"""USD/CHF policy. All times, prices and position sizes come from the caller."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D, ROUND_CEILING

# New York remains on EST for this entire, fixed race window.
NY = timezone(timedelta(hours=-5))
START = datetime(2026, 12, 27, 18, 38, tzinfo=UTC)
CUTOFF = datetime(2027, 1, 4, 21, 45, tzinfo=UTC)
END = datetime(2027, 1, 4, 22, tzinfo=UTC)
HOLIDAY = datetime(2026, 12, 31, 17, tzinfo=NY)
REOPEN = datetime(2027, 1, 3, 17, tzinfo=NY)
CLOSES = tuple(datetime(2026, 12, d, 17, tzinfo=NY) for d in (28, 29, 30, 31)) + (END,)
TARGET = D(200000)
SLICE = D(20000)
INITIAL = D(100000)
FLOOR = INITIAL - 4000
COMMISSION = D("0.00002")
TICK = D("0.00001")
SKEW = timedelta(seconds=60)
COOLDOWN = timedelta(seconds=65)


def orders_allowed(now):
    local = now.astimezone(NY)
    minutes = local.hour * 60 + local.minute
    day = local.weekday()
    closed = day == 5 or (day == 4 and minutes >= 1020) or (day == 6 and minutes < 1020)
    return (START <= now < CUTOFF and not closed and not HOLIDAY <= now < REOPEN
            and not 1015 <= minutes < 1035)


def buying_time(now):
    local = now.astimezone(NY)
    return orders_allowed(now) and not 1005 <= local.hour * 60 + local.minute < 1200


def recent(now, when, seconds):
    return when is not None and -SKEW <= now - when <= timedelta(seconds=seconds)


@dataclass(frozen=True)
class Book:
    bid: D
    ask: D
    observed: datetime

    def permits(self, now):
        return (recent(now, self.observed, 30)
                and 0 < self.bid <= self.ask
                and (self.ask - self.bid) * 20000 <= 3 * (self.bid + self.ask))


@dataclass(frozen=True)
class Instrument:
    minimum: D
    step: D
    tick: D = TICK

    def floor(self, qty):
        return (qty // self.step) * self.step

    def smallest(self):
        return (self.minimum / self.step).to_integral_value(rounding=ROUND_CEILING) * self.step


@dataclass(frozen=True)
class Account:
    equity: D
    as_of: datetime
    at_cost: bool
    marked_at: datetime | None
    qty: D
    bid: D | None
    bid_at: datetime | None
    avg_cost: D | None

    def future(self, now):
        return any(t is not None and t > now + SKEW for t in (self.as_of, self.marked_at, self.bid_at))

    def usable(self, now):
        if self.at_cost or not recent(now, self.as_of, 300):
            return False
        if self.qty == 0:
            return self.marked_at is None or recent(now, self.marked_at, 300)
        return (self.qty > 0 and self.bid is not None and self.bid > 0
                and recent(now, self.marked_at, 300) and recent(now, self.bid_at, 300))


@dataclass(frozen=True)
class Memory:
    mode: str = "build"
    anchor: D = INITIAL
    close: datetime | None = None
    resume: datetime | None = None
    last_buy: datetime | None = None
    buy_cap: D = SLICE


@dataclass(frozen=True)
class Stop:
    identity: str
    qty: D
    price: D


@dataclass(frozen=True)
class Action:
    kind: str
    qty: D = D(0)
    price: D | None = None
    cancel: str | None = None


WAIT = Action("wait")


def observe(now, a, m, stop_hit=False):
    """Latch exits before cancellation. A triggered protective order survives a price rebound."""
    if stop_hit and m.mode not in ("profit", "hold"):
        m = replace(m, mode="week")
    if not a.usable(now) or m.mode in ("week", "profit", "hold"):
        return m
    # Evaluate the outgoing day before rolling its baseline.
    if a.equity <= FLOOR:
        return replace(m, mode="week")
    if a.equity - COMMISSION * a.qty >= INITIAL + 1000:
        return replace(m, mode="profit")
    close = max((c for c in CLOSES if c <= min(now, a.as_of)), default=None)
    if m.mode == "build" and a.equity <= m.anchor - 2000:
        local = now.astimezone(NY)
        evening = local.replace(hour=20, minute=0, second=0, microsecond=0)
        if local >= evening:
            evening += timedelta(days=1)
        m = replace(m, mode="daily", resume=evening)
    if close is not None and (m.close is None or m.close < close):
        m = replace(m, close=close, anchor=a.equity)
    if m.mode == "daily" and not a.qty and now >= m.resume:
        m = replace(m, mode="build", resume=None)
    return m


def trigger(a, tick):
    # V - F = Q * E * (1/T - 1/P), independent of cash bookkeeping.
    if not a.bid or a.bid <= 0 or not a.avg_cost or a.avg_cost <= 0 or a.qty <= 0:
        return None
    basis = a.qty * a.avg_cost
    denominator = basis + a.bid * (a.equity - FLOOR)
    if denominator <= 0:
        return None
    price = a.bid * basis / denominator
    return (price / tick).to_integral_value(rounding=ROUND_CEILING) * tick


def can_add(now, a, m, fills):
    if not buying_time(now) or not a.usable(now) or a.qty >= TARGET:
        return False
    if m.last_buy and now - m.last_buy < COOLDOWN:
        return False
    return m.mode == "build" or (m.mode in ("profit", "week") and not a.qty and fills < 10)


def decide(now, a, m, stops, fills, instrument=None, book=None):
    """Return at most one request. The caller feeds the next decision a fresh snapshot."""
    if not orders_allowed(now):
        return WAIT
    if m.mode != "build" or not a.qty or len(stops) > 1:
        if stops:
            return Action("cancel", cancel=stops[0].identity)
        if a.qty:
            return Action("close", a.qty)
        if m.mode in ("daily", "hold") or (m.mode != "build" and fills >= 10):
            return WAIT
    if not a.usable(now):
        return WAIT
    if a.qty:
        tick = instrument.tick if instrument else TICK
        price = trigger(a, tick)
        if price is None or price <= 0:
            return WAIT
        if not stops:
            return Action("protect", a.qty, price)
        stop = stops[0]
        if stop.qty != a.qty or abs(stop.price - price) > 10 * tick:
            return Action("cancel", cancel=stop.identity)
    if not can_add(now, a, m, fills):
        return WAIT
    if not instrument or not book or not book.permits(now):
        return WAIT
    limit = min(TARGET - a.qty, SLICE, a.equity / 4)
    qty = instrument.floor(min(limit, max(m.buy_cap, instrument.smallest())))
    if qty < instrument.minimum:
        return WAIT
    return Action("buy", qty if m.mode == "build" else instrument.smallest())
