"""fetch.py: retries, partial failures and recovery, manifest contract, retention, secrets.
Runs with `python3 -m unittest` or `python3 -m pytest` (standard library only, no network)."""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import http.client
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from tests.fakes import (CLIENT_ID, DAY, H, SECRET, T0, TOKEN, Blizzard, Clock, Resp, api, auctions, fetch,
                         http_error, manifest, run, scope)

HOUSES = {101: "Alliance Auction House", 102: "Horde Auction House"}
# Keys a format 1.0 reader (Gold Intel 0.19.0 and older) relies on, with their types.
LEGACY_TOP = {"format": int, "generated_at": int, "region": str, "ruleset": int, "keep_hours": (int, float),
              "attribution": str, "houses": list, "snapshots": list, "history_days": int, "history": list,
              "items": dict, "errors": list}
LEGACY_SNAPSHOT = {"path": str, "house_id": int, "house_name": str, "scope": str, "last_modified": int,
                   "fetched_at": int, "sha256": str, "bytes": int}
LEGACY_HISTORY = {"path": str, "house_id": int, "house_name": str, "day": int, "snapshots": int, "items": int,
                  "sha256": str, "bytes": int}


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = Path(self._tmp.name) / "data"


# ── retries and rate limits ─────────────────────────────────────────────────────────────────
class RetryTests(unittest.TestCase):
    def test_retry_after_forms(self):
        self.assertEqual(fetch.retry_after_s("7", 0), 7.0)
        self.assertEqual(fetch.retry_after_s(" 1.5 ", 0), 1.5)
        self.assertEqual(fetch.retry_after_s("Mon, 24 Nov 2025 16:00:30 GMT", 1_764_000_000), 30.0)
        self.assertEqual(fetch.retry_after_s("Mon, 24 Nov 2025 15:00:00 GMT", 1_764_000_000), 0.0)   # in the past
        for junk in (None, "", "soon", "-5", "9" * 400):
            self.assertGreaterEqual(fetch.retry_after_s(junk, 0), 0.0)

    def test_retries_are_bounded_with_backoff(self):
        bz, clock = Blizzard(HOUSES, {}, plan={"index": http_error(503)}), Clock()
        a = api(bz, clock)
        with self.assertRaises(fetch.FetchError) as cm:
            a.get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")
        self.assertEqual(cm.exception.kind, "HTTP503")
        self.assertEqual(bz.calls.count("index"), fetch.MAX_TRIES)       # never more
        self.assertEqual(clock.sleeps, [2.0, 4.0, 8.0])                    # exponential, and no wait after the last try
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_non_retryable_status_is_not_retried(self):
        bz = Blizzard(HOUSES, {}, plan={"index": http_error(403)})
        with self.assertRaises(fetch.FetchError) as cm:
            api(bz).get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")
        self.assertEqual((cm.exception.kind, bz.calls.count("index")), ("HTTP403", 1))

    def test_retry_after_is_honoured(self):
        bz, clock = Blizzard(HOUSES, {}, plan={"index": [http_error(429, {"retry-after": "7"})]}), Clock()
        body, _ = api(bz, clock).get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")
        self.assertIn(b"auctions", body)
        self.assertEqual(clock.sleeps, [7.0])

    def test_retry_after_as_a_date_does_not_crash(self):
        # the old code did float("Mon, ...") here and the whole run died
        bz, clock = Blizzard(HOUSES, {}, plan={"index": [http_error(503, {"retry-after": "Mon, 24 Nov 2025 16:00:00 GMT"})]}), Clock(1_763_999_999.0)
        body, _ = api(bz, clock).get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")
        self.assertIsNotNone(body)
        self.assertEqual(clock.sleeps, [2.0])

    def test_long_retry_after_stops_asking(self):
        bz, clock = Blizzard(HOUSES, {}, plan={"index": http_error(429, {"retry-after": "600"})}), Clock()
        a = api(bz, clock)
        with self.assertRaises(fetch.FetchError) as cm:
            a.get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")
        self.assertEqual(cm.exception.kind, "RateLimited")
        self.assertEqual(clock.sleeps, [])                       # not slept through, not hammered
        n = len(bz.calls)
        with self.assertRaises(fetch.FetchError):
            a.get("/data/wow/ruleset/1/auctions/101", "dynamic-forever-us")
        self.assertEqual(len(bz.calls), n)                       # nothing is sent before the time has passed
        clock.t += 601
        bz.plan.clear()
        self.assertIsNotNone(a.get("/data/wow/ruleset/1/auctions/101", "dynamic-forever-us")[0])

    def test_cut_connection_and_truncated_gzip_are_retried(self):
        whole = gzip.compress(json.dumps(auctions(101, "items")).encode())
        cut = lambda req: Resp(whole[:len(whole) // 2], {"Content-Encoding": "gzip"})   # noqa: E731
        for failure in (http.client.IncompleteRead(b"x"), cut, urllib.error.URLError("reset"), TimeoutError()):
            bz, clock = Blizzard(HOUSES, {101: T0}, plan={(101, "items"): [failure]}), Clock()
            body, _ = api(bz, clock).get("/data/wow/ruleset/1/auctions/101", "dynamic-forever-us")
            self.assertIn(b"auctions", body, failure)
            self.assertEqual(clock.sleeps, [2.0])
        bz = Blizzard(HOUSES, {101: T0}, plan={(101, "items"): http.client.IncompleteRead(b"x")})
        with self.assertRaises(fetch.FetchError) as cm:
            api(bz).get("/data/wow/ruleset/1/auctions/101", "dynamic-forever-us")
        self.assertEqual((cm.exception.kind, bz.calls.count("101/items")), ("NetworkError", fetch.MAX_TRIES))

    def test_expired_token_is_renewed_once(self):
        bz = Blizzard(HOUSES, {}, plan={"index": [http_error(401)]})
        self.assertIsNotNone(api(bz).get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")[0])
        self.assertEqual(bz.calls, ["token", "index", "token", "index"])
        bz = Blizzard(HOUSES, {}, plan={"index": http_error(401)})
        with self.assertRaises(fetch.FetchError):
            api(bz).get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")
        self.assertEqual(bz.calls.count("index"), 2)             # one renewal, never a loop

    def test_no_request_starts_after_the_time_budget(self):
        bz, clock = Blizzard(HOUSES, {}), Clock()
        a = api(bz, clock, deadline_s=10)
        a.get("/data/wow/ruleset/1/auctions/", "dynamic-forever-us")
        clock.t += 11
        with self.assertRaises(fetch.FetchError) as cm:
            a.get("/data/wow/ruleset/1/auctions/101", "dynamic-forever-us")
        self.assertEqual(cm.exception.kind, "DeadlineExceeded")
        self.assertEqual(bz.calls, ["token", "index"])

    def test_bad_token_answer(self):
        bz = Blizzard(HOUSES, {}, plan={"token": b'{"error":"invalid_client"}'})
        with self.assertRaises(fetch.FetchError) as cm:
            api(bz).auth()
        self.assertEqual(cm.exception.kind, "AuthFailed")


# ── partial failures, visibility, recovery ──────────────────────────────────────────────────
class PartialFailureTests(Tmp):
    def test_one_scope_failing_keeps_the_rest_and_recovers(self):
        lm = {101: T0, 102: T0}
        s1 = run(self.out, Blizzard(HOUSES, lm), T0 + 60_000)
        self.assertEqual((s1["status"], s1["new_snapshots"], s1["scopes_failed"]), ("ok", 4, 0))

        lm = {101: T0 + H, 102: T0 + H}
        s2 = run(self.out, Blizzard(HOUSES, lm, plan={(102, "commodities"): http_error(503)}), T0 + H + 60_000)
        self.assertEqual((s2["status"], s2["new_snapshots"], s2["scopes_ok"], s2["scopes_failed"]), ("partial", 3, 3, 1))
        m = manifest(self.out)
        bad = scope(m, 102, "commodities")
        self.assertEqual((bad["status"], bad["consecutive_failures"], bad["last_error"], bad["last_error_at"]),
                         ("failing", 1, "HTTP503", T0 + H + 60_000))
        self.assertEqual(bad["last_ok"], T0 + 60_000)                    # the last time it did work
        self.assertEqual(scope(m, 102, "items")["status"], "ok")         # the same house's other scope is fine
        self.assertEqual(m["health"]["status"], "partial")
        self.assertEqual(m["generated_at"], T0 + H + 60_000)
        self.assertTrue(any("house 102 commodities" in e for e in m["errors"]))
        # its earlier snapshot is still published
        self.assertEqual(len([s for s in m["snapshots"] if (s["house_id"], s["scope"]) == (102, "commodities")]), 1)

        s3 = run(self.out, Blizzard(HOUSES, lm, plan={(102, "commodities"): http_error(503)}), T0 + H + 120_000)
        self.assertEqual(scope(manifest(self.out), 102, "commodities")["consecutive_failures"], 2)
        self.assertEqual(s3["failing"], ["102/commodities: HTTP503 x2"])

        s4 = run(self.out, Blizzard(HOUSES, lm), T0 + H + 180_000)       # next run: recovered on its own
        m = manifest(self.out)
        ok = scope(m, 102, "commodities")
        self.assertEqual((s4["status"], s4["new_snapshots"]), ("ok", 1))
        self.assertEqual((ok["status"], ok["consecutive_failures"], ok["last_ok"]), ("ok", 0, T0 + H + 180_000))
        self.assertEqual(ok["last_error"], "HTTP503")                    # what went wrong last stays visible
        self.assertEqual(m["errors"], [])

    def test_a_whole_house_failing_does_not_drop_the_others(self):
        boom = RuntimeError("anything at all")
        s = run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}, plan={(101, "items"): boom, (101, "commodities"): boom}),
                T0)
        self.assertEqual((s["status"], s["new_snapshots"], s["scopes_failed"]), ("partial", 2, 2))
        m = manifest(self.out)
        self.assertEqual({s["house_id"] for s in m["snapshots"]}, {102})
        self.assertEqual(scope(m, 101, "items")["last_ok"], None)        # never fetched: unknown, not a time

    def test_error_page_or_garbage_is_never_published(self):
        for body in (b"<html>503</html>", b"[1,2]", b'{"code":403,"detail":"Forbidden"}', b'{"auctions":"none"}',
                     b'{"auctions":[1,2]}', b"{}"):
            with tempfile.TemporaryDirectory() as d:
                s = run(d, Blizzard(HOUSES, {101: T0, 102: T0}, plan={(101, "items"): body}), T0)
                m = manifest(d)
                self.assertEqual(s["scopes_failed"], 1, body)
                self.assertEqual(scope(m, 101, "items")["last_error"], "InvalidPayload", body)
                self.assertFalse(any(x["house_id"] == 101 and x["scope"] == "items" for x in m["snapshots"]))
                self.assertFalse(list((Path(d) / "snapshots" / "101").glob("items-*")))

    def test_an_empty_house_is_data(self):
        empty = json.dumps({"_links": {"self": {"href": "x"}}}).encode()      # Blizzard's real empty-house answer
        s = run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}, plan={(101, "commodities"): empty}), T0)
        self.assertEqual((s["status"], s["new_snapshots"]), ("ok", 4))

    def test_index_failure_falls_back_to_the_known_houses(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        s = run(self.out, Blizzard(HOUSES, {101: T0 + H, 102: T0 + H}, plan={"index": http_error(500)}), T0 + H)
        m = manifest(self.out)
        self.assertEqual((s["status"], s["new_snapshots"], m["health"]["index"]), ("partial", 4, "HTTP500"))
        self.assertTrue(any(e.startswith("house index:") for e in m["errors"]))
        with tempfile.TemporaryDirectory() as d, self.assertRaises(RuntimeError):
            run(d, Blizzard(HOUSES, {}, plan={"index": http_error(500)}), T0)      # first run: nothing to fall back on
        self.assertFalse((Path(d) / "manifest.json").exists())

    def test_total_failure_keeps_the_published_freshness(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        before = manifest(self.out)
        down = {k: http_error(503) for k in ("index", (101, "items"), (101, "commodities"), (102, "items"), (102, "commodities"))}
        for n in (1, 2):
            s = run(self.out, Blizzard(HOUSES, {}, plan=dict(down)), T0 + n * H)
            m = manifest(self.out)
            self.assertEqual((s["status"], s["scopes_ok"]), ("failed", 0))
            self.assertEqual(m["generated_at"], T0)              # 1.0 readers read this as "data as of": unchanged
            self.assertEqual(m["health"]["checked_at"], T0 + n * H)
            self.assertEqual((m["health"]["status"], m["health"]["last_success_at"], m["health"]["consecutive_failed_runs"]),
                             ("failed", T0, n))
            self.assertEqual(m["snapshots"], before["snapshots"])      # nothing published is lost
        s = run(self.out, Blizzard(HOUSES, {101: T0 + 3 * H, 102: T0 + 3 * H}), T0 + 3 * H)
        m = manifest(self.out)
        self.assertEqual((s["status"], m["generated_at"], m["health"]["consecutive_failed_runs"]), ("ok", T0 + 3 * H, 0))

    def test_first_run_with_nothing_fetched_writes_no_manifest(self):
        plan = {k: http_error(503) for k in ((101, "items"), (101, "commodities"), (102, "items"), (102, "commodities"))}
        with self.assertRaises(RuntimeError):
            run(self.out, Blizzard(HOUSES, {}, plan=plan), T0)
        self.assertFalse((self.out / "manifest.json").exists())

    def test_house_gone_from_the_index_is_reported_missing(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        s = run(self.out, Blizzard({101: HOUSES[101]}, {101: T0 + H}), T0 + H)
        m = manifest(self.out)
        gone = scope(m, 102, "items")
        self.assertEqual((s["status"], gone["status"], gone["last_error"], gone["last_ok"]),
                         ("partial", "missing", "MissingFromIndex", T0))
        self.assertIn(102, {h["id"] for h in m["houses"]})       # still listed while its files are published
        run(self.out, Blizzard({101: HOUSES[101]}, {101: T0 + 26 * H}), T0 + 26 * H)
        m = manifest(self.out)
        self.assertFalse([s for s in m["snapshots"] if s["house_id"] == 102])          # its snapshots expired
        self.assertEqual([h["house_id"] for h in m["history"]], [101, 102])            # its finished day is kept
        self.assertIn(102, {h["id"] for h in m["houses"]})
        self.assertEqual(scope(m, 102, "items")["status"], "missing")                  # and it is still reported
        later = T0 + 5 * 86_400_000
        run(self.out, Blizzard({101: HOUSES[101]}, {101: later}), later, history_days=2)
        m = manifest(self.out)
        self.assertNotIn(102, {h["id"] for h in m["houses"]})    # nothing of it is published any more

    def test_time_budget_is_reported_not_fatal(self):
        bz, clock = Blizzard(HOUSES, {101: T0, 102: T0}), Clock()
        orig = bz.__call__

        def slow(req, timeout):
            clock.t += 400
            return orig(req, timeout)
        a = fetch.Api("us", CLIENT_ID, SECRET, opener=slow, sleep=clock.sleep, clock=clock, deadline_s=1500)
        s = fetch.run(a, self.out, 1, 24, 400, now=lambda: T0)
        m = manifest(self.out)
        self.assertEqual(s["status"], "partial")
        self.assertEqual(scope(m, 102, "commodities")["last_error"], "DeadlineExceeded")
        self.assertEqual(scope(m, 101, "items")["status"], "ok")

    def test_old_manifest_without_health_is_upgraded(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        m = manifest(self.out)
        for k in ("health", "pipeline", "history_partial", "format_minor"):
            m.pop(k)
        m["items"].pop("missing")
        (self.out / "manifest.json").write_text(json.dumps(m))
        s = run(self.out, Blizzard(HOUSES, {101: T0 + H, 102: T0 + H}, plan={(102, "items"): http_error(500)}), T0 + H)
        m = manifest(self.out)
        e = scope(m, 102, "items")
        self.assertEqual((s["status"], e["status"], e["last_ok"], e["consecutive_failures"]), ("partial", "failing", T0, 1))
        self.assertEqual(len(m["snapshots"]), 7)

    def test_truncated_file_on_disk_is_dropped_and_fetched_again(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        victim = manifest(self.out)["snapshots"][0]
        p = self.out / victim["path"]
        p.write_bytes(p.read_bytes()[:10])                               # a clone or a killed run cut it short
        s = run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0 + 60_000)
        self.assertEqual(s["new_snapshots"], 1)
        for x in manifest(self.out)["snapshots"]:
            raw = gzip.decompress((self.out / x["path"]).read_bytes())
            self.assertEqual(hashlib.sha256(raw).hexdigest(), x["sha256"])

    def test_missing_last_modified_does_not_duplicate(self):
        run(self.out, Blizzard(HOUSES, {101: None, 102: T0}), T0)
        s = run(self.out, Blizzard(HOUSES, {101: None, 102: T0}), T0 + H)
        self.assertEqual(s["new_snapshots"], 0)
        bz = Blizzard(HOUSES, {101: None, 102: T0})
        bz.payload[(101, "items")] = auctions(101, "items", n=4)
        self.assertEqual(run(self.out, bz, T0 + 2 * H)["new_snapshots"], 1)


# ── manifest contract ───────────────────────────────────────────────────────────────────────
class ManifestContractTests(Tmp):
    def test_format_1_0_keys_are_unchanged(self):
        for h in range(0, 30):                                           # one finished day, one in progress
            t = T0 + h * H
            run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        m = manifest(self.out)
        self.assertEqual(m["format"], 1)
        for k, typ in LEGACY_TOP.items():
            self.assertIsInstance(m[k], typ, k)
        for s in m["snapshots"]:
            self.assertEqual({k: type(v) for k, v in s.items()}, LEGACY_SNAPSHOT)
            self.assertRegex(s["path"], rf"^snapshots/{s['house_id']}/{s['scope']}-{s['last_modified']}\.json\.gz$")
            self.assertRegex(s["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(m["history"])
        for h in m["history"]:
            self.assertEqual({k: type(v) for k, v in h.items()}, LEGACY_HISTORY)
        self.assertEqual({"path", "count", "sha256", "pending"} - m["items"].keys(), set())
        # additions are optional keys only
        self.assertEqual(set(m) - set(LEGACY_TOP), {"format_minor", "health", "pipeline", "history_partial"})
        self.assertEqual(m["format_minor"], fetch.FORMAT_MINOR)

    def test_attribution_and_retention_are_published(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0, keep_hours=24, history_days=30)
        m = manifest(self.out)
        self.assertIn("Blizzard Battle.net API", m["attribution"])
        self.assertIn("Not affiliated with or endorsed by Blizzard", m["attribution"])
        self.assertEqual((m["keep_hours"], m["history_days"]), (24, 30))

    def test_pipeline_names_the_rules_in_use(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        p = manifest(self.out)["pipeline"]
        src = (Path(fetch.__file__).parent / "lifecycle.py").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(p["lifecycle_sha256"], hashlib.sha256(src).hexdigest())
        self.assertEqual((p["demand_version"], p["history_format"], p["fetcher"]),
                         (fetch.lifecycle.VERSION, fetch.HISTORY_FORMAT, fetch.FETCHER_VERSION))

    def test_every_listed_file_matches_its_checksum(self):
        for h in range(0, 30):
            t = T0 + h * H
            run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        m = manifest(self.out)
        for e in m["snapshots"] + m["history"]:
            data = (self.out / e["path"]).read_bytes()
            self.assertEqual(len(data), e["bytes"])
            self.assertEqual(hashlib.sha256(gzip.decompress(data)).hexdigest(), e["sha256"])
        raw = gzip.decompress((self.out / "items.json.gz").read_bytes())
        self.assertEqual(hashlib.sha256(raw).hexdigest(), m["items"]["sha256"])
        on_disk = {p.relative_to(self.out).as_posix() for p in self.out.rglob("*.json.gz")}
        listed = {e["path"] for e in m["snapshots"] + m["history"]} | {"items.json.gz"}
        self.assertEqual({p for p in on_disk if not p.startswith("history/partial/")}, listed)   # nothing unlisted
        self.assertFalse(list(self.out.rglob("*.tmp")))

    def test_publishing_is_deterministic(self):
        outs = []
        for _ in range(2):
            d = tempfile.TemporaryDirectory()
            self.addCleanup(d.cleanup)
            for h in range(0, 28):
                t = T0 + h * H
                run(d.name, Blizzard(HOUSES, {101: t, 102: t}, items={2770: {"name": "Copper Ore"}}), t + 60_000)
            outs.append({p.relative_to(d.name).as_posix(): p.read_bytes() for p in Path(d.name).rglob("*") if p.is_file()})
        self.assertEqual(outs[0].keys(), outs[1].keys())
        for k in outs[0]:
            self.assertEqual(outs[0][k], outs[1][k], k)
        m = json.loads(outs[0]["manifest.json"])
        self.assertEqual(m["snapshots"], sorted(m["snapshots"], key=lambda s: (s["last_modified"], s["house_id"], s["scope"])))
        self.assertEqual(m["houses"], sorted(m["houses"], key=lambda h: h["id"]))
        self.assertEqual(m["health"]["scopes"], sorted(m["health"]["scopes"], key=lambda e: (e["house_id"], e["scope"])))


# ── retention ───────────────────────────────────────────────────────────────────────────────
class RetentionTests(Tmp):
    def test_snapshots_older_than_keep_hours_are_deleted(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0, keep_hours=24)
        run(self.out, Blizzard(HOUSES, {101: T0 + 25 * H, 102: T0 + 25 * H}), T0 + 25 * H, keep_hours=24)
        m = manifest(self.out)
        self.assertTrue(all(s["last_modified"] >= T0 + H for s in m["snapshots"]))
        self.assertEqual(len(list((self.out / "snapshots").rglob("*.json.gz"))), 4)

    def test_history_older_than_history_days_is_deleted(self):
        for d in range(0, 6):
            t = T0 + d * DAY
            run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000, history_days=3)
        m = manifest(self.out)
        today = (T0 + 5 * DAY) // DAY
        self.assertTrue(m["history"])
        self.assertTrue(all(h["day"] >= today - 3 for h in m["history"]))
        days_on_disk = {int(p.name.split(".")[0]) for p in (self.out / "history").rglob("*.json.gz")}
        self.assertTrue(all(d >= today - 3 for d in days_on_disk))


# ── daily history ───────────────────────────────────────────────────────────────────────────
class HistoryTests(Tmp):
    def test_day_in_progress_then_finished_once(self):
        day = T0 // DAY
        for h in range(0, 6):                                    # 16:00..21:00 of the day
            t = T0 + h * H
            run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        m = manifest(self.out)
        self.assertEqual(m["history"], [])                       # nothing finished yet
        self.assertEqual(m["history_partial"], [{"house_id": 101, "day": day, "snapshots": 12},
                                                {"house_id": 102, "day": day, "snapshots": 12}])
        t = (day + 1) * DAY + 2 * H                              # 02:00 next day: inside the grace period
        run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        self.assertEqual(manifest(self.out)["history"], [])
        t = (day + 1) * DAY + 4 * H                              # after the grace period: folded
        run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        m = manifest(self.out)
        self.assertEqual([(h["house_id"], h["day"], h["snapshots"]) for h in m["history"]], [(101, day, 12), (102, day, 12)])
        self.assertEqual({p["day"] for p in m["history_partial"]}, {day + 1})
        self.assertFalse((self.out / f"history/partial/101/{day}.json.gz").exists())
        first = {h["path"]: h["sha256"] for h in m["history"]}
        doc = json.loads(gzip.decompress((self.out / m["history"][0]["path"]).read_bytes()))
        self.assertEqual((doc["format"], doc["house_id"], doc["day"], doc["fields"]), (1, 101, day, fetch.DAY_FIELDS))
        self.assertEqual(doc["demand2_fields"], fetch.lifecycle.FIELDS)
        self.assertEqual(list(doc["items"]), sorted(doc["items"]))
        # a finished day is never rewritten: same sha afterwards
        t += H
        run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        self.assertEqual({h["path"]: h["sha256"] for h in manifest(self.out)["history"]}, first)

    def test_unreadable_day_in_progress_is_rebuilt_and_reported(self):
        day = T0 // DAY
        for h in range(0, 3):
            t = T0 + h * H
            run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        p = self.out / f"history/partial/101/{day}.json.gz"
        good = json.loads(gzip.decompress(p.read_bytes()))
        p.write_bytes(p.read_bytes()[:20])
        t = T0 + 3 * H
        s = run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t + 60_000)
        m = manifest(self.out)
        self.assertEqual(s["status"], "ok")                      # fetching itself was fine
        self.assertTrue(any("day in progress unreadable" in e for e in m["errors"]))
        again = json.loads(gzip.decompress(p.read_bytes()))
        self.assertEqual(len(again["snaps"]), 8)                 # rebuilt from the snapshots still kept
        self.assertEqual({k: v[:3] for k, v in again["items"].items()}, {k: v[:3] for k, v in good["items"].items()})

    def test_a_day_with_no_readable_snapshot_is_not_published(self):
        day = T0 // DAY
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        p = self.out / f"history/partial/101/{day}.json.gz"
        p.write_bytes(gzip.compress(json.dumps({"day": day, "house_id": 101, "snaps": [], "items": {}, "demand2": {}}).encode()))
        t = (day + 2) * DAY                                      # the kept snapshots have expired by now
        run(self.out, Blizzard(HOUSES, {101: t, 102: t}), t)
        hist = manifest(self.out)["history"]
        self.assertEqual([(h["house_id"], h["day"]) for h in hist], [(102, day)])     # 101's day is a visible gap

    def test_history_failure_does_not_cost_the_snapshots(self):
        run(self.out, Blizzard(HOUSES, {101: T0, 102: T0}), T0)
        with mock.patch.object(fetch, "update_history", side_effect=MemoryError("boom")):
            s = run(self.out, Blizzard(HOUSES, {101: T0 + H, 102: T0 + H}), T0 + H)
        m = manifest(self.out)
        self.assertEqual((s["status"], s["new_snapshots"], m["health"]["history"]), ("partial", 4, "MemoryError"))


# ── item metadata ───────────────────────────────────────────────────────────────────────────
class ItemTests(Tmp):
    def test_unknown_items_stay_unknown(self):
        bz = Blizzard(HOUSES, {101: T0, 102: T0}, items={
            2770: {"name": "Copper Ore", "quality": {"type": "COMMON"}, "sell_price": 5, "level": 10,
                   "item_class": {"id": 7}, "item_subclass": {"id": 7}},
            2771: {"name": ["not", "text"], "quality": "COMMON", "sell_price": -4, "level": "ten"}})
        run(self.out, bz, T0)
        items = json.loads(gzip.decompress((self.out / "items.json.gz").read_bytes()))
        self.assertEqual(items["2770"], {"name": "Copper Ore", "quality": 1, "level": 10, "required_level": None,
                                         "sell_price": 5, "source": "blizzard_static_forever", "fetched_at": T0,
                                         "class": 7, "subclass": 7})
        # values in an unexpected shape become unknown (None), never a guess
        self.assertEqual({k: items["2771"][k] for k in ("name", "quality", "sell_price", "level")},
                         {"name": None, "quality": None, "sell_price": None, "level": None})
        # in neither Forever's nor Retail's static data: recorded as missing, with no name and no price
        self.assertEqual(items["2772"], {"missing": True, "fetched_at": T0})
        m = manifest(self.out)
        self.assertEqual(m["items"]["missing"], sum(1 for v in items.values() if v.get("missing")))
        self.assertGreater(m["items"]["missing"], 0)

    def test_missing_items_are_asked_again_after_the_ttl(self):
        bz = Blizzard(HOUSES, {101: T0, 102: T0})
        run(self.out, bz, T0)
        n = bz.calls.count("item")
        bz2 = Blizzard(HOUSES, {101: T0, 102: T0})
        run(self.out, bz2, T0 + H)
        self.assertEqual(bz2.calls.count("item"), 0)             # not hammered every hour
        later = T0 + fetch.ITEM_TTL_MS + H
        bz3 = Blizzard(HOUSES, {101: later, 102: later}, items={2772: {"name": "Tin Ore"}})
        run(self.out, bz3, later)
        self.assertEqual(bz3.calls.count("item"), n - 1)         # 2772 is found in Forever's data now: one request
        items = json.loads(gzip.decompress((self.out / "items.json.gz").read_bytes()))
        self.assertEqual(items["2772"]["name"], "Tin Ore")

    def test_item_trouble_never_aborts_the_run(self):
        bz = Blizzard(HOUSES, {101: T0, 102: T0}, plan={"item": b"<html>oops</html>"})
        s = run(self.out, bz, T0)
        m = manifest(self.out)
        self.assertEqual((s["status"], s["new_snapshots"], s["items_fetched"]), ("ok", 4, 0))
        self.assertEqual((m["items"]["pending"], m["items"]["missing"]), (6, 0))     # still to do, not marked missing
        self.assertTrue(any(e.startswith("item ") for e in m["errors"]))
        self.assertLessEqual(len(m["errors"]), fetch.MAX_ERRORS)


# ── secrets ─────────────────────────────────────────────────────────────────────────────────
class SecretTests(Tmp):
    def _run_main(self, bz, extra_env=None):
        clock = Clock()
        real = fetch.Api

        def fake_api(region, cid, sec, **kw):
            return real(region, cid, sec, opener=bz, sleep=clock.sleep, clock=clock)
        summary = self.out.parent / "summary.md"
        env = {"BLIZZARD_CLIENT_ID": CLIENT_ID, "BLIZZARD_CLIENT_SECRET": SECRET, "GITHUB_STEP_SUMMARY": str(summary),
               **(extra_env or {})}
        so, se = io.StringIO(), io.StringIO()
        with mock.patch.object(fetch, "Api", fake_api), mock.patch.dict(os.environ, env), \
                mock.patch("sys.argv", ["fetch.py", "--out", str(self.out)]), \
                mock.patch.object(fetch, "now_ms", lambda: T0), \
                contextlib.redirect_stdout(so), contextlib.redirect_stderr(se):
            rc = fetch.main()
        text = so.getvalue() + se.getvalue() + (summary.read_text() if summary.exists() else "")
        if (self.out / "manifest.json").exists():
            text += (self.out / "manifest.json").read_text()
        return rc, text

    def assert_clean(self, text):
        basic = __import__("base64").b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
        for s in (SECRET, TOKEN, CLIENT_ID, basic):
            self.assertNotIn(s, text)

    def test_exit_codes(self):
        rc, text = self._run_main(Blizzard(HOUSES, {101: T0, 102: T0}))
        self.assertEqual(rc, 0)
        self.assertIn("### Snapshot round: ok", text)
        rc, text = self._run_main(Blizzard(HOUSES, {101: T0 + H, 102: T0 + H}, plan={(101, "items"): http_error(500)}))
        self.assertEqual(rc, 0)                                  # partial: reported, not a failed job
        self.assertIn("::warning::1 house scope(s) failed", text)
        self.assertIn("`101/items: HTTP500 x1`", text)
        down = {k: http_error(500) for k in ((101, "items"), (101, "commodities"), (102, "items"), (102, "commodities"))}
        rc, text = self._run_main(Blizzard(HOUSES, {}, plan=down))
        self.assertEqual(rc, 1)                                  # everything failed
        self.assertIn("::error::nothing could be fetched", text)

    def test_missing_credentials(self):
        so, se = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"BLIZZARD_CLIENT_ID": "x"}), mock.patch("sys.argv", ["fetch.py", "--out", str(self.out)]), \
                contextlib.redirect_stdout(so), contextlib.redirect_stderr(se):
            os.environ.pop("BLIZZARD_CLIENT_SECRET", None)
            self.assertEqual(fetch.main(), 2)
        self.assertIn("Missing BLIZZARD_CLIENT_SECRET", se.getvalue())

    def test_nothing_secret_reaches_logs_summary_or_manifest(self):
        leaky = urllib.error.URLError(f"proxy said: Authorization: Bearer {TOKEN} client_secret={SECRET} id={CLIENT_ID}")
        plan = {(101, "items"): leaky, (102, "commodities"): http_error(503), "item": RuntimeError(f"boom {SECRET}")}
        rc, text = self._run_main(Blizzard(HOUSES, {101: T0, 102: T0}, plan=plan))
        self.assertEqual(rc, 0)
        self.assertIn("NetworkError", text)
        self.assert_clean(text)
        # a fatal error (first run, index down) is reported scrubbed, with no traceback
        with tempfile.TemporaryDirectory() as d:
            self.out = Path(d) / "data"
            rc, text = self._run_main(Blizzard(HOUSES, {}, plan={"index": urllib.error.URLError(f"x {SECRET} {TOKEN}")}))
            self.assertEqual(rc, 1)
            self.assertIn("::error::snapshot round failed", text)
            self.assertNotIn("Traceback", text)
            self.assert_clean(text)

    def test_error_text_is_bounded_and_single_line(self):
        a = api(Blizzard(HOUSES, {}))
        out = a.scrub("line one\nline two " + "x" * 5000)
        self.assertLessEqual(len(out), fetch.ERROR_TEXT_MAX)
        self.assertNotIn("\n", out)


# ── numbers: pinned so a change to the published statistics is always a deliberate one ──────
class StatsContractTests(unittest.TestCase):
    def test_snapshot_stats_vectors(self):
        self.assertIsNone(fetch.snapshot_stats([]))
        self.assertIsNone(fetch.snapshot_stats([(0, 5), (None, 1)]))             # no priced listing: no numbers
        self.assertEqual(fetch.snapshot_stats([(100, 1)]), [100, 100, 100, 100, 100, 100, 1, 1, 0, 1])
        for rows, want in STATS_VECTORS:
            self.assertEqual(fetch.snapshot_stats(rows), want, rows)

    def test_fold_day_vectors(self):
        for stats, want in FOLD_VECTORS:
            self.assertEqual(fetch.fold_day(stats), want, stats)

    def test_parse_house_skips_what_it_cannot_read(self):
        raw = json.dumps({"auctions": [
            {"id": 1, "item": {"id": 10}, "quantity": 2, "unit_price": 50, "time_left": "LONG"},
            {"id": 2, "item": {"id": 10}, "quantity": 4, "buyout": 402, "time_left": "SHORT"},
            {"id": 3, "item": {"id": 11}, "quantity": 1, "bid": 5},                      # bid only: no buyout price
            {"id": "x", "item": {"id": 10}, "quantity": 1, "unit_price": 1},
            {"id": 5, "item": {"id": 0}, "quantity": 1, "unit_price": 1},
            {"id": 6, "item": None, "quantity": 1}, "junk"]}).encode()
        listings, refs = fetch.parse_house(raw)
        self.assertEqual(listings, {"10": [(50, 2), (100, 4)]})
        self.assertEqual(refs, {"bz:1": ("10", 2, 50, "LONG"), "bz:2": ("10", 4, 100, "SHORT"),
                                "bz:3": ("11", 1, None, "UNKNOWN")})
        self.assertEqual(fetch.parse_house(b"not json"), ({}, {}))


# Computed with the rules Gold Intel 0.19.0 uses (market/stats.py, market/history.py; the app's own
# parity tests compare the two implementations on random data). Median: midpoint on an exact even
# split, copper rounded half up; two listings: kept when within 10x of each other.
STATS_VECTORS = [
    ([(100, 1), (300, 1)],
     [100, 100, 200, 200, 300, 100, 2, 2, 0, 1]),
    ([(100, 1), (100000, 1)],
     [100, 100, 50050, 50050, 100000, 100, 2, 2, 2, 1]),
    ([(100, 2), (101, 2)],
     [100, 100, 101, 100, 101, 100, 4, 2, 0, 1]),
    ([(5, 1), (6, 1), (7, 2)],
     [5, 5, 7, 6, 7, 5, 4, 3, 0, 1]),
    ([(1000, 10), (1050, 5), (20, 1), (40000, 2)],
     [20, 1000, 1000, 5293, 40000, 1000, 18, 4, 2, 0]),
    ([(250, 3), (250, 3), (250, 3), (9999, 1)],
     [250, 250, 250, 1225, 9999, 250, 10, 4, 1, 0]),
    ([(3, 1), (4, 1)],
     [3, 3, 4, 4, 4, 3, 2, 2, 0, 1]),
    ([(189, 30), (379120, 24), (9004, 21), (379120, 25), (9004, 22), (9478, 25), (9951, 28)],
     [189, 189, 9478, 111345, 379120, 9004, 175, 7, 3, 0]),
    ([(6683, 29), (6683, 6), (6046, 29), (6683, 24), (127, 23)],
     [127, 127, 6683, 5158, 6683, 6046, 111, 5, 1, 0]),
    ([(59640, 13), (29, 27), (1416, 14), (1416, 30), (1565, 14), (1565, 15)],
     [29, 29, 1416, 7821, 59640, 1416, 113, 6, 2, 0]),
    ([(18930, 29), (19876, 13), (17983, 2)],
     [17983, 18930, 18930, 19166, 19876, 18659, 44, 3, 0, 0]),
    ([(1960, 17), (1960, 19), (2058, 18), (1862, 17)],
     [1862, 1862, 1960, 1961, 2058, 1862, 71, 4, 0, 0]),
]
FOLD_VECTORS = [
    ([[100, 100, 200, 200, 300, 100, 2, 2, 0, 1], [100, 100, 50050, 50050, 100000, 100, 2, 2, 2, 1]],
     [100, 100, 25125, 25125, 100000, 100, 2, 2, 2, 2, 1]),
    ([[100, 100, 101, 100, 101, 100, 4, 2, 0, 1], [5, 5, 7, 6, 7, 5, 4, 3, 0, 1], [20, 1000, 1000, 5293, 40000, 1000, 18, 4, 2, 0], [250, 250, 250, 1225, 9999, 250, 10, 4, 1, 0]],
     [5, 175, 176, 663, 40000, 175, 9, 3, 4, 3, 1]),
    ([[3, 3, 4, 4, 4, 3, 2, 2, 0, 1], [189, 189, 9478, 111345, 379120, 9004, 175, 7, 3, 0], [127, 127, 6683, 5158, 6683, 6046, 111, 5, 1, 0], [29, 29, 1416, 7821, 59640, 1416, 113, 6, 2, 0], [17983, 18930, 18930, 19166, 19876, 18659, 44, 3, 0, 0], [1862, 1862, 1960, 1961, 2058, 1862, 71, 4, 0, 0]],
     [3, 158, 4322, 6490, 379120, 3954, 86, 4, 6, 6, 0]),
    ([[100, 100, 200, 200, 300, 100, 2, 2, 0, 1]],
     [100, 100, 200, 200, 300, 100, 2, 2, 1, 0, 1]),
]


if __name__ == "__main__":
    unittest.main()
