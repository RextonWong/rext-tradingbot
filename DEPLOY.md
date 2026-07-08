# Deploying to a Hetzner VPS (24/7 operation)

The whole stack (Postgres + autopilot + dashboard) runs via Docker Compose on
one small server. Once set up, the bot keeps running with your laptop off.

## 1. Create the server (~10 min, one time)

1. Sign up at https://www.hetzner.com/cloud and create a project.
2. Add your SSH key (Security -> SSH keys). On Windows, print yours with
   `type %USERPROFILE%\.ssh\id_ed25519.pub` (or create one: `ssh-keygen -t ed25519`).
3. Create a server: **CX22** (2 vCPU / 4 GB, ~€4/mo), image **Ubuntu 24.04**,
   location Falkenstein/Helsinki (fine for US markets), select your SSH key.
4. Note the server IP. Everything below happens over `ssh root@<IP>`.

## 2. Install Docker on the server (one time)

```bash
ssh root@<IP>
curl -fsSL https://get.docker.com | sh
```

## 3. Copy the project up (from your laptop)

From `C:\Users\Rexton` in Git Bash — copies code AND your .env (secrets travel
over SSH, which is fine; they are dockerignored so they never end up in the image):

```bash
rsync -av --exclude .venv --exclude .git --exclude __pycache__ --exclude .pytest_cache \
  Rext_TradingBot/ root@<IP>:/opt/rext-tradingbot/
```

(If rsync is unavailable, `scp -r` works too.)

## 4. First start

```bash
ssh root@<IP>
cd /opt/rext-tradingbot
docker compose up -d --build
docker compose logs -f autopilot   # watch it come up; Ctrl-C stops watching, not the bot
```

Postgres initializes itself from `db/schema.sql` on first boot. In
`WEBULL_ENV=test` the autopilot starts unattended. **The first run creates a
fresh Webull token — expect the ~2 minute PENDING wait** (and if Webull asks
for 2FA on the new machine, the log will say so).

## 5. Reaching the dashboard (SSH tunnel — do not expose it publicly)

The dashboard has no login and can pause the bot / change risk limits, so it
is bound to the server's localhost only. From your laptop:

```bash
ssh -L 8501:localhost:8501 root@<IP>
```

Keep that terminal open and browse to http://localhost:8501 as usual.

## 6. Going live (WEBULL_ENV=my)

1. Edit `/opt/rext-tradingbot/.env` on the server: `WEBULL_ENV=my`.
2. `docker compose up -d --force-recreate autopilot`
3. `docker attach rext-autopilot` — it is waiting at the typed confirmation.
   Check the account ID and buying power it prints, type `yes`.
4. Detach WITHOUT killing it: **Ctrl-P then Ctrl-Q** (Ctrl-C would stop the bot).

The same applies after any server reboot while in live mode: the container
restarts automatically but waits at the confirmation prompt until you attach.
In test mode, reboots need nothing — everything self-starts.

## Day-to-day commands

| What | How |
|---|---|
| Pause / resume trading | Dashboard sidebar (through the SSH tunnel) |
| Watch the bot's log | `docker compose logs -f autopilot` |
| Stop / start the whole stack | `docker compose down` / `docker compose up -d` |
| Deploy code changes | re-run the rsync, then `docker compose up -d --build` |
| DB shell | `docker compose exec db psql -U user rext_tradingbot` |

Trade history lives in the `pgdata` Docker volume and survives restarts,
rebuilds, and reboots. The local laptop database does not move to the server
(nothing of value in it yet — settings re-seed with defaults).
