"""LIP fill replay: public-only reads, fills from prints, settlement and reward netting."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from scripts import lip_fill_replay as replay
from scripts.lip_paper_quoter import Incentive, TradePrint

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
T0 = int(START.timestamp())


def _program(minutes: int = 10, reward: str = "100") -> Incentive:
    return Incentive(
        program_id="p1", ticker="KXTEST-26NOV01-T1", series="KXTEST",
        start=START, end=START + timedelta(minutes=minutes),
        reward=Decimal(reward), target=Decimal(1000), discount=Decimal("0.5"),
    )


def _trade(minute: int, yes: int, count: int, taker: str) -> TradePrint:
    return TradePrint(
        f"t{minute}{yes}{taker}", "KXTEST-26NOV01-T1", START + timedelta(minutes=minute, seconds=5),
        yes, 100 - yes, Decimal(count), taker, False,
    )


def test_allowlist_is_public_reads_only() -> None:
    assert replay.replay_path_allowed("/trade-api/v2/incentive_programs")
    assert replay.replay_path_allowed("/trade-api/v2/markets/trades")
    assert replay.replay_path_allowed("/trade-api/v2/markets/KX-1/orderbook")
    assert replay.replay_path_allowed("/trade-api/v2/series/KX/markets/KX-1/candlesticks")
    assert not replay.replay_path_allowed("/trade-api/v2/portfolio/orders")
    assert not replay.replay_path_allowed("/trade-api/v2/portfolio/balance")
    assert not replay.replay_path_allowed("/trade-api/v2/markets/KX-1/../../portfolio")


def test_quotes_use_previous_candle_and_carry_forward() -> None:
    bars = [replay.Bar(T0, 40, 45), replay.Bar(T0 + 180, 41, 44)]
    minutes = replay.quotes_by_minute(bars, T0, T0 + 300)
    assert minutes[0] == (T0, 40, 55)
    assert minutes[2] == (T0 + 120, 40, 55)  # carried forward
    assert minutes[3] == (T0 + 180, 41, 56)


def test_crossed_or_missing_top_is_not_quoted() -> None:
    minutes = replay.quotes_by_minute([replay.Bar(T0, 50, None)], T0, T0 + 60)
    assert minutes == [(T0, None, None)]


def test_front_fills_at_our_price_through_needs_lower_print() -> None:
    minutes = replay.quotes_by_minute([replay.Bar(T0 - 60, 40, 45)], T0, T0 + 600)
    trades = [_trade(2, 40, 30, "ask")]  # taker sells YES at our 40c bid
    kwargs = dict(size=10, inventory_cap=10, share=lambda n: Decimal(0), maker_free=True)
    front = replay.simulate(_program(), (T0, T0 + 600), minutes, trades, "no", queue="front", **kwargs)
    through = replay.simulate(_program(), (T0, T0 + 600), minutes, trades, "no", queue="through", **kwargs)
    assert front.contracts_filled == 10
    assert front.inventory_pnl == Decimal("-4.00")  # 10 YES at 40c, settles NO
    assert through.contracts_filled == 0


def test_no_side_fill_and_win() -> None:
    minutes = replay.quotes_by_minute([replay.Bar(T0 - 60, 40, 45)], T0, T0 + 600)
    trades = [_trade(1, 44, 5, "bid")]  # taker buys YES at 44 = sells NO at 56 > our 55 bid? no fill
    trades.append(_trade(3, 46, 5, "bid"))  # NO at 54 < our 55 bid: fills through
    out = replay.simulate(
        _program(), (T0, T0 + 600), minutes, trades, "no",
        size=10, inventory_cap=10, queue="through", share=lambda n: Decimal(0), maker_free=True,
    )
    assert [(f.side, f.price_cents, f.quantity) for f in out.fills] == [("no", 55, Decimal(5))]
    assert out.inventory_pnl == Decimal("2.25")


def test_reward_floor_and_full_share() -> None:
    minutes = replay.quotes_by_minute([replay.Bar(T0 - 60, 40, 45)], T0, T0 + 600)
    full = replay.simulate(
        _program(reward="100"), (T0, T0 + 600), minutes, [], "yes",
        size=10, inventory_cap=10, queue="front", share=lambda n: Decimal("0.5") if n else Decimal(0), maker_free=True,
    )
    assert full.reward_paid == Decimal("50.00")
    tiny = replay.simulate(
        _program(reward="100"), (T0, T0 + 600), minutes, [], "yes",
        size=10, inventory_cap=10, queue="front", share=lambda n: Decimal("0.001"), maker_free=True,
    )
    assert tiny.reward_raw == Decimal("0.1")
    assert tiny.reward_paid == Decimal("0.00")


def test_filled_side_stops_earning() -> None:
    minutes = replay.quotes_by_minute([replay.Bar(T0 - 60, 40, 45)], T0, T0 + 600)
    out = replay.simulate(
        _program(), (T0, T0 + 600), minutes, [_trade(0, 40, 100, "ask")], "yes",
        size=10, inventory_cap=10, queue="front", share=lambda n: Decimal(1) if n else Decimal(0), maker_free=True,
    )
    # minute 0 both sides rest (score 1), then YES is filled out: 9 minutes at 0.5
    assert out.reward_raw == Decimal("55")
    assert out.inventory_pnl == Decimal("6.00")


def test_share_model_joins_best_bid() -> None:
    levels = ((40, Decimal(990)), (39, Decimal(500)))
    model = replay.ShareModel({"KXTEST": [(levels, Decimal(1000), Decimal("0.5"))]})
    assert model.share("KXTEST", 10) == Decimal(10) / Decimal(1000)
    assert model.share("OTHER", 10) == model.share("KXTEST", 10)
    assert model.share("KXTEST", 0) == 0


def test_parse_program_derives_series() -> None:
    row = {
        "id": "x", "market_ticker": "KXTRUMPACT-26NOV29-T3", "incentive_type": "liquidity",
        "start_date": "2026-11-20T00:00:00Z", "end_date": "2026-11-29T00:00:00Z",
        "period_reward": 1_000_000, "discount_factor_bps": 5000, "target_size_fp": "1000.00",
    }
    assert replay.parse_program(row).series == "KXTRUMPACT"


def test_simulate_rejects_bad_queue() -> None:
    with pytest.raises(ValueError):
        replay.simulate(_program(), (T0, T0), [], [], "yes", size=1, inventory_cap=1, queue="mid",
                        share=lambda n: Decimal(0), maker_free=True)


def test_paging_stops_once_a_page_is_older_than_window() -> None:
    calls: list[dict[str, str]] = []
    old = {"end_date": "2026-09-01T00:00:00Z"}
    new = {"end_date": "2026-11-20T00:00:00Z"}

    def get(path: str, params: dict[str, str]) -> dict[str, object]:
        calls.append(params)
        batch = [new] if len(calls) == 1 else [old]
        return {"incentive_programs": batch, "next_cursor": "more"}

    stop = replay._ended_before(datetime(2026, 10, 20, tzinfo=timezone.utc))
    rows = replay.pages(get, "/x", {}, "incentive_programs", stop=stop)
    assert rows == [new, old]
    assert len(calls) == 2
