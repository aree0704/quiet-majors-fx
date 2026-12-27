"""An event-driven paper market with an optional JSON transport, entirely in process."""

import json
from copy import copy
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from urllib.parse import parse_qs, urlsplit

from bot.state import State
from bot.strategy import Account, Book, Instrument
from bot.venue import Fault, HOST, KRAKEN, LIVE, Venue

SYMBOL = "USD-CHF.KRAKEN"
COMMIT = "deadbeef"
MONDAY = datetime(2026, 12, 28, 12, tzinfo=UTC)


class PowerLoss(BaseException):
    pass


class RAM:
    """Same save/load boundary without disk latency in the large simulation."""
    def __init__(self):
        self.state = None

    def load(self, commit, symbol):
        return copy(self.state) if self.state else State(commit, symbol)

    def save(self, state):
        self.state = copy(state)


class Fake:
    def __init__(self):
        self.now = MONDAY
        self.cash = D(100000)
        self.bid = D("0.90000")
        self.cost = self.qty = D(0)
        self.override = None
        self.at_cost = self.unmarked = False
        self.age = self.quote_age = 0
        self.spread = D("0.00010")
        self.spec = Instrument(D(5), D("0.00000001"))
        self.skew = .1
        self.crumb = D(0)
        self.debit = False
        self.depth_age = 178
        self.instrument_pages = 1
        self.tradable = True
        self.pending_cancel = {}
        self.delay_market = False
        self.orders = {}
        self.requests = {}
        self.events = []
        self.fills = []
        self.faults = {}
        self.late = 0
        self.partial = self.close_cap = None
        self.hit_on_cancel = False
        self.page_size = 200
        self.trace = []
        self.die = None
        self.hidden = 0

    def clock(self):
        return self.now

    def server(self):
        return self.now + timedelta(seconds=self.skew)

    def advance(self, seconds=20):
        self.now += timedelta(seconds=seconds)

    def checkpoint(self, name):
        self.trace.append(name)
        if len(self.trace) == self.die:
            raise PowerLoss()

    def fail(self, name):
        fault = self.faults.pop(name, None)
        if fault:
            raise fault

    def snapshot(self, symbol):
        self.fail("read")
        equity = self.cash + self.qty - self.cost / self.bid
        mark = None if self.unmarked else self.server() - timedelta(seconds=self.age)
        return Account(self.override if self.override is not None else equity,
                       self.server(), self.at_cost, mark, self.qty,
                       None if self.unmarked or not self.qty else self.bid, mark if self.qty else None,
                       self.cost / self.qty if self.qty else None)

    def rows(self, name):
        assert name == "orders"
        self.fail(name)
        if self.hidden:
            self.hidden -= 1
            return []
        return list(self.orders.values())

    def instrument(self, symbol):
        assert symbol == SYMBOL
        return self.spec

    def book(self):
        self.fail("book")
        return Book(self.bid, self.bid + self.spread, self.now - timedelta(seconds=self.quote_age))

    def lookup(self, identity):
        row = self.orders[identity]
        if identity in self.pending_cancel and row["status"] in LIVE:
            if self.pending_cancel[identity]:
                self.pending_cancel[identity] -= 1
            else:
                row["status"] = "cancelled"
                del self.pending_cancel[identity]
        return row

    def cancel(self, identity):
        row = self.orders[identity]
        self.fail("cancel")
        self.events.append((self.now, "cancel", identity))
        if self.hit_on_cancel:
            self.hit_on_cancel = False
            self.execute(row, self.qty)
        if row["status"] not in LIVE:
            raise Fault(409)
        row["cancel_requested"] = True
        self.pending_cancel.setdefault(identity, self.late)
        self.late = 0
        self.fail("after_cancel")
        return row

    def active(self):
        return [r for r in self.orders.values() if r["type"] == "stop" and r["status"] in LIVE]

    def gap(self, price, cap=None):
        self.bid = D(price)
        for row in self.active():
            if self.bid <= D(row["stop_price"]):
                amount = D(row["qty"]) - D(row["filled_qty"])
                self.execute(row, min(amount, cap) if cap else amount)

    def execute(self, row, size):
        assert row["asset_class"] == "fx" and row["symbol"] == SYMBOL
        assert size > 0
        if row["side"] == "buy":
            assert row["position_effect"] == "open" and size <= 20000
            self.cost += size * (self.bid + self.spread)
            self.qty += size
        else:
            assert row["position_effect"] == "close" and 0 < size <= self.qty
            basis = self.cost * size / self.qty
            self.cost -= basis
            self.cash += size - basis / self.bid
            self.qty -= size
        self.cash -= size * D("0.00002")
        filled = D(row["filled_qty"]) + size
        row.update(filled_qty=str(filled), status="filled" if filled == D(row["qty"]) else "partially_filled")
        if not self.qty and row["status"] == "filled":
            row["filled_qty"] = str(filled + self.crumb)
        self.fills.append((self.now, row["side"], size, self.qty, row["asset_class"]))
        assert 0 <= self.qty <= 200000

    def post(self, body):
        tag = body["client_order_id"]
        assert self.requests.setdefault(tag, body.copy()) == body
        self.fail("post")
        for row in self.orders.values():
            if row["client_order_id"] == tag:
                return {"order": row, "receipt": {"signature": "simulated"}}
        identity = str(len(self.orders) + 1)
        row = dict(body, id=identity, status="accepted", filled_qty="0", accepted_at=self.server().isoformat())
        self.orders[identity] = row
        self.events.append((self.now, "post", body.copy()))
        size = D(row["qty"])
        if row["type"] == "market":
            if row["side"] == "sell":
                assert not self.active() and size == self.qty
                cap = self.close_cap
            else:
                cap = self.partial
                assert self.spec and size >= self.spec.minimum and size % self.spec.step == 0
            if not self.delay_market:
                self.execute(row, min(size, cap) if cap else size)
            if row["status"] == "partially_filled":
                row["status"] = "cancelled"
        elif row["type"] == "stop":
            assert len(self.active()) == 1 and size == self.qty and row["side"] == "sell"
            assert row["position_effect"] == "close"
        else:
            assert row["type"] == "limit" and row["symbol"] == "BTC-USD"
        self.fail("lost")
        return {"order": row, "receipt": {"signature": "simulated"}}

    def wire(self, host, method, path, raw, headers):
        assert headers["User-Agent"] == "forex-week-bot/1.0"
        self.checkpoint("before " + method + " " + path)
        if host == KRAKEN:
            assert "Authorization" not in headers
        else:
            assert host == HOST and headers["Authorization"].startswith("Bearer ")
        injected = self.faults.pop(method, None)
        if injected:
            return injected
        try:
            data = self.route(method, path, json.loads(raw) if raw else None)
        except Fault as exc:
            if exc.status == 409:
                return 409, "", b'{"code":"already_final"}'
            if exc.refused:
                return 422, "", b'{"code":"order_refused","details":{"reason":"volume_cap"}}'
            raise
        self.checkpoint("after " + method + " " + path)
        return (202 if method == "DELETE" else 200), "", json.dumps(data, default=str).encode()

    def route(self, method, path, body):
        url = urlsplit(path)
        kind = url.path.split("/")[-1]
        if method == "POST":
            assert path == "/v1/orders"
            return self.post(body)
        if method == "DELETE":
            return self.cancel(kind)
        if kind == "orders":
            params = parse_qs(url.query)
            assert "cursor" not in params
            rows = list(reversed(self.rows(kind)))
            before = int(params.get("before", [len(self.orders) + 1])[0])
            rows = [row for row in rows if int(row["id"]) < before]
            limit = min(self.page_size, int(params.get("limit", [100])[0]))
            page = dict(items=rows[:limit], has_more=len(rows) > limit)
            if page["has_more"]:
                page["next_cursor"] = int(page["items"][-1]["id"])
            return page
        if kind in ("positions", "account"):
            a = self.snapshot(SYMBOL)
            stamp = a.as_of.isoformat().replace("+00:00", "Z")
            if kind == "account":
                account = dict(equity=a.equity, starting_cash="100000", cash=self.cash - (self.qty if self.debit else 0), as_of=stamp,
                               buying_power="200000", currency="USD", seq=len(self.fills),
                               fees_total="0", funding_total="0", fx_swap_total="0", initial_requirement="0",
                               interest_total="0", long_market_value="0", maintenance_requirement="0",
                               realized_pnl="0", short_market_value="0", unrealized_pnl="0",
                               unsettled_accruals_total="0")
                if a.at_cost:
                    account["at_cost"] = True
                if a.qty and a.marked_at:
                    account["marked_at"] = a.marked_at.isoformat()
                return account
            pos = dict(symbol=SYMBOL, qty=a.qty, mark_price=a.bid, marked_at=a.bid_at,
                       avg_cost=self.cost / a.qty if a.qty else None)
            return {"items": [pos] if a.qty else [], "as_of": stamp}
        if kind == "instruments":
            params = parse_qs(url.query)
            assert params["asset_class"] == ["fx"]
            page = int(params.get("cursor", ["p1"])[0][1:])
            if page < self.instrument_pages:
                return {"items": [], "next_cursor": f"p{page + 1}", "has_more": True}
            return {"items": [dict(symbol=SYMBOL, min_qty=self.spec.minimum, qty_increment=self.spec.step,
                                   asset_class="fx", status="active", close_only=False, tradable=self.tradable,
                                   quote_currency="CHF", price_increment=self.spec.tick)] if self.spec else []}
        if kind == "Depth":
            book = self.book()
            ts = int(book.observed.timestamp()) - self.depth_age
            return {"result": {"USDCHF": {"bids": [[book.bid, 1, ts]], "asks": [[book.ask, 1, ts]]}},
                    "error": []}
        return {"order": self.lookup(kind)}

    def api(self):
        return Venue("simulated-auth-only", self.wire, self.clock)
