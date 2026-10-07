"""Tests for the hosted package: settings, the approval queue, decisions
(including a full refund through the write MCP server) and the approvals page.
Everything runs against the fake Medusa and a temporary SQLite database; no
model calls and no real store."""
from __future__ import annotations

import asyncio
import copy
import html
import os
import re
import secrets
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from tests.fake_medusa import VALID_KEY, FakeMedusa

from store_agents import approvals, db, notify, settings
from store_agents.decisions import DecisionError, approve, reject
from medusa_mcp.http import MedusaClient

RETURN = {
    "id": "ret_req", "order_id": "order_1", "status": "requested", "created_at": "2026-09-15T12:00:00Z",
    "items": [{
        "id": "retitem_1", "item_id": "item_1", "quantity": 2, "received_quantity": 0,
        "reason_id": "rr_damaged", "note": None,
        "item": {"id": "item_1", "title": "Lash Serum", "variant_title": "30ml", "variant_sku": "LASH-01", "unit_price": 40.0},
        "reason": {"id": "rr_damaged", "label": "Arrived damaged", "value": "damaged"},
    }],
}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeMedusa().__enter__()
        self.fake.db["returns"].append(copy.deepcopy(RETURN))
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {
            "CLIENT_CONFIG": "config/client.example.toml",
            "DATABASE_URL": f"sqlite:///{Path(self.tmp.name) / 'test.db'}",
            "STORE_BASE_URL": self.fake.url,
            "STORE_API_KEY": VALID_KEY,
            "PUBLIC_BASE_URL": "https://approvals.example.test",
        }
        self._old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        settings.get.cache_clear()
        self.s = settings.get()
        self.reader = MedusaClient(self.fake.url, VALID_KEY)

    def tearDown(self) -> None:
        for k, v in self._old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        settings.get.cache_clear()
        eng = db._engines.pop(self.env["DATABASE_URL"], None)
        if eng is not None:
            eng.dispose()
        self.fake.__exit__()
        self.tmp.cleanup()

    def propose(self, amount: float = 80.0) -> str:
        return approvals.propose_refund(
            self.s, self.reader, agent="test", order_id="order_1", return_id="ret_req", payment_id="pay_1",
            amount=amount, refund_reason_id=None, rationale="damaged", evidence=["reason: Arrived damaged"],
        )["proposal_id"]

    def refunds(self) -> list:
        return self.fake.db["orders"][0]["payment_collections"][0]["payments"][0]["refunds"]


class TestSettings(Base):
    def test_example_config_loads(self):
        self.assertEqual(self.s.client_name, "Demo Store")
        self.assertEqual(self.s.timezone.key, "America/New_York")
        self.assertEqual(self.s.approver("OWNER@example.com").max_refund, 500.0)
        self.assertIsNone(self.s.approver("stranger@example.com"))

    def test_slack_without_webhook_is_an_error(self):
        cfg = Path(self.tmp.name) / "c.toml"
        cfg.write_text('[delivery]\nchannel = "slack"\n')
        os.environ.pop("SLACK_WEBHOOK_URL", None)
        with self.assertRaises(settings.ConfigError):
            settings.load(cfg)

    def test_unsupported_platform_is_an_error(self):
        cfg = Path(self.tmp.name) / "c.toml"
        cfg.write_text('[store]\nplatform = "shopify"\n')
        with self.assertRaises(settings.ConfigError):
            settings.load(cfg)


class TestQueue(Base):
    def test_rules_enforced_on_propose(self):
        for kwargs, needle in [
            (dict(amount=90.0), "worth"),
            (dict(amount=200.0), "per-refund limit"),
            (dict(payment_id="pay_2"), "does not belong"),
        ]:
            args = dict(agent="t", order_id="order_1", return_id="ret_req", payment_id="pay_1", amount=80.0,
                        refund_reason_id=None, rationale="r", evidence=[])
            args.update(kwargs)
            with self.assertRaisesRegex(approvals.PolicyError, needle):
                approvals.propose_refund(self.s, self.reader, **args)

    def test_return_already_refunded_elsewhere_is_rejected(self):
        payment = self.fake.db["orders"][0]["payment_collections"][0]["payments"][0]
        payment["refunds"].append({"id": "ref_prev", "amount": 40.0, "note": "Return ret_req on order #1001. Proposal prop_old."})
        with self.assertRaisesRegex(approvals.PolicyError, "already refunded"):
            self.propose(40.0)

    def test_one_live_proposal_per_return(self):
        self.propose()
        with self.assertRaisesRegex(approvals.PolicyError, "already has proposal"):
            self.propose()


class TestDecisions(Base):
    def test_approve_refunds_through_write_server(self):
        pid = self.propose(80.0)
        before = len(self.refunds())
        msg = asyncio.run(approve(self.s, pid, "owner@example.com"))
        self.assertIn("Refunded", msg)
        self.assertEqual(len(self.refunds()), before + 1)
        self.assertEqual(self.refunds()[-1]["amount"], 80.0)
        self.assertEqual(approvals.executed_today(self.s), 80.0)
        events = db.rows(db.engine(self.s.database_url), "SELECT source FROM audit_events")
        self.assertIn("decisions", {e["source"] for e in events})

    def test_approver_ceiling(self):
        pid = self.propose(80.0)
        with self.assertRaisesRegex(DecisionError, "up to 50.00"):
            asyncio.run(approve(self.s, pid, "support@example.com"))
        self.assertEqual(approvals.pending(self.s)[0]["id"], pid)  # still pending, not consumed

    def test_strangers_cannot_decide(self):
        pid = self.propose()
        with self.assertRaisesRegex(DecisionError, "not an approver"):
            asyncio.run(approve(self.s, pid, "stranger@example.com"))
        with self.assertRaisesRegex(DecisionError, "not an approver"):
            reject(self.s, pid, "stranger@example.com", "no")

    def test_no_double_approval(self):
        pid = self.propose()
        asyncio.run(approve(self.s, pid, "owner@example.com"))
        with self.assertRaisesRegex(DecisionError, "not pending"):
            asyncio.run(approve(self.s, pid, "owner@example.com"))

    def test_store_changed_since_proposal(self):
        pid = self.propose(80.0)
        self.fake.db["returns"][-1]["status"] = "received"  # someone processed it in the store meanwhile
        with self.assertRaisesRegex(DecisionError, "not 'requested'"):
            asyncio.run(approve(self.s, pid, "owner@example.com"))
        self.assertEqual(approvals.history(self.s)[0]["status"], "failed")

    def test_reject_needs_reason(self):
        pid = self.propose()
        with self.assertRaisesRegex(DecisionError, "reason"):
            reject(self.s, pid, "owner@example.com", "  ")
        self.assertIn("Rejected", reject(self.s, pid, "owner@example.com", "duplicate"))


class TestEmail(Base):
    def setUp(self) -> None:
        super().setUp()
        notify.OUTBOX.clear()

    def test_emails_only_eligible_approvers_with_own_links(self):
        pid = self.propose(80.0)  # support lead's ceiling is 50, owner's 500
        result = notify.send_proposal_emails(self.s, [pid])
        self.assertEqual(result, {"sent": 1, "problems": []})
        self.assertEqual([m["to"] for m in notify.OUTBOX], ["owner@example.com"])
        mail = notify.OUTBOX[0]
        self.assertIn("$80.00", mail["subject"])
        self.assertRegex(mail["text"], r"https://approvals\.example\.test/r/[A-Za-z0-9_-]{40,}")
        self.assertIn("Review and confirm", mail["html"])
        self.assertIn("nothing is refunded until you click Confirm", mail["html"])

    def test_small_refund_goes_to_both_with_different_tokens(self):
        self.fake.db["orders"][0]["payment_collections"][0]["payments"][0]["refunds"].clear()
        # one 40-value item: 1 x 40
        self.fake.db["returns"][-1]["items"][0]["quantity"] = 1
        pid = self.propose(40.0)
        notify.send_proposal_emails(self.s, [pid])
        urls = [re.search(r"https://\S+", m["text"]).group(0) for m in notify.OUTBOX]
        self.assertEqual(sorted(m["to"] for m in notify.OUTBOX), ["owner@example.com", "support@example.com"])
        self.assertEqual(len(set(urls)), 2)

    def test_tokens_are_stored_hashed(self):
        pid = self.propose(80.0)
        notify.send_proposal_emails(self.s, [pid])
        token = re.search(r"/r/([A-Za-z0-9_-]+)", notify.OUTBOX[0]["text"]).group(1)
        rows = db.rows(db.engine(self.s.database_url), "SELECT token_hash FROM approval_links")
        self.assertNotIn(token, rows[0]["token_hash"])
        self.assertEqual(len(rows[0]["token_hash"]), 64)

    def test_refund_above_every_limit_emails_nobody(self):
        pid = self.propose(80.0)
        db.execute(db.engine(self.s.database_url), "UPDATE proposals SET amount = 900 WHERE id = :id", id=pid)
        result = notify.send_proposal_emails(self.s, [pid])
        self.assertEqual(result["sent"], 0)
        self.assertIn("above every approver's limit", result["problems"][0])

    def test_html_in_proposal_text_is_escaped(self):
        pid = self.propose(80.0)
        db.execute(db.engine(self.s.database_url), "UPDATE proposals SET rationale = :r WHERE id = :id",
                   r="<script>alert(1)</script>", id=pid)
        notify.send_proposal_emails(self.s, [pid])
        self.assertNotIn("<script>alert(1)", notify.OUTBOX[0]["html"])

    def test_link_never_outlives_proposal(self):
        pid = self.propose(80.0)
        db.execute(db.engine(self.s.database_url), "UPDATE proposals SET expires_at = :e WHERE id = :id",
                   e=(db.now() + timedelta(hours=2)).isoformat(), id=pid)
        notify.send_proposal_emails(self.s, [pid])
        row = db.rows(db.engine(self.s.database_url), "SELECT expires_at FROM approval_links")[0]
        self.assertLess(datetime.fromisoformat(row["expires_at"]), db.now() + timedelta(hours=3))


    def test_real_email_with_local_links_sends_nothing(self):
        pid = self.propose(80.0)
        s = replace(self.s, email_transport="smtp", public_base_url="http://127.0.0.1:8765")
        result = notify.send_proposal_emails(s, [pid])
        self.assertEqual(result["sent"], 0)
        self.assertIn("PUBLIC_BASE_URL", result["problems"][0])
        self.assertEqual(notify.OUTBOX, [])


class TestConfirmPage(Base):
    def setUp(self) -> None:
        super().setUp()
        from starlette.testclient import TestClient
        from store_agents.web import app as web
        web._FAILS.clear()
        self.web = web
        self.c = TestClient(web.app, base_url="http://127.0.0.1")
        notify.OUTBOX.clear()
        self.pid = self.propose(80.0)
        notify.send_proposal_emails(self.s, [self.pid])
        self.token = re.search(r"/r/([A-Za-z0-9_-]+)", notify.OUTBOX[0]["text"]).group(1)

    def test_opening_the_link_changes_nothing(self):
        before = len(self.refunds())
        for _ in range(3):  # an email scanner may fetch it repeatedly
            r = self.c.get(f"/r/{self.token}")
            self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.refunds()), before)
        self.assertEqual(approvals.pending(self.s)[0]["id"], self.pid)
        self.assertIn("Store checks pass", r.text)
        self.assertIn("Confirm refund of $80.00", r.text)

    def test_confirm_runs_the_refund_as_that_approver(self):
        page = self.c.get(f"/r/{self.token}").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        done = self.c.post(f"/r/{self.token}/approve", data={"csrf": csrf})
        self.assertIn("Refunded", done.text)
        self.assertEqual(self.refunds()[-1]["amount"], 80.0)
        self.assertEqual(approvals.history(self.s)[0]["decided_by"], "owner@example.com")
        again = self.c.get(f"/r/{self.token}").text
        self.assertIn("Refunded by owner@example.com", again)
        self.assertNotIn("Confirm refund of", again)

    def test_post_needs_the_form_token(self):
        self.assertEqual(self.c.post(f"/r/{self.token}/approve", data={"csrf": "wrong"}).status_code, 403)
        self.assertEqual(self.c.post(f"/r/{self.token}/approve").status_code, 403)
        self.assertEqual(len(self.refunds()), 1)  # only the seed refund

    def test_cross_site_post_refused(self):
        csrf = self.web._csrf(self.token)
        r = self.c.post(f"/r/{self.token}/approve", data={"csrf": csrf}, headers={"origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)

    def test_browser_posts_with_real_or_null_origin_work(self):
        csrf = self.web._csrf(self.token)
        same = self.c.post(f"/r/{self.token}/reject", data={"csrf": csrf, "note": " "},
                           headers={"origin": "http://127.0.0.1"})
        self.assertIn("reason", same.text)  # got past the origin check, stopped at the empty reason
        null = self.c.post(f"/r/{self.token}/reject", data={"csrf": csrf, "note": " "}, headers={"origin": "null"})
        self.assertIn("reason", null.text)
        forged = self.c.post(f"/r/{self.token}/reject", data={"csrf": "wrong", "note": "x"}, headers={"origin": "null"})
        self.assertEqual(forged.status_code, 403)

    def test_invalid_and_expired_links_look_the_same(self):
        db.execute(db.engine(self.s.database_url), "UPDATE approval_links SET expires_at = :e",
                   e=(db.now() - timedelta(minutes=1)).isoformat())
        expired = self.c.get(f"/r/{self.token}")
        unknown = self.c.get("/r/" + "x" * 43)
        self.assertEqual((expired.status_code, expired.text), (unknown.status_code, unknown.text))
        self.assertIn("isn't valid anymore", html.unescape(expired.text))

    def test_guessing_is_rate_limited(self):
        codes = [self.c.get("/r/" + secrets.token_urlsafe(32)).status_code for _ in range(18)]
        self.assertEqual(codes[:15], [404] * 15)
        self.assertEqual(set(codes[15:]), {429})

    def test_reject_through_the_link(self):
        csrf = self.web._csrf(self.token)
        self.assertIn("reason", self.c.post(f"/r/{self.token}/reject", data={"csrf": csrf, "note": " "}).text)
        done = self.c.post(f"/r/{self.token}/reject", data={"csrf": csrf, "note": "duplicate"})
        self.assertIn("Rejected", done.text)
        self.assertEqual(len(self.refunds()), 1)

    def test_changed_store_blocks_the_button(self):
        self.fake.db["returns"][-1]["status"] = "received"
        page = self.c.get(f"/r/{self.token}").text
        self.assertIn("not 'requested'", html.unescape(page))
        self.assertRegex(page, r"<button type=\"submit\" class=\"primary\" disabled>")

    def test_security_headers(self):
        r = self.c.get(f"/r/{self.token}")
        self.assertEqual(r.headers["referrer-policy"], "same-origin")
        self.assertEqual(r.headers["x-frame-options"], "DENY")
        self.assertEqual(self.c.get("/healthz").text, "ok")


class TestReportEmail(Base):
    def test_report_goes_to_recipients_as_html_and_text(self):
        from store_agents import delivery
        notify.OUTBOX.clear()
        s = replace(self.s, delivery_channel="email")
        body = "# Sweep\n\n**2 stuck.** Here:\n\n| Order | Total |\n|---|---|\n| #1 | 30 |\n\n- one\n- <b>two</b>"
        delivery.deliver(s, title="Sweep", body=body, slug="sweep", date="2026-10-06")
        mail = notify.OUTBOX[0]
        self.assertEqual(mail["to"], "owner@example.com")
        self.assertIn("<table", mail["html"])
        self.assertIn("<strong>2 stuck.</strong>", mail["html"])
        self.assertIn("&lt;b&gt;two&lt;/b&gt;", mail["html"])
        self.assertEqual(mail["text"], body)


if __name__ == "__main__":
    unittest.main()
