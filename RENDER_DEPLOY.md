# Deploying to Render + Supabase

- **Database:** Supabase Postgres (project `qxldfnwbjvmcvsrcwmxa`, region ap-south-1).
- **Autopilot:** Render Background Worker (`rext-autopilot`), Singapore, about US$7/month.
- **Dashboard:** Render free Web Service (`rext-dashboard`), Singapore.

Both services are defined in `render.yaml` and auto-deploy on every push to `main`.

## 1. Database (already done 2026-10-13)

`db/schema.sql` is idempotent, so it's safe to re-run after any schema change:

```bash
psql "$SUPABASE_DATABASE_URL" -f db/schema.sql
```

It also turns on row-level security and revokes Supabase's `anon` and
`authenticated` API roles from every table. Every table is bot-internal, and
`bot_settings`/`webull_token` work as control surfaces. Check that the public
API is shut with:

```bash
curl -s "https://qxldfnwbjvmcvsrcwmxa.supabase.co/rest/v1/bot_settings?select=*" -H "apikey: <publishable key>"
```

This should return `permission denied`.

Use the **Session pooler** connection string (Supabase → Connect →
Connection String → Session pooler, port 5432):

- Render can't reach Supabase's IPv6-only direct host.
- The autopilot's single-instance lock is a Postgres advisory lock, which
  needs session mode. The transaction pooler (port 6543) won't work.

Percent-encode special characters in the password (for example `@` → `%40`), and
add `?sslmode=require`.

## 2. Create the blueprint

1. https://dashboard.render.com → **New** → **Blueprint** → select the
   `rext-tradingbot` GitHub repo.
2. Fill in the secrets it asks for. Copy them from `.env`, except
   `DASHBOARD_PASSWORD`, which you choose (make it strong; the URL is public).
   `DATABASE_URL` is the Supabase session-pooler string above, on **both**
   services.
3. **Apply.**

## 3. Webull token

A brand-new Webull API token has to be approved (2FA) in the Webull app
before it works, and Render's disk is wiped on every deploy. So the token is
kept in the `webull_token` table:

- It's restored to `conf/token.txt` before each client is built.
- It's saved back after each client is built.

Webull extends the token every time it's used, and the autopilot rebuilds
its client every trading day. If the bot is ever off for more than about
15 days, the token expires. Then the worker log shows the token stuck in
PENDING: approve it in the Webull app and the bot continues.

## 4. Dry run → live

The worker ships with `AUTOPILOT_DRY_RUN=1`. Each trading day at 15:45 New
York time, it:

- reads the real account,
- logs to `decisions` exactly what it would trade,
- sends the plan to Telegram,
- **places nothing.**

To go live: worker → **Environment** → set `AUTOPILOT_DRY_RUN=0` → save. The
worker redeploys and, because `AUTOPILOT_AUTO_CONFIRM_LIVE=1`, starts trading
immediately. It logs and Telegrams the account id and balance; no dashboard
click is needed. To require a dashboard click on every start instead, delete
`AUTOPILOT_AUTO_CONFIRM_LIVE`.

## Day-to-day

| What | How |
|---|---|
| Pause / resume | Dashboard sidebar |
| Risk level, kill-switch floor, limits | Dashboard → Strategy & risk settings |
| Watch the bot | Worker → Logs, plus the daily Telegram summary |
| Deploy code changes | `git push`; Render auto-deploys |
| Stop everything | Suspend the worker in Render |
| Re-run the backtest | `python -m backtest.trend_parity_backtest --target-vol 0.40` |

Only one autopilot can ever trade. Every copy, on Render or a laptop pointed
at the same database, competes for the same Postgres advisory lock, and a
second copy exits immediately.
