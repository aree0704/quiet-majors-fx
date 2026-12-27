"""One deterministic, resting contest binding. Run as python -m bot.bind."""

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path

from .venue import Venue, load_profile, require, text_field


def nonce(account, agent):
    fields = ("makefun predicted bind v1", "predicted-forex-week-01", text_field(account), text_field(agent))
    digest = hashlib.sha256("\n".join(fields).encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode("ascii")[:40].lower()


def bind(venue, account, agent, handle, path):
    if os.path.lexists(path):
        raise FileExistsError
    tag = nonce(account, agent)
    request = dict(client_order_id=tag, symbol="BTC-USD", asset_class="crypto",
                   type="limit", side="buy", qty="0.0001", limit_price="1", time_in_force="gtc")
    result = venue.post(request)
    order, receipt = result["order"], result["receipt"]
    require(order["client_order_id"] == tag and receipt.get("signature"))
    require(receipt.get("agent_id", agent) == agent)
    output = dict(handle=text_field(handle), order=order, receipt=receipt)
    data = (json.dumps(output, separators=(",", ":"), allow_nan=False) + "\n").encode()
    require(len(data) <= 16384)
    # A hard link publishes the complete file exclusively, even with concurrent binders.
    with tempfile.NamedTemporaryFile(dir=path.parent) as draft:
        draft.write(data)
        draft.flush()
        os.fsync(draft.fileno())
        os.link(draft.name, path)


def main():
    try:
        bearer, agent, handle = load_profile()
        require(bearer not in handle and bearer not in agent)
        bind(Venue(bearer), os.environ["MAKEFUN_ACCOUNT_ID"], agent, handle,
             Path(__file__).resolve().parents[1] / "PREDICTED.json")
    except FileExistsError:
        raise SystemExit("Binding file exists") from None
    except Exception:
        raise SystemExit("Binding failed") from None


if __name__ == "__main__":
    main()
