#!/usr/bin/env python3
"""Validate P2P2027 waypoints and build driving routes for the trip map.

Used by sync-trip-docs.sh. Standard library only.

  trip_route.py validate WAYPOINTS.json
      Exit 0 if valid. Exit 1 with a one-line reason if the CONTENT is
      invalid (sync-trip-docs.sh rejects that commit). Exit 2 on an
      operational failure (unreadable file, unexpected error), which the sync
      retries instead of rejecting.

  trip_route.py route WAYPOINTS.json ROUTE.json STATE_DIR
      Write ROUTE.json: one driving leg per trip day, from the OSRM public
      server. Each leg runs from the previous day's end point through the
      day's routed stops (file order) to that day's overnight. Legs are cached
      by their coordinates in STATE_DIR, so an edit re-requests only the days
      it changed. Does nothing if ROUTE.json is already complete for this
      exact waypoints file; retries at most every RETRY_SECONDS, even if a
      run is killed. Keeps route.json under trip-api's size limit.
      Prints only when it writes something or a leg fails.

The OSRM demo server asks for light use: at most one request a second and an
identifying User-Agent.

Privacy: OSRM is a third party outside the site's login. It receives each
day's coordinates in driving order (never names, notes or links), i.e. the
planned route. This was an accepted trade-off for real road routes; keep
exact home addresses out of waypoints.json (use the town).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

OSRM_URL = os.environ.get("TRIP_ROUTE_OSRM_URL",  # override for testing
                          "https://router.project-osrm.org/route/v1/driving/")
USER_AGENT = "p2p2027-trip-map/1.0"
REQUEST_GAP_SECONDS = 1.1
REQUEST_TIMEOUT_SECONDS = 20
RETRY_SECONDS = 30 * 60
# Full-resolution OSRM geometry simplified to within ~40 m (degrees): close to
# the road at street zoom, ~500 points per day, ~170 kB for the whole trip.
SIMPLIFY_DEGREES = 0.0004
# Bump ROUTE_FORMAT when route.json's shape changes (rebuilds route.json from
# the cache); bump CACHE_FORMAT when a cached leg's shape changes (refetches).
ROUTE_FORMAT = "3"
CACHE_FORMAT = "2"
# Bounds on what OSRM can make us hold or publish.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_LEG_POINTS = 200_000
# Simplification (Ramer-Douglas-Peucker) can take quadratic time on
# pathological input, so longer geometries are thinned by a uniform stride
# first. Real day legs are ~5-15k points, well under this.
MAX_SIMPLIFY_INPUT = 30_000
# trip-api refuses files over 1 MiB; stay under it with room to spare.
MAX_OUTPUT_BYTES = 900 * 1024
# Stop starting new OSRM requests after this long, so the run always saves
# its progress before sync-trip-docs.sh's 300 s timeout can kill it.
TIME_BUDGET_SECONDS = 200

KINDS = {"start", "overnight", "hike", "dog", "magnet", "stop"}
STATUSES = {"idea", "planned", "booked"}
WAYPOINT_KEYS = {"day", "kind", "name", "lat", "lon", "status", "note", "link", "route"}
MAX_WAYPOINTS = 300
MAX_DAY = 60


class Invalid(Exception):
    pass


def _reject_constant(name: str):
    raise Invalid(f"{name} is not valid JSON (browsers reject it)")


def loads_strict(text):
    """json.loads, but refusing NaN/Infinity like the browser's JSON.parse."""
    return json.loads(text, parse_constant=_reject_constant)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate(doc) -> None:
    if not isinstance(doc, dict):
        raise Invalid("top level must be an object")
    for key in doc:
        if key not in {"start_date", "drive_target_hours", "waypoints"} and not key.startswith("_"):
            raise Invalid(f"unknown top-level key {key!r}")
    try:
        dt.date.fromisoformat(doc.get("start_date", ""))
    except (TypeError, ValueError):
        raise Invalid("start_date must be YYYY-MM-DD")
    target = doc.get("drive_target_hours", 6)
    if not _num(target) or not 0 < target <= 24:
        raise Invalid("drive_target_hours must be a number from 0 to 24")
    wps = doc.get("waypoints")
    if not isinstance(wps, list) or not 0 < len(wps) <= MAX_WAYPOINTS:
        raise Invalid(f"waypoints must be a list of 1-{MAX_WAYPOINTS} entries")

    starts, overnights = 0, {}
    for i, w in enumerate(wps, 1):
        where = f"waypoint {i}"
        if not isinstance(w, dict):
            raise Invalid(f"{where} must be an object")
        if isinstance(w.get("name"), str) and w["name"].strip():
            where = f"waypoint {i} ({w['name'][:40]})"
        extra = set(w) - WAYPOINT_KEYS
        if extra:
            raise Invalid(f"{where}: unknown key(s) {', '.join(sorted(extra))}")
        if not isinstance(w.get("day"), int) or isinstance(w.get("day"), bool) \
                or not 0 <= w["day"] <= MAX_DAY:
            raise Invalid(f"{where}: day must be a whole number from 0 to {MAX_DAY}")
        if not isinstance(w.get("kind"), str) or w["kind"] not in KINDS:
            raise Invalid(f"{where}: kind must be one of {', '.join(sorted(KINDS))}")
        if not isinstance(w.get("name"), str) or not 0 < len(w["name"].strip()) <= 100:
            raise Invalid(f"{where}: name must be 1-100 characters")
        if not _num(w.get("lat")) or not -90 <= w["lat"] <= 90:
            raise Invalid(f"{where}: lat must be a number from -90 to 90")
        if not _num(w.get("lon")) or not -180 <= w["lon"] <= 180:
            raise Invalid(f"{where}: lon must be a number from -180 to 180")
        if not isinstance(w.get("status", "planned"), str) \
                or w.get("status", "planned") not in STATUSES:
            raise Invalid(f"{where}: status must be one of {', '.join(sorted(STATUSES))}")
        if "note" in w and (not isinstance(w["note"], str) or len(w["note"]) > 1000):
            raise Invalid(f"{where}: note must be text of at most 1000 characters")
        if "link" in w and (not isinstance(w["link"], str) or len(w["link"]) > 500
                            or not w["link"].startswith("https://")):
            raise Invalid(f"{where}: link must be an https:// URL")
        if "route" in w and not isinstance(w["route"], bool):
            raise Invalid(f"{where}: route must be true or false")
        # The route always runs start -> overnight -> overnight, so those
        # coordinates always go to OSRM; don't let route:false suggest otherwise.
        if w.get("route") is False and w["kind"] in ("start", "overnight"):
            raise Invalid(f"{where}: route: false only applies to stops along the way; "
                          f"a {w['kind']} is always routed")
        if w["kind"] == "start":
            starts += 1
            if w["day"] != 0:
                raise Invalid(f"{where}: the start must be day 0")
        elif w["day"] == 0:
            raise Invalid(f"{where}: only the start can be day 0")
        if w["kind"] == "overnight":
            if w["day"] in overnights:
                raise Invalid(f"{where}: day {w['day']} already has an overnight "
                              f"({overnights[w['day']]})")
            overnights[w["day"]] = w["name"]
    if starts != 1:
        raise Invalid("there must be exactly one waypoint with kind \"start\"")


def legs(doc) -> list[dict]:
    """Each day's driving leg: [origin, routed stops..., overnight]."""
    wps = doc["waypoints"]
    origin = next(w for w in wps if w["kind"] == "start")
    out = []
    for day in sorted({w["day"] for w in wps if w["day"] > 0}):
        todays = [w for w in wps if w["day"] == day]
        overnight = next((w for w in todays if w["kind"] == "overnight"), None)
        stops = [w for w in todays if w["kind"] != "overnight" and w.get("route", True)]
        points = [origin, *stops] + ([overnight] if overnight else [])
        if len(points) < 2:
            continue
        out.append({"day": day, "from": origin["name"], "to": points[-1]["name"],
                    "coords": [(w["lat"], w["lon"]) for w in points]})
        origin = points[-1]
    return out


def _simplify(pts: list[list[float]], eps: float) -> list[list[float]]:
    """Ramer-Douglas-Peucker, iterative, on [lat, lon] pairs."""
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (y1, x1), (y2, x2) = pts[a], pts[b]
        dx, dy = x2 - x1, y2 - y1
        n2 = dx * dx + dy * dy
        best, idx = -1.0, -1
        for i in range(a + 1, b):
            y, x = pts[i]
            t = 0.0 if n2 == 0 else max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / n2))
            d = (x - x1 - t * dx) ** 2 + (y - y1 - t * dy) ** 2
            if d > best:
                best, idx = d, i
        if best > eps * eps:
            keep[idx] = True
            stack += [(a, idx), (idx, b)]
    return [p for p, k in zip(pts, keep) if k]


class RouteError(Exception):
    pass


def _finite(v) -> bool:
    return _num(v) and v == v and abs(v) != float("inf")


def _osrm(coords: list[tuple[float, float]]) -> dict:
    path = ";".join(f"{lon:.5f},{lat:.5f}" for lat, lon in coords)
    req = urllib.request.Request(
        f"{OSRM_URL}{path}?overview=full&geometries=geojson",
        headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as r:
            body = r.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()                      # an HTTPError holds the open response
        raise RouteError(f"HTTP {exc.code}") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise RouteError(f"response over {MAX_RESPONSE_BYTES} bytes")
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("code") != "Ok" \
            or not isinstance(data.get("routes"), list) or not data["routes"]:
        msg = data.get("message") or data.get("code") if isinstance(data, dict) else None
        raise RouteError(str(msg or "no route")[:100])
    route = data["routes"][0]
    dist, dur = route.get("distance"), route.get("duration")
    if not _finite(dist) or not _finite(dur) or dist < 0 or dur < 0:
        raise RouteError("bad distance/duration")
    raw = (route.get("geometry") or {}).get("coordinates")
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_LEG_POINTS:
        raise RouteError("bad geometry")
    pts = []
    for c in raw:
        if not (isinstance(c, list) and len(c) == 2 and _finite(c[0]) and _finite(c[1])
                and -180 <= c[0] <= 180 and -90 <= c[1] <= 90):
            raise RouteError("bad geometry coordinate")
        pts.append([c[1], c[0]])
    if len(pts) > MAX_SIMPLIFY_INPUT:
        step = -(-len(pts) // MAX_SIMPLIFY_INPUT)
        pts = pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])
    return {"distance_m": round(dist), "duration_s": round(dur),
            "geometry": [[round(lat, 5), round(lon, 5)]
                         for lat, lon in _simplify(pts, SIMPLIFY_DEGREES)]}


def _write_json(path: Path, obj) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, separators=(",", ":"), allow_nan=False)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None


def _fit_output(out: dict) -> str:
    """Serialize, simplifying further until it fits under MAX_OUTPUT_BYTES."""
    eps = SIMPLIFY_DEGREES
    while True:
        text = json.dumps(out, separators=(",", ":"), allow_nan=False)
        if len(text.encode()) <= MAX_OUTPUT_BYTES:
            return text
        eps *= 2
        if eps > 0.1:
            raise RouteError("route.json too large even after simplifying")
        for leg in out["legs"]:
            if "geometry" in leg:
                leg["geometry"] = _simplify(leg["geometry"], eps)


def _key(coords) -> str:
    return ";".join(f"{lat:.5f},{lon:.5f}" for lat, lon in coords)


def build_route(wp_path: Path, out_path: Path, state_dir: Path) -> int:
    raw = wp_path.read_bytes()
    # The map compares file_sha256 with the waypoints it loaded, and hides
    # routes that belong to a different version of the file.
    file_sha = hashlib.sha256(raw).hexdigest()
    digest = hashlib.sha256(ROUTE_FORMAT.encode() + b"\0" + raw).hexdigest()
    now = time.time()

    current = _read_json(out_path)
    if isinstance(current, dict) and current.get("waypoints_sha256") == digest \
            and current.get("complete"):
        return 0
    # The attempt is recorded BEFORE any request, so a run killed mid-way
    # still waits RETRY_SECONDS before trying this version again.
    attempt_path = state_dir / "route-attempt.json"
    attempt = _read_json(attempt_path)
    if isinstance(attempt, dict) and attempt.get("digest") == digest \
            and now - attempt.get("at", 0) < RETRY_SECONDS:
        return 0
    _write_json(attempt_path, {"digest": digest, "at": int(now)})

    doc = loads_strict(raw)
    validate(doc)
    cache_path = state_dir / f"route-cache-v{CACHE_FORMAT}.json"
    cache = _read_json(cache_path)
    cache = cache if isinstance(cache, dict) else {}
    day_legs = legs(doc)
    in_use = {_key(leg["coords"]) for leg in day_legs}
    cache = {k: v for k, v in cache.items() if k in in_use}

    result, failures, fetched, first = [], [], 0, True
    for leg in day_legs:
        key = _key(leg["coords"])
        entry = {"day": leg["day"], "from": leg["from"], "to": leg["to"],
                 "stops": len(leg["coords"]) - 2}
        if key not in cache:
            if time.time() - now > TIME_BUDGET_SECONDS:
                failures.append(f"day {leg['day']}: time budget used up")
            else:
                if not first:
                    time.sleep(REQUEST_GAP_SECONDS)
                first = False
                try:
                    cache[key] = _osrm(leg["coords"])
                    fetched += 1
                    _write_json(cache_path, cache)   # keep progress if killed
                except Exception as exc:     # noqa: BLE001 -- reported per leg
                    failures.append(f"day {leg['day']}: {type(exc).__name__}: {exc}"[:200])
        if key in cache:
            entry.update(cache[key])
        else:
            entry["error"] = "Routing failed; showing a straight line"
            entry["straight"] = [list(c) for c in leg["coords"]]
        result.append(entry)

    _write_json(cache_path, cache)
    out = {
        "waypoints_sha256": digest,
        "waypoints_file_sha256": file_sha,
        "source": "OSRM public server (router.project-osrm.org), OpenStreetMap data",
        "attempted_at": int(now),
        "complete": not failures,
        "legs": result,
    }
    text = _fit_output(out)
    fd, tmp = tempfile.mkstemp(dir=out_path.parent, prefix=f".{out_path.name}.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, out_path)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} route: {len(result)} legs, {fetched} fetched from OSRM"
          + (f", {len(failures)} failed: {'; '.join(failures)}" if failures else ""))
    return 1 if failures else 0


def _validate_file(path: Path) -> int:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        print(f"could not read {path.name}: {exc.strerror or exc}")
        return 2
    try:
        validate(loads_strict(raw.decode("utf-8")))
    except Invalid as exc:
        print(exc)
        return 1
    except ValueError as exc:            # JSONDecodeError, UnicodeDecodeError
        print(f"not valid JSON ({exc})")
        return 1
    return 0


def main(argv: list[str]) -> int:
    # Exit 1 means "invalid content" to the sync script, so any unexpected
    # error must exit 2 (retry), never fall through to Python's default 1.
    try:
        if len(argv) == 2 and argv[0] == "validate":
            return _validate_file(Path(argv[1]))
        if len(argv) == 4 and argv[0] == "route":
            return build_route(Path(argv[1]), Path(argv[2]), Path(argv[3]))
        print(__doc__, file=sys.stderr)
        return 2
    except Exception as exc:             # noqa: BLE001
        print(f"internal error: {type(exc).__name__}: {exc}"[:300])
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
