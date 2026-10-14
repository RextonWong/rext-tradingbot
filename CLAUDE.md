# Webull Trading Bot — Project Context

## What this is
An automated trading bot for a small (~US$280, Oct 2026) Webull account.
Since 2026-10-13 it is **fully rules-based**: no LLM makes trading
decisions. Once per trading day, near the US close, it rebalances the
account to what `strategy/trend_parity.py` says it should hold. It runs on
Render (worker + dashboard) against a Supabase Postgres database; nothing
runs on the owner's laptop anymore.

The Webull account/app is registered under Webull's **Malaysia** entity
(REGION_ID="my" — this controls which API gateway serves requests), but the
bot trades **US-listed** securities (the order payload's `market` field is
"US"). These are independent: "my" only ever refers to the account
region/WEBULL_ENV value, never to the traded market.

## Strategy reset + move to Render/Supabase (2026-10-13)
Why: the bot had silently stopped trading on ~2026-08-27 (stale local lock
file, then Docker/Postgres down on the laptop; the local
`rext_tradingbot_pgdata` volume was later found deleted — the July–Aug DB
history is gone). A post-mortem from **Webull's own order history** (the
authoritative record; `order_v2.get_order_history` works for the MY account
despite the SDK docstring saying HK/US only) showed: -$26.31 realized over
18 round trips since 2026-07-06, 15 losers, avg loss 2.5x avg win, and
-$23.06 of it on 3x ETFs (TQQQ/SOXL/SQQQ/UPRO/SOXS) traded by Gemini on a
10-minute loop — including after the 07-13 "regime" prompt rewrite. 21 of
73 orders FAILED at Webull.

Options were considered and rejected (one contract ≈ 30% of the account;
spreads/CSPs out of reach at this size). The owner chose leveraged ETFs,
but only with a strategy validated by a long backtest first.

**The strategy, v1** (2026-10-13, `strategy/regime_vol.py`, now removed):
TQQQ/UPRO 50/50 sleeves, each held only while QQQ/SPY was above its 200-day
SMA (±2% band), sized by target_vol / (3 × index vol). Backtest ~11%/yr,
-34% max DD 1999–2026 at 0.25. Key finding that carried over: a plain
200-SMA TQQQ rule lost -92% from 1999; volatility-scaled sizing is what
makes 3x funds survivable.

**The strategy, v2 — current** (2026-10-14, `strategy/trend_parity.py`,
pure functions shared by live and backtest — fix it once, like
`accounting.py`). Chosen in a bake-off the owner asked for ("maximise the
earning"): 2006–2026 daily backtests of ~15 candidates, leveraged funds
simulated before inception with ^IRX T-bill financing plus a 1.7%/yr drag
calibrated so the simulation matches the real funds over their overlap
(within ~0.5%/yr, slightly pessimistic), split in-sample 2006–2015 vs
out-of-sample 2016–2026, compared at MATCHED max drawdown (otherwise
"highest return" just means "most risk"). Research scripts were scratch,
not committed; `backtest/trend_parity_backtest.py` reproduces the winner.
- Universe: QQQ→TQQQ, SPY→UPRO, TLT→TMF (3x 20y Treasuries), GLD→UGL (2x
  gold). Each fund held only while its underlying is above its 200-day SMA
  (±2% hysteresis; held = currently owned).
- In-trend funds weighted by inverse 20-day vol of the FUND's returns, then
  scaled so the 60-day-covariance-predicted portfolio vol = target_vol,
  total capped at 97% (cash account, no margin). Idle cash → SGOV
  (T-bills; worth ~+1%/yr vs 0%).
- Rebalance a ticker only on entry (target ≥ $25) / exit (target 0 = out of
  trend) or >50% relative drift with a ≥$25 difference. A small target never
  forces an exit (that churned around the minimum). SGOV parking only when
  ≥ $100. Anything else held is sold. Missing/short/split-corrupted history
  for ANY asset aborts the whole day before any order (retry next minute).
- Decided once per NY trading day, 15:45–15:58 America/New_York.
- Results at matched -35% max DD (2006–now): v2 ~19.7%/yr (IS 20.6 / OOS
  19.3) vs v1 15.7%/yr (IS 11.8 / OOS 19.7) — v2's edge is consistency,
  v1 leaned on the 2016–26 tech bull. Diversification across stocks, long
  bonds and gold is what pays: dropping either TMF or UGL lowered Sharpe.
- Owner's risk level 0.40 (set 2026-10-14, "more aggressive"). Above
  ~0.40 the 97% cap binds: returns flatten while DD keeps growing.
- Rejected: adding small caps (TNA) / emerging markets (EDC) — worse;
  top-k momentum rotation — decent, less consistent; RSI(2) dip-buying
  overlay — +2-3%/yr but no gain at matched drawdown; hedgefundie 55/45
  UPRO/TMF — -74% DD; portfolio-level vol targeting of TQQQ/UPRO alone —
  worse than v1. Sensitivity: SMA 150/200/250 and band 0–4% all Sharpe
  0.71–0.83 (200/2% is not a lucky peak).
- **Fixed per-order fees decide the tuning at this account size.** First
  live fills (2026-10-14, all 10 orders filled, sale proceeds usable for
  same-day buys) showed Webull MY charges US$0.24 "US_STAMP_DUTY" per
  order (+US$0.01 SEC on sells) and lists a US$0.99 commission that is
  currently WAIVED (`actual_commission: 0`). Each buy/sell > 1 share is two
  orders (whole LIMIT + fractional MARKET) = two fees. At the original 25%
  threshold that was ~75 orders/yr ≈ US$19/yr ≈ 7% of a US$280 account,
  and with the waiver gone (US$1.24/order) the strategy LOST money. A 50%
  threshold + US$25 minimum: ~33 orders/yr; backtest (US$279 start, fee
  US$0.25, risk 0.40) 26.0%/yr 2006–now, 21.0% 2016–now, -40% max DD;
  still 20.9% / 12.5% at US$1.24. The 2006–2015 half (29.6%) drove most of
  the jump over 25% — expect ~+1%/yr, not +6%. 75% had -51% DD. Watch the
  `commission` block in fills: if `actual_commission` becomes 0.99, revisit
  (fewer, larger trades; maybe drop UGL/TMF until the account is bigger).
- Backtest defaults now model this: `--equity 279 --fee 0.25`.
- 2026 YTD at the switch: -12% in this configuration. Losing years in
  backtest: 2015 -19%, 2018 -19%, 2022 -21%.
- Expect ~30 orders/year, months where bonds/gold sit out entirely, and
  losing years.

**Removed** (git history has them): the Gemini decision engine
(`engine/decision_engine.py`, `engine/schema.py`), the weekly research
pipeline (`research/`, `run_research.bat`) and dynamic watchlist, the Gemini
daily report + reflection loop (`daily_report.py`, `engine/daily_report.py`),
the old LLM backtest runner, the Windows `.bat` launchers/Scheduled Tasks,
and the Hetzner docker-compose. The daily Telegram message is now the
rebalance summary itself (deterministic, no LLM). Gemini is only used by
the dashboard's optional read-only chat (`engine/chat.py`).

## Stack
- Python 3.12 (Docker image `python:3.12-slim`)
- PostgreSQL on **Supabase** (session pooler, port 5432) — decisions,
  trades, positions cache, settings, heartbeat, Webull token
- **Render**: Background Worker `rext-autopilot` (~$7/mo) + free Web
  Service `rext-dashboard` (Streamlit), both Singapore, auto-deploy on push
- Webull OpenAPI (official Python SDK, `webull-openapi-python-sdk`)
- Telegram (`notify.py`) for the daily summary and alerts

## Architecture
1. **Strategy** (`strategy/trend_parity.py`) — pure signal + order planning.
2. **Data** (`data/`) — Webull quotes and daily bars; `data/indicators.py`
   keeps only `has_implausible_gap` (unadjusted-split guard on the index
   bars). `data/webull_client.py` also restores/saves the Webull token
   to the `webull_token` table (see Deployment).
3. **Risk** (`risk/checks.py`) — deterministic, unchanged. Every strategy
   order passes `check_order` — no bypass. The strategy proposes; the risk
   layer can veto or resize.
4. **Execution** (`execution/trade_client.py`) — place/wait/cancel, with the
   cancel-fill race fix. Webull quantity rules live in
   `autopilot.split_order_quantity` (whole shares LIMIT at the far side of
   the spread, sub-share MARKET with ≤4 decimals, ≥$5 for fractional BUYs).
5. **Autopilot** (`autopilot.py`) — 60s loop: heartbeat, re-read
   `bot_settings`, and once per NY trading day in the decision window run
   `run_rebalance`: equity → kill-switch check → broker positions →
   reconcile DB positions to Webull → quotes (stale = market closed, retry
   next minute) → signals → plan → risk-check → execute or dry-run → log →
   Telegram summary. Decision rows are committed BEFORE each order, and
   `rebalance_done_today` keys off them, so a crash after an order can't
   cause a duplicate order on retry. Errors alert Telegram once per day.
   On every worker start, `startup_check` runs the same plan immediately
   as an always-dry run (decisions labelled `rules:trend_parity_v1:startup-check`,
   never counted as the day's rebalance) and Telegrams it — so a deploy
   proves the pipeline in minutes. It caught the SDK 3.x bars-shape break
   on 2026-10-14. A missing index-bars fetch aborts the run before any
   order (never "sell leftovers, buy nothing").
6. **Audit** (`db/`) — every fund's decision each day (including HOLDs,
   vetoes, dry runs; `decisions.model = 'rules:trend_parity_v1'`, v1 rows are `rules:regime_vol_v1`) and every
   trade.
7. **Dashboard** (`ui/dashboard.py`) — positions, decisions, P&L, live
   Webull balance, pause/resume, strategy & risk settings (target_vol,
   equity_floor, max $ per ticker, max exposure, max daily loss), confirm
   button for a waiting live session, read-only chat. No order path.
8. **Backtest** (`backtest/trend_parity_backtest.py`) — same strategy code,
   day-by-day in dollars, never touches Webull. Price cache in
   `backtest/data/` (gitignored, auto-downloaded).
9. **CLI** (`cli.py`) — positions, decisions, P&L from the DB.

## Environment / safety model
- `WEBULL_ENV`: `test` or `my` (live). Render worker is `my`.
- **`AUTOPILOT_DRY_RUN`: real orders only when explicitly `"0"`.** Default
  (unset or anything else) = dry run: reads the real account, logs + sends
  exactly what it would do, places nothing. Going live = changing this env
  var on the Render worker, deliberately. Not settable from the dashboard,
  and must stay that way.
- Live-session confirmation applies only when real orders will be placed:
  typed "yes" with a TTY; `AUTOPILOT_AUTO_CONFIRM_LIVE=1` skips it (logs
  account id + balance, Telegram notice) — **set on the Render worker by
  the owner's explicit choice 2026-10-13** so deploys/restarts don't wait
  for a click; otherwise the dashboard confirm button (`live_confirmations`).
  Don't extend auto-confirm further (e.g. dashboard-settable) without an
  explicit ask.
- **Single instance**: a Postgres advisory lock
  (`db.connection.acquire_autopilot_lock`), not a local file — covers every
  machine pointed at the same DB. A second autopilot exits immediately; the
  running one exits if its lock connection dies (Render restarts it).
  Requires a session-mode connection (Supabase session pooler or direct),
  NOT the transaction pooler on 6543.
- **Kill switch**: `bot_settings.equity_floor` (owner-editable; set to $150
  at launch ≈ -46% from $279, beyond the backtest's worst drawdown). Below
  it the autopilot pauses itself, places nothing, records the error and
  Telegrams. It is an "something is broken" stop, not a stop-loss — the
  strategy's exits are the regime/vol rules.
- Supabase exposes the `public` schema over its REST API to anyone with the
  publishable key. `db/schema.sql` enables RLS with no policies and revokes
  `anon`/`authenticated` on every table — keep that block when adding
  tables (it loops over all of them on every run).
- Secrets only from env vars / `.env` (gitignored). The Webull token is a
  credential: stored in `webull_token` (RLS-locked), `conf/` gitignored.

## Risk management rules (hard limits — code enforced, not suggestions)
- Max $ per ticker (`max_position_value`, $250 at launch — raise it as the
  account grows or it will cap the strategy), max total exposure
  (`max_exposure_pct`, 1.0 since v2: SGOV counts as exposure and v2 targets
  up to 97% invested + T-bills; 0.95 would resize the buys), max daily realized loss
  (`max_daily_loss`, $40 — blocks new BUYs for the day). All in
  `bot_settings`, editable from the dashboard.
- Every order passes through `risk/checks.py`. Exposure is re-computed per
  order within a rebalance so sells free room for the buys after them.

## Conventions
- `requirements.txt` is pinned. `webull-openapi-python-sdk` stays at
  2.0.12 (the version the order/fill code is verified against) — an
  unpinned Render build pulled 3.0.3, whose response shapes differ.
  Upgrade deliberately, re-verify, then bump the pin.
- All monetary values as Decimal, never float (strategy weights/vol are
  float analytics; converted to Decimal for dollar targets).
- All timestamps UTC in storage; trading-day logic uses America/New_York.
- Every decision (including HOLDs, vetoes, dry runs) and every trade gets a
  row — nothing is discarded.
- `db/schema.sql` is idempotent and additive-only; re-run it after changes
  (`psql "$DATABASE_URL" -f db/schema.sql`). Unused legacy columns
  (`watchlist`, `scan_interval_seconds`, `system_prompt`,
  `watchlist_max_size`) and the `market_memory` table are kept for that
  reason.
- `accounting.py`'s `apply_fill` is the one average-cost function.
- Validate strategy changes in the backtest before they touch the account.

## History (pre-2026-10-13)
The sections below document the Gemini-driven era and its components,
most of which were removed on 2026-10-13. Kept for context on past
incidents and decisions — they do not describe the current system.

### Performance review + guards (2026-07-10)
First ~3 live days: -$8.33 realized across 24 fills. Post-mortem on the
trade log found three loss patterns, each now countered:
1. **Same-session reversals / churn** (SQQQ sold 11 min after buying, then
   rebought 34 min later; SOXS two round trips in 2h, second one bigger) —
   countered by a deterministic cooldown in `autopilot.process_ticker`:
   no BUY within TRADE_COOLDOWN_HOURS of selling that ticker, no SELL
   within the window of buying it unless P/L < COOLDOWN_LOSS_OVERRIDE_PCT
   (cut real losers anytime). The AI is told about the cooldown and its own
   recent fills (get_recent_fills_for_ticker) in its context.
2. **Decisions on stale weekend/overnight quotes** — countered by the
   stale-quote guard: any ticker whose quote_time is older than
   STALE_QUOTE_MAX_AGE_SECONDS is skipped BEFORE the Gemini call, and
   scan_once idles the whole cycle when all quotes are stale (market
   closed). Also saves ~16 Gemini calls per closed-market cycle.
3. **Counter-trend inverse-ETF bets** ("overbought, buy SQQQ" during a
   rally — the single biggest loser at -$3.43) — countered in the strategy
   prompt (inverse ETFs only on confirmed multi-day downtrend, never on
   "overextended") and by giving the model 15-minute bars
   (data/bars.get_intraday_bars) so intraday timing isn't guessed from
   daily bars.
Plus a spread guard: BUYs are skipped when bid-ask spread > MAX_BUY_SPREAD_PCT
(market orders in a wide book are a guaranteed overpay). These guards are
code, not suggestions — the prompt repeats them so the model doesn't
propose what the code will block, but enforcement is deterministic.

### Strategy overhaul: regime following (2026-07-13)
After the first week closed 3 winners / 9 losers (-$11.28 realized, avg
loss 2x avg win, biggest losses from 3x ETFs stop-cut at -3% — which is
inside ONE normal day's range for a 3x instrument), the strategy was
rebuilt around the only leveraged-ETF approach with robust public backtest
evidence: a moving-average regime filter (long 3x only while the underlying
index is above its long-term SMAs; inverse only in a confirmed downtrend;
cash when mixed). Key changes:
- `data/indicators.py`: SMA20/50/200, ATR14, regime classification —
  computed deterministically in code, never delegated to the LLM.
- Every decision now includes a MARKET REGIME block (QQQ/SPY/SOXX daily
  trend, from 210-bar history) plus the ticker's own indicators. The model
  is instructed to never act against the regime label.
- Exits are ATR-scaled (1.5x ATR stop, ~5-9% on a 3x ETF; profit-taking
  ~2x ATR), replacing the fixed -3% rule that was harvesting noise.
- Intended pace: 0-3 trades/WEEK, holds of days-to-weeks. The prompt frames
  cash as a position.
- `autopilot.reconcile_positions()` runs at every live session start:
  positions table is forced to match Webull's position API (the broker is
  the source of truth; our table is a cache). Added after the 2026-07-13
  cancel-fill race left a phantom TQQQ share in the DB for 3 days of
  SELL_SHORT rejections. Drift corrections are Telegram-notified.

### Risk posture change (2026-07-10)
Owner explicitly wants more volatility given the small account size ("not
all my money"). Chose: keep the deterministic risk layer fully active
(no loosening/removal — that was explicitly declined), but concentrate the
watchlist. `bot_settings` now: watchlist = TQQQ,SOXL,UPRO,SQQQ,SOXS only
(dropped all plain stocks, broad ETFs, and the 1x SH); max_position_value
raised 60->100. max_exposure_pct (0.95) and max_daily_loss ($30) left
unchanged — the daily-loss halt is the backstop the owner chose to keep.
Strategy prompt rewritten around an all-leveraged universe: trend-only
entries (never counter-trend "looks tired" bets — the single costliest
mistake from the first sessions), faster profit-taking given 3x moves,
strict loss-cutting (no averaging down on a 3x instrument). Revisit the
$30 daily-loss halt if it starts triggering most sessions — that would
mean the position cap increase made it too easy to hit before the code
guards even get a chance to work.

### Research memory + macro context (2026-07-16, Phase 1)
Following an advisor conversation about giving the bot access to news/
fundamentals/money-flow/macro context, Phase 1 of a 3-phase plan was built
(Phase 2/3 — a scheduled cloud agent doing genuine open-web research and
writing it back via a git-committed JSON file — are not yet built):
- **`market_memory` table** (`db/schema.sql`): additive-only research notes
  (`ticker` NULL = macro/global, else per-symbol; `category` = research/
  news/fundamentals/macro/catalyst; `summary`/`detail`/`sentiment`/
  `sources`). Queried via `db/queries.py`'s `get_latest_memory_for_ticker`/
  `get_latest_macro_memory`/`get_all_latest_memory` (newest row per
  ticker+category, capped at `max_age_days=14` — stale research isn't shown
  at all rather than shown labeled-stale). **Memory is color, not law**: it
  is appended to the decision context as a labeled "Research notes...never
  override the market regime or risk limits above" block
  (`autopilot.build_market_data`) — the regime filter and risk layer bind
  regardless of what memory says. Nothing populates this table yet (Phase 2
  is the writer); the dashboard has a read-only "Market memory" section.
- **Volume anomaly** (`data.indicators.volume_anomaly`): today's volume vs
  the prior 20-day average (today excluded from its own baseline), shown in
  each ticker's indicator line when the ratio is computable.
- **VIXY fear-gauge + macro stance** (`data.indicators.vixy_line`,
  `macro_stance_line`): VIX itself isn't quotable via Webull
  (`INVALID_SYMBOL`), but VIXY (a VIX ETF) is — confirmed live. Unlike the
  equity index proxies, VIXY decays over time (contango roll cost) so only
  its short-term (5-day) trend is used, never its SMA level. A deterministic
  RISK-ON/RISK-OFF/MIXED line combines the three index proxies' regimes with
  VIXY's trend and is appended to the MARKET REGIME block — advisory
  context only, same as ticker memory; it does not gate trades itself.
- **Cadence**: `scan_interval_seconds` default changed 900 -> 600 (10 min),
  per the advisor-notes instruction to decide roughly every 10 minutes while
  reserving heavier research for a much slower cadence (weekly, in Phase 2).
  Applied to both the schema default and the live `bot_settings` row.

### Research memory, Phase 2: the weekly research agent (2026-07-16)
Phase 1 built the `market_memory` table and the plumbing to surface it in
decisions, but nothing populated it. Phase 2 is the writer: a headless
Claude Code agent, run weekly by a Windows Scheduled Task
(`RextTradingBot-Research`, Sunday 6pm local), that does genuine open-web
research and writes `research/market_memory.json`, which `pull_memory.py`
(called at every autopilot startup, best-effort/non-fatal) ingests into the
DB.

**This was not a simple "add a cron job" task — two real safety gaps were
found and fixed while building it, both worth remembering for any future
unattended/headless Claude Code usage on this machine:**
1. This account's global Claude Code settings
   (`skipAutoPermissionPrompt`/`skipDangerousModePermissionPrompt` in
   `~/.claude/settings.json`) were found to auto-run at least some Bash
   commands in headless (`claude -p`) mode even when they weren't on an
   explicit `--allowedTools` allowlist and `--permission-mode` was set
   explicitly. **`--allowedTools`/`--permission-mode` are not a reliable
   sandboxing boundary on this account.** `--tools` (the loaded tool SET,
   not the approval layer) was verified to be a hard boundary instead —
   confirmed by testing that a tool left out of `--tools` is reported by
   the model as literally unavailable, not just unapproved.
2. `--tools` restricts which tools exist, not which files a loaded Write
   tool can reach — by default that's anywhere under the process's working
   directory. The fix: `run_research.bat` runs `claude -p` with its cwd
   pointed at a freshly created, empty scratch directory (deleted after
   every run), never the real repo. The agent can only ever produce one
   file in a throwaway folder — it never has the *ability* to reach
   `.env`, `autopilot.py`, or `git`, regardless of what a malicious
   fetched web page tries to inject into it.

The resulting design, mirroring this project's existing "AI proposes, code
disposes" split (risk/checks.py for trades) applied to research too:
- **Agent's job only**: read the prompt (`research/research_prompt.md`,
  piped via stdin — never touched with the Read tool), use WebSearch/
  WebFetch to research the current watchlist (told to it as plain text,
  fetched beforehand by trusted code) plus the macro picture, and write
  `market_memory.json` in its sandboxed cwd. Invoked with `--tools
  "WebSearch,WebFetch,Write" --strict-mcp-config --permission-mode auto`
  — first tried `--permission-mode acceptEdits`, which covers Write but
  still blocks WebSearch/WebFetch pending an approval nobody is present to
  give (caught on the owner's first real test run: the agent correctly
  refused to fabricate research rather than proceed without search access,
  and the run aborted cleanly via the validate/notify failure path with no
  bad commit); `auto` covers all three tool approvals. `--strict-mcp-config`
  keeps this account's other MCP connectors (Gmail/Drive/Sellabot/etc.)
  from loading at all.
- **Trusted code's job** (`run_research.bat`, `research/get_watchlist.py`,
  `research/validate_memory.py`): fetch the real watchlist from
  `bot_settings` before invoking the agent (it never touches the DB
  itself), copy the agent's output back into the real repo, validate its
  JSON shape (`validate_memory.py` — malformed output is never committed),
  and only then `git add`/`commit`/`push`. The agent never runs git.
  `research/notify_result.py` pings Telegram on success or failure so a
  silent break doesn't go unnoticed for a week.
- **`research/pull_memory.py`**: best-effort `git pull --ff-only` then
  upserts each note via `upsert_market_memory`, skipping any note that
  already exists verbatim (`memory_note_exists(ticker, category, summary)`
  — exact-content dedupe, not "matches the newest row for this
  ticker+category": a single research pass routinely writes several
  distinct notes under the same category, e.g. multiple `macro` notes on
  different topics, and comparing against just the newest one made the
  others look changed on every restart and reinsert forever — caught on
  the owner's first real run, fixed same day). One bad note in the JSON is
  skipped individually, never drops the rest of the batch. Never raises —
  a broken research file must never block trading.

Before scheduling this to run unattended, Claude Code's own auto-mode
safety classifier twice declined to let the assistant execute
`run_research.bat` itself via tool calls — correctly identifying it as
"an unattended agent loop with approvals off" whose sandboxing it couldn't
independently verify. Per that guidance, the assistant stopped and handed
execution to the owner rather than working around the block. The owner's
first two manual runs surfaced two real, now-fixed bugs: (1)
`--permission-mode acceptEdits` covers Write but still blocks
WebSearch/WebFetch pending an approval nobody is present to give in a
headless run — the agent correctly refused to fabricate research rather
than proceed blind, and the run aborted cleanly via the validate/notify
failure path with no bad commit; switched to `--permission-mode auto`. (2)
The `DISTINCT ON (category)` retrieval/dedupe queries silently collapsed
multiple distinct same-category notes (see `pull_memory.py` above) — the
third run confirmed clean (0 reinserted) after the fix. The
`RextTradingBot-Research` Scheduled Task now exists (weekly, Sunday 6pm
local, same `DisallowStartIfOnBatteries`/no-wake-from-off conventions as
`RextTradingBot-Start`/`Stop`) — created only after a real end-to-end pass
was verified clean.

### Dynamic, unrestricted weekly-selected watchlist (2026-07-19)
The watchlist is no longer fixed. Previously `bot_settings.watchlist` was a
manually-set 5-ticker list (TQQQ, SOXL, UPRO, SQQQ, SOXS) — see "Risk
posture change (2026-07-10)" above, which deliberately concentrated the
bot onto leveraged ETFs only after undisciplined free-form stock-picking
lost money in the first sessions. This is a deliberate reversal of that
decision: the owner asked for the weekly research pass to screen the
*entire* US stock/ETF market — explicitly confirmed as "fully
unrestricted" (any sector, any market cap, any instrument type, not just
leveraged ETFs) after being warned this is the option closest to what
caused those original losses. The mitigation isn't a narrower universe —
it's making sure the same regime-following discipline binds on whatever
gets picked, plus new deterministic guardrails a fixed 5-name universe
never needed (below). Auto-applies weekly, Telegram-notified, no manual
approval gate — same trust level the research-memory pipeline already had.

**The hardcoded per-ticker strategy text is gone.** The old live
`bot_settings.system_prompt` (edited via the dashboard, not
version-controlled in this repo) hardcoded a table: "TQQQ (3x Nasdaq) — BUY
only when QQQ regime is UPTREND... SQQQ (3x short Nasdaq) — BUY only when
QQQ regime is DOWNTREND," which only worked for exactly 5 known tickers.
Replaced with one generalized rule: **BUY only when a ticker's own regime
is UPTREND**, computed from its own SMA50/SMA200 (`autopilot.build_market_data`
now shows a `"{ticker} regime (from its own price/SMA trend): ..."` line
for every scan, using `data.indicators.classify_regime` — previously only
applied to the 3 fixed index proxies QQQ/SPY/SOXX for the shared macro
block, never to the scanned ticker itself). This single rule already
handles inverse/leveraged instruments correctly without any special-casing:
a sustained Nasdaq downtrend mechanically produces a *rising* SQQQ price,
which mechanically produces `close > SMA50 > SMA200` in SQQQ's own data —
i.e. "SQQQ's own regime reads UPTREND" during a Nasdaq downtrend, which is
exactly correct. Two consequences worth knowing, not bugs: (1) daily-
rebalanced leveraged/inverse funds decay, so their own SMAs lag/understate
the underlying move vs. reading the index directly — expect **fewer**
leveraged/inverse entries than the old QQQ-proxy scheme, a feature given
this account's loss history on leveraged instruments; (2) the old prompt's
leverage-awareness ("faster profit-taking given 3x moves") wasn't
reintroduced — ATR14/ATR% is already a ticker-agnostic volatility measure
that needs no separate leverage-awareness. The fixed QQQ/SPY/SOXX/VIXY
macro block still shows as broad additional context, it's just no longer
the primary per-ticker gate. The rewritten prompt text isn't in this repo
(same as before — only the unrelated `DEFAULT_SYSTEM_PROMPT` fallback in
`autopilot.py` is); applied directly to the live `bot_settings` row.

**New safety measures, added beyond what was explicitly asked for** (an
unrestricted universe raises risks a 5-name leveraged-ETF list never
had — surfaced to the owner before building, not silently included):
- `data.indicators.has_implausible_gap(bars, threshold=0.45)`: flags any
  close-to-close move exceeding 45% in the lookback as a probable
  unadjusted-split data glitch rather than a real move. Nothing in
  `data/bars.py` confirms Webull's history is split-adjusted; this never
  mattered while regime classification only ran on 3 near-split-proof
  indices, but matters once it runs on arbitrary leveraged ETFs and
  micro-caps, where reverse splits are common. When it fires,
  `build_market_data` shows `"regime: UNKNOWN (data gap...)"` instead of a
  confidently-wrong label, and the strategy prompt treats UNKNOWN the same
  as MIXED (no new entries). Also used as a hard reject in
  `apply_watchlist.py` before a new ticker ever reaches the watchlist.
- A minimum liquidity floor in `research/apply_watchlist.py`
  (`MIN_AVG_DOLLAR_VOLUME = $1,000,000/day`, from ~30 daily bars): nothing
  else in the pipeline stops a thinly-traded name from being accepted just
  because it happened to return a quote once.

**`research/apply_watchlist.py`** (new) is the deterministic "code
disposes" half — the weekly agent only ever proposes tickers by name;
nothing is trusted as tradable until re-verified here against LIVE Webull
data. Three gates per candidate, any one of which drops it without
aborting the batch: a real quote fetch succeeds (catches hallucinated/
delisted/mistyped tickers), the liquidity floor above, and the gap guard
above. Candidates are sorted by the agent's own `confidence` field
(0.0-1.0), not list order, before truncating to `bot_settings.watchlist_max_size`
(new column, default 8, dashboard-editable like every other risk knob —
raising it doesn't raise aggregate risk since `max_exposure_pct` already
caps *total* exposure regardless of ticker count, so a higher cap is pure
diversification). **A ticker with an open position (checked across both
`env='my'` and `env='test'` — `bot_settings` has no env column, it's one
shared row) is NEVER dropped and NEVER counts against the cap**, even if
that week's research doesn't pick it again — otherwise the bot would lose
the ability to ever scan/manage/exit it. This can legitimately make the
effective watchlist bigger than the cap; that's intended safety behavior,
not something to "fix" later by force-dropping a held position. If zero
candidates survive validation, `bot_settings.watchlist` is left untouched
entirely (never blanked) and a distinct "skipped" Telegram message fires
instead of the normal added/removed/kept diff. Applies directly to
Postgres from within `run_research.bat` (no restart-triggered sync needed
like `pull_memory.py` uses — `autopilot.py` already re-reads
`bot_settings` at the top of every cycle, so a direct write takes effect
on the very next scan).

**`run_research.bat`** now: fetches both the current watchlist and the cap
(`research/get_watchlist.py` extended to print a second line), runs the
agent with `--model opus` per the owner's request (a weekly cadence keeps
this to a reasonable amount of Claude usage), requires BOTH
`market_memory.json` and `watchlist_candidates.json` to exist (all-or-
nothing), validates both (`validate_memory.py` and the new
`validate_watchlist.py`), commits/pushes both together, then runs
`apply_watchlist.py` for real as the final step — committing before
applying so an `apply_watchlist.py` failure (e.g. DB unreachable) still
leaves the week's candidates safely recorded for a cheap retry without
burning another Opus call. `research/notify_result.py` was extended to
take an optional custom message so "research invalid, nothing committed"
and "committed but not applied" send distinguishable alerts — the recovery
action differs (rerun `apply_watchlist.py` alone vs. rerun everything).

**Rollout, completed 2026-07-19**: the first real run was manually
triggered by the owner (not the scheduled task — same execution-boundary
handoff as before, since Claude Code's own auto-mode classifier again
declined to let the assistant run `run_research.bat` itself). It surfaced
two real bugs, both fixed same-session:
1. `run_research.bat` had em-dash characters in its own REM comments that
   corrupted cmd.exe's batch parser under the active codepage — the script
   failed outright before ever reaching the research step, with garbled
   "'weekly' is not recognized" errors. Same class of issue already fixed
   in `apply_watchlist.py`'s print statements, this time in the script
   itself; fixed by keeping the whole file ASCII-only.
2. `apply_watchlist.py` treated a Webull rate-limit response (HTTP 429)
   identically to a genuinely untradable ticker. The first live 8-candidate
   run made rapid back-to-back per-candidate quote/bars calls, tripped
   Webull's rate limit, and wrongly rejected 3 of 8 real candidates (GDX,
   LMT, XLU). Fixed with a retry-with-backoff specific to 429 responses
   (`RATE_LIMIT_RETRIES`/`RATE_LIMIT_BACKOFF_SECONDS`) plus a 1s pacing
   delay between candidates (`INTER_CANDIDATE_DELAY_SECONDS`) — re-running
   against the same candidate list then correctly included all 8.

After the fix, the owner reviewed the real diff in `--dry-run` (8 new
picks at the cap — XLE, XBI, IWM, XLV, IBIT, GDX, LMT, XLU — plus AAPL/
NVDA/SOXL/UPRO kept for open positions, SOXS/SQQQ/TQQQ dropped) and
explicitly approved applying it for real. `bot_settings.watchlist` now
reflects that 12-ticker result. `run_research.bat`'s `APPLY_DRY_RUN` flag
is now cleared — every Sunday run from here applies for real,
unattended, same trust level as the rest of the research pipeline.

`research/research_prompt.md` was rewritten accordingly: the agent now
does two things per run (screen the whole market for up to the stated cap
of new candidates, ranked by its own confidence; research every ticker
that matters this week — new picks AND the current/carried-forward
watchlist, so a ticker kept only because of an open position doesn't go
research-blind) and writes two files instead of one. It's explicitly told
it won't be informed whether a candidate is leveraged/inverse (conviction
and stops come from the regime label and ATR% only), to prefer objective
screening signals over generic "hot stock" listicles, and the prompt-
injection guardrail was extended to also cover pump-and-dump-style
manipulation nudges from untrusted fetched content. An empty candidate
list is explicitly valid ("no attractive setup this week").

### Daily Telegram report + self-reflection feedback loop (2026-07-24)
Every morning after a live session, a Telegram report covers that day's
trades, realized P&L, the reasoning behind it (what went right/wrong,
grounded in the actual decision reasoning from that day), and a short
self-reflection — and that reflection feeds back into the bot's own future
decisions, not just the owner's inbox.

**The feedback loop needed zero new plumbing.** `market_memory.category`
is free TEXT (no CHECK constraint), and `autopilot.build_market_data()`
already surfaces every `category='macro'` (`ticker IS NULL`) row from
`get_latest_macro_memory()` into every ticker's decision prompt on every
future scan — this is the same channel Phase 1/2's weekly research notes
already write into. `daily_report.py` just writes a second kind of note
into it each morning (`category='reflection'`), and it's automatically
read back in.

**Why this is a separate script/task, not part of `autopilot.py`**:
`RextTradingBot-Stop` force-kills the autopilot process (`taskkill /F`) at
4:15am — a force-kill means no on-exit hook is reliable, so the report
can't be generated from inside the session it's reporting on. New
Scheduled Task `RextTradingBot-DailyReport`, Tue-Sat 4:30am local (15 min
after Stop, exact same day-of-week list — Stop always ends the session
that *started* the preceding weekday evening, so its day list is exactly
"the morning after a live session"). No Docker/Postgres wait loop needed
in `run_daily_report.bat` unlike the other scheduled scripts — the DB
stays up between sessions in this project's local-first deployment model;
`daily_report.py`'s own try/except around the DB connection is the safety
net if that's ever wrong, producing a distinct "DB unreachable" Telegram
message rather than crashing silently.

**"AI proposes, code disposes" applies here too — every fact the LLM sees
is computed in Python first, never inferred by the model:**
- **Session classification** (`daily_report.classify_session`): zero
  decisions logged for a day is ambiguous on its own — could mean the
  process never ran (Docker down, laptop asleep — both hit this exact
  account this week), or it ran fine but every quote was stale all night,
  or it was `paused`. A pure function resolves `"ran"` /
  `"ran_zero_decisions"` (heartbeat present, no decisions) /
  `"no_session"` from `autopilot_status` before the LLM ever sees the
  data, and the prompt explicitly tells it to treat that field as ground
  truth, never second-guess it. Zero-trades days are a first-class
  expected outcome, not an error — same philosophy as HOLDs/vetoes being
  meaningful signal everywhere else in this codebase.
- **Headline P/L number**: `SUM(trades.realized_pnl)` for the day,
  computed in Python from a new day-scoped query
  (`db.queries.get_trades_for_day`), not derived from `equity_snapshots`.
  `equity_snapshots` mixes market-move noise on held positions with
  actual trading P/L, and gets written by dashboard views too (not just
  the autopilot loop), so "first snapshot of the UTC day" isn't reliably
  "session start." Unrealized P&L on remaining open positions is reported
  separately as context (best-effort, via `execution.trade_client.get_balance_summary`'s
  `total_unrealized_profit_loss` — Webull-authoritative, one call,
  degrades to omitted rather than fabricated if it fails), never folded
  into the headline number.
- `market_memory.sentiment` is deliberately left `None` on reflection
  rows. Everywhere else that field grades market direction
  (`macro`/`research`/`news`); reusing it to grade the bot's own process
  risked a future scan misreading `reflection [bearish]` as a market call.

**Structured output** (`engine/schema.py`'s `DailyReportOutput`, generated
by `engine/daily_report.py` — same `gemini-3.1-flash-lite` +
`response_schema` + 3-attempt retry-on-malformed-JSON shape as
`engine/decision_engine.py`) has three genuinely separate fields, not one
blob reused three ways: `telegram_message` (full report, phone-formatted,
~3500 char budget, hard-truncated to 4000 in code as defense-in-depth
beyond the prompt instruction since Telegram's real limit is 4096 and
LLMs don't always obey length instructions exactly), `memory_summary`
(1-2 dense sentences — the *only* part shown to the decision engine on
future days, so the prompt demands it name a specific pattern/mistake,
not a platitude), `memory_detail` (fuller reflection, dashboard-only,
genuinely more detailed than the Telegram version).

**Failure handling, matching this codebase's established "never go
silent" pattern** (`pull_memory.py` never blocking trading on a broken
research file; `apply_watchlist.py`'s explicit "skipped" branch rather
than silent no-op): if report generation itself fails (Gemini
quota/malformed after retries, unexpected exception), a pure
`format_fallback_message()` — built only from whatever raw data was
already fetched — gets sent to Telegram instead, and `market_memory` is
never written in that path (a malformed/absent reflection is worse than
none, same principle as `validate_memory.py` never committing malformed
research output). If the DB itself was unreachable before any data could
be fetched, a distinct bare message goes out instead, mirroring the
research pipeline's already-established pattern of different messages for
different failure points because the recovery action differs.

**Console-print encoding guard**: `daily_report.py`'s `_ascii_safe()`
wraps any console/log print of LLM-generated or fallback text. This exact
bug class already hit this codebase twice this week (em-dash in a `.bat`
REM comment corrupting cmd.exe's parser under the active codepage;
em-dash in an `apply_watchlist.py` print corrupting the console the same
way) and LLM-authored text is meaningfully more likely to contain
em-dashes/curly quotes than hand-written code. Telegram and the
`market_memory` write keep full UTF-8 — only the console/log print needs
the guard.

**Not changed, deliberately**: `get_latest_macro_memory` (no row cap,
only a 14-day age cutoff) is left untouched for v1. Daily reflection rows
will accumulate up to ~14 of them and get replayed into every ticker's
prompt on every scan cycle (default every 10 min) — a real, if modest,
prompt-length/cost trend. Revisit with a row-count cap if it becomes an
actual problem rather than pre-optimizing now — matches this project's
established pattern of shipping the simple version first.

Created only after manual review: `python daily_report.py --dry-run
--date <a real day with trades>` against real history, then a real
(non-dry-run) run reviewed by the owner (Telegram formatting on an actual
phone, the `market_memory` row landing as expected) — same "prove it
clean before automating" bar as the research pipeline and the dynamic
watchlist, even though this feature never risks capital directly, because
it does feed real future trading context once it writes into
`market_memory`.

### Live-API facts learned 2026-07 (still valid)
Live (production, region "my") trading API confirmed working 2026-07-05 via
a read-only probe: token flow OK (first token takes ~2 min to activate,
PENDING→NORMAL, then cached in `conf/token.txt` — gitignored, it's a
credential), account list and balance shapes confirmed and now hardcoded in
`autopilot.py` (`account_id`; equity = `total_market_value` +
`total_cash_balance`). The owner has accepted skipping the sandbox (which
remains down) in favor of careful live testing with a small account.

Both former live blockers are cleared (2026-07-06):
1. **Quotes** — the owner claimed the free "Nasdaq Basic - Non Display"
   OpenAPI subscription (1 year). Live quotes confirmed working; response
   shape is bids/asks arrays (no flat last/close field), handled by
   `autopilot.extract_prices` (mid-price for risk sizing; limit orders
   cross the spread: ask on BUY, bid on SELL). Note: OpenAPI quote
   subscriptions are separate from app permissions AND from terminal/app
   subscriptions — they live under avatar → Advanced Quotes → "Open API
   Advanced Quotes" in the portal. Also: `data/quotes.py` must NOT pass
   `overnight_required=True` — that requests the separate paid overnight-session
   tier and 401s without it. Not needed anyway: regular US market hours
   (9:30am-4pm ET) already fall in the owner's ~9:30pm-4am Malaysia-time
   trading window, confirmed against a live quote fetch 2026-07-06.
2. **Fill-status handling** — `execution.trade_client.wait_for_fill` polls
   `get_order_detail` after every placement (60s, 5s interval): positions/
   P&L are updated only with confirmed filled quantity at the actual avg
   fill price; unfilled orders are cancelled at timeout (partial fills keep
   the filled part, remainder cancelled); an unparseable order state is
   never cancelled blind — it's recorded as 'submitted' with a loud
   operator warning. The order-detail field names (order_status /
   filled_quantity / avg_filled_price and wrapper shapes) are best-effort
   candidates, not yet confirmed against a real fill — verify on the first
   live order.

First real live run (2026-07-06) surfaced Webull's actual quantity rules,
now implemented at the execution boundary in `autopilot.process_ticker`
(deliberately NOT in risk/checks.py — the backtest shares that code and
fractional sizes are harmless in simulation):
- **Whole shares (>= 1)**: floor `approved_size` with
  `to_integral_value(ROUND_DOWN)` and place the usual LIMIT order. A mixed
  size like 2.5 floors to 2 — one order per decision, never split into a
  whole + fractional pair.
- **Sub-share (< 1)**: fractional orders ARE supported, but only as
  MARKET orders (docs), with at most 4 decimal places (confirmed live:
  `FRACT_QTY_SCALE_LESS_5` rejection on a 28-decimal quantity — the
  original 10/10 order failures were this, not "fractional unsupported"),
  quantity in (0, 1), and >= $5 order value (`MIN_FRACTIONAL_ORDER_VALUE`).
  Quantize to `Decimal("0.0001")` ROUND_DOWN; skip below the $5 minimum.
  MARKET means no price control — `ref_price` (ask/bid) is logged as the
  estimate, and positions record the actual avg fill price from
  wait_for_fill. `place_order` takes `order_type="MARKET"` and omits
  `limit_price` for these.
This makes expensive tickers tradeable on a small account (0.32 AAPL etc.),
so the full 16-name watchlist (mega-caps + broad/leveraged/inverse ETFs)
was restored after briefly being trimmed to the four cheap tickers.

The bot has NOT yet placed a real order. Next step when the owner is ready:
set WEBULL_ENV=my in .env, run `python autopilot.py` in a terminal, answer
the typed confirmation. First session should be watched, during US market
hours, to confirm the order-detail response shape on a real fill.

### Old deployment notes (superseded)
**Current mode: local-first.** The owner evaluated cloud options and decided
against them for now (Render's ~$17.50/mo floor felt too expensive; a paid
Hetzner server also exists but went unused). The bot runs on the owner's
laptop during US market hours (~9:30pm-4am Malaysia time) via
`start_autopilot.bat` — a one-click launcher that brings up Docker,
Postgres, and the dashboard, then starts the autopilot at its typed
live-confirmation. Sleep-on-AC is disabled so the machine survives the
overnight session. Both cloud deployments below remain packaged and ready
if the owner changes their mind.

Two packaged cloud targets (currently unused):

**Render** (`render.yaml` + `RENDER_DEPLOY.md`): managed Postgres + worker
(autopilot) + web service (dashboard), deployed from the GitHub repo,
auto-deploys on push. Render specifics: the dashboard is a PUBLIC URL gated
only by DASHBOARD_PASSWORD (the password gate in ui/dashboard.py activates
only when that env var is set — local use stays gateless); db/schema.sql
must be applied manually once (no init-script support); the Webull token
cache is on ephemeral disk so every deploy redoes the ~2-min token
activation; live-mode confirmation is the **dashboard confirm button**
backed by the `live_confirmations` table — a headless autopilot
(stdin not a TTY) publishes account id + buying power and blocks until the
operator confirms; a fresh confirmation is required per process start,
including after every deploy/restart while WEBULL_ENV=my. The typed-"yes"
prompt still applies whenever stdin IS a TTY (local runs, docker attach).

**Hetzner/Docker Compose** (`docker-compose.yml` + `DEPLOY.md`) remains
valid as an alternative: dashboard bound to 127.0.0.1 behind an SSH tunnel,
confirmation via `docker attach` (Ctrl-P Ctrl-Q to detach), schema
auto-applies on first boot, token persists in the `webull_token` volume.

The dashboard hides its spawn/kill process buttons off-Windows — in cloud
deployments, liveness is heartbeat-based and start/stop is the platform's
(Render suspend / docker compose), while pause/resume (DB flag) works
everywhere.

## Deployment (current)
See RENDER_DEPLOY.md. Supabase project `qxldfnwbjvmcvsrcwmxa` (ap-south-1),
Render services in Singapore defined in `render.yaml`. Webull token:
a brand-new token needs 2FA approval in the Webull app (PENDING -> NORMAL),
and Render's disk is wiped per deploy, so `data/webull_client.py` restores
`conf/token.txt` from the `webull_token` row before building a client and
saves it back after; Webull extends a token on use (~15-day sliding
expiry) and the autopilot rebuilds its client daily. Off for >15 days ->
approve the new token in the app.

The owner's laptop must not run the old Windows Scheduled Tasks
(`RextTradingBot-Start/Stop/Research/DailyReport`) — their .bat files are
gone; the tasks themselves should be deleted on the laptop.
