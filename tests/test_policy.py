import unittest
from dataclasses import replace
from datetime import timedelta, datetime
from decimal import Decimal as D

from bot.run import Runner
from bot.strategy import (Book, CUTOFF, END, INITIAL, Instrument, Memory, NY, TARGET,
                          buying_time, decide, observe, orders_allowed, trigger)
from tests.fake import COMMIT, Fake, MONDAY, RAM, SYMBOL


class ClockTests(unittest.TestCase):
    def test_clock(self):
        for hour, minute, buy, trade in [
            (16, 44, True, True), (16, 45, False, True), (16, 54, False, True),
            (16, 55, False, False), (17, 0, False, False), (17, 14, False, False),
            (17, 15, False, True), (19, 59, False, True), (20, 0, True, True)
        ]:
            when = datetime(2026, 12, 29, hour, minute, tzinfo=NY)
            self.assertEqual((buying_time(when), orders_allowed(when)), (buy, trade))
        for day in [27, 31]:
            self.assertFalse(buying_time(datetime(2026, 12, day, 16 if day == 27 else 21, tzinfo=NY)))
        for day in [1, 2]:
            self.assertFalse(orders_allowed(datetime(2027, 1, day, 21, tzinfo=NY)))
        self.assertFalse(orders_allowed(datetime(2027, 1, 3, 16, 59, tzinfo=NY)))
        self.assertTrue(orders_allowed(datetime(2027, 1, 3, 17, 15, tzinfo=NY)))
        self.assertTrue(buying_time(datetime(2027, 1, 3, 20, tzinfo=NY)))
        self.assertTrue(buying_time(CUTOFF - timedelta(seconds=1)))
        for t in [CUTOFF, END - timedelta(seconds=1), END, END + timedelta(seconds=1)]:
            self.assertFalse(orders_allowed(t))

    def test_quote(self):
        b = Book(D("0.99985"), D("1.00015"), MONDAY)
        self.assertTrue(b.permits(MONDAY + timedelta(seconds=30)))
        self.assertFalse(b.permits(MONDAY + timedelta(seconds=31)))
        self.assertFalse(replace(b, bid=D(".99984")).permits(MONDAY))
        self.assertFalse(replace(b, bid=D("1.001")).permits(MONDAY))

    def test_increment_and_interval(self):
        f = Fake()
        a = f.snapshot(SYMBOL)
        m = Memory(last_buy=f.now)
        spec = Instrument(D("1.3"), D("0.5"))
        for seconds, amount in [(64, 0), (65, 20000)]:
            f.now = MONDAY + timedelta(seconds=seconds)
            self.assertEqual(decide(f.now, a, m, [], 0, spec, f.book()).qty, amount)
        self.assertEqual(decide(f.now, a, replace(m, mode="week"), [], 8, spec, f.book()).qty, D("1.5"))

    def test_exact_edges(self):
        a = replace(Fake().snapshot(SYMBOL), qty=TARGET, bid=D("0.91"), bid_at=MONDAY)
        for edge, just_inside, mode in [(101004, "101003.999", "profit"),
                                        (96000, "96000.001", "week"), (98000, "98000.001", "daily")]:
            m = Memory(anchor=D(97000) if mode == "week" else INITIAL)
            self.assertEqual(observe(MONDAY, replace(a, equity=D(just_inside)), m).mode, "build")
            exact = replace(a, equity=D(edge))
            self.assertEqual(observe(MONDAY + timedelta(seconds=300), exact, m).mode, mode)
            for bad in [dict(at_cost=True), dict(bid=None), dict(bid_at=None), dict(marked_at=None),
                        dict(marked_at=MONDAY - timedelta(seconds=301)),
                        dict(bid_at=MONDAY - timedelta(seconds=301))]:
                self.assertEqual(observe(MONDAY, replace(exact, **bad), m), m)

    def test_stop_math(self):
        a = replace(Fake().snapshot(SYMBOL), avg_cost=D(".911"), equity=D("99800"),
                    qty=TARGET, bid=D(".91"), bid_at=MONDAY)
        tick = D("0.00001")
        stop = trigger(a, tick)
        basis = a.avg_cost * a.qty
        reference = a.equity + basis / a.bid
        self.assertEqual(stop % tick, 0)
        self.assertGreaterEqual(reference - basis / stop, 96000)
        self.assertLess(reference - basis / (stop - tick), 96000)


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.f = Fake()
        self.r = Runner(self.f.api(), RAM(), COMMIT, clock=self.f.clock)

    def build(self, count=10):
        for _ in range(count):
            self.r.step()
            self.f.advance(80)

    def test_quiet_week(self):
        self.f.page_size = 4
        for _ in range(42):
            self.r.step()
            self.f.advance()
        self.assertEqual(self.f.qty, TARGET)
        self.assertEqual(len(self.f.fills), 10)
        for i, row in enumerate(self.f.orders.values(), 1):
            self.assertEqual(row["client_order_id"], f"mf1.{COMMIT}.{i}")
        self.assertEqual(len(self.f.active()), 1)
        self.assertEqual(D(self.f.active()[0]["qty"]), TARGET)
        for hours in range(6, 174, 6):
            self.f.now = MONDAY + timedelta(hours=hours)
            self.r.step()
        self.f.override = D(90000)
        for t in [CUTOFF, END, END + timedelta(days=1)]:
            self.f.now = t
            self.r.step()
        self.assertEqual(self.f.qty, TARGET)
        self.assertEqual(len(self.f.orders), 20)

    def test_daily_anchor_and_return(self):
        self.build()
        f = self.f
        f.now = datetime(2026, 12, 28, 17, tzinfo=NY)
        f.override = D(100600)
        self.r.step()
        self.assertEqual(self.r.state.memory.anchor, D(100600))
        f.advance(16 * 3600)
        f.override = D(98600)
        f.close_cap = 25000
        for _ in range(3):
            self.r.step()
            f.advance()
        self.assertEqual(f.qty, 0)
        self.assertEqual(self.r.state.memory.mode, "daily")
        f.now = datetime(2026, 12, 29, 17, tzinfo=NY)
        self.r.step()
        f.advance(10799)
        self.r.step()
        self.assertFalse(f.qty)
        f.advance(1)
        self.r.step()
        self.assertEqual(f.qty, 20000)

    def test_exit_after_stale_marks(self):
        for threshold, mode in [(101004, "profit"), (96000, "week"), (98000, "daily")]:
            with self.subTest(mode=mode):
                self.setUp()
                self.build()
                f = self.f
                f.override = D(threshold)
                f.age = 301
                self.r.step()
                f.age, f.at_cost = 0, True
                self.r.step()
                f.at_cost, f.unmarked = False, True
                self.r.step()
                self.assertEqual(f.qty, TARGET)
                f.unmarked = False
                self.r.step()
                self.assertEqual(f.qty, 0)
                self.assertEqual(self.r.state.memory.mode, mode)
                if mode != "daily":
                    f.advance(86400)
                    f.override = INITIAL
                    self.r.step()
                    self.assertEqual(f.qty, 0)

    def test_makeups(self):
        self.build(1)
        self.f.override = D(101001)
        self.r.step()
        self.f.override = INITIAL
        self.build(7)
        self.assertEqual(len(self.f.fills), 10)
        self.assertEqual(self.f.qty, 0)
        self.assertTrue(all(q == self.f.spec.minimum for _, _, q, _, _ in self.f.fills[2:]))

    def test_late_cancel(self):
        self.build()
        self.f.late = 2
        self.f.override = D(96000)
        self.r.step()
        self.assertEqual(self.f.qty, TARGET)
        self.f.override = INITIAL
        self.build(4)
        self.assertFalse(self.f.qty)

    def test_cancel_races_fill(self):
        self.build()
        self.f.override = D(98000)
        self.f.hit_on_cancel = True
        self.r.step()
        self.assertFalse(self.f.qty)
        self.assertEqual(self.r.state.memory.mode, "week")
        self.assertEqual(len(self.f.fills), 11)

    def test_stop_while_asleep_and_rebound(self):
        for cap in (None, D(15000)):
            self.setUp()
            self.build()
            self.f.gap(".80", cap)
            self.f.bid = D(".90")
            self.f.advance(86400)
            self.r.step()
            self.assertEqual(self.r.state.memory.mode, "week")
            self.assertFalse(self.f.qty)

    def test_no_listing_or_quote(self):
        spec = self.f.spec
        self.f.spec = None
        self.r.step()
        self.f.spec, self.f.tradable = spec, False
        self.r.step()
        self.f.tradable, self.f.spread = True, D(".001")
        self.r.step()
        self.assertFalse(self.f.orders)

    def test_partial_fills(self):
        self.f.partial = 7500
        self.build(30)
        self.assertEqual(self.f.qty, TARGET)
        self.assertEqual(len(self.f.fills), 27)
        self.assertEqual(self.f.fills[-1][2], 5000)
