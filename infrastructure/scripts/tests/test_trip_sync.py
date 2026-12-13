"""Regression tests for trip_route.py and sync-trip-docs.sh.

Synthetic data only; no network: OSRM is a local fake server and the "GitHub"
remote is a local bare repo.

    python3 -m unittest discover -s infrastructure/scripts/tests -v
"""
from __future__ import annotations

import copy
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import trip_route  # noqa: E402

SYNC = SCRIPTS / "sync-trip-docs.sh"

GOOD = {
    "start_date": "2030-05-01",
    "waypoints": [
        {"day": 0, "kind": "start", "name": "Alpha", "lat": 40.0, "lon": -100.0},
        {"day": 1, "kind": "hike", "name": "Trail", "lat": 40.5, "lon": -99.5},
        {"day": 1, "kind": "magnet", "name": "Shop", "lat": 40.6, "lon": -99.4, "route": False},
        {"day": 1, "kind": "overnight", "name": "Bravo", "lat": 41.0, "lon": -99.0},
        {"day": 2, "kind": "overnight", "name": "Charlie", "lat": 42.0, "lon": -98.0,
         "status": "booked", "link": "https://example.com/x"},
    ],
}


class FakeOSRM:
    """Local stand-in for router.project-osrm.org. mode: ok | fail | huge | badgeo."""

    def __init__(self):
        self.mode, self.calls, self.huge_points = "ok", 0, 120_000
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.calls += 1
                if outer.mode == "fail":
                    self.send_response(503); self.end_headers(); return
                pts = [[float(x) for x in p.split(",")]
                       for p in self.path.split("/driving/")[1].split("?")[0].split(";")]
                if outer.mode == "huge":   # very long, dense, winding road
                    (x1, y1), (x2, y2) = pts[0], pts[-1]
                    n = outer.huge_points
                    pts = [[x1 + (x2 - x1) * i / n,
                            y1 + (y2 - y1) * i / n + 0.05 * math.sin(i / 50)]
                           for i in range(n + 1)]
                if outer.mode == "badgeo":
                    pts = [[500, 500], [1, 1]]
                body = json.dumps({"code": "Ok", "routes": [{
                    "distance": 1000.0, "duration": 600.0,
                    "geometry": {"type": "LineString", "coordinates": pts}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/route/v1/driving/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ValidateTests(unittest.TestCase):
    def check(self, mutate, fragment):
        d = copy.deepcopy(GOOD)
        mutate(d)
        with self.assertRaises(trip_route.Invalid) as cm:
            trip_route.validate(d)
        self.assertIn(fragment, str(cm.exception))

    def test_good(self):
        trip_route.validate(copy.deepcopy(GOOD))

    def test_rejections(self):
        w = lambda i, **kw: (lambda d: d["waypoints"][i].update(**kw))  # noqa: E731
        self.check(w(1, lng=1), "unknown key")
        self.check(w(1, lat=95), "lat must")
        self.check(w(1, lat="40"), "lat must")
        self.check(w(1, lat=True), "lat must")
        self.check(w(1, kind="hotel"), "kind must")
        self.check(w(1, kind=["hike"]), "kind must")        # unhashable: no TypeError
        self.check(w(1, status={"a": 1}), "status must")
        self.check(w(1, link="javascript:alert(1)"), "link must")
        self.check(w(1, route="no"), "route must")
        self.check(lambda d: d["waypoints"].append(dict(d["waypoints"][3], name="X")),
                   "already has an overnight")
        self.check(lambda d: d["waypoints"].pop(0), "exactly one")
        self.check(lambda d: d.update(start_date="May 1"), "start_date")
        self.check(w(0, route=False), "always routed")       # start
        self.check(w(3, route=False), "always routed")       # overnight

    def test_strict_json(self):
        for text in ('{"start_date": "2030-05-01", "_x": NaN, "waypoints": []}',
                     '{"start_date": "2030-05-01", "waypoints": [{"lat": Infinity}]}'):
            with self.assertRaises(trip_route.Invalid):
                trip_route.loads_strict(text)


class ExitCodeTests(unittest.TestCase):
    """validate: 0 valid, 1 invalid content (rejected), 2 operational (retried)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def code(self, content=None, path=None):
        p = path or self.tmp / "w.json"
        if content is not None:
            p.write_text(content)
        return trip_route.main(["validate", str(p)])

    def test_codes(self):
        good = copy.deepcopy(GOOD)
        self.assertEqual(self.code(json.dumps(good)), 0)
        self.assertEqual(self.code('{"start_date": '), 1)                    # malformed
        good["_note"] = float("nan")
        self.assertEqual(self.code(json.dumps(good)), 1)                     # NaN
        self.assertEqual(self.code(path=self.tmp / "missing.json"), 2)      # unreadable
        self.assertEqual(self.code(path=self.tmp), 2)                       # a directory

    def test_unexpected_error_is_operational(self):
        orig = trip_route.validate
        trip_route.validate = lambda d: 1 / 0
        try:
            self.assertEqual(self.code(json.dumps(GOOD)), 2)
        finally:
            trip_route.validate = orig


class LegTests(unittest.TestCase):
    def test_legs(self):
        legs = trip_route.legs(GOOD)
        self.assertEqual([l["day"] for l in legs], [1, 2])
        # Day 1 routes through the hike, skips route:false, ends at overnight.
        self.assertEqual(legs[0]["coords"], [(40.0, -100.0), (40.5, -99.5), (41.0, -99.0)])
        self.assertEqual(legs[1]["coords"], [(41.0, -99.0), (42.0, -98.0)])

    def test_simplify_keeps_ends(self):
        pts = [[0, i / 100] for i in range(101)]
        self.assertEqual(trip_route._simplify(pts, 0.001), [[0, 0.0], [0, 1.0]])


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.osrm = FakeOSRM()
        trip_route.OSRM_URL = self.osrm.url
        trip_route.REQUEST_GAP_SECONDS = 0
        self.wp = self.tmp / "waypoints.json"
        self.wp.write_text(json.dumps(GOOD))
        self.out = self.tmp / "route.json"

    def tearDown(self):
        self.osrm.close()
        shutil.rmtree(self.tmp)

    def build(self):
        return trip_route.build_route(self.wp, self.out, self.tmp)

    def test_complete_then_cached(self):
        self.assertEqual(self.build(), 0)
        r = json.loads(self.out.read_text())
        self.assertTrue(r["complete"])
        self.assertEqual(len(r["legs"]), 2)
        self.assertEqual(self.osrm.calls, 2)
        self.assertEqual(self.build(), 0)          # unchanged: no requests
        self.assertEqual(self.osrm.calls, 2)

    def test_file_hash_matches_published_file(self):
        import hashlib
        self.build()
        r = json.loads(self.out.read_text())
        self.assertEqual(r["waypoints_file_sha256"],
                         hashlib.sha256(self.wp.read_bytes()).hexdigest())

    def test_failure_straight_line_and_retry_window(self):
        self.osrm.mode = "fail"
        self.assertEqual(self.build(), 1)
        r = json.loads(self.out.read_text())
        self.assertFalse(r["complete"])
        self.assertTrue(all("straight" in l for l in r["legs"]))
        calls = self.osrm.calls
        self.osrm.mode = "ok"
        self.build()                                # inside retry window
        self.assertEqual(self.osrm.calls, calls)
        att = self.tmp / "route-attempt.json"
        a = json.loads(att.read_text()); a["at"] -= trip_route.RETRY_SECONDS + 1
        att.write_text(json.dumps(a))
        self.assertEqual(self.build(), 0)
        self.assertTrue(json.loads(self.out.read_text())["complete"])

    def test_attempt_recorded_before_requests(self):
        # A run killed mid-way must still respect the retry window.
        orig = trip_route._osrm
        trip_route._osrm = lambda c: (_ for _ in ()).throw(KeyboardInterrupt())
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.build()
        finally:
            trip_route._osrm = orig
        self.assertTrue((self.tmp / "route-attempt.json").exists())
        self.build()
        self.assertEqual(self.osrm.calls, 0)

    def test_bad_geometry_rejected(self):
        self.osrm.mode = "badgeo"
        self.assertEqual(self.build(), 1)
        self.assertIn("error", json.loads(self.out.read_text())["legs"][0])

    def test_long_response_is_thinned_and_fast(self):
        self.osrm.mode = "huge"
        t0 = time.time()
        self.assertEqual(self.build(), 0)
        self.assertLess(time.time() - t0, 60)
        for leg in json.loads(self.out.read_text())["legs"]:
            self.assertLessEqual(len(leg["geometry"]), trip_route.MAX_SIMPLIFY_INPUT)

    def test_output_stays_under_api_limit(self):
        self.osrm.mode, self.osrm.huge_points = "huge", 20_000
        old = trip_route.MAX_OUTPUT_BYTES
        trip_route.MAX_OUTPUT_BYTES = 20_000       # force extra simplification
        try:
            self.assertEqual(self.build(), 0)
        finally:
            trip_route.MAX_OUTPUT_BYTES = old
        self.assertLessEqual(self.out.stat().st_size, 20_000)


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class SyncTests(unittest.TestCase):
    """End-to-end runs of sync-trip-docs.sh against a local bare repo."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.osrm = FakeOSRM()
        t = self.tmp
        git("init", "-q", "--bare", "-b", "main", "origin.git", cwd=t)
        git("clone", "-q", "origin.git", "work", cwd=t)
        w = t / "work"
        git("config", "user.email", "t@t", cwd=w)
        git("config", "user.name", "t", cwd=w)
        (w / "trip-tracker.md").write_text("# tracker v1\n")
        (w / "budget.md").write_text("# budget v1\n")
        (w / "waypoints.json").write_text(json.dumps(GOOD))
        self.commit("v1")
        git("clone", "-q", "origin.git", "checkout", cwd=t)
        (t / "key").write_text("dummy")            # local remote: ssh unused
        # git wrapper that can fail `cat-file blob` on demand.
        (t / "bin").mkdir()
        wrapper = t / "bin" / "git"
        wrapper.write_text('#!/bin/bash\n'
                           'if [ -e "$FAIL_CATFILE" ] && [[ " $* " == *" cat-file blob "* ]]; then exit 128; fi\n'
                           f'exec {shutil.which("git")} "$@"\n')
        wrapper.chmod(0o755)
        # python3 wrapper that can make the waypoints validator fail
        # operationally (exit 2) on demand.
        py = t / "bin" / "python3"
        py.write_text('#!/bin/bash\n'
                      'if [ -e "$FAIL_VALIDATE" ] && [[ " $* " == *" validate "* ]]; then exit 2; fi\n'
                      f'exec {shutil.which("python3")} "$@"\n')
        py.chmod(0o755)

    def tearDown(self):
        self.osrm.close()
        shutil.rmtree(self.tmp)

    def commit(self, msg):
        w = self.tmp / "work"
        git("add", "-A", cwd=w)
        git("commit", "-qm", msg, cwd=w)
        git("push", "-q", "origin", "main", cwd=w)

    def run_sync(self):
        t = self.tmp
        env = {"HOME": str(t), "PATH": f"{t / 'bin'}:/usr/bin:/bin",
               "TRIP_DOCS_REPO": str(t / "checkout"), "TRIP_DOCS_PUBLISH_DIR": str(t / "pub"),
               "TRIP_DOCS_STATE_DIR": str(t / "state"), "TRIP_DOCS_SSH_KEY": str(t / "key"),
               "TRIP_ROUTE_OSRM_URL": self.osrm.url, "FAIL_CATFILE": str(t / "fail-catfile"),
               "FAIL_VALIDATE": str(t / "fail-validate")}
        return subprocess.run(["bash", str(SYNC)], env=env, capture_output=True).returncode

    def pub(self, name):
        return (self.tmp / "pub" / name).read_text()

    def log(self):
        return (self.tmp / "state" / "sync.log").read_text()

    def test_publish_and_route(self):
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")
        self.assertTrue(json.loads(self.pub("route.json"))["complete"])
        for f in ("budget.md", "waypoints.json", "route.json"):
            self.assertEqual(oct((self.tmp / "pub" / f).stat().st_mode & 0o777), "0o600")

    def test_git_read_failure_never_publishes_empty_file(self):
        self.run_sync()
        (self.tmp / "work" / "budget.md").write_text("# budget v2\n")
        self.commit("v2")
        (self.tmp / "fail-catfile").touch()
        self.assertNotEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")   # untouched
        self.assertIn("will retry", self.log())
        self.assertFalse((self.tmp / "state" / "rejected-commit").exists())
        (self.tmp / "fail-catfile").unlink()
        self.assertEqual(self.run_sync(), 0)                       # retried
        self.assertEqual(self.pub("budget.md"), "# budget v2\n")
        self.assertEqual(list((self.tmp / "pub").glob(".*")), [])  # no temp files left

    def test_validator_operational_failure_is_retried_not_rejected(self):
        self.run_sync()
        (self.tmp / "work" / "budget.md").write_text("# budget v4\n")
        self.commit("v4")
        (self.tmp / "fail-validate").touch()
        self.assertNotEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")
        self.assertFalse((self.tmp / "state" / "rejected-commit").exists())
        (self.tmp / "fail-validate").unlink()
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v4\n")

    def test_invalid_waypoints_rejected_once(self):
        self.run_sync()
        d = copy.deepcopy(GOOD); d["waypoints"][1]["kind"] = "trail"
        (self.tmp / "work" / "waypoints.json").write_text(json.dumps(d))
        (self.tmp / "work" / "budget.md").write_text("# budget v3\n")
        self.commit("bad")
        self.assertNotEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")   # nothing published
        lines = self.log().count("rejected")
        self.run_sync()
        self.assertEqual(self.log().count("rejected"), lines)      # logged once

    def test_symlink_rejected(self):
        self.run_sync()
        b = self.tmp / "work" / "budget.md"
        b.unlink(); b.symlink_to("/etc/passwd")
        self.commit("symlink")
        self.assertNotEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")
        self.assertIn("not a regular file", self.log())

    def test_waypoints_removed_withdraws_map_data(self):
        self.run_sync()
        (self.tmp / "work" / "waypoints.json").unlink()
        self.commit("rm")
        self.assertEqual(self.run_sync(), 0)
        self.assertFalse((self.tmp / "pub" / "waypoints.json").exists())
        self.assertFalse((self.tmp / "pub" / "route.json").exists())


if __name__ == "__main__":
    unittest.main()
