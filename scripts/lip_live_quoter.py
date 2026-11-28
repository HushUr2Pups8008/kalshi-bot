"""Tiny live quoter for Kalshi's Liquidity Incentive Program.

Joins the best YES bid and the best NO bid with post-only, maker-only orders
on a short operator-chosen list of rewarded markets. The goal is to check the
reward model against a real payout, not to scale.

Default is a dry run: signed GETs only, the planned orders are logged and
nothing is sent. Live orders need BOTH ``--live`` and
``LIP_LIVE_ENABLED=true``. The paper sidecar env still blocks every order
write at the REST client.

Hard limits that no flag can raise:

- HARD_MAX_EXPOSURE dollars of position cost plus resting-order cost, total.
- HARD_MAX_CONTRACTS per order and per side of inventory.
- HARD_MAX_MARKETS tickers.
- post_only on every order, so an order can never take liquidity.

The exposure cap is account-wide: every open position on the account, any
desk, plus every resting order this quoter owns. A ticker that already holds
a position when the run starts is refused, so the quoter never nets against
another desk's holding.

An exception, SIGINT, SIGTERM, SIGHUP, a STOP file, the loss stop, and the run
deadline all cancel every resting order this process owns. A process that dies
without running Python (SIGKILL, power loss) cannot cancel, so every order also
carries an exchange-side expiry of ORDER_TTL.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.lip_paper_quoter import (  # noqa: E402
    Book,
    Incentive,
    PublicPathError,
    _ticker_ok,
    fetch_book,
    fetch_programs,
    public_get,
)

HARD_MAX_EXPOSURE = Decimal("55")
HARD_MAX_CONTRACTS = 60
HARD_MAX_MARKETS = 3
HARD_MAX_LOSS = Decimal("25")
MIN_PRICE_CENTS = 3
MAX_PRICE_CENTS = 97
JUMP_CENTS = 4
PAUSE_AFTER_JUMP = timedelta(minutes=15)
CLIENT_PREFIX = "lip-"
LIVE_ENV = "LIP_LIVE_ENABLED"
SIDECAR_ENV = "KALSHI_GROK_PAPER_SIDECAR"
OUTPUT_DIR = Path("logs/state/lip_live")
STOP_FILE_NAME = "STOP"
SIDES = ("yes", "no")
ORDER_TTL = timedelta(minutes=10)
PLACE_GRACE = timedelta(seconds=120)

GetJson = Callable[[str, Mapping[str, str]], Mapping[str, object]]


class LiveStop(RuntimeError):
    """A guard tripped. The caller cancels every owned order and exits."""


class OrderClient(Protocol):
    def _request(self, method: str, endpoint: str, params: dict | None = None) -> dict[str, Any]: ...

    def place_limit_order(
        self,
        ticker: str,
        side: str,
        count: int,
        limit_price: int,
        expiration_ts: int | None = None,
        client_order_id: str | None = None,
        post_only: bool = False,
    ) -> Any: ...

    def cancel_order(self, order_id: str) -> bool: ...

    def get_order_receipt(self, order_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class OwnedOrder:
    order_id: str
    ticker: str
    side: str
    price_cents: int
    remaining: int

    @property
    def cost(self) -> Decimal:
        return Decimal(self.remaining * self.price_cents) / Decimal(100)


@dataclass(frozen=True)
class Position:
    ticker: str
    net_yes: int
    exposure: Decimal


@dataclass(frozen=True)
class Quote:
    ticker: str
    side: str
    price_cents: int
    count: int

    @property
    def cost(self) -> Decimal:
        return Decimal(self.count * self.price_cents) / Decimal(100)


@dataclass(frozen=True)
class Limits:
    contracts: int
    max_exposure: Decimal
    max_loss: Decimal
    min_hours_to_close: float

    def __post_init__(self) -> None:
        if type(self.contracts) is not int or not 1 <= self.contracts <= HARD_MAX_CONTRACTS:
            raise ValueError(f"contracts must be 1-{HARD_MAX_CONTRACTS}")
        if not Decimal(0) < self.max_exposure <= HARD_MAX_EXPOSURE:
            raise ValueError(f"max exposure must be above 0 and at most {HARD_MAX_EXPOSURE}")
        if not Decimal(0) < self.max_loss <= HARD_MAX_LOSS:
            raise ValueError(f"max loss must be above 0 and at most {HARD_MAX_LOSS}")
        if self.min_hours_to_close < 1:
            raise ValueError("min hours to close must be at least 1")


@dataclass
class Memory:
    """In-process state between cycles. Nothing here is trusted over the exchange."""

    last_best: dict[str, tuple[int | None, int | None]] = field(default_factory=dict)
    paused_until: dict[str, datetime] = field(default_factory=dict)
    # order_id -> (quote, placed_at). Placed but not yet seen on the orders read.
    pending: dict[str, tuple[Quote, datetime]] = field(default_factory=dict)
    # Every order id this process placed or saw as its own. The cancel fallback.
    known_ids: set[str] = field(default_factory=set)


# ── Parsing exchange rows. Anything unreadable stops the run. ───────────────


def _int_count(row: Mapping[str, object], *names: str) -> int:
    for name in names:
        raw = row.get(name)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = Decimal(str(raw))
        except InvalidOperation as exc:
            raise LiveStop(f"unreadable {name}") from exc
        if value != value.to_integral_value():
            raise LiveStop(f"fractional {name}")
        return int(value)
    raise LiveStop("missing " + "/".join(names))


def _dollars(row: Mapping[str, object], dollars_name: str, cents_name: str) -> Decimal:
    raw = row.get(dollars_name)
    if raw is not None and not isinstance(raw, bool):
        try:
            return Decimal(str(raw))
        except InvalidOperation as exc:
            raise LiveStop(f"unreadable {dollars_name}") from exc
    raw = row.get(cents_name)
    if raw is not None and not isinstance(raw, bool):
        try:
            return Decimal(str(raw)) / Decimal(100)
        except InvalidOperation as exc:
            raise LiveStop(f"unreadable {cents_name}") from exc
    raise LiveStop(f"missing {dollars_name}/{cents_name}")


def make_client_order_id(side: str, price_cents: int) -> str:
    """Side and price ride in the id, so ownership never depends on the V2 row shape."""
    if side not in SIDES or not 1 <= price_cents <= 99:
        raise ValueError("quote")
    return f"{CLIENT_PREFIX}{side[0]}{price_cents:02d}-{uuid.uuid4().hex[:16]}"


def parse_client_order_id(client_order_id: str) -> tuple[str, int] | None:
    if not client_order_id.startswith(CLIENT_PREFIX):
        return None
    body = client_order_id[len(CLIENT_PREFIX):]
    if len(body) < 4 or body[0] not in "yn" or not body[1:3].isdigit() or body[3] != "-":
        return None
    price = int(body[1:3])
    if not 1 <= price <= 99:
        return None
    return ("yes" if body[0] == "y" else "no"), price


def parse_owned_orders(rows: Sequence[object]) -> list[OwnedOrder]:
    owned: list[OwnedOrder] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue  # not readable, so not provably ours; another desk's rows never stop us
        parsed = parse_client_order_id(str(row.get("client_order_id") or ""))
        if parsed is None:
            continue
        status = str(row.get("status") or "").lower()
        if status and status != "resting":
            continue
        order_id = str(row.get("order_id") or "")
        ticker = str(row.get("ticker") or "")
        if not order_id or not ticker:
            raise LiveStop("owned order without id or ticker")
        remaining = _int_count(row, "remaining_count_fp", "remaining_count")
        if remaining <= 0:
            continue
        side, price = parsed
        owned.append(OwnedOrder(order_id, ticker, side, price, remaining))
    return owned


def parse_positions(rows: Sequence[object]) -> dict[str, Position]:
    positions: dict[str, Position] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise LiveStop("position row shape")
        ticker = str(row.get("ticker") or "")
        if not ticker:
            raise LiveStop("position without ticker")
        net = _int_count(row, "position_fp", "position")
        exposure = _dollars(row, "market_exposure_dollars", "market_exposure")
        positions[ticker] = Position(ticker, net, exposure)
    return positions


# ── Pure decisions ───────────────────────────────────────────────────────────


def best_bids(book: Book) -> tuple[int | None, int | None]:
    yes = book.yes[0][0] if book.yes else None
    no = book.no[0][0] if book.no else None
    return yes, no


def without_ours(book: Book, owned: Sequence[OwnedOrder]) -> Book:
    """The public book minus our own resting size, so we never chase our own bid."""
    mine: dict[tuple[str, int], int] = {}
    for order in owned:
        key = (order.side, order.price_cents)
        mine[key] = mine.get(key, 0) + order.remaining

    def strip(side: str, levels: Sequence[tuple[int, Decimal]]) -> tuple[tuple[int, Decimal], ...]:
        kept = []
        for price, size in levels:
            left = size - Decimal(mine.get((side, price), 0))
            if left > 0:
                kept.append((price, left))
        return tuple(kept)

    return Book(yes=strip("yes", book.yes), no=strip("no", book.no))


def jumped(previous: tuple[int | None, int | None] | None, current: tuple[int | None, int | None]) -> bool:
    if previous is None:
        return False
    for before, now in zip(previous, current):
        if before is None or now is None:
            if before != now:
                return True
            continue
        if abs(before - now) >= JUMP_CENTS:
            return True
    return False


def desired_quotes(
    ticker: str,
    book: Book,
    position: Position | None,
    contracts: int,
) -> list[Quote]:
    """Join the best bid on each side, minus the side that would grow inventory past the cap."""
    yes_bid, no_bid = best_bids(book)
    if yes_bid is None or no_bid is None:
        return []
    if yes_bid + no_bid >= 100:
        return []
    net = position.net_yes if position else 0
    quotes: list[Quote] = []
    for side, price in (("yes", yes_bid), ("no", no_bid)):
        if not MIN_PRICE_CENTS <= price <= MAX_PRICE_CENTS:
            continue
        held_same_side = net if side == "yes" else -net
        room = contracts - max(held_same_side, 0)
        if room <= 0:
            continue
        quotes.append(Quote(ticker, side, price, min(contracts, room)))
    return quotes


def reconcile(
    wanted: Sequence[Quote],
    owned: Sequence[OwnedOrder],
    *,
    committed: Decimal,
    max_exposure: Decimal,
) -> tuple[list[OwnedOrder], list[Quote]]:
    """Cancel what no longer matches. Place what is missing, inside the exposure cap.

    ``committed`` is position cost on every ticker this run touches. An order
    kept in place counts at its full remaining cost. A cancel is assumed to
    fail, so cancelled orders are not credited back until the next cycle
    re-reads the exchange.
    """
    keep: list[OwnedOrder] = []
    cancel: list[OwnedOrder] = []
    wanted_size = {(quote.ticker, quote.side, quote.price_cents): quote.count for quote in wanted}
    seen: set[tuple[str, str, int]] = set()
    for order in owned:
        key = (order.ticker, order.side, order.price_cents)
        if key in wanted_size and key not in seen and order.remaining <= wanted_size[key]:
            keep.append(order)
            seen.add(key)
        else:
            cancel.append(order)
    used = committed + sum((order.cost for order in owned), Decimal(0))
    place: list[Quote] = []
    for quote in wanted:
        if (quote.ticker, quote.side, quote.price_cents) in seen:
            continue
        budget = max_exposure - used
        if budget <= 0:
            break
        affordable = int(budget * 100 // quote.price_cents)
        count = min(quote.count, affordable)
        if count <= 0:
            continue
        sized = Quote(quote.ticker, quote.side, quote.price_cents, count)
        place.append(sized)
        used += sized.cost
    return cancel, place


def mark_loss(positions: Mapping[str, Position], books: Mapping[str, Book]) -> Decimal | None:
    """Unrealized loss at the best bid we could sell into. None when a book is missing."""
    total = Decimal(0)
    for ticker, position in positions.items():
        if position.net_yes == 0:
            continue
        book = books.get(ticker)
        if book is None:
            return None
        yes_bid, no_bid = best_bids(book)
        exit_cents = yes_bid if position.net_yes > 0 else no_bid
        if exit_cents is None:
            return None
        value = Decimal(abs(position.net_yes) * exit_cents) / Decimal(100)
        total += position.exposure - value
    return total


def rewarded_tickers(programs: Sequence[Incentive], now: datetime) -> set[str]:
    return {program.ticker for program in programs if program.start <= now < program.end}


# ── Exchange I/O ─────────────────────────────────────────────────────────────


def read_owned_orders(client: OrderClient) -> list[OwnedOrder]:
    rows: list[object] = []
    cursor = ""
    for _page in range(20):
        params: dict[str, str] = {"status": "resting", "limit": "200"}
        if cursor:
            params["cursor"] = cursor
        data = client._request("GET", "/portfolio/orders", params=params)
        batch = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            raise LiveStop("orders response shape")
        rows.extend(batch)
        cursor = str(data.get("cursor") or "")
        if not cursor:
            return parse_owned_orders(rows)
    raise LiveStop("orders pages")


def read_positions(client: OrderClient) -> dict[str, Position]:
    rows: list[object] = []
    cursor = ""
    for _page in range(20):
        params: dict[str, str] = {"limit": "200", "count_filter": "position"}
        if cursor:
            params["cursor"] = cursor
        data = client._request("GET", "/portfolio/positions", params=params)
        batch = data.get("market_positions") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            raise LiveStop("positions response shape")
        rows.extend(batch)
        cursor = str(data.get("cursor") or "")
        if not cursor:
            return parse_positions(rows)
    raise LiveStop("positions pages")


def read_close_time(get_json: GetJson, ticker: str) -> datetime:
    payload = get_json(f"/trade-api/v2/markets/{ticker}", {})
    market = payload.get("market") if isinstance(payload.get("market"), Mapping) else payload
    if not isinstance(market, Mapping) or str(market.get("status") or "") != "active":
        raise LiveStop(f"{ticker} not active")
    raw = str(market.get("close_time") or "").replace("Z", "+00:00")
    try:
        closes = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise LiveStop(f"{ticker} close_time") from exc
    return closes if closes.tzinfo else closes.replace(tzinfo=timezone.utc)


class Journal:
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, event: str, **fields: object) -> None:
        row = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "event": event}
        row.update({key: str(value) if isinstance(value, Decimal) else value for key, value in fields.items()})
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
        print(json.dumps(row, sort_keys=True), flush=True)


def cancel_all(client: OrderClient, journal: Journal, *, live: bool, known_ids: set[str] | None = None) -> int:
    """Cancel every resting order this process owns.

    Re-reads the exchange first. If that read fails, every order id this
    process ever placed or saw is cancelled blind. A blind cancel of an order
    already gone just fails.
    """
    try:
        targets = [(order.order_id, order.ticker, order.side, order.price_cents) for order in read_owned_orders(client)]
    except Exception as exc:  # noqa: BLE001 - fall back to the local ledger
        journal.write("cancel_all_read_failed", error=type(exc).__name__, fallback=len(known_ids or ()))
        if not live:
            return 0
        failed = 0
        for order_id in sorted(known_ids or ()):
            ok = client.cancel_order(order_id)
            journal.write("cancel_blind", ok=ok)
            failed += 0 if ok else 1
        # A blind cancel of an order already gone also fails, so this exit is never clean.
        return max(failed, 1)
    failed = 0
    for order_id, ticker, side, price in targets:
        if not live:
            journal.write("dry_cancel", ticker=ticker, side=side, price_cents=price)
            continue
        ok = client.cancel_order(order_id)
        journal.write("cancel", ticker=ticker, side=side, price_cents=price, ok=ok)
        failed += 0 if ok else 1
    return failed


def settle_pending(client: OrderClient, memory: Memory, owned: Sequence[OwnedOrder], now: datetime) -> list[OwnedOrder]:
    """Orders we placed that the orders read does not show yet.

    Inside PLACE_GRACE they count as resting. After it, the exchange receipt
    decides. A receipt saying resting while the list omits it means the list
    cannot be trusted, so the run stops.
    """
    seen = {order.order_id for order in owned}
    memory.known_ids.update(seen)
    shadow: list[OwnedOrder] = []
    for order_id, (quote, placed_at) in list(memory.pending.items()):
        if order_id in seen:
            del memory.pending[order_id]
            continue
        if now - placed_at < PLACE_GRACE:
            shadow.append(OwnedOrder(order_id, quote.ticker, quote.side, quote.price_cents, quote.count))
            continue
        receipt = client.get_order_receipt(order_id)
        status = str(receipt.get("status") or "").lower()
        if status == "resting":
            raise LiveStop("orders read omits a resting order")
        del memory.pending[order_id]
    return shadow


# ── One cycle ────────────────────────────────────────────────────────────────


def run_cycle(
    *,
    client: OrderClient,
    get_json: GetJson,
    tickers: Sequence[str],
    limits: Limits,
    memory: Memory,
    journal: Journal,
    live: bool,
    now: datetime,
) -> None:
    series = sorted({ticker.split("-", 1)[0] for ticker in tickers})
    programs, notes = fetch_programs(get_json, series)
    for note in notes:
        journal.write("program_note", note=note)
    rewarded = rewarded_tickers(programs, now)
    owned = read_owned_orders(client)
    owned = owned + settle_pending(client, memory, owned, now)
    positions = read_positions(client)
    ours = {ticker: positions[ticker] for ticker in tickers if ticker in positions}
    books: dict[str, Book] = {}
    wanted: list[Quote] = []
    for ticker in tickers:
        try:
            book = fetch_book(get_json, ticker)
        except (OSError, ValueError, PublicPathError) as exc:
            journal.write("skip", ticker=ticker, reason=f"book {type(exc).__name__}")
            continue
        book = without_ours(book, [order for order in owned if order.ticker == ticker])
        books[ticker] = book
        bids = best_bids(book)
        previous = memory.last_best.get(ticker)
        memory.last_best[ticker] = bids
        if jumped(previous, bids):
            memory.paused_until[ticker] = now + PAUSE_AFTER_JUMP
            journal.write("pause", ticker=ticker, before=list(previous or ()), after=list(bids))
        if memory.paused_until.get(ticker, now) > now:
            continue
        if ticker not in rewarded:
            journal.write("skip", ticker=ticker, reason="no active liquidity program")
            continue
        try:
            closes = read_close_time(get_json, ticker)
        except (OSError, ValueError, PublicPathError, LiveStop) as exc:
            journal.write("skip", ticker=ticker, reason=f"market {exc}")
            continue
        if closes - now < timedelta(hours=limits.min_hours_to_close):
            journal.write("skip", ticker=ticker, reason="near close")
            continue
        wanted.extend(desired_quotes(ticker, book, ours.get(ticker), limits.contracts))

    loss = mark_loss(ours, books)
    if loss is None and any(position.net_yes for position in ours.values()):
        raise LiveStop("cannot mark an open position")
    if loss is not None and loss >= limits.max_loss:
        raise LiveStop(f"loss stop {loss}")

    owned_here = [order for order in owned if order.ticker in tickers]
    stray = [order for order in owned if order.ticker not in tickers]
    # Account-wide: every desk's open positions, plus our orders on other tickers.
    committed = sum((position.exposure for position in positions.values()), Decimal(0))
    committed += sum((order.cost for order in stray), Decimal(0))
    cancel, place = reconcile(wanted, owned_here, committed=committed, max_exposure=limits.max_exposure)
    cancel.extend(stray)
    journal.write(
        "cycle",
        live=live,
        committed=committed,
        owned=len(owned),
        wanted=len(wanted),
        cancel=len(cancel),
        place=len(place),
        unrealized_loss=loss,
    )
    for order in cancel:
        if order.order_id in memory.pending:
            continue  # not visible yet; it expires on its own or is cancelled next cycle
        if live:
            ok = client.cancel_order(order.order_id)
            journal.write("cancel", ticker=order.ticker, side=order.side, price_cents=order.price_cents, ok=ok)
        else:
            journal.write("dry_cancel", ticker=order.ticker, side=order.side, price_cents=order.price_cents)
    if live and cancel:
        # Placing beside an order whose cancel is unconfirmed could double the side.
        return
    for quote in place:
        if not live:
            journal.write("dry_place", ticker=quote.ticker, side=quote.side, price_cents=quote.price_cents, count=quote.count)
            continue
        result = client.place_limit_order(
            ticker=quote.ticker,
            side=quote.side,
            count=quote.count,
            limit_price=quote.price_cents,
            expiration_ts=int((now + ORDER_TTL).timestamp()),
            client_order_id=make_client_order_id(quote.side, quote.price_cents),
            post_only=True,
        )
        status = str(getattr(result, "status", ""))
        http_status = getattr(result, "http_status", None)
        order_id = str(getattr(result, "order_id", "") or "")
        journal.write(
            "place",
            ticker=quote.ticker,
            side=quote.side,
            price_cents=quote.price_cents,
            count=quote.count,
            status=status,
            http_status=http_status,
            error=getattr(result, "error", None),
        )
        if status == "error":
            if http_status is None or http_status >= 500:
                raise LiveStop("order outcome unknown")
            continue
        if not order_id:
            raise LiveStop("accepted order without an order id")
        memory.pending[order_id] = (quote, now)
        memory.known_ids.add(order_id)


# ── Entry point ──────────────────────────────────────────────────────────────


def live_allowed(flag: bool, environ: Mapping[str, str]) -> bool:
    if not flag:
        return False
    if str(environ.get(SIDECAR_ENV) or "").strip().lower() == "true":
        return False
    return str(environ.get(LIVE_ENV) or "").strip().lower() == "true"


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Tiny live LIP quoter. Dry run unless --live and LIP_LIVE_ENABLED=true.")
    parser.add_argument("--tickers", required=True, help=f"Comma list, at most {HARD_MAX_MARKETS}.")
    parser.add_argument("--contracts", type=int, default=20)
    parser.add_argument("--max-exposure", default="50")
    parser.add_argument("--max-loss", default="15")
    parser.add_argument("--min-hours-to-close", type=float, default=6.0)
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--hours", type=float, default=168.0, help="Stop, cancelling everything, after this long.")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(list(argv))
    tickers = tuple(dict.fromkeys(part.strip().upper() for part in args.tickers.split(",") if part.strip()))
    if not tickers or len(tickers) > HARD_MAX_MARKETS:
        parser.error(f"give 1-{HARD_MAX_MARKETS} tickers")
    bad = [ticker for ticker in tickers if not _ticker_ok(ticker) or "-" not in ticker]
    if bad:
        parser.error("bad ticker " + ", ".join(bad))
    if args.interval < 10:
        parser.error("interval must be at least 10 seconds")
    if not 0 < args.hours <= 24 * 8:
        parser.error("hours must be above 0 and at most 192")
    try:
        args.limits = Limits(
            contracts=args.contracts,
            max_exposure=Decimal(args.max_exposure),
            max_loss=Decimal(args.max_loss),
            min_hours_to_close=args.min_hours_to_close,
        )
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))
    args.ticker_list = tickers
    return args


def main(argv: Sequence[str] | None = None, *, client: OrderClient | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    live = live_allowed(args.live, os.environ)
    if args.live and not live:
        print(f"--live given but {LIVE_ENV} is not true (or the paper sidecar env is set); dry run", file=sys.stderr)
    if client is None:
        from dotenv import load_dotenv

        load_dotenv(_ROOT / ".env", override=False)
        from kalshi.rest_client import KalshiRestClient

        client = KalshiRestClient()
    journal = Journal(OUTPUT_DIR / "journal.jsonl")
    stop_file = OUTPUT_DIR / STOP_FILE_NAME
    if stop_file.exists():
        print(f"{stop_file} exists; remove it to run", file=sys.stderr)
        return 2
    try:
        held = {ticker for ticker, position in read_positions(client).items() if position.net_yes}
    except Exception as exc:  # noqa: BLE001 - no clean start without a positions read
        print(f"positions read failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    clash = sorted(held & set(args.ticker_list))
    if clash:
        print("refusing tickers that already hold a position: " + ", ".join(clash), file=sys.stderr)
        return 2

    def _stop_signal(signum: int, _frame: object) -> None:
        raise KeyboardInterrupt(signal.Signals(signum).name)

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop_signal)
    deadline = datetime.now(timezone.utc) + timedelta(hours=args.hours)
    memory = Memory()
    journal.write("start", live=live, tickers=list(args.ticker_list), contracts=args.limits.contracts,
                  max_exposure=args.limits.max_exposure, max_loss=args.limits.max_loss, deadline=deadline.isoformat())
    code = 0
    try:
        while True:
            now = datetime.now(timezone.utc)
            if stop_file.exists():
                journal.write("stop", reason="stop file")
                break
            if now >= deadline:
                journal.write("stop", reason="deadline")
                break
            run_cycle(
                client=client,
                get_json=public_get,
                tickers=args.ticker_list,
                limits=args.limits,
                memory=memory,
                journal=journal,
                live=live,
                now=now,
            )
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        journal.write("stop", reason="interrupt")
    except LiveStop as exc:
        journal.write("stop", reason=str(exc))
        stop_file.write_text(f"{datetime.now(timezone.utc).isoformat()} {exc}\n", encoding="utf-8")
        code = 1
    except Exception as exc:  # noqa: BLE001 - any surprise cancels and stops
        journal.write("stop", reason=f"error {type(exc).__name__}: {exc}")
        stop_file.write_text(f"{datetime.now(timezone.utc).isoformat()} {type(exc).__name__}\n", encoding="utf-8")
        code = 1
    finally:
        failed = cancel_all(client, journal, live=live, known_ids=memory.known_ids)
        if failed:
            journal.write("cancel_all_incomplete", failed=failed)
            code = 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())
