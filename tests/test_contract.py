"""Protocol regressions from the operator's read-only comparison."""

import unittest
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

from bot.run import Runner, payload
from bot.strategy import Action, TICK, recent
from bot.state import Tape
from bot.venue import Fault
from tests.fake import COMMIT, SYMBOL, Fake, RAM


class Contract(unittest.TestCase):
    def setUp(self):
        self.f = Fake()
        self.api = self.f.api()
        self.r = Runner(self.api, RAM(), COMMIT, clock=self.f.clock)

    def seed(self, qty=20000):
        self.f.post(payload(Action("buy", D(qty)), SYMBOL, f"mf1.{COMMIT}.1"))

    def test_absent_false(self):
        self.assertFalse(self.api.snapshot(SYMBOL).at_cost)
        self.f.at_cost = True
        self.assertTrue(self.api.snapshot(SYMBOL).at_cost)

    def test_clock(self):
        for offset in (.1, 5, 60, 61):
            with self.subTest(offset=offset):
                self.setUp()
                self.f.skew = offset
                self.assertEqual(recent(self.f.now, self.f.server(), 300), offset <= 60)
                self.r.step()
                if offset <= 60:
                    self.assertEqual(self.f.qty, 20000)
                    self.assertEqual(len(self.f.active()), 1)
                else:
                    self.assertFalse(self.f.orders)
                    self.assertIn("future", self.r.line())

    def test_depth_age(self):
        self.assertEqual(self.api.book().observed, self.f.now)
        self.f.depth_age = 700
        self.r.step()
        self.assertEqual(self.f.qty, 20000)

    def test_pages(self):
        self.seed()
        self.f.post(payload(Action("buy", D(100)), SYMBOL, f"mf1.{COMMIT}.2"))
        self.f.page_size = 1
        self.f.instrument_pages = 2
        self.assertEqual([row["id"] for row in self.api.rows("orders")], ["2", "1"])
        self.assertEqual(self.api.instrument(SYMBOL), self.f.spec)
        paths = [line for line in self.f.trace if line.startswith("before")]
        self.assertTrue(all("limit=500" in path for path in paths))
        self.assertIn("before=2", paths[1])
        self.assertIn("cursor=p2", paths[3])

    def test_cash_accounting_and_tolerance(self):
        values = []
        for debit in (False, True):
            self.setUp()
            f = self.f
            f.debit = debit
            self.seed()
            self.r.step()
            stop = f.active()[0]
            original = D(stop["stop_price"])
            values.append(original)
            self.assertGreater(original, D(".70"))
            self.assertLess(original, f.bid)
            for ticks in (-10, 10):
                stop["stop_price"] = str(original + TICK * ticks)
                self.r.step()
                self.assertIs(f.active()[0], stop)
            stop["stop_price"] = str(original + TICK * 11)
            self.r.step()
            self.assertEqual(D(f.active()[0]["stop_price"]), original)
        self.assertEqual(values[0], values[1])

    def test_unprotected(self):
        self.seed()
        self.f.unmarked = True
        self.f.advance(80)
        self.r.step()
        self.assertIn("stop", self.r.line())
        self.assertEqual(self.f.qty, 20000)
        self.f.unmarked = False
        self.r.step()
        self.assertEqual(len(self.f.active()), 1)

    def test_crumbs(self):
        for crumb in ("-0.00000001", "0.00000001"):
            self.setUp()
            self.f.crumb = D(crumb)
            self.seed()
            self.f.override = D(101002)
            self.r.step()
            self.assertFalse(self.f.qty)
            self.f.advance(80)
            self.r.step()
            self.assertEqual(len(self.f.fills), 4)
            self.assertFalse(self.f.qty)

    def test_large_mismatch(self):
        self.seed()
        self.f.orders["1"].update(qty="19995", filled_qty="19995")
        self.f.advance(80)
        self.r.step()
        self.assertEqual(D(self.f.active()[0]["qty"]), self.f.qty)
        self.r.step()
        self.assertEqual(self.f.qty, 20000)
        self.assertIn("mismatch", self.r.line())
        self.f.override = D(96000)
        self.r.step()
        self.assertFalse(self.f.qty)

    def test_accepted_at(self):
        self.seed()
        t = Tape.read(self.f.rows("orders"), SYMBOL, COMMIT)
        self.assertEqual(t.last_buy, self.f.server())
        self.f.orders["1"]["accepted_at"] = (self.f.now + timedelta(days=2)).isoformat()
        self.r.step()
        self.assertTrue(self.f.active())
        self.f.advance(80)
        self.r.step()
        self.assertEqual(self.f.qty, 20000)
        self.assertIn("future", self.r.line())

    def test_untagged_liquidation(self):
        self.seed()
        self.r.step()
        f = self.f
        row = dict(id="3", client_order_id="liquidation", symbol=SYMBOL, side="sell",
                   asset_class="fx", type="market", position_effect="close", qty="3000", filled_qty="0")
        f.orders["3"] = row
        f.execute(row, D(3000))
        self.r.step()
        self.assertEqual(self.r.state.memory.mode, "hold")
        self.assertIn("untagged", self.r.line())
        self.assertFalse(f.qty)
        self.assertEqual(Tape.read(f.rows("orders"), SYMBOL, COMMIT).fills, 3)

    def test_cancel_409(self):
        self.seed()
        self.assertEqual(self.api.cancel("1")["status"], "filled")
        self.assertTrue(any("GET /v1/orders/1" in line for line in self.f.trace))

    def test_cancel_requested(self):
        self.seed()
        self.r.step()
        self.f.late = 2
        self.f.override = D(96000)
        self.r.step()
        stop = self.f.active()[0]
        self.assertTrue(stop["cancel_requested"])
        self.assertEqual(self.f.qty, 20000)
        for _ in range(3):
            self.f.advance()
            self.r.step()
        self.assertEqual(len([e for e in self.f.events if e[1] == "cancel"]), 1)
        self.assertFalse(self.f.qty)

    def test_safe_error_label(self):
        self.f.faults["GET"] = (200, "", b'{"at_cost":"do-not-print","starting_cash":"100000"}')
        with self.assertRaises(Fault) as err:
            self.r.step()
        line = self.r.line(err.exception)
        self.assertIn("error=account.at_cost", line)
        self.assertNotIn("do-not-print", line)

    def test_wait_for_fill_delay(self):
        self.f.delay_market = True
        self.r.step()
        self.assertEqual(len(self.f.events), 1)
        self.assertEqual(self.f.orders["1"]["status"], "accepted")
        self.f.advance(5)
        self.f.execute(self.f.orders["1"], D(20000))
        self.f.advance(15)
        self.r.step()
        self.assertEqual(D(self.f.active()[0]["qty"]), 20000)

    def test_lapsed_stop(self):
        self.seed()
        post = self.f.post

        def expire_stop(body):
            reply = post(body)
            reply["order"]["status"] = "cancelled"
            return reply

        with patch.object(self.f, "post", expire_stop):
            self.r.step()
            self.assertIn("error=stop.cancelled", self.r.line())
        self.f.advance(80)
        self.r.step()
        self.assertEqual(len(self.f.active()), 1)
        self.assertEqual(self.f.qty, 20000)

    def test_numeric_order_id(self):
        self.seed()
        self.f.orders["1"]["id"] = 1
        self.assertEqual(self.api.lookup("1")["status"], "filled")

    def test_sparse_final_and_absent_optional_fields(self):
        self.seed()
        self.f.orders["1"].pop("position_effect")
        self.f.orders["1"].pop("asset_class")
        route = self.f.route

        def sparse(method, path, body):
            doc = route(method, path, body)
            if path == "/v1/account":
                doc.pop("cash")
                doc.pop("marked_at", None)
            return doc

        with patch.object(self.f, "route", sparse):
            self.r.step()
            self.assertTrue(self.f.active())
            self.f.override = D(96000)
            self.r.step()
            self.assertFalse(self.f.qty)

    def test_missing_average_only_blocks_entry(self):
        self.seed()
        route = self.f.route

        def missing(method, path, body):
            doc = route(method, path, body)
            if path == "/v1/positions" and doc["items"]:
                doc["items"][0].pop("avg_cost")
            return doc

        with patch.object(self.f, "route", missing):
            self.r.step()
            self.assertIn("stop.avg_cost", self.r.line())
            self.f.advance(80)
            self.r.step()
            self.assertEqual(len(self.f.orders), 1)
            self.f.override = D(96000)
            self.r.step()
            self.assertFalse(self.f.qty)

    def test_bad_time_does_not_poison_memory(self):
        self.seed()
        self.f.orders["1"]["accepted_at"] = (self.f.now + timedelta(days=30)).isoformat()
        self.r.step()
        self.f.orders["1"]["accepted_at"] = self.f.now.isoformat()
        self.f.advance(80)
        self.r.step()
        self.assertEqual(self.f.qty, 40000)

    def test_cancel_requested_across_state_loss(self):
        self.seed()
        self.r.step()
        f = self.f
        f.late = 2
        f.cancel("2")
        f.advance(80)
        runner = Runner(f.api(), RAM(), COMMIT, clock=f.clock)
        runner.step()
        self.assertEqual(f.qty, 20000)
        self.assertEqual(len([e for e in f.events if e[1] == "cancel"]), 1)

    def test_future_fill_blocks_only_opening(self):
        self.seed()
        self.f.orders["1"]["filled_at"] = (self.f.now + timedelta(hours=1)).isoformat()
        self.f.advance(80)
        self.r.step()
        self.assertTrue(self.f.active())
        self.r.step()
        self.assertEqual(self.f.qty, 20000)
        self.assertIn("orders.future", self.r.line())
        self.f.override = D(96000)
        self.r.step()
        self.assertFalse(self.f.qty)

    def test_future_mark_blocks_equity_trigger(self):
        self.seed()
        self.f.age = -61
        self.f.override = D(95000)
        self.r.step()
        self.assertIn("account.future", self.r.line())
        self.assertEqual(self.f.qty, 20000)
        self.f.age = -5
        self.r.step()
        self.assertFalse(self.f.qty)

    def test_new_fill_temporarily_missing_from_page(self):
        post = self.f.post

        def omit(body):
            answer = post(body)
            if body["side"] == "buy":
                self.f.hidden = 1
            return answer

        with patch.object(self.f, "post", omit):
            self.r.step()
        self.assertTrue(any("GET /v1/orders/1" in x for x in self.f.trace))
        self.assertEqual(len(self.f.fills), 1)
        self.assertEqual(len(self.f.active()), 1)

    def test_unlisted_rejection_is_recoverable(self):
        self.f.faults["POST"] = (200, "", b'{"order":{"client_order_id":"mf1.deadbeef.1","status":"rejected"},"receipt":{}}')
        self.r.step()
        self.assertIn("error=buy.rejected", self.r.line())
        self.f.advance(80)
        self.r.step()
        self.assertEqual(self.f.qty, 20000)
        self.assertEqual(self.f.orders["1"]["client_order_id"], "mf1.deadbeef.2")

    def test_stop_refusal_named_and_retried(self):
        self.seed()
        self.f.faults["POST"] = (422, "", b'{"code":"order_refused","details":{"reason":"private-text"}}')
        with self.assertRaises(Fault) as err:
            self.r.step()
        line = self.r.line(err.exception)
        self.assertIn("stop.http422", line)
        self.assertNotIn("private-text", line)
        self.f.advance(80)
        self.r.step()
        self.assertEqual(self.f.qty, 20000)
        self.assertEqual(len(self.f.active()), 1)
