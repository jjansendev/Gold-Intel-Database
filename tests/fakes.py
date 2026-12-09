"""A stand-in for the Blizzard API (urlopen). No test here touches the network."""
from __future__ import annotations

import io
import json
import sys
import urllib.error
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetch  # noqa: E402

H = 3_600_000
DAY = 86_400_000
T0 = 1_764_000_000_000          # 2025-11-24T16:00Z
SECRET = "s3cr3t-value-never-print"
CLIENT_ID = "client-id-0001"
TOKEN = "tok-abcdef-123456"


def auctions(house: int, scope: str, n: int = 3, base: int = 1000) -> dict:
    off = 500 if scope == "commodities" else 0
    return {"_links": {"self": {"href": "x"}},
            "auctions": [{"id": house * 100_000 + off + i, "item": {"id": 2770 + off + i}, "quantity": 5 + i,
                          "unit_price": base + off + 10 * i, "time_left": "LONG"} for i in range(n)]}


class Resp(io.BytesIO):
    def __init__(self, body: bytes, headers: dict | None = None):
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def http_error(code: int, headers: dict | None = None):
    return urllib.error.HTTPError("https://x.invalid/hidden?access_token=" + TOKEN, code, "err", headers or {}, None)


class Blizzard:
    """houses: {id: name}; lm: {house: ms} Last-Modified per house (None = header left out).
    plan: {key: behaviour or [behaviours...]} where key is 'token', 'index', 'item', or
    (house, scope); a list is used up one call at a time, a single behaviour is permanent.
    A behaviour is an Exception to raise, bytes to answer with, or a callable(req) -> Resp."""

    def __init__(self, houses: dict, lm: dict, items: dict | None = None, plan: dict | None = None):
        self.houses, self.lm, self.items, self.plan = dict(houses), dict(lm), items or {}, plan or {}
        self.calls: list[str] = []
        self.payload: dict = {}

    def _planned(self, key):
        b = self.plan.get(key)
        if isinstance(b, list):
            return b.pop(0) if b else None
        return b

    def __call__(self, req, timeout):
        url = req.full_url
        if "oauth.battle.net" in url:
            key = "token"
        else:
            path = url.split("api.blizzard.com", 1)[1].split("?")[0]
            if path.endswith("/auctions/"):
                key = "index"
            elif path.startswith("/data/wow/item/"):
                key = "item"
            else:
                parts = path.split("/")
                key = (int(parts[6]), "commodities" if path.endswith("/commodities") else "items")
        self.calls.append(key if isinstance(key, str) else f"{key[0]}/{key[1]}")
        b = self._planned(key)
        if isinstance(b, BaseException):
            raise b
        if isinstance(b, bytes):
            return Resp(b, self._lm_header(key))
        if callable(b):
            return b(req)
        if key == "token":
            return Resp(json.dumps({"access_token": TOKEN, "expires_in": 3600}).encode())
        if key == "index":
            return Resp(json.dumps({"auctions": [{"id": h, "name": n} for h, n in self.houses.items()]}).encode())
        if key == "item":
            iid = int(url.split("/data/wow/item/")[1].split("?")[0])
            if iid in self.items and "static-forever" in url:
                return Resp(json.dumps(self.items[iid]).encode())
            raise http_error(404)
        doc = self.payload.get(key) or auctions(key[0], key[1])
        return Resp(json.dumps(doc).encode(), self._lm_header(key))

    def _lm_header(self, key):
        if not isinstance(key, tuple):
            return {}
        lm = self.lm.get(key, self.lm.get(key[0]))
        if lm is None:
            return {}
        return {"Last-Modified": format_datetime(datetime.fromtimestamp(lm / 1000, tz=timezone.utc), usegmt=True)}


class Clock:
    """Deterministic time for the retry loop: sleeping moves the clock, nothing really waits."""

    def __init__(self, start: float = 1_000_000.0):
        self.t, self.sleeps = start, []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def api(bz: Blizzard, clock: Clock | None = None, **kw) -> fetch.Api:
    clock = clock or Clock()
    return fetch.Api("us", CLIENT_ID, SECRET, opener=bz, sleep=clock.sleep, clock=clock, **kw)


def run(out, bz: Blizzard, now: int, keep_hours: float = 24, history_days: int = 30, item_limit: int = 400,
        clock: Clock | None = None, **kw) -> dict:
    return fetch.run(api(bz, clock, **kw), Path(out), 1, keep_hours, item_limit, now=lambda: now,
                     history_days=history_days)


def manifest(out) -> dict:
    return json.loads((Path(out) / "manifest.json").read_text())


def scope(m: dict, house: int, sc: str) -> dict:
    return next(e for e in m["health"]["scopes"] if e["house_id"] == house and e["scope"] == sc)
