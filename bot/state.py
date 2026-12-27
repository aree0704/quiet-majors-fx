"""Persistent order intent and reconciliation with the agent's full order history."""

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from decimal import Decimal as D

from .strategy import Memory, Stop, SKEW
from .venue import Fault, LIVE, amount, order_id, require, stamp, status

TAG = re.compile(r"mf1\.([0-9a-f]{8})\.([0-9]+)")


@dataclass
class Tape:
    orders: dict = field(default_factory=dict)
    high: int = 0
    net: D = D(0)
    fills: int = 0
    stops: list = field(default_factory=list)
    markets: list = field(default_factory=list)
    stop_hit: bool = False
    sold: bool = False
    cancelling: str | None = None
    last_buy: datetime | None = None
    latest: datetime | None = None
    untagged: int = 0
    issue: str | None = None

    @classmethod
    def read(cls, rows, symbol, commit):
        tape = cls()
        for row in rows:
            client = row.get("client_order_id") or ""
            if client.startswith("mf1:") and row.get("symbol") == "BTC-USD":
                require(not amount(row.get("filled_qty", "0")), "orders.bind_fill")
                continue
            match = TAG.fullmatch(client)
            own = match and match[1] == commit
            if not own:
                # Venue liquidations need not carry any client tag or regular order terms.
                tape.untagged += 1
                filled = amount(row.get("filled_qty") or "0")
                tape.fills += int(filled > 0)
                if row.get("symbol", symbol) == symbol:
                    tape.net += filled if row.get("side") == "buy" else -filled
                continue
            require(client not in tape.orders, "orders.duplicate")
            require(row.get("symbol", symbol) == symbol and row.get("asset_class", "fx") == "fx",
                    "orders.instrument")
            tape.orders[client] = row
            tape.high = max(tape.high, int(match[2]))
            state = status(row)
            active = state in LIVE
            if active and row.get("cancel_requested") is True:
                tape.cancelling = order_id(row)
            buy = row.get("side") == "buy"
            require(buy or row.get("side") == "sell", "orders.side")
            for field in ("accepted_at", "filled_at", "last_fill_at"):
                if not row.get(field):
                    continue
                try:
                    when = stamp(row[field])
                except (ValueError, TypeError, Fault, OverflowError):
                    tape.issue = "orders." + field
                else:
                    if tape.latest is None or when > tape.latest:
                        tape.latest = when
                    if field == "accepted_at" and buy and (tape.last_buy is None or when > tape.last_buy):
                        tape.last_buy = when

            value = row.get("filled_qty")
            if value is None and state in ("filled", "partially_filled"):
                tape.issue = "orders.filled_qty"
            filled = amount(value or "0")
            require(filled >= 0, "orders.negative_fill")
            tape.net += filled if buy else -filled
            tape.fills += int(filled > 0)
            if buy and row.get("qty") and filled > amount(row["qty"]):
                tape.issue = "orders.overfill"
            if row.get("type") == "stop":
                require(not buy, "orders.stop_side")
                tape.stop_hit |= bool(filled) or state == "filled"
                if active:
                    price = amount(row.get("stop_price") or "0")
                    size = amount(row.get("qty") or "0")
                    tape.stops.append(Stop(order_id(row), size - filled, price))
            else:
                if active:
                    require(row.get("type") == "market", "orders.active_type")
                    tape.markets.append(order_id(row))
                if not buy and (filled or state == "filled"):
                    tape.sold = True
        return tape


@dataclass
class State:
    commit: str
    symbol: str
    counter: int = 0
    memory: Memory = Memory()
    pending: dict | None = None
    acknowledged: bool = False
    cancelling: str | None = None
    live: dict = field(default_factory=dict)

    def reconcile(self, tape, now):
        for tag, identity in self.live.items():
            require(tag in tape.orders, "orders.missing_live")
            if status(tape.orders[tag]) in LIVE:
                require(order_id(tape.orders[tag]) == identity, "orders.changed_id")
        self.live = {tag: order_id(row) for tag, row in tape.orders.items() if status(row) in LIVE}
        if not self.cancelling:
            self.cancelling = tape.cancelling
        if tape.untagged:
            self.memory = replace(self.memory, mode="hold")
        if tape.latest and tape.latest > now + SKEW:
            tape.issue = "orders.future"
        if tape.high > self.counter:
            # A surviving order beyond the local journal, e.g. a restored older disk.
            if tape.sold and self.memory.mode == "build":
                self.memory = replace(self.memory, mode="hold")
            self.counter = tape.high
            if not tape.last_buy or tape.last_buy > now + SKEW:
                self.memory = replace(self.memory, last_buy=now)
        if (tape.last_buy and tape.last_buy <= now + SKEW
                and (not self.memory.last_buy or self.memory.last_buy < tape.last_buy)):
            self.memory = replace(self.memory, last_buy=tape.last_buy)
        if self.pending:
            row = tape.orders.get(self.pending["client_order_id"])
            if row:
                for name in ("side", "type", "symbol"):
                    if row.get(name, self.pending[name]) != self.pending[name]:
                        tape.issue = "orders.terms"
                self.pending = None
                self.acknowledged = False
            elif self.acknowledged:
                tape.issue = "orders.missing_ack"


def encode(state):
    body = json.dumps(asdict(state), sort_keys=True, default=str).encode()
    return hashlib.sha256(body).hexdigest().encode() + b"\n" + body


def decode(raw):
    digest, body = raw.split(b"\n", 1)
    if digest != hashlib.sha256(body).hexdigest().encode():
        raise ValueError
    data = json.loads(body)
    mem = data.pop("memory")
    for name in ("close", "resume", "last_buy"):
        mem[name] = stamp(mem[name])
    mem.pop("stop_cash", None)
    mem.pop("stop_price", None)
    for name in ("anchor", "buy_cap"):
        if mem[name] is not None:
            mem[name] = amount(mem[name])
    require(mem["mode"] in ("build", "hold", "week", "profit", "daily"))
    return State(memory=Memory(**mem), **data)


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, path)
        finally:
            if os.path.exists(stream.name):
                os.unlink(stream.name)
    parent = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


class Journal:
    def __init__(self, path):
        self.path = path
        self.mirror = path.with_name(path.name + ".mirror")
        self.saved = None

    def load(self, commit, symbol):
        for path in (self.path, self.mirror):
            try:
                state = decode(path.read_bytes())
            except (FileNotFoundError, ValueError, TypeError, KeyError, Fault, OverflowError):
                self.saved = None
                continue
            require(state.commit == commit and state.symbol == symbol)
            return state
        return State(commit, symbol)

    def save(self, state):
        raw = encode(state)
        if raw != self.saved:
            atomic_write(self.path, raw)
            atomic_write(self.mirror, raw)
            self.saved = raw
