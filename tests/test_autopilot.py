import datetime as dt
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from autopilot import (
    AutopilotConfigError,
    _account_state,
    _fetch_equity,
    extract_prices,
    first_account_id,
    process_ticker,
)
from risk.checks import RiskLimits


class _FakeCursor:
    def __init__(self, fetchone_results=None, fetchall_results=None):
        self.executed = []
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return self._fetchone_results.pop(0)

    def fetchall(self):
        return self._fetchall_results.pop(0)


class _FakeAccountV2:
    def __init__(self, account_list_status=200, accounts=None, balance_status=200, balance=None):
        self.account_list_status = account_list_status
        self._accounts = accounts if accounts is not None else [{"account_id": "acct-1"}]
        self.balance_status = balance_status
        # mirrors the confirmed live Webull MY balance response shape
        self._balance = balance if balance is not None else {
            "total_market_value": "0.00", "total_cash_balance": "10000.00",
        }

    def get_account_list(self):
        return SimpleNamespace(status_code=self.account_list_status, json=lambda: self._accounts, text="")

    def get_account_balance(self, account_id):
        return SimpleNamespace(status_code=self.balance_status, json=lambda: self._balance, text="")


class _FakeOrderV3:
    """Fake order API: placement plus the detail/cancel calls wait_for_fill
    makes. Default behavior: order fills fully on the first status poll.
    """

    def __init__(self, status_code=200, detail=None):
        self.status_code = status_code
        self.calls = []
        self.cancel_calls = []
        self._detail = detail  # dict, or list of dicts consumed one per poll

    def place_order(self, account_id, orders):
        self.calls.append((account_id, orders))
        return SimpleNamespace(status_code=self.status_code, json=lambda: {"status": "ACCEPTED"}, text="")

    def get_order_detail(self, account_id, client_order_id):
        if isinstance(self._detail, list):
            body = self._detail.pop(0) if len(self._detail) > 1 else self._detail[0]
        elif self._detail is not None:
            body = self._detail
        else:
            qty = self.calls[-1][1][0]["quantity"] if self.calls else "0"
            # MARKET orders (fractional) carry no limit_price — fill at a stand-in
            price = self.calls[-1][1][0].get("limit_price", "100") if self.calls else "0"
            body = {"order_status": "FILLED", "filled_quantity": qty, "avg_filled_price": price}
        return SimpleNamespace(status_code=200, json=lambda: body, text="")

    def cancel_order(self, account_id, client_order_id):
        self.cancel_calls.append(client_order_id)
        return SimpleNamespace(status_code=200, json=lambda: {}, text="")


class _FakeTradeClient:
    def __init__(self, **kwargs):
        self.account_v2 = _FakeAccountV2(**kwargs)
        self.order_v3 = _FakeOrderV3()


class _FakeGeminiClient:
    """Mimics genai.Client enough for engine.decision_engine.get_decision()."""

    def __init__(self, decision: dict):
        self._decision = decision
        self.models = SimpleNamespace(generate_content=self._generate_content)

    def _generate_content(self, model, contents, config):
        return SimpleNamespace(text=json.dumps(self._decision))


def _limits():
    return RiskLimits(
        max_position_value=Decimal("1000"), max_total_exposure_pct=Decimal("0.5"), max_daily_loss=Decimal("300")
    )


def test_extract_prices_reads_confirmed_bid_ask_shape():
    # exact shape returned by the live Webull MY quotes API (2026-07-06)
    quote = {
        "symbol": "AAPL",
        "asks": [{"price": "308.4700", "size": "56"}],
        "bids": [{"price": "304.0100", "size": "32"}],
        "instrument_id": "913256135",
        "quote_time": 1783036800265,
    }
    prices = extract_prices(quote)
    assert prices.bid == Decimal("304.0100")
    assert prices.ask == Decimal("308.4700")
    assert prices.mid == Decimal("306.2400")
    assert prices.buy_limit() == Decimal("308.4700")   # cross the spread on BUY
    assert prices.sell_limit() == Decimal("304.0100")  # cross the spread on SELL


def test_extract_prices_one_sided_book_uses_available_side():
    prices = extract_prices({"bids": [{"price": "100", "size": "1"}], "asks": []})
    assert prices.mid == Decimal("100")
    assert prices.buy_limit() == Decimal("100")  # falls back to mid


def test_extract_prices_legacy_flat_shape_still_works():
    prices = extract_prices({"close": "150.25"})
    assert prices.mid == Decimal("150.25")
    assert prices.bid is None and prices.ask is None


def test_extract_prices_raises_when_nothing_usable():
    with pytest.raises(AutopilotConfigError):
        extract_prices({"symbol": "AAPL"})


def test_first_account_id_finds_id_field():
    trade_client = _FakeTradeClient(accounts=[{"account_id": "acct-42"}])
    assert first_account_id(trade_client) == "acct-42"


def test_first_account_id_raises_when_no_accounts():
    trade_client = _FakeTradeClient(accounts=[])
    with pytest.raises(AutopilotConfigError):
        first_account_id(trade_client)


def test_fetch_equity_falls_back_when_balance_call_fails_in_test_env():
    trade_client = _FakeTradeClient(balance_status=500)
    equity = _fetch_equity(trade_client, "acct-1", env="test")
    assert equity > 0  # fell back to AUTOPILOT_STARTING_EQUITY rather than raising


def test_fetch_equity_returns_none_in_live_env_when_balance_fails():
    # live must never size orders off a fabricated equity — cycle is skipped
    trade_client = _FakeTradeClient(balance_status=500)
    assert _fetch_equity(trade_client, "acct-1", env="my") is None


def test_fetch_equity_sums_market_value_and_cash():
    trade_client = _FakeTradeClient(balance={"total_market_value": "120.50", "total_cash_balance": "305.71"})
    assert _fetch_equity(trade_client, "acct-1") == Decimal("426.21")


def test_account_state_sums_positions_from_snapshot():
    cur = _FakeCursor(
        fetchall_results=[[{"ticker": "AAPL", "quantity": Decimal("5"), "avg_cost": Decimal("100")}]],
        fetchone_results=[{"total": Decimal("-10")}],
    )
    account = _account_state(cur, "test", equity=Decimal("10000"))
    assert account.total_exposure == Decimal("500")
    assert account.daily_realized_pnl == Decimal("-10")


def test_process_ticker_logs_hold_without_placing_order():
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],  # position ctx, recent fills, ticker memory, risk-state snapshot
        fetchone_results=[{"total": Decimal("0")}, {"id": 1}],  # daily pnl, insert_decision
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "HOLD", "ticker": "AAPL", "size": 0, "confidence": 0.7, "reasoning": "flat", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", {"close": "150"},
        decision_client=decision_client,
    )

    assert decision_id == 1
    assert trade_id is None
    assert trade_client.order_v3.calls == []


def test_process_ticker_vetoes_without_placing_order():
    cur = _FakeCursor(
        fetchall_results=[[{"ticker": "AAPL", "quantity": Decimal("100"), "avg_cost": Decimal("10")}], [], [],
                          [{"ticker": "AAPL", "quantity": Decimal("100"), "avg_cost": Decimal("10")}]],
        fetchone_results=[{"total": Decimal("0")}, {"id": 2}],
    )
    trade_client = _FakeTradeClient()
    # position already at $1000 (100 * 10) == max_position_value -> no room, should veto
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "AAPL", "size": 10, "confidence": 0.9, "reasoning": "breakout", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", {"close": "10"},
        decision_client=decision_client,
    )

    assert decision_id == 2
    assert trade_id is None
    assert trade_client.order_v3.calls == []


def test_process_ticker_executes_and_updates_position_on_approved_buy():
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],  # no positions; no recent fills; no ticker memory
        fetchone_results=[
            {"total": Decimal("0")},  # daily pnl
            {"id": 3},  # insert_decision
            None,  # apply_fill_to_position SELECT (no existing row)
            {"id": 99},  # insert_trade
        ],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "AAPL", "size": 5, "confidence": 0.85, "reasoning": "setup", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", {"close": "100"},
        decision_client=decision_client,
    )

    assert decision_id == 3
    assert trade_id == 99
    assert len(trade_client.order_v3.calls) == 1
    account_id, orders = trade_client.order_v3.calls[0]
    assert account_id == "acct-1"
    assert orders[0]["symbol"] == "AAPL"
    assert orders[0]["side"] == "BUY"


def test_process_ticker_floors_resized_fractional_shares_to_whole_number():
    # $1000 position cap / $30 price = 33.33... shares if sent raw — Webull
    # rejects fractional equity orders, so this must submit exactly 33.
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 10}, None, {"id": 100}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "AAPL", "size": 100, "confidence": 0.8, "reasoning": "big proposal", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", {"close": "30"},
        decision_client=decision_client,
    )

    assert trade_id == 100
    account_id, orders = trade_client.order_v3.calls[0]
    assert orders[0]["quantity"] == "33"  # floored, not "33.333..."


def test_process_ticker_places_fractional_market_order_below_one_share():
    # $50 cap / $100 price = 0.5 shares — goes out as a MARKET order with a
    # 4-decimal quantity and NO limit_price (Webull fractional rules).
    tiny_limits = RiskLimits(
        max_position_value=Decimal("50"), max_total_exposure_pct=Decimal("0.5"), max_daily_loss=Decimal("300")
    )
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 11}, None, {"id": 101}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "AAPL", "size": 10, "confidence": 0.8, "reasoning": "setup", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, tiny_limits, Decimal("10000"), "AAPL", {"close": "100"},
        decision_client=decision_client,
    )

    assert trade_id == 101
    _, orders = trade_client.order_v3.calls[0]
    assert orders[0]["order_type"] == "MARKET"
    assert orders[0]["quantity"] == "0.5000"
    assert "limit_price" not in orders[0]


def test_process_ticker_fractional_quantity_capped_at_4_decimals():
    # $100 cap / $402.20 price = 0.24863... shares — must be truncated to
    # 4 decimals (0.2486), or Webull rejects with FRACT_QTY_SCALE_LESS_5.
    hundred_cap = RiskLimits(
        max_position_value=Decimal("100"), max_total_exposure_pct=Decimal("0.5"), max_daily_loss=Decimal("300")
    )
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 12}, None, {"id": 102}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "TSLA", "size": 10, "confidence": 0.8, "reasoning": "setup", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, hundred_cap, Decimal("10000"), "TSLA", {"close": "402.20"},
        decision_client=decision_client,
    )

    assert trade_id == 102
    _, orders = trade_client.order_v3.calls[0]
    assert orders[0]["order_type"] == "MARKET"
    qty = orders[0]["quantity"]
    assert qty == "0.2486"  # exactly 4 decimals, rounded down


def test_process_ticker_skips_fractional_order_under_five_dollars():
    # $3 cap / $100 price = 0.03 shares = $3 order value < Webull's $5 minimum.
    tiny_limits = RiskLimits(
        max_position_value=Decimal("3"), max_total_exposure_pct=Decimal("0.5"), max_daily_loss=Decimal("300")
    )
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 13}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "AAPL", "size": 10, "confidence": 0.8, "reasoning": "setup", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, tiny_limits, Decimal("10000"), "AAPL", {"close": "100"},
        decision_client=decision_client,
    )

    assert decision_id == 13
    assert trade_id is None
    assert trade_client.order_v3.calls == []  # never attempted


def test_build_market_data_includes_bars_and_position():
    from autopilot import QuotePrices, build_market_data

    prices = QuotePrices(Decimal("304"), Decimal("308"), Decimal("306"))
    bars = [{"time": "2026-07-06T04:00:00.000+0000", "open": "307", "high": "314", "low": "307",
             "close": "312", "volume": "53589977"}]
    position = {"quantity": Decimal("0.3213"), "avg_cost": Decimal("311.10")}

    text = build_market_data("AAPL", prices, bars, position)

    assert "bid 304" in text
    assert "2026-07-06 O307 H314 L307 C312" in text
    assert "0.3213 shares at avg cost 311.10" in text
    assert "unrealized -1.64%" in text  # (306 - 311.10) / 311.10


def test_build_market_data_no_bars_no_position():
    from autopilot import QuotePrices, build_market_data

    text = build_market_data("SPY", QuotePrices(None, None, Decimal("750")), None, None)
    assert "No historical bars" in text
    assert "hold no position" in text


def test_build_market_data_includes_own_regime_line():
    from autopilot import QuotePrices, build_market_data

    prices = QuotePrices(Decimal("100"), Decimal("100.1"), Decimal("100.05"))
    bars = [{"time": "2026-07-01", "open": str(90 + i), "high": str(90 + i), "low": str(90 + i),
             "close": str(90 + i), "volume": "1000"} for i in range(60)][::-1]  # rising -> UPTREND

    text = build_market_data("AAPL", prices, bars, None)
    assert "AAPL regime (from its own price/SMA trend): UPTREND." in text


def test_build_market_data_flags_implausible_gap_as_unknown_regime():
    from autopilot import QuotePrices, build_market_data

    prices = QuotePrices(Decimal("100"), Decimal("100.1"), Decimal("100.05"))
    flat = [{"time": "2026-07-01", "open": "10", "high": "10", "low": "10", "close": "10", "volume": "1000"}
            for _ in range(10)]
    spike = [{"time": "2026-07-11", "open": "25", "high": "25", "low": "25", "close": "25", "volume": "1000"}]
    bars = spike + flat  # newest-first: today jumps 150% vs yesterday

    text = build_market_data("MICROCAP", prices, bars, None)
    assert "MICROCAP regime: UNKNOWN (data gap" in text
    assert "MICROCAP regime (from its own price/SMA trend)" not in text


def test_build_market_data_flags_volume_spike():
    from autopilot import QuotePrices, build_market_data

    prices = QuotePrices(Decimal("100"), Decimal("100.1"), Decimal("100.05"))
    bars = [{"time": "2026-07-16T04:00:00.000+0000", "open": "100", "high": "101", "low": "99",
              "close": "100", "volume": "5000"}]
    bars += [{"time": f"2026-07-{15 - i:02d}T04:00:00.000+0000", "open": "100", "high": "101",
               "low": "99", "close": "100", "volume": "1000"} for i in range(20)]

    text = build_market_data("AAPL", prices, bars, None)
    assert "volume 5.0x 20d avg (unusual)" in text


def test_build_market_data_includes_research_notes_advisory_language():
    from autopilot import QuotePrices, build_market_data

    now = dt.datetime.now(dt.timezone.utc)
    ticker_memory = [{"category": "news", "summary": "Beat earnings estimates.", "sentiment": "bullish", "created_at": now}]
    macro_memory = [{"category": "macro", "summary": "Fed signals rate cuts.", "sentiment": "bullish", "created_at": now}]

    text = build_market_data(
        "AAPL", QuotePrices(None, None, Decimal("150")), None, None,
        ticker_memory=ticker_memory, macro_memory=macro_memory,
    )

    assert "Beat earnings estimates." in text
    assert "Fed signals rate cuts." in text
    assert "never override" in text  # advisory framing, not a hard rule


def test_build_market_data_no_memory_section_when_none_available():
    from autopilot import QuotePrices, build_market_data

    text = build_market_data("AAPL", QuotePrices(None, None, Decimal("150")), None, None)
    assert "Research notes" not in text


def test_process_ticker_passes_memory_through_to_decision_context():
    ticker_memory_row = {
        "category": "news", "summary": "Beat earnings estimates.", "sentiment": "bullish",
        "created_at": dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1),
    }
    macro_memory_row = {
        "category": "macro", "summary": "Fed signals rate cuts.", "sentiment": "bullish",
        "created_at": dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2),
    }
    cur = _FakeCursor(
        fetchall_results=[[], [], [ticker_memory_row], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 40}],
    )
    trade_client = _FakeTradeClient()
    captured = {}

    class _CapturingGemini:
        def __init__(self):
            self.models = SimpleNamespace(generate_content=self._generate)

        def _generate(self, model, contents, config):
            captured["contents"] = contents
            return SimpleNamespace(text=json.dumps(
                {"action": "HOLD", "ticker": "AAPL", "size": 0, "confidence": 0.6, "reasoning": "wait", "risk_flags": []}
            ))

    process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", {"close": "150"},
        decision_client=_CapturingGemini(), macro_memory=[macro_memory_row],
    )

    assert "Beat earnings estimates." in captured["contents"]
    assert "Fed signals rate cuts." in captured["contents"]


def test_process_ticker_skips_sell_when_nothing_held():
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 20}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "SELL", "ticker": "AAPL", "size": 5, "confidence": 0.9, "reasoning": "overbought", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", {"close": "100"},
        decision_client=decision_client,
    )

    assert decision_id == 20
    assert trade_id is None
    assert trade_client.order_v3.calls == []  # no short attempt


def test_process_ticker_clamps_sell_to_held_quantity():
    held = [{"ticker": "AAPL", "quantity": Decimal("3"), "avg_cost": Decimal("90")}]
    cur = _FakeCursor(
        fetchall_results=[held, [], [], held],
        fetchone_results=[
            {"total": Decimal("0")},  # daily pnl
            {"id": 21},               # insert_decision
            {"quantity": Decimal("3"), "avg_cost": Decimal("90")},  # apply_fill SELECT
            {"id": 200},              # insert_trade
        ],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "SELL", "ticker": "AAPL", "size": 50, "confidence": 0.9, "reasoning": "take profit", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", {"close": "100"},
        decision_client=decision_client,
    )

    assert trade_id == 200
    _, orders = trade_client.order_v3.calls[0]
    assert orders[0]["side"] == "SELL"
    assert orders[0]["quantity"] == "3"  # clamped from 50 to what we hold


def _dt_ago(minutes):
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)


def test_process_ticker_skips_stale_quote_without_calling_gemini():
    import time as _time
    cur = _FakeCursor()  # no DB results needed — must return before any query
    trade_client = _FakeTradeClient()
    stale_quote = {
        "bids": [{"price": "100", "size": "1"}], "asks": [{"price": "100.1", "size": "1"}],
        "quote_time": int((_time.time() - 3600) * 1000),  # an hour old
    }

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", stale_quote,
        decision_client=None,  # would crash if a Gemini call were attempted
    )

    assert decision_id is None and trade_id is None
    assert cur.executed == []  # not even a DB query
    assert trade_client.order_v3.calls == []


def test_process_ticker_blocks_rebuy_within_cooldown():
    recent_sell = [{"side": "SELL", "quantity": Decimal("1"), "price": Decimal("100"),
                    "realized_pnl": Decimal("-1"), "filled_at": _dt_ago(45)}]
    cur = _FakeCursor(
        fetchall_results=[[], recent_sell, [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 30}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "SQQQ", "size": 1, "confidence": 0.9, "reasoning": "again", "risk_flags": []}
    )

    decision_id, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "SQQQ", {"close": "41"},
        decision_client=decision_client,
    )

    assert decision_id == 30
    assert trade_id is None
    assert trade_client.order_v3.calls == []  # rebuy blocked


def test_process_ticker_blocks_scalp_sell_but_allows_cutting_losers():
    held = [{"ticker": "SQQQ", "quantity": Decimal("1"), "avg_cost": Decimal("41.00")}]
    recent_buy = [{"side": "BUY", "quantity": Decimal("1"), "price": Decimal("41.00"),
                   "realized_pnl": None, "filled_at": _dt_ago(20)}]

    # Case 1: tiny move (+0.2%) 20 minutes after buying -> scalp blocked
    cur = _FakeCursor(
        fetchall_results=[held, recent_buy, [], held],
        fetchone_results=[{"total": Decimal("0")}, {"id": 31}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "SELL", "ticker": "SQQQ", "size": 1, "confidence": 0.9, "reasoning": "scalp", "risk_flags": []}
    )
    _, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "SQQQ", {"close": "41.10"},
        decision_client=decision_client,
    )
    assert trade_id is None
    assert trade_client.order_v3.calls == []

    # Case 2: down 5% 20 minutes after buying -> cutting the loser is allowed
    cur = _FakeCursor(
        fetchall_results=[held, recent_buy, [], held],
        fetchone_results=[
            {"total": Decimal("0")}, {"id": 32},
            {"quantity": Decimal("1"), "avg_cost": Decimal("41.00")},  # apply_fill SELECT
            {"id": 300},  # insert_trade
        ],
    )
    trade_client = _FakeTradeClient()
    _, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "SQQQ", {"close": "38.95"},
        decision_client=decision_client,
    )
    assert trade_id == 300  # exit executed


def test_process_ticker_blocks_buy_on_wide_spread():
    cur = _FakeCursor(
        fetchall_results=[[], [], [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 33}],
    )
    trade_client = _FakeTradeClient()
    decision_client = _FakeGeminiClient(
        {"action": "BUY", "ticker": "AAPL", "size": 1, "confidence": 0.9, "reasoning": "buy", "risk_flags": []}
    )
    wide_quote = {"bids": [{"price": "304.00", "size": "1"}], "asks": [{"price": "308.50", "size": "1"}]}

    _, trade_id = process_ticker(
        "test", "acct-1", trade_client, cur, _limits(), Decimal("10000"), "AAPL", wide_quote,
        decision_client=decision_client,
    )
    assert trade_id is None
    assert trade_client.order_v3.calls == []  # ~1.5% spread -> blocked


def test_build_market_data_includes_intraday_and_recent_fills():
    from autopilot import QuotePrices, build_market_data

    prices = QuotePrices(Decimal("41.0"), Decimal("41.1"), Decimal("41.05"))
    intraday = [{"time": "2026-07-09T15:45:00.000+0000", "open": "41.2", "high": "41.3", "low": "41.0", "close": "41.1"}]
    fills = [{"side": "SELL", "quantity": Decimal("1"), "price": Decimal("41.54"),
              "realized_pnl": Decimal("0.10"), "filled_at": _dt_ago(30)}]

    text = build_market_data("SQQQ", prices, None, None, intraday_bars=intraday, recent_fills=fills)

    assert "15:45 O41.2" in text
    assert "SELL 1 @ 41.54 (realized +0.10) 30m ago" in text
    assert "cooldown" in text


def test_single_instance_lock_allows_first_start_and_blocks_second(tmp_path, monkeypatch):
    import autopilot

    lock_path = tmp_path / "autopilot.lock"
    monkeypatch.setattr(autopilot, "_LOCK_PATH", str(lock_path))
    monkeypatch.setattr(autopilot, "_pid_is_running", lambda pid: True)  # pretend any PID is alive

    autopilot._acquire_single_instance_lock()
    assert lock_path.exists()
    assert lock_path.read_text().strip() == str(__import__("os").getpid())

    with pytest.raises(SystemExit):
        autopilot._acquire_single_instance_lock()  # second attempt refused


def test_single_instance_lock_takes_over_stale_lock(tmp_path, monkeypatch):
    import autopilot

    lock_path = tmp_path / "autopilot.lock"
    lock_path.write_text("999999")  # a PID that isn't actually running
    monkeypatch.setattr(autopilot, "_LOCK_PATH", str(lock_path))
    monkeypatch.setattr(autopilot, "_pid_is_running", lambda pid: False)  # stale

    autopilot._acquire_single_instance_lock()  # does not raise — takes over
    assert lock_path.read_text().strip() == str(__import__("os").getpid())


def test_release_single_instance_lock_removes_file(tmp_path, monkeypatch):
    import autopilot

    lock_path = tmp_path / "autopilot.lock"
    lock_path.write_text(str(__import__("os").getpid()))
    monkeypatch.setattr(autopilot, "_LOCK_PATH", str(lock_path))

    autopilot._release_single_instance_lock()
    assert not lock_path.exists()


def test_scan_once_keeps_error_banner_when_one_ticker_errors_and_another_succeeds():
    from autopilot import CycleConfig, scan_once

    cur = _FakeCursor(
        # 1 for scan_once's own macro-memory lookup, then position/recent-fills/
        # ticker-memory/account-snapshot for the healthy ticker
        fetchall_results=[[], [], [], [], []],
        fetchone_results=[{"total": Decimal("0")}, {"id": 1}],
    )
    trade_client = _FakeTradeClient()

    def broken_quotes_fn(tickers):
        return {"GOOD": {"close": "100"}, "BAD": {"close": "100"}}

    calls = {"n": 0}

    class _SometimesBrokenGemini:
        def __init__(self):
            self.models = SimpleNamespace(generate_content=self._generate)

        def _generate(self, model, contents, config):
            calls["n"] += 1
            if "BAD" in contents:
                raise RuntimeError("boom")
            return SimpleNamespace(text=json.dumps(
                {"action": "HOLD", "ticker": "GOOD", "size": 0, "confidence": 0.7, "reasoning": "ok", "risk_flags": []}
            ))

    config = CycleConfig(
        watchlist=["GOOD", "BAD"], interval_seconds=900, limits=_limits(),
        system_prompt="test", paused=False,
    )
    recorded = []
    import db.queries as queries_mod
    import autopilot as autopilot_mod

    def fake_record(cur, msg):
        recorded.append(msg)

    cleared = {"n": 0}

    def fake_clear(cur):
        cleared["n"] += 1

    import types
    orig_record = autopilot_mod.record_autopilot_error
    orig_clear = autopilot_mod.clear_autopilot_error
    autopilot_mod.record_autopilot_error = fake_record
    autopilot_mod.clear_autopilot_error = fake_clear
    try:
        scan_once(
            "test", "acct-1", trade_client, cur, config,
            quotes_fn=broken_quotes_fn, decision_client=_SometimesBrokenGemini(),
            bars_fn=lambda tickers: {}, intraday_fn=lambda tickers: {},
        )
    finally:
        autopilot_mod.record_autopilot_error = orig_record
        autopilot_mod.clear_autopilot_error = orig_clear

    assert recorded, "the BAD ticker's error should have been recorded"
    assert cleared["n"] == 0, "must NOT clear the error just because GOOD succeeded in the same cycle"


def test_auto_confirm_live_trading_never_prompts_and_fetches_balance(monkeypatch):
    from autopilot import _auto_confirm_live_trading

    trade_client = _FakeTradeClient(balance={"total_cash_balance": "305.71", "total_market_value": "0"})

    def _boom(*a, **kw):
        raise AssertionError("must never call input() in the auto-confirm path")

    monkeypatch.setattr("builtins.input", _boom)
    notified = {}
    monkeypatch.setattr(
        "autopilot._notify_windows", lambda title, msg: notified.update(title=title, msg=msg)
    )
    telegram_calls = []
    monkeypatch.setattr("autopilot.notify_telegram", lambda msg: telegram_calls.append(msg) or True)

    _auto_confirm_live_trading("acct-1", trade_client)  # must not raise, must not prompt

    assert notified["title"] == "Rext TradingBot"
    assert "305.71" in notified["msg"]
    assert telegram_calls and "305.71" in telegram_calls[0]  # Telegram gets the same info


def test_notify_windows_never_raises_on_subprocess_failure(monkeypatch):
    from autopilot import _notify_windows

    def _boom(*a, **kw):
        raise OSError("no powershell here")

    monkeypatch.setattr("autopilot.subprocess.Popen", _boom)
    _notify_windows("t", "m")  # must swallow the error, not propagate


def _synthetic_daily_bars(start_close=100, n=60, volume="1000"):
    bars = [
        {"time": f"2026-05-{(i % 28) + 1:02d}T04:00:00.000+0000", "open": str(start_close + i),
         "high": str(start_close + i), "low": str(start_close + i), "close": str(start_close + i), "volume": volume}
        for i in range(n)
    ]
    return bars[::-1]  # newest first


def test_build_regime_text_includes_vixy_and_macro_stance():
    from autopilot import REGIME_PROXIES, VIXY_TICKER, _build_regime_text

    def fake_bars_fn(symbols, count=None):
        result = {}
        for sym in symbols:
            if sym == VIXY_TICKER:
                result[sym] = [
                    {"time": "2026-07-16T04:00:00.000+0000", "open": "14", "high": "14", "low": "14",
                     "close": "14", "volume": "100"}
                    for _ in range(6)
                ]
            else:
                result[sym] = _synthetic_daily_bars()
        return result

    text = _build_regime_text(fake_bars_fn)
    assert "VIXY (VIX fear-gauge proxy)" in text
    assert "Macro stance:" in text
    for label in REGIME_PROXIES.values():
        assert label.split(" /")[0] in text


def test_build_regime_text_returns_none_when_bars_fetch_fails():
    from autopilot import _build_regime_text

    def broken_bars_fn(symbols, count=None):
        raise RuntimeError("Webull unreachable")

    assert _build_regime_text(broken_bars_fn) is None
