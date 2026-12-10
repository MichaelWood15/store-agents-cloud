# Store agents

AI agents that handle the daily operations work of an online store, with a human approval step before anything touches money.

They run against [Medusa](https://medusajs.com), an open-source e-commerce platform, through an MCP server that wraps Medusa's admin API. The agents are built on the Claude Agent SDK, and every run is scheduled, logged and capped in cost.

| Agent | What it does | Writes to the store? |
|---|---|---|
| `sweep` | Finds orders stuck unpaid, unfulfilled or unshipped | No |
| `briefing` | Daily summary: sales, stuck orders, returns and refunds, low stock, anomalies | No |
| `returns-prep` | Applies the return policy, files refund proposals and emails approvers | No, proposals only |

## How it fits together

```
 Cloud Scheduler ──▶ Cloud Run job: store-agents run <agent>
                        │
                        ├─ Claude Agent SDK ──▶ medusa_mcp (MCP server) ──▶ Medusa admin API
                        │                         read tools always; write tools only
                        │                         behind preview + single-use token
                        │
                        ├─ approval queue (SQLite / Postgres) ── hard limits in code
                        │
                        └─ report ──▶ email / Slack / file

 Approver's inbox ──▶ confirm page (Starlette) ──▶ re-check live store ──▶ refund via MCP write tool
```

## Safety design

The model never gets to move money on its own:

- **Read and write are separate.** The agents get read-only tools. Refunds run through a separate write server, and only after a person approves.
- **Every write is previewed first.** A write tool returns a preview and a single-use token bound to the exact action and arguments. The action only runs if called again with the same arguments and that token, so a model can't preview one refund and execute a different one.
- **Hard limits live in code, not the prompt.** A refund can't exceed what the returned items are worth, per-refund and per-day caps apply, the payment must belong to the order, and each return can have only one live proposal.
- **Everything is audited.** Every tool call, proposal, email and decision is written to an audit table.

## How a refund gets approved

1. `returns-prep` files a proposal in the queue. The queue enforces hard limits in code (refund no more than the returned items are worth, per-refund and per-day caps, payment must belong to the order, one live proposal per return).
2. Each approver whose ceiling covers the amount gets an email with their own link.
3. The link opens a small confirm page. **Opening it changes nothing**, so email scanners that follow links can't approve a refund. A person has to click Confirm (or Reject with a reason).
4. Confirm re-checks everything against the live store, then runs the refund through the write MCP server (preview, compare amount, single-use token). Every step lands in the audit table.

Links: 256-bit random token, only its hash is stored, bound to one proposal and one approver, expire after `link_ttl_hours` (never later than the proposal), invalid and expired look identical, repeated bad guesses from one address are rate limited. Known limit: whoever holds the link can act as that approver until it expires, so forwarded emails are a risk. Keep `link_ttl_hours` short and approver ceilings sensible.

## Layout

```
src/medusa_mcp/        MCP server for the Medusa admin API (read tools, previewed write tools)
src/store_agents/
  settings.py          client config file + environment
  db.py                SQLite/Postgres schema and audit
  approvals.py         proposal queue and hard limits
  decisions.py         approve/reject; shared by the confirm page and CLI
  notify.py            sending email (SMTP or console), approval links, proposal emails
  runner.py            runs one agent, stores and delivers its report
  delivery.py          report delivery: stdout / file / Slack / email
  agents/              sweep.py, briefing.py, returns_prep.py
  web/app.py           the confirm page
  cli.py               entrypoint
config/client.example.toml
deploy/gcp/            setup, build, deploy-web, deploy-jobs scripts
tests/                 66 tests against a fake Medusa (no model calls)
Dockerfile
```

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
cp .env.example .env            # fill in STORE_API_KEY etc.; load it with: set -a; source .env; set +a
.venv/bin/store-agents check-config
.venv/bin/store-agents run returns-prep     # with [email] transport "console", emails print instead of sending
.venv/bin/store-agents web                  # the confirm page on 127.0.0.1:8765
.venv/bin/python -m unittest discover -s tests -t .
```

Locally the agents use your Claude Code login unless `ANTHROPIC_API_KEY` is set. In a container you must set `ANTHROPIC_API_KEY`.

### Real email

Set `[email] transport = "smtp"` in the client config, plus `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` and `PUBLIC_BASE_URL` (the confirm page's address; it refuses `smtp` while that still points at localhost). Then check delivery before relying on it:

```bash
store-agents email-test --to you@example.com
```

New sending addresses often land in spam until the sender domain has SPF and DKIM records; that's DNS setup with your mail provider, not code.

## Deploy to Google Cloud Run

One Google Cloud project per client. For just the daily briefing (no approvals page or database), run `00_cost_cap.sh` and then `reports_only.sh`. The full deploy is below. You need the `gcloud` CLI, signed in, and billing enabled.

1. `cp deploy/gcp/env.example.sh deploy/gcp/env.sh` and fill it in.
2. **Hard spending cap first:** link billing, then `CAP_USD=20 BILLING_ACCOUNT=... bash deploy/gcp/00_cost_cap.sh`. A budget alone only sends alerts; this adds a function that removes billing from the project when the budget is exceeded (Google's documented pattern). It ends with a dry-run test that must print PASS. Caveats: cost data lags, so spending can overshoot slightly; removing billing stops everything in the project and resources may be deleted. Fine for a test project; think twice for production.
3. `bash deploy/gcp/01_setup.sh` — APIs, repository, service accounts, Cloud SQL, empty secrets. Then add the secret values it lists.
4. `bash deploy/gcp/02_build.sh` — builds the image with Cloud Build (no local Docker needed; native amd64).
5. `bash deploy/gcp/03_deploy_web.sh` — the confirm page as a public Cloud Run service (the link token is the credential). Prints its URL.
6. `bash deploy/gcp/04_deploy_jobs.sh` — one job per agent, scheduled with Cloud Scheduler, pointed at the page URL.

The client config file must be in the image: put it under `config/` before building and set `CLIENT_CONFIG_FILE` in `env.sh`.

## Status: what's tested and what isn't

Running for real:
- **The morning briefing is deployed** as a scheduled Cloud Run job (`deploy/gcp/reports_only.sh`): Cloud Scheduler starts it each morning, it reads the store and emails the report. A run costs about $0.07 in model usage, and the project has a hard spending cap (`00_cost_cap.sh`).
- **Refund approval end to end with real email:** `returns-prep` filed a proposal, the approver got the email, confirmed on the page, and the refund executed against a Medusa demo store.

Tested:
- 66 tests against a fake Medusa store (no model calls), including the full path (proposal, email, link, confirm page, refund through the write server), opening a link changing nothing, forms refused without their token, cross-site posts refused, invalid vs expired links, rate limiting, per-approver ceilings, double approval, and store changes caught at approval time.
- The sample approval email renders correctly on a phone-sized screen.

Not yet done:
- The full cloud deploy of the approvals page with Cloud SQL (`01_setup.sh`, `03`, `04`). Approvals so far ran from a local machine.
- Postgres. Only SQLite has been exercised.
- A Shopify adapter. Only Medusa stores work today.
- Alerts when a scheduled job fails or doesn't run, and data retention for reports, links and audit events.
