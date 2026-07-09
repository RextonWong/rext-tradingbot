# Deploying to Render (24/7 operation)

Render runs the stack as three pieces defined in `render.yaml`: a managed
Postgres, the autopilot as a Background Worker, and the dashboard as a Web
Service. ~$21/mo total on starter plans (see the cost note in render.yaml
for the -$7 local-dashboard option).

## 1. Prerequisite: the repo on GitHub

Render deploys from GitHub. The repo must be pushed (private is fine —
Render gets access via the GitHub app authorization).

## 2. Create the blueprint

1. https://dashboard.render.com -> **New** -> **Blueprint**
2. Connect GitHub and select the `rext-tradingbot` repo
3. Render reads `render.yaml` and lists what it will create. It will prompt
   for the secret values:
   - `WEBULL_APP_KEY` / `WEBULL_APP_SECRET` — from your `.env`
   - `GOOGLE_API_KEY` — from your `.env`
   - `WEBULL_ACCOUNT_ID` — your account id (skips a lookup; from `.env` or
     the confirmation banner)
   - `DASHBOARD_PASSWORD` — CHOOSE A STRONG ONE; the dashboard URL is public
4. **Apply**. The first build takes a few minutes. Then do step 3 before
   the worker can do anything useful — the schema is not applied
   automatically on Render.

## 3. Apply the schema (one time)

Render's managed Postgres doesn't run init scripts. After the database is
live: open the database in the Render dashboard -> **Connect** -> copy the
**External** `psql` command, run it from your laptop with the schema:

```bash
psql "<external-connection-string>" < db/schema.sql
```

(Or use Render's built-in web shell for the database and paste db/schema.sql.)

## 4. First run (test env)

The blueprint ships with `WEBULL_ENV=test`. Watch the worker's **Logs** tab:
expect the Webull token creation (~2 min PENDING -> NORMAL). The token cache
is on ephemeral disk — each deploy/restart redoes this dance; it is
automatic but adds ~2 minutes before the first scan.

The dashboard is at `https://rext-dashboard-XXXX.onrender.com` — it asks for
DASHBOARD_PASSWORD.

## 5. Going live

1. Worker service -> **Environment** -> set `WEBULL_ENV=my` (and on the
   dashboard service too) -> save; the worker redeploys.
2. The worker starts, connects to Webull, and **waits** — headless processes
   can't take the typed "yes", so it publishes a confirmation request
   instead.
3. Open the dashboard: a red banner shows the account id and buying power
   with a **Confirm live trading session** button. Clicking it is the
   session authorization — the worker then trades automatically until it
   stops/restarts. Every restart requires a fresh confirmation, so after
   any deploy or crash-restart in live mode, check the dashboard.

## Day-to-day

| What | How |
|---|---|
| Pause / resume trading | Dashboard sidebar (works from anywhere, password-gated) |
| Watch the bot log | Worker service -> Logs (live tail) |
| Change settings/strategy | Dashboard ⚙️ Bot settings |
| Deploy code changes | `git push` — Render auto-deploys on commit |
| Stop everything | Suspend the worker service in Render |

## Differences vs the Hetzner/docker-compose setup

- Live confirmation is the dashboard button (no terminal attach on Render).
- Dashboard is a public URL protected only by DASHBOARD_PASSWORD — pick a
  strong one, or delete the dashboard service and run it locally.
- Webull token cache does not survive deploys (ephemeral disk).
- DEPLOY.md (Hetzner) remains valid if you ever switch back.
