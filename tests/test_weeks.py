"""Seeded weeks. Use a separate calendar oracle at every actual order dispatch."""

import random
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D

from bot.run import Runner
from bot.strategy import END, NY
from bot.venue import Fault
from tests.fake import COMMIT, Fake, RAM


def calendar(now):
    local = now.astimezone(NY)
    if local.date().isoformat() in ("2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03"):
        if local.day not in (3, 31) or (local.day == 31 and local.hour >= 17) or (local.day == 3 and local.hour < 17):
            return False
    return now < END - timedelta(minutes=15) and not "16:45" <= local.strftime("%H:%M") < "20:00"


def week(seed):
    r = random.Random(seed)
    f, journal = Fake(), RAM()
    times = []
    for day in range(9):
        base = datetime(2026, 12, 27, tzinfo=NY) + timedelta(days=day)
        times.extend(base + timedelta(minutes=n) for n in (
            3, 580, 1004, 1005, 1015, 1020, 1035, 1199, 1200, 1202, 1204, 1220))
        times.extend(base + timedelta(minutes=r.randrange(1440)) for _ in range(3))
    start = datetime(2026, 12, 27, 20, tzinfo=NY)
    times.extend(start + timedelta(seconds=n * 20) for n in range(55))
    lock = False
    last_buy = None
    actions = 0
    place = f.post

    def inspect_dispatch(body):
        nonlocal last_buy
        if body["side"] == "buy":
            assert calendar(f.now) and f.quote_age <= 30 and f.spread < D(".0003")
            assert not f.at_cost and not f.age
            assert not last_buy or (f.now - last_buy).total_seconds() >= 65
            last_buy = f.now
            mode = journal.state.memory.mode
            if lock or mode in ("week", "profit"):
                assert mode in ("week", "profit")
                assert D(body["qty"]) == f.spec.minimum and len(f.fills) < 10
            else:
                assert mode == "build" and f.snapshot(body["symbol"]).equity > 96000
        return place(body)

    f.post = inspect_dispatch
    for now in sorted(set(times + [END])):
        if now < start or now > END:
            continue
        f.now = now
        if r.random() < .07 and f.qty:
            jump = r.choice([-3500, -1200, -500, -50, 30, 100, 600, 1500])
            f.gap(f.bid * (1 + D(jump) / 100000))
        f.at_cost = r.random() < .025
        f.age = 400 if r.random() < .03 else 0
        f.quote_age = 90 if r.random() < .04 else 0
        f.spread = D(".0005" if r.random() < .06 else ".00010")
        f.partial = r.choice([None, None, None, 5000, 7500, 13000])
        f.close_cap = r.choice([None, None, 10000, 30000])
        f.late = 1 if r.random() < .07 else 0
        f.faults.clear()
        if r.random() < .25:
            name = r.choice(["read", "orders", "book", "cancel", "after_cancel", "post", "lost"])
            f.faults[name] = (Fault(422, refused=True, capped=True) if name == "post" and r.random() < .5
                              else Fault(r.choice([0, 429, 500, 503])))
        if journal.state and journal.state.memory.mode in ("profit", "week"):
            lock = True
        before = len(f.events)
        runner = Runner(f, journal, COMMIT, clock=f.clock)
        try:
            runner.step()
        except Fault:
            pass
        if journal.state and journal.state.memory.mode in ("profit", "week"):
            lock = True
        for when, what, body in f.events[before:]:
            actions += 1
            assert when < END - timedelta(minutes=15)
            if what != "post":
                continue
            assert body["asset_class"] == "fx" and body["symbol"] == "USD-CHF.KRAKEN"
            if body["side"] == "sell":
                assert body["position_effect"] == "close"
        assert 0 <= f.qty <= 200000
    assert all(0 <= q <= 200000 and cls == "fx" for _, _, _, q, cls in f.fills)
    assert len(f.orders) == len({order["client_order_id"] for order in f.orders.values()})
    return actions, len(f.fills)


class Weeks(unittest.TestCase):
    def run_group(self, group):
        requests = fills = 0
        for seed in range(group * 250, (group + 1) * 250):
            with self.subTest(seed=seed):
                n, m = week(seed)
                requests += n
                fills += m
        self.assertGreater(fills, 2500)
        print(f"Group {group} ran 250 weeks, {requests} mutations, {fills} fills", flush=True)

    def test_group0(self):
        self.run_group(0)

    def test_group1(self):
        self.run_group(1)

    def test_group2(self):
        self.run_group(2)

    def test_group3(self):
        self.run_group(3)
