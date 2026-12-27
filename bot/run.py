"""One owner per state path. Invoke with python -m bot.run."""

import argparse
import fcntl
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

from .state import Journal, Tape
from .strategy import (Action, END, SLICE, TARGET, WAIT, can_add,
                       decide, observe, orders_allowed)
from .venue import FINAL, LIVE, Fault, Venue, load_profile, order_id, require, status


def utc():
    return datetime.now(UTC)


def payload(action, symbol, client):
    require(action.kind in ("buy", "close", "protect") and action.qty > 0)
    buying = action.kind == "buy"
    body = dict(client_order_id=client, symbol=symbol, asset_class="fx",
                side="buy" if buying else "sell", type="market",
                qty=format(action.qty, "f"), time_in_force="gtc",
                position_effect="open" if buying else "close")
    if action.kind == "protect":
        body.update(type="stop", stop_price=format(action.price, "f"))
    return body


class Runner:
    def __init__(self, venue, journal, commit, symbol="USD-CHF.KRAKEN", clock=utc, dry=False):
        require(re.fullmatch("[0-9a-f]{8}", commit))
        require(symbol in ("USD-CHF.KRAKEN", "USD-CHF.MASSIVE_FX"))
        self.venue, self.journal = venue, journal
        self.commit, self.symbol = commit, symbol
        self.clock, self.dry = clock, dry
        self.account = self.state = None
        self.actions = []
        self.stage = "start"
        self.flags = set()
        self.minimum = D(5)
        self.exposed = False
        self.awaiting = None

    def save(self):
        if not self.dry:
            stage = self.stage
            self.stage = "journal"
            self.journal.save(self.state)
            self.stage = stage

    def read(self, retry=True):
        self.stage = "account"
        self.account = a = self.venue.snapshot(self.symbol)
        s = self.state
        self.stage = "orders"
        rows = self.venue.rows("orders")
        listed = {row.get("client_order_id") for row in rows}
        # A missing, unfilled stop would be invisible to a net quantity check.
        for tag, identity in s.live.items():
            if tag not in listed:
                rows.append(self.venue.lookup(identity))
        tape = Tape.read(rows, self.symbol, self.commit)
        now = self.clock()
        s.reconcile(tape, now)
        self.exposed = bool(a.qty and not any(stop.qty == a.qty for stop in tape.stops))
        s.memory = observe(now, a, s.memory, tape.stop_hit)
        if tape.untagged:
            self.flags.add(f"untagged={tape.untagged}")
        if a.future(now):
            self.flags.add("error=account.future")
        if tape.issue:
            self.flags.add("error=" + tape.issue)
        self.save()
        if abs(a.qty - tape.net) >= self.minimum:
            self.flags.add("error=orders.mismatch")
            if retry:
                return self.read(False)
        return tape

    def choose(self, tape, allow_buy):
        a, m = self.account, self.state.memory
        now = self.clock()
        if not orders_allowed(now):
            return WAIT, None, None
        if tape.markets:
            if self.awaiting in tape.markets:
                self.actions.append("await-fill")
                return WAIT, None, None
            return Action("cancel", cancel=tape.markets[0]), None, None
        action = decide(now, a, m, tape.stops, tape.fills)
        if a.qty and m.mode == "build" and (not a.avg_cost or a.avg_cost <= 0):
            self.flags.add("error=stop.avg_cost")
        if action != WAIT or self.flags or not allow_buy or not can_add(now, a, m, tape.fills):
            return action, None, None
        self.stage = "instruments"
        spec = self.venue.instrument(self.symbol)
        if not spec or TARGET - a.qty < spec.minimum:
            return WAIT, None, None
        self.minimum = spec.minimum
        if abs(a.qty - tape.net) >= spec.minimum:
            self.flags.add("error=orders.mismatch")
            return WAIT, None, None
        self.stage = "depth"
        book = self.venue.book()
        return decide(self.clock(), a, m, tape.stops, tape.fills, spec, book), spec, book

    def cancel(self, identity):
        self.stage = "cancel"
        self.state.cancelling = identity
        self.save()
        if not orders_allowed(self.clock()):
            return False
        response = self.venue.cancel(identity)
        self.actions.append("cancel")
        return status(response) in FINAL

    def confirm(self):
        identity = self.state.cancelling
        if identity is None:
            return True
        self.stage = "lookup"
        response = self.venue.lookup(identity)
        if status(response) not in FINAL:
            if not response.get("cancel_requested") and orders_allowed(self.clock()):
                self.cancel(identity)
            return False
        self.state.cancelling = None
        self.save()
        return True

    def send(self, action, tape, spec, book):
        self.stage = "stop" if action.kind == "protect" else action.kind
        s = self.state
        if s.pending:
            candidate = payload(action, self.symbol, s.pending["client_order_id"])
            if candidate != s.pending:
                # Never reuse an uncertain id with different terms.
                s.pending = None
        if not s.pending:
            s.acknowledged = False
            s.counter += 1
            client = f"mf1.{self.commit}.{s.counter}"
            s.pending = payload(action, self.symbol, client)
        before = s.memory
        if action.kind == "buy":
            s.memory = replace(before, last_buy=self.clock())
        self.save()
        # A read or disk sync can span a gate. Recheck at the dispatch boundary.
        now = self.clock()
        if decide(now, self.account, before, tape.stops, tape.fills, spec, book) != action:
            return False
        try:
            response = self.venue.post(s.pending)
        except Fault as error:
            if error.refused or error.status == 409:
                s.pending = None
                if error.capped and action.kind == "buy":
                    s.memory = replace(s.memory, buy_cap=action.qty / 2)
                self.save()
            raise
        order = response["order"]
        self.actions.append(action.kind)
        s.acknowledged = True
        result = status(order)
        if result in LIVE or (result == "filled" and (order.get("id") or order.get("order_id"))):
            # Check the acknowledgement by ID if it has not reached the next order page yet.
            s.live[s.pending["client_order_id"]] = order_id(order)
        if action.kind == "buy":
            capped = status(order) == "rejected" and order.get("reason") == "volume_cap"
            s.memory = replace(s.memory, buy_cap=action.qty / 2 if capped else SLICE,
                               last_buy=self.clock())
        if result in ("rejected", "expired") or (result == "cancelled" and action.kind == "protect"):
            self.flags.add("error=" + self.stage + "." + result)
            s.pending, s.acknowledged = None, False
            self.save()
            return False
        if result == "cancelled":
            s.pending, s.acknowledged = None, False
        self.save()
        if action.kind == "protect":
            self.exposed = result != "accepted"
            if result in ("filled", "partially_filled"):
                s.memory = replace(s.memory, mode="week")
                self.save()
        elif result == "accepted":
            # Refresh once now. Allow a fill delay before attempting to cancel the remainder.
            self.awaiting = order_id(order)
        elif action.kind == "buy":
            self.exposed = True
        return True

    def step(self):
        self.actions = []
        self.flags.clear()
        self.awaiting = None
        self.exposed = False
        self.stage = "journal"
        self.account = None
        self.state = self.journal.load(self.commit, self.symbol)
        # Re-read after a fill or confirmed cancellation. Bound work per tick
        # even if a market close only removes a small fraction each time.
        for turn in range(6):
            tape = self.read()
            identity = self.state.cancelling
            if identity:
                if self.dry or not self.confirm():
                    return
                if any(stop.identity == identity for stop in tape.stops) or identity in tape.markets:
                    continue  # Lookup finished after the list. Refresh both inventory and history.
            action, spec, book = self.choose(tape, turn == 0)
            if action.kind == "buy":
                # A stop may have executed during instrument discovery or the public quote.
                tape = self.read()
                if tape.markets:
                    return
                action = decide(self.clock(), self.account, self.state.memory, tape.stops,
                                tape.fills, spec, book)
                if action.kind == "buy" and self.flags:
                    return
            if self.dry:
                self.actions.append("dry-" + action.kind)
                return
            if action == WAIT:
                return
            if action.kind == "cancel":
                if not self.cancel(action.cancel):
                    return
            elif not self.send(action, tape, spec, book) or action.kind == "protect":
                return

    def line(self, error=None):
        a = self.account
        mode = self.state.memory.mode if self.state else "unknown"
        events = self.actions.copy()
        flags = self.flags.copy()
        if self.exposed and not self.dry:
            flags.add("stop=unprotected")
        if error is not None:
            if isinstance(error, Fault):
                label = error.label or (f"{self.stage}.http{error.status}" if error.status else self.stage + ".invalid")
                if self.stage == "stop" and label.startswith("submit."):
                    label = "stop." + label.split(".", 1)[1]
            elif isinstance(error, OSError):
                label = self.stage + ".io"
            elif isinstance(error, (KeyError, ValueError, TypeError, IndexError)):
                label = self.stage + ".schema"
            else:
                label = self.stage + ".unexpected"
            flags.add("error=" + label)
        detail = " ".join(sorted(flags))
        return (f"{self.clock().isoformat()} equity={a.equity if a else '-'} "
                f"qty={a.qty if a else '-'} state={mode} action={','.join(events) or 'wait'} {detail}").rstrip()


def log_line(path, line):
    try:
        with path.open("a", encoding="utf-8") as log:
            print(line, file=log)
    except OSError:
        try:
            print(line, file=sys.stderr)
        except OSError:
            pass


def loop(runner, log, once, sleep=time.sleep):
    failures = 0
    while True:
        started = time.monotonic()
        error = None
        try:
            runner.step()
            failures = 0
        except Exception as exc:
            error = exc
            failures = min(3, failures + 1)
        log_line(log, runner.line(error))
        if once or runner.clock() >= END:
            return int(error is not None)
        wait = max(0, 20 - (time.monotonic() - started))
        if error is not None:
            wait = max(20 * failures, error.retry if isinstance(error, Fault) else 0)
        sleep(min(wait, 60))


@contextmanager
def ownership(path):
    with path.open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        os.umask(0o077)
        state = Path(os.environ["BOT_STATE_FILE"]).resolve()
        log = Path(os.environ["BOT_LOG_FILE"]).resolve()
        repo = Path(__file__).resolve().parents[1]
        lock = state.with_name(state.name + ".lock")
        journal = Journal(state)
        paths = (state, lock, journal.mirror, log, Path(os.environ["PREDICTED_KEY_FILE"]).resolve())
        require(len(set(paths)) == len(paths) and all(not p.is_relative_to(repo) for p in paths))
        with ownership(lock):
            bearer, _, _ = load_profile()
            bot = Runner(Venue(bearer), journal, os.environ["RACE_COMMIT8"],
                         os.getenv("BOT_SYMBOL", "USD-CHF.KRAKEN"), dry=args.dry_run)
            return loop(bot, log, args.once)
    except Exception:
        raise SystemExit("Cannot start bot. Check configuration, storage and lock.") from None


if __name__ == "__main__":
    sys.exit(main())
