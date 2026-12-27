"""Offline judge entrypoint. Keep signed data byte for byte."""

import json
import os
from pathlib import Path


def invalid_number(value):
    raise ValueError("non-JSON number")


def read_binding(path):
    with path.open("rb") as stream:
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("binding too large")
    obj = json.loads(data.decode("utf-8"), parse_constant=invalid_number)
    if not isinstance(obj, dict) or not isinstance(obj.get("handle"), str) or not obj["handle"].strip():
        raise ValueError("missing handle")
    for name in ("order", "receipt"):
        if not isinstance(obj.get(name), dict):
            raise ValueError("missing object")
    return data


def main():
    source = Path(os.getenv("MAKEFUN_BOT_DIR", "/bot"))
    destination = Path(os.getenv("MAKEFUN_OUTPUT_DIR", "/output"))
    name = "PREDICTED.json"
    payload = read_binding(source / name)
    destination.mkdir(exist_ok=True, parents=True)
    (destination / name).write_bytes(payload)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RecursionError):
        raise SystemExit("Cannot copy binding") from None
