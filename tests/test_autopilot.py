import datetime as dt
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

import autopilot as ap
from risk.checks import RiskLimits

TODAY = dt.date(2026, 10, 13)


# --- fakes --------------------------------------------------------------------

class _FakeAccountV2:
    def __init__(self, positions=None, cash="100.00", market_value="0.00", position_status=200):
        self._positions = positions if positions is not None else []
        self._balance = {"total_market_value": market_value, "total_cash_balance": cash}
        self.position_status = position_status

    def get_account_list(self):
        return SimpleNamespace(status_code=200, json=lambda: [{"account_id": "acct-1"}], text="")

    def get_account_balance(self, account_id):
        return SimpleNamespace(status_code=200, json=lambda: self._balance, text="")

    def get_account_position(self, account_id):
        return SimpleNamespace(status_code=self.position_status, json=lambda: self._positions, text="boom")


class _FakeOrderV3:
    """Every order fills fully on the first poll at its limit price (or 100
    for MARKET orders, which carry none)."""

    def __init__(self):
        self.calls = []

    def place_order(self, account_id, orders):
        self.calls.append(orders[0])
        return SimpleNamespace(status_code=200, json=lambda: {"status": "ACCEPTED"}, text="")

    def get_order_detail(self, account_id, client_order_id):
        o = next(c for c in self.calls if c["client_order_id"] == client_order_id)
        body = {"order_status": "FILLED", "filled_quantity": o["quantity"], "avg_filled_price": o.get("limit_price", "100")}
        return SimpleNamespace(status_code=200, json=lambda: body, text="")

    def cancel_order(self, account_id, client_order_id):
        return SimpleNamespace(status_code=200, json=lambda: {}, text="")


class _FakeTradeClient:
    def __init__(self, **kwargs):
        self.account_v2 = _FakeAccountV2(**kwargs)
        self.order_v3 = _FakeOrderV3()


class _FakeCursor:
    def __init__(self):
        self.connection = SimpleNamespace(commit=lambda: None)


def _quote(price, age_seconds=5):
    p = Decimal(str(price))
    return {"bids": [{"price": str(p - Decimal("0.01"))}], "asks": [{"price": str(p + Decimal("0.01"))}],
            "quote_time": int((time.time() - age_seconds) * 1000)}


def _series_bars(closes):
    """Webull shape, NEWEST first, one bar per day ending yesterday."""
    n = len(closes)
    return list(reversed([{"time": f"{(TODAY - dt.timedelta(days=n - i)).isoformat()}T04:00:00.000+0000",
                           "close": str(c)} for i, c in enumerate(closes)]))


def _uptrend_bars(n=230, start=100.0, step=0.1):
    return _series_bars([start + i * step + (0.3 if i % 2 else -0.3) for i in range(n)])


def _downtrend_bars(n=230):
    return _series_bars([200 - i * 0.3 for i in range(n)])


def _fund_bars(level, wiggle=0.01, n=230):
    return _series_bars([level * (1 + (wiggle if i % 2 else -wiggle)) for i in range(n)])


PRICES = {"QQQ": 130, "SPY": 130, "TLT": 80, "GLD": 120, "TQQQ": 50, "UPRO": 80, "TMF": 30, "UGL": 40,
          "SGOV": 100, "AAPL": 400}


def _quotes(**overrides):
    return {t: _quote(p) for t, p in {**PRICES, **overrides}.items()}


def _bars(up=("QQQ", "SPY"), **overrides):
    """Stocks trending up, bonds/gold trending down unless told otherwise."""
    bars = {s: (_uptrend_bars() if s in up else _downtrend_bars()) for s in ("QQQ", "SPY", "TLT", "GLD")}
    bars.update({"TQQQ": _fund_bars(50, 0.02), "UPRO": _fund_bars(80, 0.012),
                 "TMF": _fund_bars(30, 0.015), "UGL": _fund_bars(40, 0.01)})
    bars.update(overrides)
    return bars


@pytest.fixture
def db(monkeypatch):
    """Replace every DB helper autopilot.run_rebalance touches with recorders."""
    rec = SimpleNamespace(decisions=[], trades=[], settings_updates=[], errors=[], fills=[])

    def insert_decision(cur, **kw):
        rec.decisions.append(kw)
        return len(rec.decisions)

    def insert_trade(cur, **kw):
        rec.trades.append(kw)
        return len(rec.trades)

    monkeypatch.setattr(ap, "insert_decision", insert_decision)
    monkeypatch.setattr(ap, "insert_trade", insert_trade)
    monkeypatch.setattr(ap, "insert_equity_snapshot", lambda cur, env, eq: None)
    monkeypatch.setattr(ap, "get_position_snapshot", lambda cur, env: {})
    monkeypatch.setattr(ap, "set_position_quantity", lambda *a: None)
    monkeypatch.setattr(ap, "get_daily_realized_pnl", lambda cur, env: Decimal(0))
    monkeypatch.setattr(ap, "update_settings", lambda cur, **kw: rec.settings_updates.append(kw))
    monkeypatch.setattr(ap, "record_autopilot_error", lambda cur, msg: rec.errors.append(msg))
    monkeypatch.setattr(ap, "mark_decision_executed", lambda *a: None)
    monkeypatch.setattr(ap, "mark_decision_failed", lambda *a: None)
    monkeypatch.setattr(ap, "apply_fill_to_position",
                        lambda cur, env, t, side, q, p: rec.fills.append((t, side, q, p)) or Decimal(0))
    monkeypatch.setattr("execution.trade_client.time.sleep", lambda s: None)
    return rec


def _settings(**overrides):
    base = dict(target_vol=0.25, equity_floor=None, paused=False,
                limits=RiskLimits(Decimal("10000"), Decimal("0.95"), Decimal("1000")))
    base.update(overrides)
    return ap.Settings(**base)


def _run(tc, settings=None, quotes=None, dry_run=True, bars=None):
    quotes = quotes or _quotes()
    bars = bars or _bars()
    return ap.run_rebalance("my", "acct-1", tc, _FakeCursor(), settings or _settings(), dry_run,
                            quotes_fn=lambda tickers: {t: quotes[t] for t in tickers if t in quotes},
                            bars_fn=lambda tickers, n: bars, today=TODAY)


# --- pure helpers ---------------------------------------------------------------

def test_extract_prices_reads_confirmed_bid_ask_shape():
    prices = ap.extract_prices({"asks": [{"price": "308.4700"}], "bids": [{"price": "304.0100"}]})
    assert (prices.bid, prices.ask, prices.mid) == (Decimal("304.0100"), Decimal("308.4700"), Decimal("306.2400"))
    assert prices.buy_limit() == Decimal("308.4700") and prices.sell_limit() == Decimal("304.0100")


def test_extract_prices_raises_when_nothing_usable():
    with pytest.raises(ap.AutopilotConfigError):
        ap.extract_prices({"symbol": "AAPL"})


def test_closes_with_live_price_drops_todays_partial_bar_and_appends_live():
    bars = [{"time": "2026-10-13T04:00:00.000+0000", "close": "999"},   # today's partial — must be dropped
            {"time": "2026-10-12T04:00:00.000+0000", "close": "102"},
            {"time": "2026-10-09T04:00:00.000+0000", "close": "101"}]
    assert ap.closes_with_live_price(bars, 103.5, TODAY) == [101.0, 102.0, 103.5]


def test_split_order_quantity_follows_webull_whole_and_fractional_rules():
    assert ap.split_order_quantity(Decimal("2.37891")) == [(Decimal("2"), "LIMIT"), (Decimal("0.3789"), "MARKET")]
    assert ap.split_order_quantity(Decimal("3")) == [(Decimal("3"), "LIMIT")]
    assert ap.split_order_quantity(Decimal("0.58490")) == [(Decimal("0.5849"), "MARKET")]


def test_decision_window_is_weekday_near_close_only():
    assert ap.in_decision_window(dt.datetime(2026, 10, 13, 15, 50, tzinfo=ap.NY)) is True
    assert ap.in_decision_window(dt.datetime(2026, 10, 13, 15, 30, tzinfo=ap.NY)) is False
    assert ap.in_decision_window(dt.datetime(2026, 10, 13, 15, 58, tzinfo=ap.NY)) is False
    assert ap.in_decision_window(dt.datetime(2026, 10, 17, 15, 50, tzinfo=ap.NY)) is False  # Saturday


def test_dry_run_is_the_default(monkeypatch):
    monkeypatch.delenv("AUTOPILOT_DRY_RUN", raising=False)
    assert ap.is_dry_run() is True
    monkeypatch.setenv("AUTOPILOT_DRY_RUN", "0")
    assert ap.is_dry_run() is False


def test_fetch_broker_positions_raises_instead_of_returning_empty():
    with pytest.raises(ap.AutopilotConfigError):
        ap.fetch_broker_positions(_FakeTradeClient(position_status=500), "acct-1")


def test_reconcile_positions_reports_and_fixes_drift(monkeypatch):
    writes = []
    monkeypatch.setattr(ap, "get_position_snapshot", lambda cur, env: {"TQQQ": {"quantity": Decimal("1"), "avg_cost": Decimal("50")}})
    monkeypatch.setattr(ap, "set_position_quantity", lambda cur, env, t, q, c: writes.append((t, q)))
    drift = ap.reconcile_positions(None, "my", {"UPRO": {"quantity": Decimal("0.5"), "cost_price": Decimal("80")}})
    assert writes == [("TQQQ", Decimal(0)), ("UPRO", Decimal("0.5"))]
    assert len(drift) == 2


# --- the daily rebalance --------------------------------------------------------

def test_dry_run_plans_but_never_places_orders(db):
    tc = _FakeTradeClient(cash="1000.00")
    summary = _run(tc, dry_run=True)
    assert tc.order_v3.calls == []
    assert "DRY RUN" in summary and "would BUY" in summary
    assert {d["ticker"] for d in db.decisions} == {"TQQQ", "UPRO", "TMF", "UGL", "SGOV"}
    assert all(d["model"] == ap.MODEL_NAME and "dry_run" in d["risk_flags"] for d in db.decisions)


def test_only_in_trend_funds_are_bought_and_idle_cash_goes_to_tbills(db):
    tc = _FakeTradeClient(cash="1000.00")
    _run(tc, dry_run=False)
    bought = [o["symbol"] for o in tc.order_v3.calls if o["side"] == "BUY"]
    assert set(bought) == {"TQQQ", "UPRO", "SGOV"}      # TLT/GLD trending down -> no TMF/UGL
    assert bought[-1] == "SGOV"                           # cash parked last, after the real buys


def test_live_run_sells_leftovers_before_buying_and_records_fills(db):
    tc = _FakeTradeClient(cash="500.00", market_value="200.00",
                          positions=[{"symbol": "AAPL", "quantity": "0.5", "cost_price": "300"}])
    summary = _run(tc, dry_run=False)
    sides = [(o["symbol"], o["side"]) for o in tc.order_v3.calls]
    assert sides[0] == ("AAPL", "SELL")
    assert all(side == "BUY" for _, side in sides[1:]) and len(sides) > 1
    assert Decimal(tc.order_v3.calls[0]["quantity"]) == Decimal("0.5")   # whole leftover position
    assert any(f[0] == "AAPL" and f[1] == "SELL" and f[2] == Decimal("0.5") for f in db.fills)
    assert "DRY RUN" not in summary


def test_stale_quotes_mean_market_closed_and_nothing_happens(db):
    tc = _FakeTradeClient(cash="1000.00")
    stale = {t: _quote(p, age_seconds=3600) for t, p in PRICES.items()}
    assert _run(tc, quotes=stale, dry_run=False) is None
    assert tc.order_v3.calls == [] and db.decisions == []


def test_equity_below_floor_pauses_and_places_nothing(db):
    tc = _FakeTradeClient(cash="100.00")
    summary = _run(tc, settings=_settings(equity_floor=Decimal("150")), dry_run=False)
    assert db.settings_updates == [{"paused": True}]
    assert tc.order_v3.calls == [] and "PAUSED" in summary


def test_risk_layer_still_resizes_strategy_orders(db):
    tc = _FakeTradeClient(cash="1000.00")
    tight = _settings(limits=RiskLimits(Decimal("20"), Decimal("0.95"), Decimal("1000")))  # $20 per ticker
    _run(tc, settings=tight, dry_run=False)
    buys = [d for d in db.decisions if d["action"] == "BUY"]
    assert buys and all(d["status"] == "resized" for d in buys)
    for o in tc.order_v3.calls:
        assert Decimal(o["quantity"]) * (Decimal(PRICES[o["symbol"]]) + Decimal("0.01")) <= Decimal("20.05")


def test_downtrend_everywhere_means_cash_and_exits_existing_holding(db):
    tc = _FakeTradeClient(cash="300.00", market_value="200.00",
                          positions=[{"symbol": "TQQQ", "quantity": "4", "cost_price": "50"}])
    _run(tc, quotes=_quotes(QQQ=131, SPY=131), bars=_bars(up=()), dry_run=False)
    calls = [(o["symbol"], o["side"], o["quantity"]) for o in tc.order_v3.calls]
    assert calls[0] == ("TQQQ", "SELL", "4")
    assert all(sym == "SGOV" for sym, side, _ in calls[1:] if side == "BUY")


def test_short_history_aborts_instead_of_trading_on_a_partial_picture(db):
    tc = _FakeTradeClient(cash="1000.00")
    with pytest.raises(ap.AutopilotConfigError, match="not enough history"):
        _run(tc, bars=_bars(QQQ=_uptrend_bars(n=50)), dry_run=False)
    assert tc.order_v3.calls == []


def test_no_index_bars_aborts_before_any_order_even_with_leftovers_to_sell(db):
    # 2026-10-13 Render dry run: 0 bars for QQQ/SPY. It must not go on to
    # sell the leftover positions with nothing bought — it must stop.
    tc = _FakeTradeClient(cash="100.00", market_value="200.00",
                          positions=[{"symbol": "AAPL", "quantity": "0.5", "cost_price": "300"}])
    with pytest.raises(ap.AutopilotConfigError, match="no usable daily bars"):
        _run(tc, bars=_bars(QQQ=[]), dry_run=False)
    assert tc.order_v3.calls == [] and db.decisions == []


def test_aligned_fund_returns_uses_common_dates_plus_live_price():
    a = [{"time": "2026-10-09T04:00:00.000+0000", "close": "10"}, {"time": "2026-10-12T04:00:00.000+0000", "close": "11"}]
    b = [{"time": "2026-10-12T04:00:00.000+0000", "close": "20"}]          # missing 10-09
    out = ap.aligned_fund_returns({"A": a, "B": b}, {"A": 12.1, "B": 22.0}, TODAY)
    assert [round(x, 6) for x in out["A"]] == [0.1] and [round(x, 6) for x in out["B"]] == [0.1]


def test_bars_fetch_retries_and_reports_non_200(monkeypatch, capsys):
    import data.bars as bars_mod
    calls = []

    def get_history_bar(ticker, category, timespan, count):
        calls.append(ticker)
        if len(calls) < 3:
            return SimpleNamespace(status_code=429, text="TOO_MANY_REQUESTS", json=lambda: {})
        return SimpleNamespace(status_code=200, text="", json=lambda: [{"close": "1"}])

    fake = SimpleNamespace(market_data=SimpleNamespace(get_history_bar=get_history_bar))
    monkeypatch.setattr(bars_mod, "build_data_client", lambda: fake)
    monkeypatch.setattr(bars_mod.time, "sleep", lambda s: None)
    assert bars_mod.get_daily_bars(["QQQ"], 260) == {"QQQ": [{"close": "1"}]}
    assert len(calls) == 3
    assert "HTTP 429" in capsys.readouterr().out


class _FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    connection = property(lambda self: self)


def _startup(monkeypatch, tc, bars):
    sent = []
    quotes = _quotes()
    monkeypatch.setattr(ap, "get_connection", lambda: _FakeConn())
    monkeypatch.setattr(ap, "load_settings", lambda cur: _settings())
    monkeypatch.setattr(ap, "notify_telegram", lambda msg: sent.append(msg))
    monkeypatch.setattr(ap, "get_quotes", lambda tickers: {t: quotes[t] for t in tickers if t in quotes})
    monkeypatch.setattr(ap, "get_daily_bars", lambda tickers, n: bars)
    monkeypatch.setattr(ap, "run_rebalance", lambda *a, **kw: _orig(*a, **{**kw, "quotes_fn": ap.get_quotes,
                                                                             "bars_fn": ap.get_daily_bars, "today": TODAY}))
    return sent


_orig = ap.run_rebalance


def test_startup_check_is_always_dry_and_never_counts_as_the_days_run(db, monkeypatch):
    monkeypatch.setenv("AUTOPILOT_DRY_RUN", "0")   # even in LIVE mode
    tc = _FakeTradeClient(cash="100.00", market_value="200.00",
                          positions=[{"symbol": "AAPL", "quantity": "0.5", "cost_price": "300"}])
    sent = _startup(monkeypatch, tc, _bars())
    ap.startup_check("my", "acct-1", tc)
    assert tc.order_v3.calls == []
    assert db.decisions and all(d["model"] == ap.STARTUP_CHECK_MODEL for d in db.decisions)
    assert len(sent) == 1 and "Startup check (dry run)" in sent[0] and "would BUY" in sent[0]


def test_startup_check_failure_alerts_with_the_reason_and_does_not_raise(db, monkeypatch):
    import data.bars as bars_mod
    monkeypatch.setitem(bars_mod.LAST_ERRORS, "QQQ", "HTTP 429: TOO_MANY_REQUESTS")
    tc = _FakeTradeClient(cash="300.00")
    sent = _startup(monkeypatch, tc, _bars(QQQ=[]))
    ap.startup_check("my", "acct-1", tc)
    assert len(sent) == 1 and "FAILED" in sent[0] and "HTTP 429" in sent[0]
    assert tc.order_v3.calls == []


def test_bars_accept_the_wrapped_sdk3_response_shape(monkeypatch):
    import data.bars as bars_mod
    wrapped = {"result": [{"symbol": "QQQ", "result": [{"time": "2026-10-13T04:00:00.000+0000", "close": "743.57"}]}]}
    fake = SimpleNamespace(market_data=SimpleNamespace(
        get_history_bar=lambda *a, **k: SimpleNamespace(status_code=200, text="", json=lambda: wrapped)))
    monkeypatch.setattr(bars_mod, "build_data_client", lambda: fake)
    assert bars_mod.get_daily_bars(["QQQ"], 260)["QQQ"] == [{"time": "2026-10-13T04:00:00.000+0000", "close": "743.57"}]
