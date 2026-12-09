#!/usr/bin/env python3
"""Hourly snapshot of the WoW: Forever auction houses from the Blizzard Game Data API.

Runs in GitHub Actions (see .github/workflows/snapshot.yml) and writes into OUT_DIR:
  manifest.json                          what's here, for Gold Intel to download
  snapshots/<house>/<scope>-<ms>.json.gz the Blizzard payloads, byte-for-byte, gzipped
  items.json.gz                          item names/quality/vendor price (refreshed every <25 days)
  history/<house>/<day>.json.gz          one row per item per finished UTC day (prices + demand), kept
                                         --history-days (default 30), so Gold Intel can fill days its
                                         computer was off and new installs start with a month of history
  history/partial/<house>/<day>.json.gz  the day in progress (per-snapshot stats), folded into the above

Only stdlib. Credentials come from BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET and are never
printed. Snapshots older than --keep-hours are dropped (Blizzard's API terms: refresh or delete
data within 30 days), and the publishing step force-pushes a single commit so the repo stays small.

Manifest format 1. Readers must ignore keys they don't know: keys are only ever ADDED within a format
(FORMAT_MINOR counts those additions; see README "Manifest versions"). Format 1.1 added `format_minor`,
`health` (per house and scope: last successful fetch, consecutive failures, last error class),
`pipeline` (which rules computed the history files), `history_partial` (days in progress) and
`items.missing`. None of them changes a key that format 1.0 readers use.

One house or scope failing never drops the others: it is listed under `health` and `errors`, keeps
its earlier snapshots, and is fetched again on the next run. The exit code is non-zero only when
nothing at all could be fetched.

Endpoint shape is undocumented by Blizzard (community-tested 2026-11-24):
  namespace dynamic-forever-{region}; /data/wow/ruleset/{id}/auctions/ (trailing slash required)
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from email.utils import parsedate_to_datetime
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lifecycle  # noqa: E402  (demand classifier, shared with Gold Intel)

FORMAT = 1
FORMAT_MINOR = 1                       # additive keys only; readers of format 1 ignore what they don't know
FETCHER_VERSION = 2                    # this script's own revision (manifest pipeline.fetcher)
TOKEN_URL = "https://oauth.battle.net/token"
UA = "ForeverGoldIntel-DataRepo/1.0"
ITEM_TTL_MS = 25 * 86_400_000
DAY_MS = 86_400_000
HISTORY_FORMAT = 1
FINALIZE_GRACE_MS = 3 * 3_600_000      # a day is folded once its last hour has surely been fetched
DAY_FIELDS = ["min_unit", "p10_unit", "median_unit", "mean_unit", "max_unit", "market_value",
              "units_listed", "listings", "snapshots", "outliers_removed", "thin"]
ATTRIBUTION = ("Auction data from the Blizzard Battle.net API (World of Warcraft: Forever). "
               "Not affiliated with or endorsed by Blizzard Entertainment. Free to use; never sold.")
SCOPES = ("items", "commodities")

# Retry policy (bounded: no request is ever tried more than MAX_TRIES times, no wait is longer than
# MAX_WAIT_S, and a Retry-After longer than that is honoured by not asking again this run).
MAX_TRIES = 4
MAX_WAIT_S = 60.0
BACKOFF_S = 2.0
TIMEOUT_S = 90
RETRY_STATUS = (429, 500, 502, 503, 504)
MAX_BODY_BYTES = 512 * 1024 * 1024     # largest real payload (Dec 2026): 20 MB decompressed
MAX_ERRORS = 50
ERROR_TEXT_MAX = 300


def now_ms() -> int:
    return int(time.time() * 1000)


class FetchError(RuntimeError):
    """A request that failed for good. `kind` is a short class name that is safe to publish
    (HTTP503, RateLimited, NetworkError, InvalidPayload, ...): no URL query, header or credential."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def retry_after_s(value: str | None, now_s: float) -> float:
    """Retry-After as seconds: a number of seconds or an HTTP date (RFC 9110). Unreadable -> 0."""
    if not value:
        return 0.0
    value = str(value).strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - now_s)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _gunzip_capped(data: bytes, limit: int = MAX_BODY_BYTES) -> bytes:
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(data, limit + 1)
    if len(out) > limit:
        raise ValueError("response too large")
    if not d.eof:
        raise EOFError("truncated gzip response")
    return out


class Api:
    def __init__(self, region: str, client_id: str, secret: str, opener=urllib.request.urlopen,
                 sleep=time.sleep, clock=time.time, deadline_s: float | None = None) -> None:
        self.region, self.base = region, f"https://{region}.api.blizzard.com"
        self._cid, self._sec, self._open = client_id, secret, opener
        self._sleep, self._clock = sleep, clock
        self._token: str | None = None
        self.deadline = clock() + deadline_s if deadline_s else None     # no request starts after this
        self.blocked_until = 0.0        # a long Retry-After: nothing is asked again before this time
        self.requests = self.retries = 0

    def scrub(self, text: str) -> str:
        """Error text that is safe to print and publish: credentials and the token replaced, one line,
        bounded. Nothing here should ever contain them (URLs are reduced to their path, the token
        travels in a header); this is the second line of defence."""
        text = str(text)
        secrets = [self._sec, self._token, self._cid]
        if self._cid and self._sec:
            secrets.append(base64.b64encode(f"{self._cid}:{self._sec}".encode()).decode())
        for s in secrets:
            if s:
                text = text.replace(s, "***")
        return " ".join(text.split())[:ERROR_TEXT_MAX]

    def out_of_time(self) -> bool:
        return self.deadline is not None and self._clock() >= self.deadline

    def _req(self, url: str, headers: dict, data: bytes | None = None, tries: int = MAX_TRIES):
        path = urllib.parse.urlsplit(url).path           # never the query string or a header
        h = {"User-Agent": UA, "Accept-Encoding": "gzip", **headers}
        for attempt in range(tries):
            if self.out_of_time():
                raise FetchError("DeadlineExceeded", f"run time budget used up before {path}")
            if self._clock() < self.blocked_until:
                raise FetchError("RateLimited", f"rate limited: not asking for {path} before Retry-After has passed")
            last = attempt == tries - 1
            self.requests += 1
            try:
                with self._open(urllib.request.Request(url, data=data, headers=h), timeout=TIMEOUT_S) as r:
                    body = r.read(MAX_BODY_BYTES + 1)
                    if len(body) > MAX_BODY_BYTES:
                        raise FetchError("TooLarge", f"response over {MAX_BODY_BYTES} bytes for {path}")
                    hdrs = {k.lower(): v for k, v in r.headers.items()}
                    if hdrs.get("content-encoding") == "gzip":
                        body = _gunzip_capped(body)
                    return body, hdrs
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None, {}
                if e.code not in RETRY_STATUS:
                    raise FetchError(f"HTTP{e.code}", f"HTTP {e.code} for {path}") from None
                wait = retry_after_s(e.headers.get("retry-after") if e.headers else None, self._clock())
                if wait > MAX_WAIT_S:
                    # honour it: no further request until then (the next hourly run tries again)
                    self.blocked_until = self._clock() + wait
                    raise FetchError("RateLimited", f"HTTP {e.code} for {path}: asked to wait {int(wait)} s") from None
                if last:
                    raise FetchError("RateLimited" if e.code == 429 else f"HTTP{e.code}",
                                     f"HTTP {e.code} for {path} after {tries} tries") from None
            except FetchError:
                raise
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, EOFError,
                    zlib.error, ValueError) as e:
                # incl. a connection cut mid-body (IncompleteRead) and a truncated gzip stream
                if last:
                    raise FetchError("NetworkError", self.scrub(
                        f"network error for {path} after {tries} tries: {type(e).__name__}: {e}")) from None
                wait = 0.0
            self.retries += 1
            self._sleep(min(MAX_WAIT_S, max(wait, BACKOFF_S * 2 ** attempt)))
        raise FetchError("NetworkError", f"gave up on {path}")     # not reached: the last try raises

    def auth(self) -> dict:
        if not self._token:
            basic = base64.b64encode(f"{self._cid}:{self._sec}".encode()).decode()
            body, _ = self._req(TOKEN_URL, {"Authorization": f"Basic {basic}",
                                            "Content-Type": "application/x-www-form-urlencoded"},
                                b"grant_type=client_credentials")
            if body is None:
                raise FetchError("AuthFailed", "token endpoint returned 404")
            try:
                token = json.loads(body)["access_token"]
            except (ValueError, KeyError, TypeError):
                token = None
            if not isinstance(token, str) or not token:
                raise FetchError("AuthFailed", "token endpoint answered without an access token")
            self._token = token
        return {"Authorization": f"Bearer {self._token}"}

    def get(self, path: str, namespace: str):
        q = urllib.parse.urlencode({"namespace": namespace, "locale": "en_US"})
        url = f"{self.base}{path}?{q}"
        try:
            return self._req(url, self.auth())
        except FetchError as e:
            if e.kind != "HTTP401":
                raise
        self._token = None              # the token expired or was revoked: one new token, one more try
        return self._req(url, self.auth())


def last_modified_ms(v: str | None) -> int | None:
    try:
        return int(parsedate_to_datetime(v).timestamp() * 1000) if v else None
    except (TypeError, ValueError):
        return None


def gz(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=9, mtime=0)


def write_atomic(path: Path, data: bytes) -> None:
    """Write through a temporary file, so a run killed part-way never leaves a truncated file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def load_manifest(out: Path) -> dict:
    try:
        m = json.loads((out / "manifest.json").read_text())
        return m if isinstance(m, dict) and m.get("format") == FORMAT else {}
    except (OSError, ValueError):
        return {}


def load_items(out: Path) -> dict:
    try:
        d = json.loads(gzip.decompress((out / "items.json.gz").read_bytes()))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, EOFError, zlib.error):
        return {}


def check_payload(raw: bytes) -> dict:
    """An auction payload worth publishing: a JSON object whose `auctions`, when present, is a list of
    objects. (Blizzard leaves `auctions` out for an empty house; that is data, not an error.) Anything
    else is a failed fetch: publishing it would make every reader reject the file, or worse, read an
    error page as an empty house."""
    try:
        doc = json.loads(raw)
    except ValueError:
        raise FetchError("InvalidPayload", "response is not JSON") from None
    if not isinstance(doc, dict):
        raise FetchError("InvalidPayload", "response is not a JSON object")
    rows = doc.get("auctions")
    if rows is not None and not (isinstance(rows, list) and all(isinstance(a, dict) for a in rows)):
        raise FetchError("InvalidPayload", "auctions is not a list of objects")
    if rows is None and not ({"_links", "id", "commodities", "name"} & doc.keys()):
        raise FetchError("InvalidPayload", "response has neither auctions nor the house's own fields")
    return doc


def doc_item_ids(doc: dict) -> set[int]:
    out = set()
    for a in doc.get("auctions") or []:
        item = a.get("item") if isinstance(a, dict) else None
        iid = item.get("id") if isinstance(item, dict) else None
        if type(iid) is int:
            out.add(iid)
    return out


def item_ids(payload: bytes) -> set[int]:
    try:
        doc = json.loads(payload)
    except ValueError:
        return set()
    return doc_item_ids(doc) if isinstance(doc, dict) else set()


QUALITY = {"POOR": 0, "COMMON": 1, "UNCOMMON": 2, "RARE": 3, "EPIC": 4, "LEGENDARY": 5}


def _whole(v, hi: int):
    """A whole number 0..hi, else None (unknown): a value Blizzard sends in another shape is never guessed."""
    return v if type(v) is int and 0 <= v <= hi else None


def fetch_item(api: Api, iid: int, now: int) -> dict:
    """Item metadata from Forever's static data, else Retail's (labelled by `source`; Gold Intel never
    uses a Retail vendor price). An item in neither is recorded as missing: no name, no price, tried
    again after ITEM_TTL_MS."""
    for ns, src in ((f"static-forever-{api.region}", "blizzard_static_forever"),
                    (f"static-{api.region}", "blizzard_static_retail")):
        body, _ = api.get(f"/data/wow/item/{iid}", ns)
        if body is not None:
            try:
                d = json.loads(body)
            except ValueError:
                raise FetchError("InvalidPayload", f"item {iid}: response is not JSON") from None
            if not isinstance(d, dict):
                raise FetchError("InvalidPayload", f"item {iid}: response is not a JSON object")
            q = d.get("quality")
            name = d.get("name")
            cls, sub = d.get("item_class"), d.get("item_subclass")
            return {"name": name if isinstance(name, str) and 0 < len(name) <= 200 and "\x00" not in name else None,
                    "quality": QUALITY.get(q.get("type")) if isinstance(q, dict) and isinstance(q.get("type"), str) else None,
                    "level": _whole(d.get("level"), 10_000), "required_level": _whole(d.get("required_level"), 10_000),
                    "sell_price": _whole(d.get("sell_price"), 10 ** 12), "source": src, "fetched_at": now,
                    "class": _whole(cls.get("id"), 10_000) if isinstance(cls, dict) else None,
                    "subclass": _whole(sub.get("id"), 10_000) if isinstance(sub, dict) else None}
    return {"missing": True, "fetched_at": now}


# ── daily history ─────────────────────────────────────────────────────────────────────────────
# Mirrors Gold Intel's own rules exactly (core/goldintel/market/stats.py snapshot_stats,
# history.py rollup_day, demand.py record_pair); core/tests/test_hub_history.py checks parity.

PER_AUCTION_MODIFIERS = frozenset({28})   # describe the single auction, not the item (Gold Intel GI-033)


def _variant(item: dict) -> str | None:
    """Item variant key exactly as Gold Intel's ingest/variants.blizzard makes it (parity test:
    core/tests/test_data_repo_parity.py): bonus ids sorted, modifiers without the per-auction ones,
    sorted as text. Keys that differ from the app's never join its pages."""
    bl = sorted(int(b) for b in (item.get("bonus_lists") or []) if str(b).lstrip("-").isdigit())
    mods = sorted(((m.get("type"), m.get("value")) for m in (item.get("modifiers") or []) if isinstance(m, dict)
                   and m.get("type") not in PER_AUCTION_MODIFIERS), key=lambda x: (str(x[0]), str(x[1])))
    if not bl and not mods:
        return None
    return "bz:" + ".".join(str(b) for b in bl) + ";" + ",".join(f"{t}={v}" for t, v in mods)


def _int(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    raise ValueError(v)


def parse_house(raw: bytes) -> tuple[dict, dict]:
    """-> ({item_key: [(unit, qty), ...]} buyout listings, {auction_id: (item_key, qty, unit, time_left)})."""
    listings, refs = {}, {}
    try:
        doc = json.loads(raw)
    except ValueError:
        return listings, refs
    for a in (doc.get("auctions") or []) if isinstance(doc, dict) else []:
        try:
            item = a.get("item") or {}
            aid, iid, qty = _int(a.get("id")), _int(item.get("id")), _int(a.get("quantity"))
            if aid is None or iid is None or qty is None or iid <= 0:
                continue
            unit, buyout = _int(a.get("unit_price")), _int(a.get("buyout"))
            if unit is None and buyout is not None:
                unit = buyout // qty if qty > 0 else None
            v = _variant(item)
            key = str(iid) if not v else f"{iid}|{v}"
            tl = str(a.get("time_left") or "UNKNOWN").upper()
        except (ValueError, TypeError, AttributeError):
            continue
        refs[f"bz:{aid}"] = (key, qty, unit, tl)
        if unit is not None:
            listings.setdefault(key, []).append((unit, qty))
    return listings, refs


def _wq(vals, wts, q):
    pairs = sorted(zip(vals, wts))
    total = sum(w for _, w in pairs)
    target, acc = q * total, 0.0
    for v, w in pairs:
        acc += w
        if acc >= target - 1e-12:
            return v
    return pairs[-1][0]


def _wmed(vals, wts):
    """Weighted median; the midpoint on an exact even split (Gold Intel's market/stats.weighted_median, GB-141)."""
    pairs = sorted(zip(vals, wts))
    total = sum(w for _, w in pairs)
    target, acc = 0.5 * total, 0.0
    for i, (v, w) in enumerate(pairs):
        acc += w
        if acc >= target - 1e-12:
            if abs(acc - target) <= 1e-12 * max(1.0, total) and i + 1 < len(pairs):
                return (v + pairs[i + 1][0]) / 2
            return v
    return pairs[-1][0]


def _half_up(x):
    """Copper rounding half up (Gold Intel's market/stats.round_half_up)."""
    import math
    return math.floor(x + 0.5)


def snapshot_stats(rows, floor_fraction=0.15, min_units=5, min_listings=3):
    """-> [min, p10, median, mean, max, market_value, units, listings, outliers_low+high, thin] or None."""
    import math
    priced = [(u, q) for u, q in rows if u and u > 0 and q > 0]
    if not priced:
        return None
    units, n_list = sum(q for _, q in priced), len(priced)
    vals, w = [u for u, _ in priced], [q for _, q in priced]
    kept, out = priced, 0
    if len(priced) >= 2:                     # two listings: the 10x band (GB-059)
        logs = [math.log(u) for u in vals]
        med = _wmed(logs, w)
        mad = _wmed([abs(x - med) for x in logs], w)
        kept = []
        if mad < 1e-12 or len(priced) == 2:
            lim = math.log(10.0)
            for r, x in zip(priced, logs):
                (kept.append(r) if med - lim <= x <= med + lim else None)
        else:
            mad = max(mad, 0.05)
            for r, x in zip(priced, logs):
                if abs(0.6745 * (x - med) / mad) <= 3.5:
                    kept.append(r)
        out = len(priced) - len(kept)
        kept = kept or priced
    ks = sorted(kept)
    take = max(1, math.ceil(sum(q for _, q in ks) * floor_fraction))
    acc_u = acc_v = 0
    for u, q in ks:
        t = min(q, take - acc_u)
        acc_u += t
        acc_v += t * u
        if acc_u >= take:
            break
    return [min(vals), round(_wq(vals, w, 0.10)), _half_up(_wmed(vals, w)),
            round(sum(v * q for v, q in zip(vals, w)) / units), max(vals), round(acc_v / acc_u),
            units, n_list, out, 1 if (units < min_units or n_list < min_listings) else 0]


def fold_day(stats: list[list[int]]) -> list[int]:
    """Daily row from per-snapshot stats, as Gold Intel's rollup_day does for one source."""
    col = list(zip(*stats))
    return [min(col[0]), _half_up(median(col[1])), _half_up(median(col[2])), _half_up(median(col[3])), max(col[4]),
            _half_up(median(col[5])), round(sum(col[6]) / len(stats)), round(sum(col[7]) / len(stats)),
            len(stats), sum(col[8]), 1 if median(col[9]) >= 0.5 else 0]


def _read_gz_json(p: Path) -> dict:
    try:
        d = json.loads(gzip.decompress(p.read_bytes()))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, EOFError, zlib.error):
        return {}


def _partial_ok(d: dict) -> bool:
    return (isinstance(d.get("snaps"), list) and isinstance(d.get("items"), dict)
            and isinstance(d.get("demand2", {}), dict))


def _file_intact(out: Path, entry: dict) -> bool:
    """The listed file is on disk with the size the manifest recorded. A file that was cut short (a
    killed run, a bad clone of the data branch) stops being listed: a snapshot is then fetched again
    while Blizzard still serves it, and readers never get a file whose checksum can't match."""
    try:
        size = (out / entry["path"]).stat().st_size
    except (OSError, KeyError, TypeError):
        return False
    return entry.get("bytes") is None or size == entry["bytes"]


def update_history(out: Path, snaps: list[dict], houses: list[dict], old: list[dict], t0: int,
                   history_days: int, errors: list[str], in_progress: list[dict] | None = None) -> list[dict]:
    """Fold new snapshots into each house's day-in-progress, finish days that are over, expire old ones.
    Returns the manifest's history list; `in_progress` (when given) receives the days still open.

    Finalisation: a day is finished once, FINALIZE_GRACE_MS after it ends, from the snapshots fetched
    for it (its `snapshots` count says how many; a day with fewer is still published, never padded).
    A finished day is never rewritten, so its sha256 is stable; a snapshot for it that arrives later
    is left out. A day-in-progress file that can't be read is rebuilt from the snapshots still kept.
    One house's failure is reported in `errors` and never stops the other houses."""
    names = {h["id"]: h["name"] for h in houses}
    hist = {(h["house_id"], h["day"]): h for h in old if _file_intact(out, h)}
    partials: dict[tuple[int, int], dict] = {}

    def partial(house: int, day: int) -> dict:
        k = (house, day)
        if k not in partials:
            p = out / f"history/partial/{house}/{day}.json.gz"
            d = _read_gz_json(p)
            if p.exists() and not (d and _partial_ok(d)):
                errors.append(f"history house {house} day {day}: day in progress unreadable, rebuilt from the kept snapshots")
                d = {}
            partials[k] = d or {"day": day, "house_id": house, "snaps": [], "items": {}, "demand": {}}
            partials[k].setdefault("demand2", {})
        return partials[k]

    for f in (out / "history/partial").glob("*/*.json.gz") if (out / "history/partial").exists() else []:
        if f.parent.name.isdigit() and f.name.split(".")[0].isdigit():
            partial(int(f.parent.name), int(f.name.split(".")[0]))

    parsed: dict[str, tuple[dict, dict]] = {}

    def load(s: dict) -> tuple[dict, dict]:
        if s["path"] not in parsed:
            parsed[s["path"]] = parse_house(gzip.decompress((out / s["path"]).read_bytes()))
        return parsed[s["path"]]

    by_series: dict[tuple[int, str], list[dict]] = {}
    for s in sorted(snaps, key=lambda s: s["last_modified"]):
        by_series.setdefault((s["house_id"], s["scope"]), []).append(s)
    for series in by_series.values():
        for i, s in enumerate(series):
            day = s["last_modified"] // DAY_MS
            sid = f"{s['scope']}-{s['last_modified']}"
            if (s["house_id"], day) in hist:
                continue                                    # that day is already finished
            d = partial(s["house_id"], day)
            if sid in d["snaps"]:
                continue
            try:
                listings, refs = load(s)
                for key, rows in listings.items():
                    st = snapshot_stats(rows)
                    if st:
                        d["items"].setdefault(key, []).append(st)
                prev = series[i - 1] if i else None
                if prev and 0 < s["last_modified"] - prev["last_modified"] <= lifecycle.MAX_GAP_MS:
                    gap = s["last_modified"] - prev["last_modified"]
                    _, before = load(prev)
                    # demand v2: bought / gone before it could expire / maybe expired (lifecycle.py,
                    # the same module Gold Intel runs on its own snapshots)
                    for key, row in lifecycle.classify_pair(before, refs, gap, s["scope"] == "commodities").items():
                        d["demand2"][key] = lifecycle.add(d["demand2"].get(key), row)
                d["snaps"].append(sid)
            except Exception as e:  # noqa: BLE001 - one unreadable snapshot must not stop the other houses
                errors.append(f"history {s['path']}: {type(e).__name__}: {e}"[:ERROR_TEXT_MAX])

    today = (t0 - FINALIZE_GRACE_MS) // DAY_MS
    for (house, day), d in sorted(partials.items()):
        p = out / f"history/partial/{house}/{day}.json.gz"
        if day < today and not d["snaps"]:
            p.unlink(missing_ok=True)       # nothing was fetched for that day: no file, so the gap shows
            continue
        if day < today:
            doc = {"format": HISTORY_FORMAT, "house_id": house, "house_name": names.get(house, ""), "day": day,
                   "snapshots": len(d["snaps"]), "fields": DAY_FIELDS,
                   "items": {k: fold_day(v) for k, v in sorted(d["items"].items()) if v},
                   "demand2_fields": lifecycle.FIELDS, "demand_version": lifecycle.VERSION,
                   "demand2": {k: v for k, v in sorted((d.get("demand2") or {}).items())}}
            raw = json.dumps(doc, separators=(",", ":")).encode()
            rel = f"history/{house}/{day}.json.gz"
            data = gz(raw)
            write_atomic(out / rel, data)
            hist[(house, day)] = {"path": rel, "house_id": house, "house_name": doc["house_name"], "day": day,
                                  "snapshots": doc["snapshots"], "items": len(doc["items"]),
                                  "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(data)}
            p.unlink(missing_ok=True)
        else:
            write_atomic(p, gz(json.dumps(d, separators=(",", ":")).encode()))
            if in_progress is not None and d["snaps"]:
                in_progress.append({"house_id": house, "day": day, "snapshots": len(d["snaps"])})

    keep_from = t0 // DAY_MS - history_days
    for k in [k for k in hist if k[1] < keep_from]:
        (out / hist.pop(k)["path"]).unlink(missing_ok=True)
    for f in (out / "history").rglob("*.json.gz") if (out / "history").exists() else []:
        if f.parent.parent.name == "partial":
            if not f.name.split(".")[0].isdigit() or int(f.name.split(".")[0]) < keep_from:
                f.unlink()
        elif f.relative_to(out).as_posix() not in {h["path"] for h in hist.values()}:
            f.unlink()
    return sorted(hist.values(), key=lambda h: (h["day"], h["house_id"]))


# ── fetch health (manifest `health`, additive since format 1.1) ─────────────────────────────
def _entry(house: int, scope: str) -> dict:
    return {"house_id": house, "scope": scope, "status": "unknown", "last_ok": None, "last_new": None,
            "last_modified": None, "consecutive_failures": 0, "last_error": None, "last_error_at": None}


def _ts(v):
    return v if type(v) is int and 0 <= v < 10 ** 14 else None


def previous_health(old: dict) -> dict[tuple[int, str], dict]:
    """Per (house, scope) state carried from the last manifest. A manifest written before `health`
    existed is seeded from its snapshot list (the newest snapshot's fetch time is the last success
    that is known for certain)."""
    out: dict[tuple[int, str], dict] = {}
    section = old.get("health") if isinstance(old.get("health"), dict) else {}
    for e in section.get("scopes") or []:
        if not isinstance(e, dict) or type(e.get("house_id")) is not int or e.get("scope") not in SCOPES:
            continue
        n = _entry(e["house_id"], e["scope"])
        for k in ("last_ok", "last_new", "last_modified", "last_error_at"):
            n[k] = _ts(e.get(k))
        fails = e.get("consecutive_failures")
        n["consecutive_failures"] = fails if type(fails) is int and 0 <= fails < 10 ** 6 else 0
        err = e.get("last_error")
        n["last_error"] = err[:40] if isinstance(err, str) else None
        out[(n["house_id"], n["scope"])] = n
    if not section:
        for s in old.get("snapshots", []):
            n = out.setdefault((s["house_id"], s["scope"]), _entry(s["house_id"], s["scope"]))
            at = _ts(s.get("fetched_at"))
            if at is not None and at >= (n["last_ok"] or 0):
                n["last_ok"] = n["last_new"] = at
            n["last_modified"] = max(n["last_modified"] or 0, s["last_modified"])
    return out


def pipeline_info() -> dict:
    """Which rules produced the history files, so a reader can tell when its own copy of the shared
    demand classifier differs (line endings are normalised before hashing)."""
    try:
        src = Path(lifecycle.__file__).read_bytes().replace(b"\r\n", b"\n")
        sha = hashlib.sha256(src).hexdigest()
    except OSError:
        sha = None
    return {"fetcher": FETCHER_VERSION, "history_format": HISTORY_FORMAT,
            "demand_version": lifecycle.VERSION, "lifecycle_sha256": sha}


def run(api: Api, out: Path, ruleset: int, keep_hours: float, item_limit: int, now=now_ms,
        history_days: int = 30) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    old = load_manifest(out)
    t0 = now()
    cutoff = t0 - int(keep_hours * 3_600_000)
    snaps = [s for s in old.get("snapshots", []) if s["last_modified"] >= cutoff and _file_intact(out, s)]
    have = {(s["house_id"], s["scope"], s["last_modified"]) for s in snaps}
    latest_sha: dict[tuple[int, str], tuple[int, str]] = {}
    for s in snaps:
        k = (s["house_id"], s["scope"])
        if k not in latest_sha or s["last_modified"] > latest_sha[k][0]:
            latest_sha[k] = (s["last_modified"], s["sha256"])
    errors: list[str] = []
    new, seen_items = 0, set()
    health = previous_health(old)
    old_health = old.get("health") if isinstance(old.get("health"), dict) else {}
    ns = f"dynamic-forever-{api.region}"

    def note(msg: str) -> None:
        if len(errors) < 4 * MAX_ERRORS:
            errors.append(api.scrub(msg))

    # House index. When it can't be read the houses of the last manifest are tried anyway, so an
    # index hiccup doesn't cost every house its hourly snapshot.
    index_state = "ok"
    old_houses = [{"id": h["id"], "name": str(h.get("name") or "")} for h in old.get("houses", [])
                  if isinstance(h, dict) and type(h.get("id")) is int]
    try:
        body, _ = api.get(f"/data/wow/ruleset/{ruleset}/auctions/", ns)
        if body is None:
            raise FetchError("NotFound", f"ruleset {ruleset} auction index not found")
        doc = json.loads(body)
        listed = doc.get("auctions") if isinstance(doc, dict) else None
        if not isinstance(listed, list):
            raise FetchError("InvalidPayload", "auction index has no house list")
        houses = [{"id": int(h["id"]), "name": str(h.get("name") or "")} for h in listed]
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError) as e:
        index_state = e.kind if isinstance(e, FetchError) else "InvalidPayload"
        if not old_houses:
            raise RuntimeError(api.scrub(f"house index: {e}")) from None
        houses = old_houses
        note(f"house index: {e}; trying the {len(houses)} houses of the last manifest")
    houses = sorted({h["id"]: h for h in houses}.values(), key=lambda h: h["id"])
    in_index = {h["id"] for h in houses}

    ok_keys: set[tuple[int, str]] = set()
    failed_keys: set[tuple[int, str]] = set()

    def fail(key: tuple[int, str], kind: str, msg: str) -> None:
        e = health.setdefault(key, _entry(*key))
        e.update(status="failing", consecutive_failures=e["consecutive_failures"] + 1,
                 last_error=kind[:40], last_error_at=t0)
        failed_keys.add(key)
        note(f"house {key[0]} {key[1]}: {msg}")

    for h in houses:
        for scope in SCOPES:
            key = (h["id"], scope)
            path = f"/data/wow/ruleset/{ruleset}/auctions/{h['id']}" + ("/commodities" if scope == "commodities" else "")
            try:
                raw, hdrs = api.get(path, ns)
                if raw is None:
                    raise FetchError("NotFound", "404")
                doc = check_payload(raw)
                sha = hashlib.sha256(raw).hexdigest()
                lm = last_modified_ms(hdrs.get("last-modified"))
                if lm is None:
                    # no Last-Modified: the same bytes as the newest kept snapshot are the same snapshot
                    if key in latest_sha and latest_sha[key][1] == sha:
                        lm = latest_sha[key][0]
                    else:
                        lm = t0
                is_new = (h["id"], scope, lm) not in have       # else Blizzard hasn't refreshed this house yet
                if is_new:
                    rel = f"snapshots/{h['id']}/{scope}-{lm}.json.gz"
                    data = gz(raw)
                    write_atomic(out / rel, data)
                    snaps.append({"path": rel, "house_id": h["id"], "house_name": h["name"], "scope": scope,
                                  "last_modified": lm, "fetched_at": t0, "sha256": sha, "bytes": len(data)})
                    have.add((h["id"], scope, lm))
                    new += 1
                seen_items |= doc_item_ids(doc)
                e = health.setdefault(key, _entry(*key))
                e.update(status="ok", last_ok=t0, consecutive_failures=0,
                         last_modified=max(e["last_modified"] or 0, lm))
                if is_new:
                    e["last_new"] = t0
                ok_keys.add(key)
            except FetchError as e:
                fail(key, e.kind, str(e))
            except Exception as e:  # noqa: BLE001 - one house or scope failing must never drop the others
                fail(key, type(e).__name__, f"{type(e).__name__}: {e}")

    if not ok_keys and not old:
        # nothing fetched and nothing published before: there is no truthful manifest to write
        raise RuntimeError("nothing could be fetched: " + "; ".join(errors[:3]))

    # A house the index no longer lists keeps its files until they expire and is reported as missing.
    for key, e in health.items():
        if key[0] not in in_index and key not in ok_keys and key not in failed_keys:
            e.update(status="missing", consecutive_failures=e["consecutive_failures"] + 1,
                     last_error="MissingFromIndex", last_error_at=t0)
            failed_keys.add(key)

    in_progress: list[dict] = []
    try:
        history = update_history(out, snaps, houses, old.get("history", []), t0, history_days, errors, in_progress)
        history_state = "ok"
    except Exception as e:  # noqa: BLE001 - history trouble must not cost the hour's snapshots
        history = sorted((h for h in old.get("history", []) if _file_intact(out, h)),
                         key=lambda h: (h["day"], h["house_id"]))
        history_state = type(e).__name__
        in_progress = []
        note(f"history: {type(e).__name__}: {e}")

    # Delete files no longer listed (expired).
    keep = {s["path"] for s in snaps}
    for f in (out / "snapshots").rglob("*") if (out / "snapshots").exists() else []:
        if f.is_file() and f.relative_to(out).as_posix() not in keep:
            f.unlink()

    items = load_items(out)
    todo = sorted(i for i in seen_items if str(i) not in items)
    # expired, or fetched before item class was recorded (disenchant values need it)
    todo += sorted((int(k) for k, v in items.items()
                    if t0 - v.get("fetched_at", 0) > ITEM_TTL_MS or (not v.get("missing") and "class" not in v)),
                   key=lambda k: items[str(k)].get("fetched_at", 0))
    fetched = item_errors = 0
    for iid in todo[:item_limit]:
        if api.out_of_time():
            note("items: run time budget used up; the rest waits for the next run")
            break
        try:
            items[str(iid)] = fetch_item(api, iid, t0)
            fetched += 1
        except Exception as e:  # noqa: BLE001 - an item that can't be read stays unknown and is tried again
            item_errors += 1
            note(f"item {iid}: {e}")
            if item_errors > MAX_ERRORS or (isinstance(e, FetchError) and e.kind in ("RateLimited", "DeadlineExceeded")):
                break
    items_raw = json.dumps(items, sort_keys=True, separators=(",", ":")).encode()
    write_atomic(out / "items.json.gz", gz(items_raw))

    # Houses still listed: the index, plus any whose files are still published.
    names = {h["id"]: h["name"] for h in old_houses}
    names.update({h["id"]: h["name"] for h in houses})
    for s in snaps:
        names.setdefault(s["house_id"], s.get("house_name") or "")
    for h in history:
        names.setdefault(h["house_id"], h.get("house_name") or "")
    listed_ids = in_index | {s["house_id"] for s in snaps} | {h["house_id"] for h in history}
    houses_out = [{"id": i, "name": names.get(i, "")} for i in sorted(listed_ids)]
    cutoff_days = t0 - history_days * DAY_MS
    scopes = [health[k] for k in sorted(health) if k[0] in listed_ids or (health[k]["last_ok"] or 0) >= cutoff_days]

    status = "ok" if not failed_keys and index_state == "ok" and history_state == "ok" else "partial" if ok_keys else "failed"
    prev_runs = old_health.get("consecutive_failed_runs")
    health_out = {
        "checked_at": t0, "status": status, "index": index_state, "history": history_state,
        "ok": len(ok_keys), "failed": len(failed_keys),
        "last_success_at": t0 if ok_keys else _ts(old_health.get("last_success_at")) or _ts(old.get("generated_at")),
        "consecutive_failed_runs": 0 if ok_keys else (prev_runs if type(prev_runs) is int and prev_runs >= 0 else 0) + 1,
        "scopes": scopes,
    }
    snaps.sort(key=lambda s: (s["last_modified"], s["house_id"], s["scope"]))
    manifest = {
        # generated_at is the last run that fetched something: readers of format 1.0 use it as the
        # data's freshness, so a run where everything failed must not move it (health.checked_at does)
        "format": FORMAT, "format_minor": FORMAT_MINOR, "generated_at": t0 if ok_keys else old.get("generated_at"),
        "region": api.region, "ruleset": ruleset,
        "keep_hours": keep_hours, "attribution": ATTRIBUTION, "houses": houses_out, "snapshots": snaps,
        "history_days": history_days, "history": history,
        "history_partial": sorted(in_progress, key=lambda p: (p["day"], p["house_id"])),
        "items": {"path": "items.json.gz", "count": len(items), "sha256": hashlib.sha256(items_raw).hexdigest(),
                  "pending": max(0, len(todo) - fetched),
                  "missing": sum(1 for v in items.values() if isinstance(v, dict) and v.get("missing"))},
        "health": health_out, "pipeline": pipeline_info(),
        "errors": errors[:MAX_ERRORS],
    }
    prev = load_manifest(out)
    if prev.get("recipes"):                      # written by recipes.py (weekly); keep it listed
        manifest["recipes"] = prev["recipes"]
    write_atomic(out / "manifest.json", json.dumps(manifest, indent=1).encode())
    return {"status": status, "houses": len(in_index), "new_snapshots": new, "kept": len(snaps),
            "scopes_ok": len(ok_keys), "scopes_failed": len(failed_keys),
            "failing": [f"{k[0]}/{k[1]}: {health[k]['last_error']} x{health[k]['consecutive_failures']}"
                        for k in sorted(failed_keys)][:60],
            "items_fetched": fetched, "items_pending": manifest["items"]["pending"],
            "items_missing": manifest["items"]["missing"], "errors": len(errors),
            "history_days": len({h["day"] for h in history}), "requests": api.requests, "retries": api.retries,
            "total_mb": round(sum(s["bytes"] for s in snaps) / 1e6, 2)}


def write_job_summary(summary: dict, path: str | None) -> None:
    """A short table for the Actions run page ($GITHUB_STEP_SUMMARY). House ids, scopes, counts and
    error classes only: nothing from a request or response."""
    if not path:
        return
    lines = [f"### Snapshot round: {summary.get('status', 'failed')}", "",
             "| houses | scopes ok | scopes failed | new snapshots | kept | history days | items pending | retries |",
             "|---|---|---|---|---|---|---|---|",
             "| {houses} | {scopes_ok} | {scopes_failed} | {new_snapshots} | {kept} | {history_days} | {items_pending} | {retries} |"
             .format(**{k: summary.get(k, "?") for k in ("houses", "scopes_ok", "scopes_failed", "new_snapshots",
                                                         "kept", "history_days", "items_pending", "retries")}), ""]
    if summary.get("failing"):
        lines += ["Failing (house/scope: last error class x consecutive failures):", ""]
        lines += [f"- `{f}`" for f in summary["failing"]] + [""]
    if summary.get("fatal"):
        lines += [f"Fatal: `{summary['fatal']}`", ""]
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main() -> int:
    """Exit code: 0 the round fetched something (partial failures are in the manifest, the job summary
    and a ::warning::); 1 nothing at all could be fetched; 2 credentials missing."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default="data")
    ap.add_argument("--region", default=os.environ.get("REGION", "us"))
    ap.add_argument("--ruleset", type=int, default=int(os.environ.get("RULESET", "1")))
    ap.add_argument("--keep-hours", type=float, default=float(os.environ.get("KEEP_HOURS", "24")))
    ap.add_argument("--history-days", type=int, default=int(os.environ.get("HISTORY_DAYS", "30")))
    ap.add_argument("--item-limit", type=int, default=int(os.environ.get("ITEM_LIMIT", "400")))
    ap.add_argument("--max-minutes", type=float, default=float(os.environ.get("MAX_RUN_MINUTES", "45")),
                    help="no new request starts after this many minutes (the next hourly run continues)")
    a = ap.parse_args()
    cid, sec = os.environ.get("BLIZZARD_CLIENT_ID"), os.environ.get("BLIZZARD_CLIENT_SECRET")
    missing = [n for n, v in (("BLIZZARD_CLIENT_ID", cid), ("BLIZZARD_CLIENT_SECRET", sec)) if not v]
    if missing:
        print(f"::error::Missing {', '.join(missing)}. Add it under Settings -> Secrets and variables -> "
              "Actions -> 'Repository secrets' (not 'Environment secrets'), with exactly that name in capitals.",
              file=sys.stderr)
        return 2
    api = Api(a.region, cid, sec, deadline_s=a.max_minutes * 60 if a.max_minutes > 0 else None)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    try:
        summary = run(api, Path(a.out), a.ruleset, a.keep_hours, a.item_limit, history_days=a.history_days)
    except Exception as e:  # noqa: BLE001 - report the class and a scrubbed message, never a traceback with locals
        msg = api.scrub(f"{type(e).__name__}: {e}")
        print(f"::error::snapshot round failed: {msg}")
        write_job_summary({"status": "failed", "fatal": msg}, step_summary)
        return 1
    print(json.dumps(summary, sort_keys=True))
    write_job_summary(summary, step_summary)
    if summary["status"] == "failed":
        print(f"::error::nothing could be fetched this round ({summary['scopes_failed']} house scopes failed)")
        return 1
    if summary["status"] == "partial":
        print(f"::warning::{summary['scopes_failed']} house scope(s) failed this round: "
              + ", ".join(summary["failing"][:10]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
