"""Narrow HTTP boundary. Never include server text, credentials or headers in diagnostics."""

import http.client
import json
import os
from datetime import UTC, datetime
from decimal import Decimal as D
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from .strategy import Account, Book, INITIAL, Instrument

HOST = "api.predicted.gg"
KRAKEN = "api.kraken.com"
LIVE = {"accepted", "partially_filled"}
FINAL = {"filled", "cancelled", "expired", "rejected"}


class Fault(Exception):
    def __init__(self, status=0, retry=0, refused=False, capped=False, label=None):
        super().__init__("venue error")
        self.label = label
        self.status = status
        self.retry = retry
        self.refused = refused
        self.capped = capped


def require(ok, label=None):
    if not ok:
        raise Fault(label=label)


def field(row, name, parser, place):
    try:
        return parser(row[name])
    except (Fault, ValueError, TypeError, KeyError, ArithmeticError):
        raise Fault(label=place + "." + name) from None


def amount(value):
    require(isinstance(value, (str, int, D)) and not isinstance(value, bool))
    try:
        result = D(value)
        if result.is_finite() and abs(result) < D("1e18") and result.as_tuple().exponent >= -48:
            return result
    except ArithmeticError:
        pass
    raise Fault()


def stamp(value):
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    require(parsed.tzinfo is not None)
    return parsed.astimezone(UTC)


def text_field(value):
    require(isinstance(value, str) and value.strip() and value.isprintable())
    return value


def load_profile():
    try:
        data = json.loads(Path(os.environ["PREDICTED_KEY_FILE"]).read_bytes())
        return tuple(text_field(data[name]) for name in ("api_key", "agent_id", "handle"))
    except Exception:
        pass
    raise Fault()


def retry_delay(value):
    try:
        if value.isdigit():
            return min(60, int(value))
        delta = parsedate_to_datetime(value) - datetime.now(UTC)
        return min(60, max(0, int(delta.total_seconds()) + 1))
    except Exception:
        return 0


def exchange(host, method, path, body, headers):
    connection = http.client.HTTPSConnection(host, timeout=6)
    try:
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        return response.status, response.getheader("Retry-After", ""), response.read(4000001)
    finally:
        connection.close()


def reject_constant(_):
    raise Fault()


class Venue:
    def __init__(self, bearer, transport=exchange, clock=None):
        self.clock = clock or (lambda: datetime.now(UTC))
        self.place = "http"
        self._bearer = text_field(bearer)
        self.transport = transport

    def request(self, method, path, data=None, *, public=False):
        self.place = ("depth" if public else "cancel" if method == "DELETE" else
                      "submit" if method == "POST" else "lookup" if path.startswith("/v1/orders/") else
                      path.split("?", 1)[0].split("/")[-1])
        reason = "transport"
        try:
            headers = {"User-Agent": "forex-week-bot/1.0", "Accept": "application/json"}
            if not public:
                headers["Authorization"] = "Bearer " + self._bearer
            body = None
            if data is not None:
                body = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
                headers["Content-Type"] = "application/json"
            status, after, raw = self.transport(KRAKEN if public else HOST, method, path, body, headers)
            if status in (429, 503):
                raise Fault(status, retry_delay(after))
            if status >= 300 and status != 422:
                raise Fault(status)
            require(len(raw) <= 4000000)
            if not raw and method == "DELETE" and status == 204:
                return {}
            reason = "json"
            doc = json.loads(raw.decode(), parse_constant=reject_constant)
            require(isinstance(doc, dict))
            # Reject reflected credentials even if escaped in the original JSON.
            require(self._bearer not in json.dumps(doc, ensure_ascii=False))
            if status == 422:
                refused = doc.get("code") == "order_refused"
                refusal = (doc.get("details") or {}).get("reason")
                raise Fault(status, refused=refused, capped=refusal == "volume_cap")
            return doc
        except Fault as error:
            if not error.label:
                kind = "volume_cap" if error.capped else f"http{error.status}" if error.status else reason
                error.label = self.place + "." + kind
            raise
        except TimeoutError:
            reason = "timeout"
        except Exception:
            pass
        raise Fault(label=self.place + "." + reason)

    def rows(self, name, **params):
        if name in ("orders", "instruments"):
            params["limit"] = 500
        seen = set()
        result = []
        while True:
            query = "?" + urlencode(params) if params else ""
            doc = self.request("GET", "/v1/" + name + query)
            page = doc.get(name, doc.get("items", doc.get("data")))
            require(isinstance(page, list) and all(isinstance(row, dict) for row in page), name + ".page")
            result.extend(page)
            cursor = doc.get("next_cursor", doc.get("next"))
            if doc.get("has_more") is False or cursor in (None, ""):
                require(not doc.get("has_more"), name + ".missing_cursor")
                return result
            param = "before" if name == "orders" else "cursor"
            require(type(cursor) is (int if name == "orders" else str), name + ".cursor_type")
            require(cursor not in seen and len(seen) < 100, name + ".cursor_loop")
            seen.add(cursor)
            params[param] = cursor

    def instrument(self, symbol):
        rows = self.rows("instruments", asset_class="fx")
        for row in rows:
            if row.get("symbol") == symbol:
                require(row.get("asset_class", "fx") == "fx")
                if (row.get("tradable", True) is not True or row.get("close_only", False) is not False
                        or row.get("status", "active") != "active"):
                    return None
                steps = [amount(row[k]) for k in ("min_qty", "qty_increment", "price_increment")]
                require(min(steps) > 0)
                return Instrument(*steps)
        return None

    def snapshot(self, symbol):
        account = self.request("GET", "/v1/account")
        at_cost = account.get("at_cost", False)
        require(type(at_cost) is bool, "account.at_cost")
        require(field(account, "starting_cash", amount, "account") == INITIAL, "account.starting_cash")
        equity = field(account, "equity", amount, "account")
        as_of = field(account, "as_of", stamp, "account")
        require(as_of is not None, "account.as_of")
        qty, bid, marked, average = D(0), None, None, None
        for row in self.rows("positions"):
            size = field(row, "qty", amount, "positions")
            if not size:
                continue
            require(size > 0 and not qty and row.get("symbol") == symbol
                    and row.get("asset_class", "fx") == "fx", "positions.unexpected")
            qty = size
            if row.get("mark_price") is not None:
                bid = field(row, "mark_price", amount, "positions")
            marked = field(row, "marked_at", stamp, "positions") if "marked_at" in row else None
            if row.get("avg_cost") is not None:
                try:
                    average = amount(row["avg_cost"])
                except Fault:
                    pass  # No stop calculation or adding. Risk exits still work.
        account_mark = field(account, "marked_at", stamp, "account") if "marked_at" in account else marked
        return Account(equity, as_of, at_cost, account_mark, qty, bid, marked, average)

    def book(self):
        doc = self.request("GET", "/0/public/Depth?pair=USDCHF&count=1", public=True)
        received = self.clock()
        require(doc["error"] == [] and len(doc["result"]) == 1)
        pair, depth = next(iter(doc["result"].items()))
        require(pair in ("USDCHF", "ZUSDZCHF", "USD/CHF"))
        bid, ask = depth["bids"][0], depth["asks"][0]
        return Book(amount(bid[0]), amount(ask[0]), received)

    def post(self, body):
        answer = self.request("POST", "/v1/orders", body)
        order = answer["order"]
        require(order["client_order_id"] == body["client_order_id"] and isinstance(answer["receipt"], dict))
        return answer

    def cancel(self, identity):
        path = "/v1/orders/" + quote(identity, safe="")
        try:
            self.request("DELETE", path)
        except Fault as error:
            if error.status != 409:
                raise
        return self.lookup(identity)

    def lookup(self, identity):
        doc = self.request("GET", "/v1/orders/" + quote(identity, safe=""))
        result = doc.get("order", doc)
        require(order_id(result) == identity)
        return result


def order_id(row):
    value = row.get("id") or row.get("order_id")
    if type(value) is int and value > 0:
        return str(value)
    return text_field(value)


def status(row):
    state = row.get("status", row.get("state"))
    require(state in LIVE or state in FINAL, "orders.status")
    return state
