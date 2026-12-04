"""Free replay: do Kalshi liquidity rewards survive the fills they attract?

Public GETs only. No credentials, no orders, no paid API.

For each settled market whose liquidity program has closed, the replay rests
``size`` contracts on both sides at the public best bid, minute by minute,
using Kalshi's own 1-minute candlesticks for the top of book. Public trade
prints fill the resting bids. Filled contracts are held to the public
settlement. The reward uses the published LIP formula
(``lip_paper_quoter.liquidity_payout``), including the $1 floor.

What is NOT in the public record, and how it is handled:

- Historical book depth. Our share of the reward needs the size resting next
  to us. The replay borrows depth from today's books of active programs in
  the same series (``--proxy-books`` per series) and says so in the report.
- Queue position. Two bounds are reported: ``front`` (any print at our price
  fills us first, the most fills) and ``through`` (only prints strictly below
  our price fill us, the fewest fills, and the most adversely selected).

Raw reads are cached under the output directory, so a second run is free.

Run (from the repo root, Python 3.14 venv):

    PYTHONPATH=. .venv/bin/python scripts/lip_fill_replay.py --days 45 --max-markets 300
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from scripts.lip_paper_quoter import (
    PUBLIC_HOST,
    Incentive,
    TradePrint,
    _RefuseRedirect,
    _retry_delay,
    _ticker_ok,
    cents_from_dollars,
    hit_price,
    liquidity_payout,
    maker_fee,
    merge_levels,
    parse_book,
    parse_incentive,
    parse_trade,
    score_side,
    with_our_bid,
)

OUTPUT_DIR = Path("logs/reports/lip-fill-replay")
DEFAULT_SIZES = (1, 10, 50, 100, 250, 1000)
DEFAULT_FOCUS = ("KXTRUMPACT", "KXEOWEEK", "KXTRUTHSOCIAL")
MAKER_FREE_FEE_TYPES = frozenset({"quadratic"})
QUEUE_MODES = ("front", "through")
MINUTE = 60
CANDLE_CHUNK_SECONDS = 3 * 24 * 3600
MAX_REPLAY_SECONDS = 14 * 24 * 3600
REQUEST_SPACING_SECONDS = 0.12
DOLLAR = Decimal(1)

Getter = Callable[[str, Mapping[str, str]], Mapping[str, object]]


# ---------------------------------------------------------------- public reads


def replay_path_allowed(path: str) -> bool:
    """Only the public reads this replay needs. Nothing under /portfolio."""
    base = "/trade-api/v2/"
    if not path.startswith(base):
        return False
    parts = path[len(base):].split("/")
    if parts in (["incentive_programs"], ["markets", "trades"]):
        return True
    if len(parts) == 2 and parts[0] == "markets":
        return _ticker_ok(parts[1]) and parts[1] != "trades"
    if len(parts) == 3 and parts[0] == "markets" and parts[2] == "orderbook":
        return _ticker_ok(parts[1])
    if len(parts) == 2 and parts[0] == "series":
        return _ticker_ok(parts[1])
    if len(parts) == 5 and parts[0] == "series" and parts[2] == "markets" and parts[4] == "candlesticks":
        return _ticker_ok(parts[1]) and _ticker_ok(parts[3])
    return False


def make_getter(cache_dir: Path | None, attempts: int = 5) -> Getter:
    opener = urllib.request.build_opener(_RefuseRedirect)
    last = [0.0]

    def get(path: str, params: Mapping[str, str]) -> Mapping[str, object]:
        if not replay_path_allowed(path):
            raise ValueError(f"path not allowed: {path}")
        query = urllib.parse.urlencode(sorted(params.items()))
        url = f"https://{PUBLIC_HOST}{path}" + (f"?{query}" if query else "")
        cached = None
        if cache_dir is not None:
            cached = cache_dir / (hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")
            if cached.is_file():
                return json.loads(cached.read_text(encoding="utf-8"))
        for attempt in range(attempts):
            wait = REQUEST_SPACING_SECONDS - (time.monotonic() - last[0])
            if wait > 0:
                time.sleep(wait)
            last[0] = time.monotonic()
            request = urllib.request.Request(
                url, method="GET", headers={"Accept": "application/json", "User-Agent": "kalshi-bot-lip-replay"}
            )
            try:
                with opener.open(request, timeout=30) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt + 1 < attempts:
                    time.sleep(_retry_delay(exc, attempt))
                    continue
                raise OSError(f"status {exc.code} {path}") from None
        else:
            raise OSError(f"status 429 {path}")
        if not isinstance(payload, dict):
            raise ValueError("shape")
        if cached is not None:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(json.dumps(payload), encoding="utf-8")
        return payload

    return get


def pages(
    get: Getter,
    path: str,
    params: Mapping[str, str],
    key: str,
    max_pages: int = 200,
    stop: Callable[[list[object]], bool] | None = None,
) -> list[object]:
    """Follow cursors. ``stop(batch)`` True ends paging after that batch (newest-first feeds)."""
    rows: list[object] = []
    cursor = ""
    for _ in range(max_pages):
        query = dict(params)
        if cursor:
            query["cursor"] = cursor
        payload = get(path, query)
        batch = payload.get(key)
        if not isinstance(batch, list):
            raise ValueError(key)
        rows.extend(batch)
        cursor = str(payload.get("next_cursor") or payload.get("cursor") or "")
        if not cursor or (stop is not None and stop(batch)):
            return rows
    raise OSError(f"too many pages {path}")


def series_of(ticker: str) -> str:
    return ticker.split("-", 1)[0].upper()


def parse_program(row: Mapping[str, object]) -> Incentive:
    """parse_incentive, with the series taken from the ticker when the row has none."""
    if not row.get("series_ticker"):
        row = {**row, "series_ticker": series_of(str(row.get("market_ticker") or ""))}
    return parse_incentive(row)


# ---------------------------------------------------------------- candles


@dataclass(frozen=True)
class Bar:
    end_ts: int
    yes_bid: int | None
    yes_ask: int | None


def _close_cents(block: object) -> int | None:
    if not isinstance(block, Mapping):
        return None
    raw = block.get("close_dollars")
    if raw is None:
        return None
    try:
        cents = cents_from_dollars(raw)
    except (ValueError, ArithmeticError):
        return None
    return cents if 1 <= cents <= 99 else None


def parse_candles(payload: Mapping[str, object]) -> list[Bar]:
    rows = payload.get("candlesticks")
    if not isinstance(rows, list):
        raise ValueError("candlesticks")
    bars: list[Bar] = []
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("end_period_ts"), int):
            continue
        bars.append(Bar(int(row["end_period_ts"]), _close_cents(row.get("yes_bid")), _close_cents(row.get("yes_ask"))))
    return sorted(bars, key=lambda bar: bar.end_ts)


def quotes_by_minute(bars: Sequence[Bar], start_ts: int, end_ts: int) -> list[tuple[int, int | None, int | None]]:
    """(minute_start, our_yes_bid, our_no_bid) for every minute of the window.

    Our bid in a minute is the best bid at the close of the previous candle,
    carried forward across minutes with no candle. A side is not quoted when
    that best bid is missing or when the quote would cross.
    """
    out: list[tuple[int, int | None, int | None]] = []
    index = 0
    yes_bid: int | None = None
    yes_ask: int | None = None
    minute = start_ts - start_ts % MINUTE
    while minute < end_ts:
        while index < len(bars) and bars[index].end_ts <= minute:
            yes_bid, yes_ask = bars[index].yes_bid, bars[index].yes_ask
            index += 1
        no_bid = None if yes_ask is None else 100 - yes_ask
        ok = yes_bid is not None and no_bid is not None and yes_bid + no_bid < 100
        out.append((minute, yes_bid if ok else None, no_bid if ok else None))
        minute += MINUTE
    return out


# ---------------------------------------------------------------- depth proxy


@dataclass
class ShareModel:
    """Our share of one side's score when we join the best bid with ``n`` contracts.

    Built from today's books of active programs. Shares are cached per size.
    """

    books: Mapping[str, list[tuple[tuple[tuple[int, Decimal], ...], Decimal, Decimal]]]
    cache: dict[tuple[str, int], Decimal] = field(default_factory=dict)

    def share(self, series: str, contracts: int) -> Decimal:
        if contracts <= 0:
            return Decimal(0)
        key = series if self.books.get(series) else "*"
        hit = self.cache.get((key, contracts))
        if hit is not None:
            return hit
        samples: list[Decimal] = []
        pool = self.books.get(key) or [row for rows in self.books.values() for row in rows]
        for levels, target, discount in pool:
            if not levels:
                continue
            best = merge_levels(levels)[0][0]
            scored = score_side(with_our_bid(levels, best, contracts), target, discount)
            samples.append(Decimal(0) if scored is None else scored.our_share)
        value = Decimal(str(statistics.median(samples))) if samples else Decimal(0)
        self.cache[(key, contracts)] = value
        return value


def proxy_books(get: Getter, programs: Sequence[Incentive], per_series: int, rng: random.Random) -> ShareModel:
    grouped: dict[str, list[Incentive]] = {}
    for program in programs:
        grouped.setdefault(program.series, []).append(program)
    books: dict[str, list[tuple[tuple[tuple[int, Decimal], ...], Decimal, Decimal]]] = {}
    for series, rows in grouped.items():
        for program in rng.sample(rows, min(per_series, len(rows))):
            try:
                book = parse_book(get(f"/trade-api/v2/markets/{program.ticker}/orderbook", {"depth": "0"}))
            except (OSError, ValueError, ArithmeticError):
                continue
            for side in (book.yes, book.no):
                if side:
                    books.setdefault(series, []).append((side, program.target, program.discount))
    return ShareModel(books)


# ---------------------------------------------------------------- simulation


@dataclass(frozen=True)
class Fill:
    side: str
    price_cents: int
    quantity: Decimal
    ts: int


@dataclass(frozen=True)
class Outcome:
    ticker: str
    series: str
    size: int
    queue: str
    minutes: int
    quoted_minutes: int
    reward_raw: Decimal
    reward_paid: Decimal
    fills: tuple[Fill, ...]
    cost: Decimal
    payoff: Decimal
    fees: Decimal

    @property
    def inventory_pnl(self) -> Decimal:
        return self.payoff - self.cost

    @property
    def net(self) -> Decimal:
        return self.reward_paid + self.inventory_pnl - self.fees

    @property
    def contracts_filled(self) -> Decimal:
        return sum((fill.quantity for fill in self.fills), Decimal(0))


def _fills_us(trade_price: int, our_price: int, queue: str) -> bool:
    return trade_price < our_price if queue == "through" else trade_price <= our_price


def simulate(
    program: Incentive,
    window: tuple[int, int],
    minutes: Sequence[tuple[int, int | None, int | None]],
    trades: Sequence[TradePrint],
    result: str,
    *,
    size: int,
    inventory_cap: int,
    queue: str,
    share: Callable[[int], Decimal],
    maker_free: bool,
) -> Outcome:
    """Rest ``size`` per side at the best bid; refill until ``inventory_cap`` per side is filled."""
    if queue not in QUEUE_MODES or result not in {"yes", "no"}:
        raise ValueError("queue/result")
    filled = {"yes": Decimal(0), "no": Decimal(0)}
    fills: list[Fill] = []
    score_sum = Decimal(0)
    quoted = 0
    by_minute: dict[int, list[TradePrint]] = {}
    for trade in trades:
        ts = int(trade.created.timestamp())
        by_minute.setdefault(ts - ts % MINUTE, []).append(trade)
    for minute, yes_bid, no_bid in minutes:
        prices = {"yes": yes_bid, "no": no_bid}
        resting = {
            side: int(min(Decimal(size), Decimal(inventory_cap) - filled[side])) if prices[side] else 0
            for side in prices
        }
        if resting["yes"] > 0 or resting["no"] > 0:
            quoted += 1
        # Both sides must qualify for the snapshot to pay; a missing quote side scores zero for us only.
        if yes_bid is not None and no_bid is not None:
            score_sum += (share(resting["yes"]) + share(resting["no"])) / 2
        for trade in sorted(by_minute.get(minute, ()), key=lambda item: item.created):
            for side in ("yes", "no"):
                price = prices[side]
                left = Decimal(inventory_cap) - filled[side]
                if not price or left <= 0:
                    continue
                printed = hit_price(trade, side)
                if printed is None or not _fills_us(printed, price, queue):
                    continue
                quantity = min(trade.count, Decimal(resting[side]), left)
                if quantity <= 0:
                    continue
                resting[side] -= int(quantity)
                filled[side] += quantity
                fills.append(Fill(side, price, quantity, minute))
    total = max(1, int((program.end - program.start).total_seconds() // MINUTE))
    observed = len(minutes)
    # Score over observed minutes, extrapolated to the full program period for the $1 floor.
    rate = score_sum / Decimal(observed) if observed else Decimal(0)
    reward_raw = rate * program.reward * Decimal(observed) / Decimal(total)
    full_period = liquidity_payout(rate, program.reward, total, total, program.cap)
    reward_paid = Decimal("0.00") if full_period < DOLLAR else (full_period * Decimal(observed) / Decimal(total)).quantize(Decimal("0.01"))
    cost = sum((fill.quantity * Decimal(fill.price_cents) / 100 for fill in fills), Decimal(0))
    payoff = sum((fill.quantity for fill in fills if fill.side == result), Decimal(0))
    fees = Decimal(0)
    if not maker_free:
        for index, fill in enumerate(fills):
            fee, _ = maker_fee(
                price_cents=fill.price_cents,
                quantity=fill.quantity,
                accumulator=Decimal(0),
                order_id=f"replay-{index}",
                now=datetime.fromtimestamp(fill.ts, tz=timezone.utc),
            )
            fees += fee
    return Outcome(
        program.ticker, program.series, size, queue, observed, quoted,
        reward_raw, reward_paid, tuple(fills), cost, payoff, fees,
    )


# ---------------------------------------------------------------- data gathering


def _ended_before(cutoff: datetime) -> Callable[[list[object]], bool]:
    """True when every program in a page ended before ``cutoff``."""

    def check(batch: list[object]) -> bool:
        ends: list[datetime] = []
        for row in batch:
            try:
                ends.append(datetime.fromisoformat(str(row.get("end_date")).replace("Z", "+00:00")))  # type: ignore[union-attr]
            except (AttributeError, ValueError):
                return False
        return bool(ends) and max(ends) < cutoff

    return check


def list_programs(get: Getter, status: str, since: datetime | None = None) -> list[Incentive]:
    rows = pages(
        get, "/trade-api/v2/incentive_programs",
        {"type": "liquidity", "status": status, "limit": "1000"}, "incentive_programs",
        stop=None if since is None else _ended_before(since - timedelta(days=2)),
    )
    found: list[Incentive] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        try:
            found.append(parse_program(row))
        except (ValueError, ArithmeticError):
            continue
    return found


def pick_programs(
    programs: Sequence[Incentive], *, since: datetime, now: datetime, focus: Sequence[str], limit: int, rng: random.Random
) -> list[Incentive]:
    """Most recent program per market that ended inside the window; focus series first, then a random draw."""
    latest: dict[str, Incentive] = {}
    for program in programs:
        if not since <= program.end <= now:
            continue
        held = latest.get(program.ticker)
        if held is None or program.end > held.end:
            latest[program.ticker] = program
    chosen = [p for p in latest.values() if p.series in focus]
    rest = [p for p in latest.values() if p.series not in focus]
    rng.shuffle(chosen)
    rng.shuffle(rest)
    return (chosen[: limit // 3] + rest)[:limit]


def market_result(get: Getter, ticker: str) -> str:
    payload = get(f"/trade-api/v2/markets/{ticker}", {})
    market = payload.get("market") if isinstance(payload.get("market"), Mapping) else payload
    return str(market.get("result") or "").lower() if isinstance(market, Mapping) else ""


def candles(get: Getter, series: str, ticker: str, start: int, end: int) -> list[Bar]:
    bars: list[Bar] = []
    cursor = start - MINUTE
    while cursor < end:
        stop = min(end, cursor + CANDLE_CHUNK_SECONDS)
        payload = get(
            f"/trade-api/v2/series/{series}/markets/{ticker}/candlesticks",
            {"start_ts": str(cursor), "end_ts": str(stop), "period_interval": "1"},
        )
        bars.extend(parse_candles(payload))
        cursor = stop
    return sorted({bar.end_ts: bar for bar in bars}.values(), key=lambda bar: bar.end_ts)


def trades(get: Getter, ticker: str, start: int, end: int) -> list[TradePrint]:
    rows = pages(
        get, "/trade-api/v2/markets/trades",
        {"ticker": ticker, "min_ts": str(start), "max_ts": str(end), "limit": "1000"}, "trades",
    )
    parsed = [parse_trade(row) for row in rows if isinstance(row, Mapping)]
    return [trade for trade in parsed if trade is not None and start <= trade.created.timestamp() < end]


def maker_free_series(get: Getter, series: Sequence[str]) -> frozenset[str]:
    free: set[str] = set()
    for name in series:
        try:
            payload = get(f"/trade-api/v2/series/{name}", {})
        except (OSError, ValueError):
            continue
        row = payload.get("series") if isinstance(payload.get("series"), Mapping) else payload
        if isinstance(row, Mapping) and str(row.get("fee_type") or "").lower() in MAKER_FREE_FEE_TYPES:
            free.add(name)
    return frozenset(free)


# ---------------------------------------------------------------- report


def _money(value: Decimal) -> str:
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


def summarize(outcomes: Sequence[Outcome], sizes: Sequence[int], days: float, skipped: Mapping[str, int]) -> str:
    lines = [
        "# LIP fill replay",
        "",
        f"Markets replayed: {len({o.ticker for o in outcomes})}. Replay days covered: {days:.1f}.",
        "Skipped: " + (", ".join(f"{k}={v}" for k, v in sorted(skipped.items())) or "none"),
        "",
        "Net = reward actually paid (after the $1 floor) + settlement P&L of filled contracts - maker fees.",
        "Per-market numbers are summed over all replayed markets.",
        "",
        "| size/side | queue | reward paid | reward before floor | contracts filled | fill P&L | fill P&L per contract | fees | net | markets net>0 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for size in sizes:
        for queue in QUEUE_MODES:
            rows = [o for o in outcomes if o.size == size and o.queue == queue]
            if not rows:
                continue
            paid = sum((o.reward_paid for o in rows), Decimal(0))
            raw = sum((o.reward_raw for o in rows), Decimal(0))
            contracts = sum((o.contracts_filled for o in rows), Decimal(0))
            inv = sum((o.inventory_pnl for o in rows), Decimal(0))
            fees = sum((o.fees for o in rows), Decimal(0))
            net = paid + inv - fees
            per = (inv / contracts * 100) if contracts else Decimal(0)
            wins = sum(1 for o in rows if o.net > 0)
            lines.append(
                f"| {size} | {queue} | {_money(paid)} | {_money(raw)} | {contracts:,.0f} | {_money(inv)} | "
                f"{per:+.1f}c | {_money(fees)} | **{_money(net)}** | {wins}/{len(rows)} |"
            )
    lines += ["", "## By series (front queue, largest size)", "", "| series | markets | reward paid | fill P&L | net |", "|---|---|---|---|---|"]
    top = max(sizes)
    by_series: dict[str, list[Outcome]] = {}
    for o in outcomes:
        if o.size == top and o.queue == "front":
            by_series.setdefault(o.series, []).append(o)
    ranked = sorted(by_series.items(), key=lambda item: -len(item[1]))[:25]
    for series, rows in ranked:
        paid = sum((o.reward_paid for o in rows), Decimal(0))
        inv = sum((o.inventory_pnl - o.fees for o in rows), Decimal(0))
        lines.append(f"| {series} | {len(rows)} | {_money(paid)} | {_money(inv)} | {_money(paid + inv)} |")
    return "\n".join(lines) + "\n"


def outcome_row(o: Outcome) -> dict[str, object]:
    return {
        "ticker": o.ticker, "series": o.series, "size": o.size, "queue": o.queue,
        "minutes": o.minutes, "quoted_minutes": o.quoted_minutes,
        "reward_raw": str(o.reward_raw), "reward_paid": str(o.reward_paid),
        "contracts_filled": str(o.contracts_filled), "cost": str(o.cost), "payoff": str(o.payoff),
        "fees": str(o.fees), "net": str(o.net),
    }


# ---------------------------------------------------------------- main


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--days", type=int, default=45, help="programs that ended in the last N days")
    parser.add_argument("--max-markets", type=int, default=300)
    parser.add_argument("--sizes", default=",".join(str(s) for s in DEFAULT_SIZES))
    parser.add_argument("--refill-multiple", type=int, default=1, help="inventory cap per side = size x this")
    parser.add_argument("--proxy-books", type=int, default=5, help="active books sampled per series for depth")
    parser.add_argument("--focus", default=",".join(DEFAULT_FOCUS))
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    sizes = tuple(int(s) for s in args.sizes.split(",") if s.strip())
    if not sizes or min(sizes) < 1 or args.refill_multiple < 1:
        raise SystemExit("sizes and refill multiple must be positive")
    rng = random.Random(args.seed)
    now = datetime.now(timezone.utc)
    args.output.mkdir(parents=True, exist_ok=True)
    get = make_getter(args.output / "cache")
    nocache = make_getter(None)

    past: list[Incentive] = []
    for status in ("paid_out", "closed"):
        past.extend(list_programs(get, status, since=now - timedelta(days=args.days)))
    active = list_programs(nocache, "active")
    picked = pick_programs(
        past, since=now - timedelta(days=args.days), now=now,
        focus=[s.strip().upper() for s in args.focus.split(",") if s.strip()], limit=args.max_markets, rng=rng,
    )
    print(f"programs past={len(past)} active={len(active)} picked={len(picked)}", file=sys.stderr)
    wanted = {p.series for p in picked}
    model = proxy_books(nocache, [p for p in active if p.series in wanted] or active, args.proxy_books, rng)
    free = maker_free_series(get, sorted(wanted))

    outcomes: list[Outcome] = []
    skipped: dict[str, int] = {}
    seconds = 0
    with (args.output / "markets.jsonl").open("w", encoding="utf-8") as sink:
        for number, program in enumerate(picked, 1):
            start = int(program.start.timestamp())
            end = min(int(program.end.timestamp()), int(now.timestamp()))
            start = max(start, end - MAX_REPLAY_SECONDS)
            try:
                result = market_result(get, program.ticker)
                if result not in {"yes", "no"}:
                    skipped["unsettled"] = skipped.get("unsettled", 0) + 1
                    continue
                bars = candles(get, program.series, program.ticker, start, end)
                prints = trades(get, program.ticker, start, end)
            except (OSError, ValueError, ArithmeticError) as exc:
                key = str(exc).split(" ")[0:2]
                skipped["_".join(key)] = skipped.get("_".join(key), 0) + 1
                continue
            minutes = quotes_by_minute(bars, start, end)
            seconds += end - start
            for size in sizes:
                for queue in QUEUE_MODES:
                    outcome = simulate(
                        program, (start, end), minutes, prints, result,
                        size=size, inventory_cap=size * args.refill_multiple, queue=queue,
                        share=lambda n, s=program.series: model.share(s, n), maker_free=program.series in free,
                    )
                    outcomes.append(outcome)
                    sink.write(json.dumps(outcome_row(outcome)) + "\n")
            print(f"[{number}/{len(picked)}] {program.ticker} trades={len(prints)} bars={len(bars)}", file=sys.stderr)

    report = summarize(outcomes, sizes, seconds / 86400, skipped)
    proxy_note = ", ".join(f"{k}:{len(v)}" for k, v in sorted(model.books.items())) or "none"
    report += f"\nDepth proxy book sides per series: {proxy_note}\n"
    (args.output / "report.md").write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
