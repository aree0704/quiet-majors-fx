import contextlib
import io
import json
import secrets
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from bot import state
from bot.bind import bind, nonce
from bot.run import Runner, loop, ownership
from bot.state import Journal
from bot.strategy import CUTOFF, TARGET
from bot.venue import Fault, Venue
from tests.fake import COMMIT, Fake, PowerLoss, SYMBOL


class Workspace(unittest.TestCase):
    def setUp(self):
        Path(".work").mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=".work")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / "state"
        self.log = self.folder / "log"
        self.fake = Fake()
        self.restart()

    def restart(self):
        self.runner = Runner(self.fake.api(), Journal(self.path), COMMIT, clock=self.fake.clock)
        return self.runner

    def build(self, n):
        for _ in range(n):
            self.runner.step()
            self.fake.advance(80)


class BoundaryTests(Workspace):
    def test_copy(self):
        source = self.folder / "PREDICTED.json"
        out = self.folder / "dest"
        env = {"MAKEFUN_BOT_DIR": str(self.folder), "MAKEFUN_OUTPUT_DIR": str(out)}
        good = b'  { "receipt":{}, "handle":"fx","order":{} } \n'
        for data in [None, b"[]", b"{", b'{"handle":"x","order":{}}', good + b" " * 16384,
                     good.replace(b"{}", b"NaN"), b"\xff", good, good.ljust(16384)]:
            if data:
                source.write_bytes(data)
            result = subprocess.run([sys.executable, "-B", "-P", "-s", "main.py"],
                                    env=env, capture_output=True, timeout=10)
            dest = out / source.name
            if data and data.startswith(good) and len(data) <= 16384:
                self.assertEqual(result.returncode, 0)
                self.assertEqual(dest.read_bytes(), data)
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(dest.exists())

    def test_binding(self):
        path = self.folder / "PREDICTED.json"
        bind(self.fake.api(), "account", "agent", "quiet", path)
        self.assertEqual(len(path.read_bytes().splitlines()), 1)
        data = json.loads(path.read_bytes())
        self.assertEqual(data["handle"], "quiet")
        self.assertRegex(data["order"]["client_order_id"], r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(data["order"]["client_order_id"], nonce("account", "agent"))
        self.assertFalse(self.fake.fills)
        with self.assertRaises(FileExistsError):
            bind(self.fake.api(), "different", "agent", "quiet", path)
        self.assertEqual(len(self.fake.orders), 1)
        self.runner.step()
        self.assertEqual(self.fake.qty, 20000)

    def test_bad_binding(self):
        path = self.folder / "PREDICTED.json"
        reply = {"order": {"client_order_id": "other"}, "receipt": {"signature": "mock"}}
        with patch.object(self.fake, "post", return_value=reply), self.assertRaises(Fault):
            bind(self.fake, "account", "agent", "quiet", path)
        self.assertFalse(path.exists())

    def test_no_disclosure(self):
        marker = secrets.token_hex(24)

        def hostile(*args):
            raise OSError(marker)

        capture = io.StringIO()
        for transport in (hostile, lambda *_: (200, "", json.dumps({"note": marker}).encode()),
                          lambda *_: (500, "", marker.encode()), lambda *_: (200, "", marker.encode())):
            api = Venue(marker, transport)
            with self.assertRaises(Fault) as err:
                api.request("POST", "/v1/orders")
            self.assertNotIn(marker, str(err.exception))
            self.assertIsNone(err.exception.__context__)
            self.runner.venue = api
            with contextlib.redirect_stderr(capture), contextlib.redirect_stdout(capture):
                self.assertEqual(loop(self.runner, self.log, True), 1)
        self.runner.venue = Venue(marker, self.fake.wire)
        self.assertEqual(loop(self.runner, self.log, True), 0)
        self.assertNotIn(marker, capture.getvalue())
        for item in self.folder.iterdir():
            self.assertNotIn(marker.encode(), item.read_bytes())

    def test_retry_loop(self):
        faults = [(429, "33", b"busy"), (500, "", b"down"), (200, "", b"garbage"), (503, "999", b"down")]
        waits = []
        self.fake.faults["GET"] = faults.pop(0)

        def advance(seconds):
            waits.append(seconds)
            if faults:
                self.fake.faults["GET"] = faults.pop(0)
            elif len(waits) == 5:
                raise PowerLoss
            self.fake.advance(seconds)

        with self.assertRaises(PowerLoss):
            loop(self.runner, self.log, False, sleep=advance)
        self.assertEqual(waits[:4], [33, 40, 60, 60])
        self.assertEqual(self.fake.qty, 20000)
        self.assertEqual(len(self.log.read_text().splitlines()), 5)

    def test_dry_run(self):
        self.runner.dry = True
        self.runner.step()
        self.assertFalse(self.fake.events)
        self.assertFalse(self.path.exists())
        self.restart()
        self.build(1)
        self.fake.override = D(95000)
        self.runner.dry = True
        before = self.path.read_bytes()
        self.runner.step()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(self.fake.events), 2)


class RecoveryTests(Workspace):
    def test_lost_answer(self):
        self.fake.faults["lost"] = TimeoutError()
        with self.assertRaises(Fault):
            self.runner.step()
        self.assertEqual(self.fake.qty, 20000)
        self.restart().step()
        self.assertEqual(len(self.fake.fills), 1)
        self.assertEqual(len(self.fake.active()), 1)

    def test_retry_same_request(self):
        self.fake.faults["POST"] = (503, "20", b"")
        with self.assertRaises(Fault):
            self.runner.step()
        pending = Journal(self.path).load(COMMIT, SYMBOL).pending
        self.fake.advance(65)
        self.restart().step()
        self.assertEqual(self.fake.events[0][2], pending)
        self.assertEqual(self.fake.qty, 20000)

    def test_volume_cap(self):
        self.fake.faults["post"] = Fault(422, refused=True, capped=True)
        with self.assertRaises(Fault):
            self.runner.step()
        self.fake.advance(65)
        self.restart().step()
        self.assertEqual(self.fake.qty, 10000)
        self.assertEqual(len(self.fake.requests), 3)

    def test_missing_and_corrupt(self):
        self.build(2)
        self.fake.page_size = 1
        for damage in [False, True]:
            self.path.unlink()
            self.runner.journal.mirror.unlink()
            if damage:
                self.path.write_bytes(b"broken")
            self.restart()
            self.build(1)
        self.assertEqual(self.fake.qty, 80000)
        self.fake.override = D(101010)
        self.runner.step()
        self.fake.override = None
        self.path.write_bytes(b"broken")
        self.restart().step()
        self.assertEqual(self.runner.state.memory.mode, "profit")
        self.path.unlink()
        self.runner.journal.mirror.unlink()
        self.restart().step()
        self.assertEqual(self.runner.state.memory.mode, "hold")

    def test_rubbish_order_and_missing_history(self):
        self.build(1)
        self.fake.orders["1"]["status"] = "unknown"
        with self.assertRaises(Fault):
            self.runner.step()
        self.fake.orders["1"]["status"] = "filled"
        self.fake.hidden = 1
        self.runner.step()
        self.assertEqual(self.fake.hidden, 0)
        self.assertIn("orders.mismatch", self.runner.line())
        self.assertEqual(self.fake.qty, 20000)

    def test_cutoff_while_reading(self):
        self.fake.now = CUTOFF - timedelta(seconds=1)
        original = self.fake.book

        def slow():
            self.fake.advance(2)
            return original()

        self.fake.book = slow
        self.runner.step()
        self.assertFalse(self.fake.orders)


class CrashTests(Workspace):
    def crash(self, operation, checkpoint):
        self.fake = f = Fake()
        self.path = self.folder / f"{operation}-{checkpoint}"
        self.restart()
        if operation != "first":
            self.build(1)
        if operation == "close":
            f.override, f.close_cap = D(101001), D(12000)
        f.trace.clear()
        f.die = checkpoint
        write = state.atomic_write

        def disk(path, data):
            f.checkpoint("before save")
            write(path, data)
            f.checkpoint("after save")

        with patch.object(state, "atomic_write", disk):
            try:
                self.runner.step()
            except PowerLoss:
                pass
        if not checkpoint:
            return len(f.trace)
        self.assertEqual(len(f.trace), checkpoint)
        f.die = None
        for _ in range(3):
            self.restart().step()
            if operation == "close" and not f.qty:
                break
            if operation != "close" and f.active() and D(f.active()[0]["qty"]) == f.qty:
                break
            f.advance(80)
        if operation == "close":
            self.assertEqual(f.qty, 0)
        else:
            self.assertEqual(len(f.active()), 1)
            self.assertEqual(D(f.active()[0]["qty"]), f.qty)
        self.assertLessEqual(f.qty, TARGET)
        self.assertEqual(len(f.requests), len(f.orders))
        self.assertEqual(len({o["client_order_id"] for o in f.orders.values()}), len(f.orders))

    def matrix(self, operation):
        count = self.crash(operation, None)
        for n in range(1, count + 1):
            with self.subTest(operation=operation, boundary=n):
                self.crash(operation, n)
        print(f"Verified {count} restart boundaries during {operation}", flush=True)

    def test_first(self):
        self.matrix("first")

    def test_replace(self):
        self.matrix("replace")

    def test_close(self):
        self.matrix("close")


class RaceTests(Workspace):

    def test_stop_gaps_during_spread_read(self):
        self.build(1)
        f = self.fake
        original = f.book

        def gap():
            f.gap(".65")
            f.bid = D(".9")
            return original()

        f.book = gap
        self.runner.step()
        self.assertEqual(self.runner.state.memory.mode, "week")
        self.assertTrue(all(D(body["qty"]) == f.spec.minimum for _, what, body in f.events[2:]
                            if what == "post" and body["side"] == "buy"))
        self.assertFalse(f.qty)

    def test_missing_stop_in_list(self):
        self.build(1)
        f = self.fake
        self.runner.step()
        f.override = D(96000)
        original = f.rows

        def incomplete(name):
            return [row for row in original(name) if row["type"] != "stop"]

        f.rows = incomplete
        self.restart().step()
        self.assertFalse(f.qty)
        self.assertFalse(f.active())
        self.assertEqual(f.events[-2][1], "cancel")

    def test_quote_goes_stale_before_dispatch(self):
        original = self.runner.venue.book

        def slow():
            book = original()
            self.fake.advance(31)
            return book

        self.runner.venue.book = slow
        self.runner.step()
        self.assertFalse(self.fake.orders)

    def test_wrong_trigger_repaired(self):
        self.build(1)
        f = self.fake
        expected = f.active()[0]["stop_price"]
        f.active()[0]["stop_price"] = "0.00001"
        self.restart().step()
        self.assertEqual(f.active()[0]["stop_price"], expected)
        self.assertEqual(f.qty, 20000)

    def test_lock_exclusion_and_release(self):
        lock = self.folder / "owner.lock"
        with ownership(lock):
            with self.assertRaises(BlockingIOError), ownership(lock):
                self.fail("second owner admitted")
        with ownership(lock):
            self.assertTrue(lock.is_file())

    def test_lost_cancel(self):
        self.build(1)
        self.fake.override = D(101010)
        self.fake.faults["after_cancel"] = TimeoutError()
        with self.assertRaises(Fault):
            self.runner.step()
        self.assertTrue(self.fake.active()[0]["cancel_requested"])
        self.assertTrue(self.fake.qty)
        self.fake.override = D(100000)
        self.restart().step()
        self.assertFalse(self.fake.qty)
        self.assertEqual(self.runner.state.memory.mode, "profit")

    def test_multiple_ticks_for_partial_close(self):
        self.build(2)
        self.fake.close_cap = D(3000)
        self.fake.override = D(95000)
        self.runner.step()
        self.assertEqual(self.fake.qty, 25000)
        for _ in range(2):
            self.fake.advance()
            self.restart().step()
        self.assertEqual(self.fake.qty, 0)

    def test_accepted_market_is_not_another_buy(self):
        self.fake.partial = D(5000)
        original = self.fake.post

        def resting(body):
            result = original(body)
            if body["side"] == "buy":
                result["order"]["status"] = "partially_filled"
            return result

        self.fake.post = resting
        self.runner.step()
        self.assertEqual(len(self.fake.fills), 1)
        self.assertEqual(self.fake.orders["1"]["status"], "cancelled")
        self.assertEqual(D(self.fake.active()[0]["qty"]), D(5000))
