"""Tiny live LIP quoter: caps, post-only, ownership, and cancel-on-exit."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts import lip_live_quoter as live
from scripts.lip_paper_quoter import Book, Incentive

NOW = datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc)
TICKER = "KXTRUMPACT-26DEC06-T4"


def _book(yes: list[tuple[int, str]], no: list[tuple[int, str]]) -> Book:
    return Book(
        yes=tuple(sorted(((p, Decimal(s)) for p, s in yes), reverse=True)),
        no=tuple(sorted(((p, Decimal(s)) for p, s in no), reverse=True)),
    )


def _program(ticker: str = TICKER) -> dict:
    return {
        "id": "prog-1",
        "market_ticker": ticker,
        "series_ticker": ticker.split("-", 1)[0],
    }


class FakeClient:
    def __init__(
        self,
        *,
        orders=None,
        positions=None,
        place_status="resting",
        http_status=201,
        cancel_ok=True,
        receipt_status="canceled",
        orders_fail=False,
    ):
        self.orders = list(orders or [])
        self.positions = list(positions or [])
        self.placed: list[dict] = []
        self.cancelled: list[str] = []
        self.place_status = place_status
        self.http_status = http_status
        self.cancel_ok = cancel_ok
        self.receipt_status = receipt_status
        self.orders_fail = orders_fail

    def _request(self, method, endpoint, params=None):
        assert method == "GET"
        if endpoint == "/portfolio/orders":
            if self.orders_fail:
                raise RuntimeError("orders read down")
            return {"orders": self.orders, "cursor": ""}
        if endpoint == "/portfolio/positions":
            return {"market_positions": self.positions, "cursor": ""}
        raise AssertionError(endpoint)

    def place_limit_order(self, **kwargs):
        self.placed.append(kwargs)
        return SimpleNamespace(
            status=self.place_status,
            http_status=self.http_status,
            error=None,
            order_id=f"oid-{len(self.placed)}" if self.place_status != "error" else "",
        )

    def get_order_receipt(self, order_id):
        return {"order_id": order_id, "status": self.receipt_status}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return self.cancel_ok


class Journal:
    def __init__(self):
        self.rows: list[tuple[str, dict]] = []

    def write(self, event, **fields):
        self.rows.append((event, fields))

    def events(self):
        return [event for event, _ in self.rows]


def _get_json(book_payload, *, close=NOW + timedelta(days=3), status="active"):
    def get_json(path, params):
        if path == "/trade-api/v2/incentive_programs":
            return {"incentive_programs": [], "next_cursor": ""}
        if path.endswith("/orderbook"):
            return book_payload
        if path.startswith("/trade-api/v2/markets/"):
            return {"market": {"status": status, "close_time": close.isoformat()}}
        raise AssertionError(path)

    return get_json


def _payload(yes, no):
    return {
        "orderbook_fp": {
            "yes_dollars": [[f"{p / 100:.2f}", s] for p, s in yes],
            "no_dollars": [[f"{p / 100:.2f}", s] for p, s in no],
        }
    }


@pytest.fixture
def rewarded(monkeypatch):
    def fake_programs(get_json, series):
        program = Incentive(
            program_id="prog-1",
            ticker=TICKER,
            series="KXTRUMPACT",
            start=NOW - timedelta(days=1),
            end=NOW + timedelta(days=2),
            reward=Decimal("150"),
            target=Decimal("1000"),
            discount=Decimal("0.5"),
        )
        return [program], []

    monkeypatch.setattr(live, "fetch_programs", fake_programs)


def _limits(**overrides):
    values = dict(contracts=20, max_exposure=Decimal("50"), max_loss=Decimal("15"), min_hours_to_close=6.0)
    values.update(overrides)
    return live.Limits(**values)


def _cycle(client, get_json, *, live_mode=True, memory=None, limits=None, journal=None):
    journal = journal or Journal()
    live.run_cycle(
        client=client,
        get_json=get_json,
        tickers=(TICKER,),
        limits=limits or _limits(),
        memory=memory or live.Memory(),
        journal=journal,
        live=live_mode,
        now=NOW,
    )
    return journal


# ── Hard limits ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "overrides",
    [
        {"contracts": live.HARD_MAX_CONTRACTS + 1},
        {"contracts": 0},
        {"max_exposure": live.HARD_MAX_EXPOSURE + 1},
        {"max_exposure": Decimal(0)},
        {"max_loss": live.HARD_MAX_LOSS + 1},
        {"min_hours_to_close": 0.5},
    ],
)
def test_limits_cannot_be_raised_past_the_hard_caps(overrides) -> None:
    with pytest.raises(ValueError):
        _limits(**overrides)


def test_more_than_three_tickers_is_refused() -> None:
    with pytest.raises(SystemExit):
        live.parse_args(["--tickers", "A-1,B-1,C-1,D-1"])


def test_live_needs_both_the_flag_and_the_env() -> None:
    assert not live.live_allowed(False, {"LIP_LIVE_ENABLED": "true"})
    assert not live.live_allowed(True, {})
    assert not live.live_allowed(True, {"LIP_LIVE_ENABLED": "false"})
    assert not live.live_allowed(True, {"LIP_LIVE_ENABLED": "true", "KALSHI_GROK_PAPER_SIDECAR": "true"})
    assert live.live_allowed(True, {"LIP_LIVE_ENABLED": "true"})


# ── Pure decisions ───────────────────────────────────────────────────────────


def test_quotes_join_the_best_bid_on_both_sides() -> None:
    book = _book([(40, "300"), (38, "500")], [(55, "200"), (50, "900")])
    quotes = live.desired_quotes(TICKER, book, None, 20)
    assert [(q.side, q.price_cents, q.count) for q in quotes] == [("yes", 40, 20), ("no", 55, 20)]


def test_inventory_cap_drops_the_side_that_would_grow_it() -> None:
    book = _book([(40, "300")], [(55, "200")])
    long_yes = live.Position(TICKER, net_yes=20, exposure=Decimal("8"))
    assert [q.side for q in live.desired_quotes(TICKER, book, long_yes, 20)] == ["no"]
    long_no = live.Position(TICKER, net_yes=-15, exposure=Decimal("8"))
    quotes = live.desired_quotes(TICKER, book, long_no, 20)
    assert [(q.side, q.count) for q in quotes] == [("yes", 20), ("no", 5)]


def test_extreme_prices_and_empty_sides_are_not_quoted() -> None:
    assert live.desired_quotes(TICKER, _book([(2, "10")], [(90, "10")]), None, 20)[0].side == "no"
    assert live.desired_quotes(TICKER, _book([], [(50, "10")]), None, 20) == []


def test_our_own_size_is_removed_before_finding_the_best_bid() -> None:
    book = _book([(40, "20"), (35, "500")], [(55, "200")])
    owned = [live.OwnedOrder("o1", TICKER, "yes", 40, 20)]
    stripped = live.without_ours(book, owned)
    assert live.best_bids(stripped) == (35, 55)


def test_reconcile_never_exceeds_the_exposure_cap() -> None:
    wanted = [live.Quote(TICKER, "yes", 40, 60), live.Quote(TICKER, "no", 55, 60)]
    cancel, place = live.reconcile(wanted, [], committed=Decimal("20"), max_exposure=Decimal("50"))
    assert cancel == []
    spent = Decimal(20) + sum((q.cost for q in place), Decimal(0))
    assert spent <= Decimal(50)
    assert [(q.side, q.count) for q in place] == [("yes", 60), ("no", 10)]


def test_reconcile_keeps_matching_orders_and_counts_cancels_as_still_live() -> None:
    owned = [
        live.OwnedOrder("keep", TICKER, "yes", 40, 20),
        live.OwnedOrder("stale", TICKER, "no", 50, 20),
    ]
    wanted = [live.Quote(TICKER, "yes", 40, 20), live.Quote(TICKER, "no", 55, 20)]
    cancel, place = live.reconcile(wanted, owned, committed=Decimal(0), max_exposure=Decimal("20"))
    assert [o.order_id for o in cancel] == ["stale"]
    # 8 (kept) + 10 (stale, not yet confirmed gone) leaves $2 for the new NO bid.
    assert [(q.side, q.price_cents, q.count) for q in place] == [("no", 55, 3)]


def test_jump_detection() -> None:
    assert not live.jumped(None, (40, 55))
    assert not live.jumped((40, 55), (42, 53))
    assert live.jumped((40, 55), (44, 55))
    assert live.jumped((40, 55), (None, 55))


def test_mark_loss_uses_the_bid_we_could_sell_into() -> None:
    book = _book([(30, "100")], [(60, "100")])
    yes = {TICKER: live.Position(TICKER, net_yes=20, exposure=Decimal("8"))}
    assert live.mark_loss(yes, {TICKER: book}) == Decimal("2")
    no = {TICKER: live.Position(TICKER, net_yes=-10, exposure=Decimal("6"))}
    assert live.mark_loss(no, {TICKER: book}) == Decimal("0")
    assert live.mark_loss(yes, {}) is None


# ── Parsing ──────────────────────────────────────────────────────────────────


def test_client_order_id_round_trips_side_and_price() -> None:
    cid = live.make_client_order_id("no", 7)
    assert cid.startswith("lip-n07-")
    assert live.parse_client_order_id(cid) == ("no", 7)
    assert live.parse_client_order_id("politics-abc") is None
    assert live.parse_client_order_id("lip-x07-abc") is None


def test_only_our_resting_orders_are_owned() -> None:
    rows = [
        {"order_id": "a", "ticker": TICKER, "client_order_id": "lip-y40-1", "status": "resting", "remaining_count_fp": "20.00"},
        {"order_id": "b", "ticker": TICKER, "client_order_id": "politics-1", "status": "resting", "remaining_count": 8},
        {"order_id": "c", "ticker": TICKER, "client_order_id": "lip-n55-1", "status": "canceled", "remaining_count": 0},
    ]
    assert live.parse_owned_orders(rows) == [live.OwnedOrder("a", TICKER, "yes", 40, 20)]


def test_unreadable_rows_stop_the_run() -> None:
    with pytest.raises(live.LiveStop):
        live.parse_owned_orders([{"order_id": "a", "ticker": TICKER, "client_order_id": "lip-y40-1"}])
    with pytest.raises(live.LiveStop):
        live.parse_positions([{"ticker": TICKER, "position": 3}])
    positions = live.parse_positions([{"ticker": TICKER, "position_fp": "-5.00", "market_exposure_dollars": "2.75"}])
    assert positions[TICKER] == live.Position(TICKER, -5, Decimal("2.75"))


# ── Cycles ───────────────────────────────────────────────────────────────────


def test_live_cycle_places_post_only_orders_at_the_best_bids(rewarded) -> None:
    client = FakeClient()
    _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])))
    assert [(o["side"], o["limit_price"], o["count"], o["post_only"]) for o in client.placed] == [
        ("yes", 40, 20, True),
        ("no", 55, 20, True),
    ]
    assert all(o["client_order_id"].startswith("lip-") for o in client.placed)
    assert all(o["expiration_ts"] == int((NOW + live.ORDER_TTL).timestamp()) for o in client.placed)


def test_dry_run_sends_nothing(rewarded) -> None:
    client = FakeClient()
    journal = _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])), live_mode=False)
    assert client.placed == [] and client.cancelled == []
    assert journal.events().count("dry_place") == 2


def test_no_program_means_no_quotes(monkeypatch) -> None:
    monkeypatch.setattr(live, "fetch_programs", lambda get_json, series: ([], []))
    client = FakeClient()
    _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])))
    assert client.placed == []


def test_near_close_means_no_quotes(rewarded) -> None:
    client = FakeClient()
    _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")]), close=NOW + timedelta(hours=2)))
    assert client.placed == []


def test_a_cancel_this_cycle_defers_placing(rewarded) -> None:
    stale = {"order_id": "s", "ticker": TICKER, "client_order_id": "lip-y38-1", "status": "resting", "remaining_count": 20}
    client = FakeClient(orders=[stale])
    _cycle(client, _get_json(_payload([(40, "300"), (38, "20")], [(55, "300")])))
    assert client.cancelled == ["s"]
    assert client.placed == []


def test_a_price_jump_pauses_the_ticker(rewarded) -> None:
    memory = live.Memory(last_best={TICKER: (30, 55)})
    client = FakeClient()
    journal = _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])), memory=memory)
    assert client.placed == []
    assert "pause" in journal.events()
    assert memory.paused_until[TICKER] > NOW


def test_loss_stop_raises(rewarded) -> None:
    position = {"ticker": TICKER, "position": 40, "market_exposure": 2400}
    client = FakeClient(positions=[position])
    with pytest.raises(live.LiveStop):
        _cycle(client, _get_json(_payload([(20, "300")], [(70, "300")])), limits=_limits(contracts=40))


def test_an_unknown_order_outcome_stops_the_run(rewarded) -> None:
    client = FakeClient(place_status="error", http_status=None)
    with pytest.raises(live.LiveStop):
        _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])))
    assert len(client.placed) == 1


def test_main_cancels_everything_on_the_way_out(rewarded, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(live, "OUTPUT_DIR", tmp_path)
    monkeypatch.setenv("LIP_LIVE_ENABLED", "true")
    monkeypatch.delenv("KALSHI_GROK_PAPER_SIDECAR", raising=False)
    owned = {"order_id": "mine", "ticker": TICKER, "client_order_id": "lip-y40-1", "status": "resting", "remaining_count": 20}
    client = FakeClient(orders=[owned])

    def boom(**kwargs):
        raise RuntimeError("network")

    monkeypatch.setattr(live, "run_cycle", boom)
    code = live.main(["--tickers", TICKER, "--live", "--once"], client=client)
    assert code == 1
    assert client.cancelled == ["mine"]
    assert (tmp_path / "STOP").exists()
    assert live.main(["--tickers", TICKER, "--live", "--once"], client=client) == 2


def test_a_placed_order_missing_from_the_read_is_not_placed_again(rewarded) -> None:
    client = FakeClient()
    memory = live.Memory()
    get_json = _get_json(_payload([(40, "300")], [(55, "300")]))
    _cycle(client, get_json, memory=memory)
    assert len(client.placed) == 2
    # The orders read still shows nothing; inside the grace window nothing is re-placed.
    _cycle(client, get_json, memory=memory)
    assert len(client.placed) == 2


def test_a_receipt_saying_resting_while_the_read_omits_it_stops_the_run(rewarded) -> None:
    client = FakeClient(receipt_status="resting")
    memory = live.Memory()
    quote = live.Quote(TICKER, "yes", 40, 20)
    memory.pending["oid-x"] = (quote, NOW - live.PLACE_GRACE - timedelta(seconds=1))
    with pytest.raises(live.LiveStop):
        _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])), memory=memory)


def test_a_5xx_on_place_is_an_unknown_outcome(rewarded) -> None:
    client = FakeClient(place_status="error", http_status=502)
    with pytest.raises(live.LiveStop):
        _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])))


def test_a_4xx_on_place_is_a_rejection_and_the_run_continues(rewarded) -> None:
    client = FakeClient(place_status="error", http_status=400)
    _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])))
    assert len(client.placed) == 2


def test_the_exposure_cap_counts_every_desk_position(rewarded) -> None:
    other = {"ticker": "KXOTHER-26DEC01-T1", "position": 50, "market_exposure": 4800}
    client = FakeClient(positions=[other])
    _cycle(client, _get_json(_payload([(40, "300")], [(55, "300")])))
    spent = sum(o["count"] * o["limit_price"] for o in client.placed) / 100
    assert 48 + spent <= 50


def test_an_oversized_kept_order_is_cancelled() -> None:
    owned = [live.OwnedOrder("big", TICKER, "yes", 40, 20)]
    wanted = [live.Quote(TICKER, "yes", 40, 5)]
    cancel, _place = live.reconcile(wanted, owned, committed=Decimal(0), max_exposure=Decimal(50))
    assert [o.order_id for o in cancel] == ["big"]


def test_other_desks_rows_never_stop_parsing() -> None:
    rows = ["junk", {"client_order_id": "politics-1"}, {"order_id": "a", "ticker": TICKER, "client_order_id": "lip-y40-1", "remaining_count": 3}]
    assert live.parse_owned_orders(rows) == [live.OwnedOrder("a", TICKER, "yes", 40, 3)]


def test_cancel_all_falls_back_to_the_local_ledger() -> None:
    client = FakeClient(orders_fail=True)
    journal = Journal()
    failed = live.cancel_all(client, journal, live=True, known_ids={"oid-1", "oid-2"})
    assert sorted(client.cancelled) == ["oid-1", "oid-2"]
    assert failed >= 1


def test_main_refuses_a_ticker_that_already_holds_a_position(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(live, "OUTPUT_DIR", tmp_path)
    client = FakeClient(positions=[{"ticker": TICKER, "position": 10, "market_exposure": 400}])
    assert live.main(["--tickers", TICKER, "--once"], client=client) == 2
