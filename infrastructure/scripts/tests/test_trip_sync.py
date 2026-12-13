"""Regression tests for trip_route.py, trip_tracker.py and sync-trip-docs.sh.

Synthetic data only; no network: OSRM is a local fake server and the "GitHub"
remote is a local bare repo.

    python3 -m unittest discover -s infrastructure/scripts/tests -v
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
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


# --------------------------------------------------------------- tracker --

TRACKER = """# Test trip

## Working itinerary

|Day|Date (2030)|Start → overnight destination|Drive estimate|Dog hike / exercise|Lodging / status|
|---|---|---|---|---|---|
|1|Wed May 1|Alpha, OR → Lookout Point → Bravo, OR|TBD|Fern Trail · 2 mi; optional loop|Unbooked · planned|
|2|Thu May 2|Bravo, OR → Charlie, CA (pass through) → Delta or Echo, CA|TBD|Hike TBD|Booked · Airbnb|
|3|Fri May 3|Delta or Echo, CA → Foxtrot, NV (route TBD)|TBD|TBD|Unbooked · tentative|

|Date|Post-drive plan|
|---|---|
|Sat May 4|Unpack|

### Souvenir and memorable-stop tracker

|Date / day|Hike or place visited|Town / state|Magnet|Sticker|Memory / note|
|---|---|---|---|---|---|
|Day 3|Rock Shop|Foxtrot, NV|☑|☐|Got one|
|Thu May 2|Giant Spoon|TBD|☐|☐||
|Someday|Big Ball|Golf, NV|☐|☐||
|TBD|TBD|TBD|☐|☐|Plan as stops become specific|
"""

# Fake gazetteer: name -> (lat, lon). The route runs north to south.
PLACES = {
    "alpha, oregon": (45.0, -123.0), "bravo, oregon": (43.0, -124.0),
    "lookout point": (44.0, -123.9), "fern trail": (44.2, -123.8),
    "charlie, california": (42.0, -124.0), "delta, california": (40.0, -124.0),
    "foxtrot, nevada": (39.0, -119.0), "rock shop, foxtrot, nevada": (39.01, -119.01),
    "giant spoon": (41.0, -124.0),
}


def pinned(md: str) -> str:
    """The tracker with every place pinned (no lookups needed)."""
    for name, (lat, lon) in [("Alpha, OR", (45.0, -123.0)), ("Bravo, OR", (43.0, -124.0)),
                             ("Lookout Point", (44.0, -123.9)), ("Fern Trail", (44.2, -123.8)),
                             ("Charlie, CA", (42.0, -124.0)), ("Delta or Echo, CA", (40.0, -124.0)),
                             ("Foxtrot, NV (route TBD)", (39.0, -119.0)),
                             ("Rock Shop", (39.01, -119.01)), ("Giant Spoon", (41.0, -124.0))]:
        md = md.replace(name, f"{name} [{lat}, {lon}]")
    return md


class FakeNominatim:
    """Stand-in for nominatim.openstreetmap.org, honouring bounded viewboxes."""

    def __init__(self):
        self.fail, self.queries = False, []
        # name -> results ranked above the PLACES hit, as Nominatim ranks
        # Monterey County above Monterey: (lat, lon, addresstype, category).
        self.ahead = {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                from urllib.parse import parse_qs, urlparse
                q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                outer.queries.append(q)
                if outer.fail:
                    self.send_response(503); self.end_headers(); return
                hits = list(outer.ahead.get(q["q"].lower(), []))
                if q["q"].lower() in PLACES:
                    hits.append((*PLACES[q["q"].lower()], "town", "place"))
                if q.get("bounded") == "1":
                    x1, y1, x2, y2 = (float(x) for x in q["viewbox"].split(","))
                    hits = [h for h in hits if min(y1, y2) <= h[0] <= max(y1, y2)
                            and min(x1, x2) <= h[1] <= max(x1, x2)]
                hits = hits[:int(q.get("limit", "1"))]
                body = json.dumps([{"lat": str(a), "lon": str(b), "addresstype": k,
                                    "category": c} for a, b, k, c in hits]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/search"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


import trip_tracker  # noqa: E402


def kinds(places):
    return [(p.kind, p.name) for p in places]


class TrackerParseTests(unittest.TestCase):
    def test_parse(self):
        start, start_date, days, warnings = trip_tracker.parse(TRACKER)
        self.assertEqual(start.name, "Alpha, OR")
        self.assertEqual(start_date.isoformat(), "2030-05-01")
        self.assertEqual(sorted(days), [1, 2, 3])
        d1 = days[1]
        self.assertEqual(d1["overnight"].name, "Bravo, OR")
        self.assertEqual(kinds(d1["stops"]), [("stop", "Lookout Point")])
        self.assertEqual(kinds(d1["extras"]), [("hike", "Fern Trail")])
        self.assertEqual(d1["extras"][0].note, "2 mi; optional loop")
        d2 = days[2]
        self.assertEqual(d2["overnight"].name, "Delta, CA")            # "X or Y, ST"
        self.assertIn("or Echo, CA", d2["overnight"].note)
        self.assertEqual(d2["overnight"].status, "booked")
        self.assertEqual(kinds(d2["stops"]), [("stop", "Charlie, CA")])
        self.assertEqual(d2["stops"][0].note, "pass through")
        self.assertNotIn("hike", [p.kind for p in d2["extras"]])       # "Hike TBD"
        self.assertEqual(days[3]["overnight"].status, "planned")       # "Unbooked"
        self.assertEqual(days[3]["overnight"].note, "route TBD")
        magnets = [(d, p.name, p.note) for d in days for p in days[d]["extras"] if p.kind == "magnet"]
        self.assertIn((3, "Rock Shop, Foxtrot, NV", "Magnet collected"), magnets)
        self.assertIn((2, "Giant Spoon", None), magnets)              # matched by date
        self.assertTrue(any("Big Ball" in w for w in warnings))       # no usable day
        self.assertEqual(trip_tracker.Place("Alpha, OR", "stop", 1).query, "Alpha, Oregon")

    def test_pin(self):
        p = trip_tracker.Place("Lookout Point [44.25, -123.95] (viewpoint)", "stop", 1)
        self.assertEqual((p.name, p.pin, p.note), ("Lookout Point", (44.25, -123.95), "viewpoint"))

    def test_continuity_warning(self):
        md = TRACKER.replace("|2|Thu May 2|Bravo, OR", "|2|Thu May 2|Zulu, OR")
        self.assertTrue(any("Day 2 starts at 'Zulu, OR'" in w for w in trip_tracker.parse(md)[3]))

    def test_booked(self):
        for lodging, status in [("Booked · Airbnb", "booked"), ("Unbooked", "planned"),
                                ("Not booked yet", "planned"), ("no booking", "planned"),
                                ("Not yet booked", "planned"), ("Booked; no deposit", "booked")]:
            md = TRACKER.replace("Booked · Airbnb", lodging)
            self.assertEqual(trip_tracker.parse(md)[2][2]["overnight"].status, status, lodging)

    def test_bad_day_numbers_hold(self):
        for old, new, why in [("|2|Thu May 2|", "|two|Thu May 2|", "day 'two'"),
                              ("|3|Fri May 3|", "|99|Fri May 3|", "expected Day 3"),
                              ("|3|Fri May 3|", "|2|Fri May 3|", "listed twice"),
                              ("|1|Wed May 1|", "|0|Wed May 1|", "expected Day 1")]:
            with self.assertRaises(trip_tracker.Hold, msg=new) as cm:
                trip_tracker.parse(TRACKER.replace(old, new))
            self.assertIn(why, str(cm.exception))

    def test_out_of_order_rows_hold(self):
        lines = TRACKER.splitlines(keepends=True)
        i2 = next(i for i, l in enumerate(lines) if l.startswith("|2|"))
        lines[i2], lines[i2 + 1] = lines[i2 + 1], lines[i2]          # rows 1, 3, 2
        with self.assertRaises(trip_tracker.Hold) as cm:
            trip_tracker.parse("".join(lines))
        self.assertIn("Day 3 comes after Day 1", str(cm.exception))

    def test_dates_out_of_step_hold(self):
        with self.assertRaises(trip_tracker.Hold) as cm:
            trip_tracker.parse(TRACKER.replace("|3|Fri May 3|", "|3|Fri May 10|"))
        self.assertIn("Day 3 is dated", str(cm.exception))

    def test_blank_line_inside_itinerary_holds(self):
        for gap in ("\n", "\n\n", "\n   \n"):
            md = TRACKER.replace("Airbnb|\n|3|", "Airbnb|\n" + gap + "|3|")
            self.assertNotEqual(md, TRACKER)
            with self.assertRaises(trip_tracker.Hold, msg=repr(gap)) as cm:
                trip_tracker.parse(md)
            self.assertIn("cut short by a blank line", str(cm.exception))
        # A separate table after a blank line (with its own header) is fine.
        self.assertEqual(len(trip_tracker.parse(TRACKER)[2]), 3)

    def test_escaped_pipe(self):
        md = TRACKER.replace("Fern Trail · 2 mi", r"Fern \| Moss Trail · 2 mi")
        _, _, days, _ = trip_tracker.parse(md)
        self.assertEqual(days[1]["extras"][0].name, "Fern | Moss Trail")
        self.assertEqual(days[1]["overnight"].status, "planned")       # columns not shifted

    def test_limits(self):
        many = " → ".join(f"Stop {i}" for i in range(20))
        md = TRACKER.replace("Lookout Point", many)
        _, _, days, warnings = trip_tracker.parse(md)
        self.assertEqual(len(days[1]["stops"]), trip_tracker.MAX_STOPS_PER_DAY)
        self.assertEqual(days[1]["overnight"].name, "Bravo, OR")
        self.assertTrue(any("first 12 stops" in w for w in warnings))
        rows = "".join(f"|Day 1|Shop {i}|TBD|☐|☐||\n" for i in range(150))
        md = TRACKER.replace("|TBD|TBD|TBD|", rows + "|TBD|TBD|TBD|")
        _, _, days, warnings = trip_tracker.parse(md)
        self.assertLessEqual(len(days[1]["stops"]) + len(days[1]["extras"]),
                             trip_tracker.MAX_STOPS_PER_DAY)

    def test_query_rules(self):
        P = trip_tracker.Place
        self.assertIsNone(P("Cape Perpetua", "stop", 1).query_problem())
        self.assertIn("street address", P("330 Elm Road, Concord, NH", "stop", 1).query_problem())
        self.assertIsNotNone(P("Home 123 Main St, OR", "stop", 1).query_problem())
        self.assertIsNotNone(P("x" * 101, "stop", 1).query_problem())
        self.assertIsNotNone(P("Spot <script>", "stop", 1).query_problem())

    def test_no_itinerary_holds(self):
        with self.assertRaises(trip_tracker.Hold):
            trip_tracker.parse("# nothing here\n")

    def test_no_dates_holds(self):
        with self.assertRaises(trip_tracker.Hold):
            trip_tracker.parse(TRACKER.replace("Date (2030)", "Date"))


class TrackerGenerateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.nom = FakeNominatim()
        self.saved = {k: getattr(trip_tracker, k) for k in
                      ("NOMINATIM_URL", "REQUEST_GAP_SECONDS", "GEOCODE_ENABLED")}
        trip_tracker.NOMINATIM_URL = self.nom.url
        trip_tracker.REQUEST_GAP_SECONDS = 0
        self.md = self.tmp / "trip-tracker.md"
        self.md.write_text(TRACKER)
        self.out = self.tmp / "waypoints.json"
        self.status_file = self.tmp / "waypoints-status.json"

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(trip_tracker, k, v)
        self.nom.close()
        shutil.rmtree(self.tmp)

    def gen(self):
        rc = trip_tracker.run(self.md, self.out, self.tmp)
        return rc, json.loads(self.out.read_text()) if self.out.exists() else None

    def status(self):
        return json.loads(self.status_file.read_text())

    def test_generate(self):
        rc, doc = self.gen()
        self.assertEqual(rc, 0)
        trip_route.validate(doc)
        self.assertNotIn("_warnings", doc)
        wps = [(w["day"], w["kind"], w["name"]) for w in doc["waypoints"]]
        # Day 1: the hike is fitted in where it adds the least distance.
        self.assertEqual(wps[:4], [(0, "start", "Alpha, OR"), (1, "hike", "Fern Trail"),
                                   (1, "stop", "Lookout Point"), (1, "overnight", "Bravo, OR")])
        self.assertIn((3, "magnet", "Rock Shop, Foxtrot, NV"), wps)
        self.assertEqual(doc["start_date"], "2030-05-01")
        # Places without a state are searched only near the day's route.
        lookout = next(q for q in self.nom.queries if q["q"] == "Lookout Point")
        self.assertEqual(lookout.get("bounded"), "1")
        self.assertTrue(all(q.get("countrycodes") == "us" for q in self.nom.queries))
        st = self.status()
        self.assertIsNone(st["held"])
        self.assertTrue(any("Big Ball" in w for w in st["warnings"]))

    def test_written_stop_order_kept(self):
        # Mid Spot is south of Lookout Point but is written first: order kept.
        self.md.write_text(TRACKER.replace("→ Lookout Point →",
                                           "→ Mid Spot [43.5, -123.5] → Lookout Point →"))
        _, doc = self.gen()
        names = [w["name"] for w in doc["waypoints"] if w["kind"] == "stop" and w["day"] == 1]
        self.assertEqual(names, ["Mid Spot", "Lookout Point"])

    def test_missing_optional_stop_is_a_warning(self):
        self.md.write_text(TRACKER.replace("Lookout Point", "Nowhere Point"))
        rc, doc = self.gen()
        self.assertEqual(rc, 0)
        self.assertNotIn("Nowhere Point", [w["name"] for w in doc["waypoints"]])
        self.assertTrue(any("'Nowhere Point' left off" in w for w in self.status()["warnings"]))

    def test_malformed_day_holds_last_map(self):
        self.gen()
        before = self.out.read_text()
        self.md.write_text(TRACKER.replace("|2|Thu May 2|", "|two|Thu May 2|"))
        self.gen()
        self.assertEqual(self.out.read_text(), before)
        self.assertIn("day 'two'", self.status()["held"])

    def test_blank_line_truncation_holds_last_map(self):
        self.gen()
        before = self.out.read_text()
        self.md.write_text(TRACKER.replace("Airbnb|\n|3|", "Airbnb|\n\n|3|"))
        self.gen()
        self.assertEqual(self.out.read_text(), before)
        self.assertIn("cut short by a blank line", self.status()["held"])

    def test_out_of_order_holds_last_map(self):
        self.gen()
        before = self.out.read_text()
        lines = TRACKER.splitlines(keepends=True)
        i2 = next(i for i, l in enumerate(lines) if l.startswith("|2|"))
        lines[i2], lines[i2 + 1] = lines[i2 + 1], lines[i2]
        self.md.write_text("".join(lines))
        self.gen()
        self.assertEqual(self.out.read_text(), before)
        self.assertIn("in order", self.status()["held"])

    def test_viewbox_is_coarse(self):
        self.gen()
        box = next(q for q in self.nom.queries if q["q"] == "Lookout Point")["viewbox"]
        self.assertTrue(all(re.fullmatch(r"-?\d+\.\d", v) for v in box.split(",")), box)

    def test_missing_overnight_holds_last_map(self):
        self.gen()
        before = self.out.read_text()
        self.md.write_text(TRACKER.replace("Bravo, OR", "Nowhere, OR"))
        self.assertEqual(self.gen()[0], 0)
        self.assertEqual(self.out.read_text(), before)
        self.assertIn("Day 1's overnight 'Nowhere, OR'", self.status()["held"])

    def test_pinned_place_is_not_looked_up(self):
        self.md.write_text(TRACKER.replace("Lookout Point", "Secret Spot [44.1, -123.7]"))
        _, doc = self.gen()
        spot = next(w for w in doc["waypoints"] if w["name"] == "Secret Spot")
        self.assertEqual((spot["lat"], spot["lon"]), (44.1, -123.7))
        self.assertFalse(any("Secret" in q["q"] for q in self.nom.queries))

    def test_area_results_skipped(self):
        # The county is ranked first; the town after it is the one used.
        self.nom.ahead["bravo, oregon"] = [(44.5, -122.0, "county", "boundary")]
        self.nom.ahead["only an area"] = [(44.1, -123.8, "region", "place")]
        self.md.write_text(TRACKER.replace("Lookout Point", "Only An Area"))
        _, doc = self.gen()
        bravo = next(w for w in doc["waypoints"] if w["name"] == "Bravo, OR")
        self.assertEqual((bravo["lat"], bravo["lon"]), (43.0, -124.0))
        self.assertFalse(any(w["name"] == "Only An Area" for w in doc["waypoints"]))
        self.assertTrue(any("Only An Area" in w and "pin it" in w
                            for w in self.status()["warnings"]))

    def test_malformed_candidate_skipped(self):
        self.nom.ahead["bravo, oregon"] = [("nan", -122.0, "town", "place"),
                                           ("x", -122.0, "town", "place"),
                                           (95.0, -122.0, "town", "place")]
        _, doc = self.gen()
        bravo = next(w for w in doc["waypoints"] if w["name"] == "Bravo, OR")
        self.assertEqual((bravo["lat"], bravo["lon"]), (43.0, -124.0))

    def test_town_never_resolves_to_a_business(self):
        # A town only matches places, never, say, a hotel named after it.
        self.nom.ahead["bravo, oregon"] = [(44.5, -122.0, "hotel", "tourism")]
        _, doc = self.gen()
        bravo = next(w for w in doc["waypoints"] if w["name"] == "Bravo, OR")
        self.assertEqual((bravo["lat"], bravo["lon"]), (43.0, -124.0))

    def test_town_matching_only_a_business_holds(self):
        self.nom.ahead["hotelville, california"] = [(40.5, -123.0, "building", "tourism")]
        self.md.write_text(TRACKER.replace("Delta or Echo, CA", "Hotelville, CA"))
        _, doc = self.gen()
        self.assertIsNone(doc)
        self.assertIn("Hotelville, CA", self.status()["held"])

    def test_souvenir_shop_and_stop_may_be_businesses(self):
        # Only the start and overnights must be towns; a shop is a shop.
        self.nom.ahead["rock shop, foxtrot, nevada"] = [(39.02, -119.02, "shop", "shop")]
        self.nom.ahead["charlie, california"] = [(42.5, -123.0, "attraction", "tourism")]
        _, doc = self.gen()
        shop = next(w for w in doc["waypoints"] if w["name"] == "Rock Shop, Foxtrot, NV")
        self.assertEqual((shop["lat"], shop["lon"]), (39.02, -119.02))
        charlie = next(w for w in doc["waypoints"] if w["name"] == "Charlie, CA")
        self.assertEqual((charlie["lat"], charlie["lon"]), (42.5, -123.0))

    def test_same_name_as_stop_and_overnight_cached_apart(self):
        # "Charlie, CA" as a stop may be a business; as an overnight it must
        # be the town, so the two lookups must not share a cache entry.
        self.nom.ahead["charlie, california"] = [(42.5, -123.0, "attraction", "tourism")]
        self.md.write_text(
            TRACKER.replace("Lookout Point → Bravo", "Charlie, CA → Bravo")
            .replace("Charlie, CA (pass through) → Delta or Echo, CA", "Charlie, CA")
            .replace("Delta or Echo, CA → Foxtrot", "Charlie, CA → Foxtrot"))
        _, doc = self.gen()
        got = {(w["kind"], w["lat"], w["lon"]) for w in doc["waypoints"]
               if w["name"] == "Charlie, CA"}
        self.assertEqual(got, {("stop", 42.5, -123.0), ("overnight", 42.0, -124.0)})

    def test_malformed_metadata_skipped(self):
        self.nom.ahead["bravo, oregon"] = [(44.5, -122.0, ["town"], "place"),
                                           (44.6, -122.0, "town", {"a": 1})]
        _, doc = self.gen()
        bravo = next(w for w in doc["waypoints"] if w["name"] == "Bravo, OR")
        self.assertEqual((bravo["lat"], bravo["lon"]), (43.0, -124.0))

    def test_pick_rejects_odd_coordinates(self):
        good = {"lat": "43.0", "lon": "-124.0", "category": "place"}
        for bad in ({"lat": True, "lon": False}, {"lat": 10 ** 400, "lon": 0},
                    {"lat": "1e999", "lon": "0"}, {"lat": None, "lon": "0"}, {"lon": "0"}):
            self.assertEqual(trip_tracker._pick([dict(bad, category="place"), good], town=True),
                             (43.0, -124.0), bad)

    def test_non_town_may_be_any_non_area_result(self):
        # Hikes and viewpoints aren't places; a tourism result is fine.
        self.nom.ahead["fern trail"] = [(44.25, -123.85, "tourism", "tourism")]
        _, doc = self.gen()
        fern = next(w for w in doc["waypoints"] if w["name"] == "Fern Trail")
        self.assertEqual((fern["lat"], fern["lon"]), (44.25, -123.85))

    def test_address_never_sent(self):
        self.md.write_text(TRACKER.replace("Bravo, OR", "12 Main St, Bravo, OR"))
        self.gen()
        self.assertFalse(any("Main" in q["q"] for q in self.nom.queries))
        self.assertIn("street address", self.status()["held"])
        self.assertFalse(self.out.exists())

    def test_geocoding_off(self):
        trip_tracker.GEOCODE_ENABLED = False
        self.gen()
        self.assertEqual(self.nom.queries, [])
        self.assertIn("TRIP_GEOCODE=off", self.status()["held"])
        self.md.write_text(pinned(TRACKER))
        _, doc = self.gen()
        self.assertEqual(self.nom.queries, [])
        self.assertIn("Rock Shop", " ".join(w["name"] for w in doc["waypoints"]))

    def test_rate_limit_persists_across_runs(self):
        trip_tracker.REQUEST_GAP_SECONDS = 10_000
        self.gen()
        self.assertEqual(len(self.nom.queries), 1)                      # one, then pending
        held = self.status()["held"]
        self.assertRegex(held, r"^looking up places: \d+ places left, about \d+ minutes$")
        self.assertNotIn("Bravo", held)                                  # a count, not a list
        self.gen()
        self.assertEqual(len(self.nom.queries), 1)                      # gap remembered
        self.assertFalse(self.out.exists())

    def test_pending_summary(self):
        trip_tracker.REQUEST_GAP_SECONDS = 15
        geo = trip_tracker.Geocoder(self.tmp)
        self.assertEqual(trip_tracker._pending_summary(10, geo, ""),
                         "looking up places: 10 places left, about 4 minutes")
        self.assertEqual(trip_tracker._pending_summary(1, geo, ""),
                         "looking up places: 1 place left, about 2 minutes")

    def test_real_problem_named_alongside_pending_count(self):
        trip_tracker.REQUEST_GAP_SECONDS = 10_000
        self.md.write_text(pinned(TRACKER).replace("Bravo, OR [43.0, -124.0]", "12 Main St, OR"))
        self.gen()
        held = self.status()["held"]
        self.assertIn("Day 1's overnight '12 Main St, OR'", held)
        self.assertNotIn("looking up", held)                             # all else pinned

    def test_pending_optional_stops_are_one_warning(self):
        md = pinned(TRACKER).replace("Lookout Point [44.0, -123.9]", "Lookout Point") \
                            .replace("Fern Trail [44.2, -123.8]", "Fern Trail")
        self.md.write_text(md)
        trip_tracker.REQUEST_GAP_SECONDS = 10_000
        _, doc = self.gen()
        self.assertIsNotNone(doc)                                        # map not held
        w = self.status()["warnings"]
        self.assertTrue(w[0].startswith("Looking up places: "), w)
        self.assertIn("to add to the map", w[0])
        self.assertFalse(any("Lookout" in x or "Fern" in x for x in w))

    def test_cached_and_unchanged(self):
        self.gen()
        n, mtime = len(self.nom.queries), self.out.stat().st_mtime_ns
        rc, _ = self.gen()
        self.assertEqual((rc, len(self.nom.queries)), (0, n))          # all cached
        self.assertEqual(self.out.stat().st_mtime_ns, mtime)           # not rewritten

    def test_outage_backs_off_and_recovers(self):
        self.nom.fail = True
        rc, doc = self.gen()
        self.assertEqual((rc, doc), (0, None))
        self.assertIn("paused after a network error", self.status()["held"])
        self.assertEqual(len(self.nom.queries), 1)                      # backed off at once
        self.gen()
        self.assertEqual(len(self.nom.queries), 1)                      # still backing off
        self.nom.fail = False
        cache = self.tmp / f"geocode-cache-v{trip_tracker.CACHE_FORMAT}.json"
        c = json.loads(cache.read_text()); c["_failed_at"] -= trip_tracker.FAILURE_BACKOFF_SECONDS + 1
        cache.write_text(json.dumps(c))
        _, doc = self.gen()
        self.assertIsNotNone(doc)
        self.assertIsNone(self.status()["held"])

    def test_tracker_without_itinerary_keeps_last_map(self):
        self.gen()
        before = self.out.read_text()
        self.md.write_text("# Rewritten without the table\n")
        self.assertEqual(trip_tracker.main(["generate", str(self.md), str(self.out), str(self.tmp)]), 0)
        self.assertEqual(self.out.read_text(), before)
        self.assertIn("no itinerary table", self.status()["held"])

    def test_unreadable_tracker_is_operational(self):
        self.assertEqual(trip_tracker.main(
            ["generate", str(self.tmp / "missing.md"), str(self.out), str(self.tmp)]), 2)


# ------------------------------------------------------------------ sync --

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
        (w / "trip-tracker.md").write_text(pinned(TRACKER))
        (w / "budget.md").write_text("# budget v1\n")
        (w / "concord.md").write_text("# concord v1\n")
        self.commit("v1")
        git("clone", "-q", "origin.git", "checkout", cwd=t)
        (t / "key").write_text("dummy")            # local remote: ssh unused
        (t / "bin").mkdir()
        # git wrapper that can fail `cat-file blob` on demand.
        wrapper = t / "bin" / "git"
        wrapper.write_text('#!/bin/bash\n'
                           'if [ -e "$FAIL_CATFILE" ] && [[ " $* " == *" cat-file blob "* ]]; then exit 128; fi\n'
                           f'exec {shutil.which("git")} "$@"\n')
        wrapper.chmod(0o755)
        # python3 wrapper that can make waypoint generation fail (exit 2).
        py = t / "bin" / "python3"
        py.write_text('#!/bin/bash\n'
                      'if [ -e "$FAIL_GENERATE" ] && [[ " $* " == *" generate "* ]]; then exit 2; fi\n'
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

    def run_sync(self, **extra):
        t = self.tmp
        env = {"HOME": str(t), "PATH": f"{t / 'bin'}:/usr/bin:/bin",
               "TRIP_DOCS_REPO": str(t / "checkout"), "TRIP_DOCS_PUBLISH_DIR": str(t / "pub"),
               "TRIP_DOCS_STATE_DIR": str(t / "state"), "TRIP_DOCS_SSH_KEY": str(t / "key"),
               "TRIP_ROUTE_OSRM_URL": self.osrm.url, "TRIP_GEOCODE": "off",
               "FAIL_CATFILE": str(t / "fail-catfile"), "FAIL_GENERATE": str(t / "fail-generate"),
               **extra}
        return subprocess.run(["bash", str(SYNC)], env=env, capture_output=True).returncode

    def pub(self, name):
        return (self.tmp / "pub" / name).read_text()

    def log(self):
        return (self.tmp / "state" / "sync.log").read_text()

    def test_publish_generate_and_route(self):
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")
        self.assertEqual(self.pub("concord.md"), "# concord v1\n")
        wps = json.loads(self.pub("waypoints.json"))
        self.assertIn("Bravo, OR", [w["name"] for w in wps["waypoints"]])
        route = json.loads(self.pub("route.json"))
        self.assertTrue(route["complete"])
        self.assertEqual(len(route["legs"]), 3)
        self.assertIsNone(json.loads(self.pub("waypoints-status.json"))["held"])
        for f in ("budget.md", "concord.md", "waypoints.json", "waypoints-status.json", "route.json"):
            self.assertEqual(oct((self.tmp / "pub" / f).stat().st_mode & 0o777), "0o600")

    def test_routing_off_sends_nothing_to_osrm(self):
        self.run_sync()
        self.assertTrue((self.tmp / "pub" / "route.json").exists())
        n = self.osrm.calls
        self.assertEqual(self.run_sync(TRIP_ROUTING="off"), 0)
        self.assertEqual(self.osrm.calls, n)
        self.assertFalse((self.tmp / "pub" / "route.json").exists())
        self.assertTrue((self.tmp / "pub" / "waypoints.json").exists())

    def test_tracker_edit_updates_map(self):
        self.run_sync()
        (self.tmp / "work" / "trip-tracker.md").write_text(
            pinned(TRACKER).replace("Foxtrot, NV (route TBD) [39.0, -119.0]", "Golf, NV [38.5, -118.5]"))
        self.commit("new overnight")
        self.assertEqual(self.run_sync(), 0)
        names = [w["name"] for w in json.loads(self.pub("waypoints.json"))["waypoints"]]
        self.assertIn("Golf, NV", names)
        self.assertNotIn("Foxtrot, NV", names)
        route = json.loads(self.pub("route.json"))
        self.assertEqual(route["legs"][-1]["to"], "Golf, NV")

    def test_repo_waypoints_file_is_ignored(self):
        (self.tmp / "work" / "waypoints.json").write_text(json.dumps(GOOD))
        self.commit("stray file")
        self.run_sync()
        names = [w["name"] for w in json.loads(self.pub("waypoints.json"))["waypoints"]]
        self.assertNotIn("Charlie", names)                  # from GOOD, not the tracker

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

    def test_generation_failure_keeps_map_and_retries(self):
        self.run_sync()
        before = self.pub("waypoints.json")
        (self.tmp / "work" / "trip-tracker.md").write_text(
            pinned(TRACKER).replace("Foxtrot, NV (route TBD) [39.0, -119.0]", "Golf, NV [38.5, -118.5]"))
        self.commit("edit")
        (self.tmp / "fail-generate").touch()
        self.assertNotEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("waypoints.json"), before)
        (self.tmp / "fail-generate").unlink()
        self.assertEqual(self.run_sync(), 0)
        self.assertIn("Golf, NV", self.pub("waypoints.json"))

    def test_symlink_rejected(self):
        self.run_sync()
        b = self.tmp / "work" / "budget.md"
        b.unlink(); b.symlink_to("/etc/passwd")
        self.commit("symlink")
        self.assertNotEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")
        self.assertIn("not a regular file", self.log())

    def test_new_doc_list_republishes_same_commit(self):
        # A release that adds a document must publish it even when the old
        # release already published the current commit.
        self.run_sync()
        state = self.tmp / "state" / "published-commit"
        commit = state.read_text().split()[0]
        state.write_text(commit + "\n")      # the old release's record: a bare commit hash
        (self.tmp / "pub" / "concord.md").unlink()
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("concord.md"), "# concord v1\n")
        self.assertEqual(self.run_sync(), 0)                           # then idle again
        self.assertEqual(self.log().count("published"), 2)

    def test_missing_doc_rejects_whole_commit(self):
        self.run_sync()
        (self.tmp / "work" / "budget.md").write_text("# budget v2\n")
        (self.tmp / "work" / "concord.md").unlink()
        self.commit("drop guide")
        self.assertNotEqual(self.run_sync(), 0)
        self.assertEqual(self.pub("budget.md"), "# budget v1\n")   # held back too
        self.assertEqual(self.pub("concord.md"), "# concord v1\n")
        self.assertIn("concord.md is missing", self.log())


if __name__ == "__main__":
    unittest.main()
