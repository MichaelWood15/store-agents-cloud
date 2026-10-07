# Store agents (cloud)

The hostable version of the demo in `../medusa-mcp-server`. Same agents and
safety design, restructured to run per client on Google Cloud Run, with
refund approvals by email.

| Agent | What it does | Writes to the store? |
|---|---|---|
| `sweep` | Finds orders stuck unpaid, unfulfilled or unshipped | No |
| `briefing` | Daily summary: sales, stuck orders, returns and refunds, low stock, anomalies | No |
| `returns-prep` | Applies the return policy, files refund proposals and emails approvers | No, proposals only |

## How a refund gets approved

1. `returns-prep` files a proposal in the queue. The queue enforces hard limits in code (refund no more than the returned items are worth, per-refund and per-day caps, payment must belong to the order, one live proposal per return).
2. Each approver whose ceiling covers the amount gets an email with their own link.
3. The link opens a small confirm page. **Opening it changes nothing**, so email scanners that follow links can't approve a refund. A person has to click Confirm (or Reject with a reason).
4. Confirm re-checks everything against the live store, then runs the refund through the write MCP server (preview, compare amount, single-use token). Every step lands in the audit table.

Links: 256-bit random token, only its hash is stored, bound to one proposal and one approver, expire after `link_ttl_hours` (never later than the proposal), invalid and expired look identical, repeated bad guesses from one address are rate limited. Known limit: whoever holds the link can act as that approver until it expires, so forwarded emails are a risk. Keep `link_ttl_hours` short and approver ceilings sensible.

## Layout

```
src/medusa_mcp/        MCP server (copied unchanged from the demo, plus return item detail)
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
tests/                 63 tests against a fake Medusa (no model calls)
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

One Google Cloud project per client. You need the `gcloud` CLI, signed in, and billing enabled.

1. `cp deploy/gcp/env.example.sh deploy/gcp/env.sh` and fill it in.
1. **Hard spending cap first:** link billing, then `CAP_USD=20 BILLING_ACCOUNT=... bash deploy/gcp/00_cost_cap.sh`. A budget alone only sends alerts; this adds a function that removes billing from the project when the budget is exceeded (Google's documented pattern). It ends with a dry-run test that must print PASS. Caveats: cost data lags, so spending can overshoot slightly; removing billing stops everything in the project and resources may be deleted. Fine for a test project; think twice for production.
2. `bash deploy/gcp/01_setup.sh` — APIs, repository, service accounts, Cloud SQL, empty secrets. Then add the secret values it lists.
3. `bash deploy/gcp/02_build.sh` — builds the image with Cloud Build (no local Docker needed; native amd64).
4. `bash deploy/gcp/03_deploy_web.sh` — the confirm page as a public Cloud Run service (the link token is the credential). Prints its URL.
5. `bash deploy/gcp/04_deploy_jobs.sh` — one job per agent, scheduled with Cloud Scheduler, pointed at the page URL.

The client config file must be in the image: put it under `config/` before building and set `CLIENT_CONFIG_FILE` in `env.sh`.

## Status: what's tested and what isn't

Tested:
- 63 tests, including the full path (proposal, email, link, confirm page, refund through the write server against a fake store), opening a link changing nothing, forms refused without their token, cross-site posts refused, invalid vs expired links, rate limiting, per-approver ceilings, double approval and store changes caught at approval time.
- The container image builds (arm64) and runs the sweep end to end with a real API key and the real local store.
- The sample approval email renders correctly on a phone-sized screen.

Not yet tested:
- Sending through a real SMTP provider, and inbox/spam behaviour.
- The amd64 build and anything on Google Cloud. The deploy scripts follow Google's docs but have never been run.
- Postgres. Only SQLite has been exercised.
- `briefing` and `returns-prep` runs against a real model with this version (the sweep has run in the container).

Not built:
- A Shopify adapter. Only Medusa stores work today.
- Alerts when a scheduled job fails or doesn't run.
- Data retention for reports, links and audit events.
