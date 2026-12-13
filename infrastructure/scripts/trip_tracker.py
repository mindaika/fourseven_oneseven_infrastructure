#!/usr/bin/env python3
"""Generate the trip map's waypoints.json from trip-tracker.md.

The tracker is the system of record (edited on GitHub, e.g. from the phone
app). sync-trip-docs.sh runs this on every sync and publishes the result next
to the tracker. Standard library only.

  trip_tracker.py generate TRACKER.md WAYPOINTS.json STATE_DIR
      Writes WAYPOINTS.json (only when it changes) and, always, the status
      file WAYPOINTS-status.json (warnings shown on the map page).
      Exit 0 ok, 2 on an operational failure (the sync retries next run).

Safety rule: the route's skeleton -- the start and every overnight -- must
all be placed, and the itinerary must have dates. If any of that is missing
(a lookup not done yet, a name not found, a table rewritten), the LAST GOOD
waypoints.json stays published and the status file says why ("held").
Hikes, stops along the way and souvenir stops are optional: one that can't
be placed is left off with a warning.

What is read
------------
Itinerary table: the table whose header has a "Day" column and an
"overnight" column ("Start → overnight destination").
  * Route cell "A → B → C": A is where the day starts, C is the overnight,
    anything in between is a stop along the way, kept in the written order.
    "(…)" becomes the marker's note. "X or Y, ST" uses X ("X, ST").
  * "Dog hike / exercise" cell: the text before the first " · " or ";" is a
    hike ("Giant Spruce Trail · 2 mi" -> "Giant Spruce Trail"); TBD ignored.
    Hikes are fitted into the day where they add the least distance.
  * "Lodging / status" cell: "booked" (not "unbooked"/"not booked") marks
    the overnight booked.
  * Date column "Fri Jan 29", with the year in the header ("Date (2027)").
Souvenir table (header has "Hike or place visited"): rows whose
"Date / day" is "Day N" or an itinerary date become magnet stops.

Coordinates and privacy -- what leaves the Pi
---------------------------------------------
Two public services are used, separately switchable (sync-trip-docs.sh env):

  1. Geocoding (this file), TRIP_GEOCODE=off to disable: the NAME of each
     unpinned place goes to OpenStreetMap's public Nominatim service. For a
     place without a state (and for hikes), the request also carries a
     search box ("viewbox") derived from that day's start and overnight
     coordinates, padded by NEARBY_PAD_DEGREES (about 55 km) and sent to one
     decimal place -- so Nominatim learns the rough area of the route.
  2. Routing (trip_route.py), TRIP_ROUTING=off to disable: the COORDINATES
     of every waypoint -- pinned or looked up, overnights included -- go to
     the public OSRM demo server to get driving routes.

Pin a place by writing coordinates in square brackets after it:
"Cape Perpetua [44.2813, -124.1089]". A pinned place's name is never sent
anywhere, but its coordinates still go to OSRM unless routing is off. For a
location that must not leave the Pi at all (e.g. a home or rental), map a
nearby town instead, or turn routing off.

With geocoding off, unpinned places can't be placed (an unpinned overnight
holds the map; other places are left off with a warning). Only the
place-name text is sent -- never notes, parentheses, dates, the lodging
column or anything else -- and only if it is at most MAX_QUERY_CHARS of plain
place-name characters with NO digits: anything with a number in it (house
numbers, "Home 123 Main St") might be an address and is never sent; pin it,
or use a nearby town. Nominatim's
policy for scheduled scripts is at most 4 requests a minute, results cached:
requests are spaced REQUEST_GAP_SECONDS apart (persisted across runs) and
each distinct name is looked up once. Towns with a state are searched in the
US; other places only near that day's route.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trip_route  # noqa: E402  (validation is shared)

NOMINATIM_URL = os.environ.get("TRIP_GEOCODE_URL",  # override for testing
                               "https://nominatim.openstreetmap.org/search")
GEOCODE_ENABLED = os.environ.get("TRIP_GEOCODE", "on").lower() not in ("off", "0", "no")
USER_AGENT = "p2p2027-trip-map/1.0"
REQUEST_GAP_SECONDS = 15               # Nominatim: <= 4/min for scheduled scripts
REQUEST_TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 256 * 1024
MISS_RETRY_SECONDS = 7 * 24 * 3600     # a name not found is retried weekly
FAILURE_BACKOFF_SECONDS = 30 * 60      # after a network failure
TIME_BUDGET_SECONDS = 90               # per run; the rest is looked up next run
SYNC_INTERVAL_MINUTES = 2              # cron interval, for the "places left" estimate
NEARBY_PAD_DEGREES = 0.5               # search box around a day's route
# Bumping CACHE_FORMAT discards every cached lookup: with geocoding on, the
# cache refills over a few runs (the last good map stays up meanwhile); with
# TRIP_GEOCODE=off, unpinned overnights hold the map until they're pinned.
CACHE_FORMAT = "2"                     # 2: candidates filtered (see _pick)
CANDIDATES = 5
# Nominatim results that are whole areas, not a point to drive to: their
# centre can be far from anything ("Monterey, California" ranks Monterey
# County, in the hills near King City, above the city).
AREA_TYPES = {"country", "state", "state_district", "province", "region", "county"}
# What the start and the overnights -- always towns, and the route's
# skeleton -- may resolve to; anything else (a hotel named after the town)
# isn't the town. Other places (stops, hikes, souvenir shops) may be anything
# but an area.
TOWN_CATEGORIES = {"place", "boundary"}

# Limits, applied while parsing, before any lookup or ordering.
MAX_DAYS = 60
MAX_STOPS_PER_DAY = 12
MAX_SOUVENIR_ROWS = 100
MAX_QUERY_CHARS = 100
QUERY_OK_RE = re.compile(r"^[\w .,'&/-]+$")

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

PIN_RE = re.compile(r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]")
PAREN_RE = re.compile(r"\(([^()]*)\)")
TBD_RE = re.compile(r"\bTBD\b", re.I)
STATE_SUFFIX_RE = re.compile(r",\s*([A-Z]{2})\s*$")
DATE_RE = re.compile(r"\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})\b")
NOT_BOOKED_RE = re.compile(r"\bunbooked\b|\b(?:not|no)\b[^·;]*\bbooked\b", re.I)


class Hold(Exception):
    """The map can't be regenerated safely; keep the last good one."""


# ---------------------------------------------------------------- markdown --

def _clean(cell: str) -> str:
    cell = html.unescape(cell)
    cell = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|~<>])", r"\1", cell)
    cell = re.sub(r"\*\*|__|`", "", cell)
    return " ".join(cell.split())


class _Table(list):
    """Rows of cleaned cells. headed: its second line is a |---| separator
    (a real Markdown table). after_blank: only blank lines separate it from
    the previous table, i.e. it may be the rest of that table cut off by a
    stray blank line."""
    headed = False
    after_blank = False


def _tables(md: str) -> list[_Table]:
    """Every run of pipe lines as a _Table (separator rows dropped)."""
    tables, cur, gap_blank = [], None, False
    for line in md.splitlines() + [""]:
        s = line.strip()
        if s.startswith("|"):
            if cur is None:
                cur, n = _Table(), 0
                cur.after_blank = gap_blank and bool(tables)
            n += 1
            # Split on pipes not escaped as "\|" (which stay part of the cell).
            raw = re.split(r"(?<!\\)\|", s[1:-1] if s.endswith("|") else s[1:])
            cells = [_clean(c) for c in raw]
            if any(cells) and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", ""))
                                  for c in cells if c):
                cur.headed = cur.headed or n == 2
            else:
                cur.append(cells)
        else:
            if cur is not None:
                tables.append(cur)
                cur, gap_blank = None, True
            if s:
                gap_blank = False
    return tables


def _col(header: list[str], test) -> int | None:
    for i, h in enumerate(header):
        if test(h.lower()):
            return i
    return None


# ------------------------------------------------------------------ places --

class Place:
    """One place mentioned in the tracker."""

    def __init__(self, text: str, kind: str, day: int, note: str | None = None):
        self.kind, self.day = kind, day
        self.status = "planned"
        self.pin = None
        m = PIN_RE.search(text)
        if m:
            self.pin = (float(m.group(1)), float(m.group(2)))
            text = PIN_RE.sub("", text)
        notes = [n.strip() for n in PAREN_RE.findall(text) if n.strip()]
        text = " ".join(PAREN_RE.sub("", text).split()).strip(" ,;·-")
        # "Cambria or San Luis Obispo, CA" -> "Cambria, CA", note "or San Luis Obispo, CA"
        if " or " in text:
            first, rest = text.split(" or ", 1)
            st = STATE_SUFFIX_RE.search(rest)
            if st and not STATE_SUFFIX_RE.search(first):
                first = f"{first.strip()}, {st.group(1)}"
            notes.insert(0, f"or {rest.strip()}")
            text = first.strip()
        if note:
            notes.append(note)
        self.name = text
        self.note = "; ".join(notes)[:1000] or None
        self.lat = self.lon = None

    @property
    def required(self) -> bool:
        return self.kind in ("start", "overnight")

    @property
    def has_state(self) -> bool:
        st = STATE_SUFFIX_RE.search(self.name)
        return bool(st and st.group(1) in STATES)

    @property
    def query(self) -> str:
        if self.has_state:
            st = STATE_SUFFIX_RE.search(self.name)
            return STATE_SUFFIX_RE.sub(f", {STATES[st.group(1)]}", self.name)
        return self.name

    def query_problem(self) -> str | None:
        """Why this name must not be sent to Nominatim, or None if it may."""
        q = self.query
        if re.search(r"\d", q):
            return "contains a number (it might be a street address, which is never sent for lookup)"
        if len(q) > MAX_QUERY_CHARS or not QUERY_OK_RE.match(q):
            return "isn't a plain place name"
        return None


def _same_place(a: str, b: str) -> bool:
    norm = lambda s: re.sub(r"[^a-z0-9]", "", Place(s, "stop", 0).name.lower())  # noqa: E731
    return norm(a) == norm(b)


# ----------------------------------------------------------------- parsing --

def _date_in(text: str, year: int) -> dt.date | None:
    m = DATE_RE.search(text)
    if not m or m.group(1).lower() not in MONTHS:
        return None
    try:
        return dt.date(year, MONTHS[m.group(1).lower()], int(m.group(2)))
    except ValueError:
        return None


def parse(md: str):
    """-> (start Place, start_date, {day: {"overnight", "stops", "extras"}}, warnings).

    Raises Hold when the skeleton (table, start, dates) isn't there.
    """
    warnings: list[str] = []
    itinerary = souvenirs = None
    tables = _tables(md)
    for i, t in enumerate(tables):
        h = [c.lower() for c in t[0]]
        if itinerary is None and "day" in h and any("overnight" in c for c in h):
            itinerary = t
            # A blank line inside the table ends it early (on GitHub too); the
            # rows after it form a headerless fragment. Mapping only the rows
            # before it would silently drop days, so hold instead.
            nxt = tables[i + 1] if i + 1 < len(tables) else None
            if nxt is not None and nxt.after_blank and not nxt.headed:
                raise Hold("the itinerary table is cut short by a blank line between rows "
                           f"(the rows from '{' | '.join(nxt[0])[:40]}' on aren't part of it)")
        elif souvenirs is None and any("hike or place visited" in c for c in h):
            souvenirs = t
    if itinerary is None:
        raise Hold("no itinerary table (a header with 'Day' and 'overnight' columns)")

    head = itinerary[0]
    c_day = _col(head, lambda h: h == "day")
    c_date = _col(head, lambda h: h.startswith("date"))
    c_route = _col(head, lambda h: "overnight" in h)
    c_hike = _col(head, lambda h: "hike" in h)
    c_lodge = _col(head, lambda h: "lodging" in h)
    m = re.search(r"\b(20\d\d)\b", head[c_date]) if c_date is not None else None
    year = int(m.group(1)) if m else None
    if year is None:
        m = re.search(r"Departure\s*\|[^|\n]*\b(20\d\d)\b", md)
        year = int(m.group(1)) if m else None

    days: dict[int, dict] = {}
    dates: dict[int, dt.date] = {}
    start = None
    prev_overnight = None
    for row in itinerary[1:]:
        cell = lambda i: row[i] if i is not None and i < len(row) else ""  # noqa: E731
        if not any(row):
            continue                       # blank row
        # A row that can't be read would silently drop an overnight, so any
        # problem with the day numbers holds the map instead.
        if not re.fullmatch(r"\d{1,2}", cell(c_day)):
            raise Hold(f"an itinerary row has day '{cell(c_day)[:20]}', not a number")
        day = int(cell(c_day))
        if day in days:
            raise Hold(f"Day {day} is listed twice in the itinerary")
        if day != len(days) + 1:
            raise Hold(f"Day {day} comes after Day {len(days)} (expected Day {len(days) + 1}); "
                       "itinerary rows must run 1, 2, 3, ... in order")
        parts = [p for p in re.split(r"\s*(?:→|->)\s*", cell(c_route)) if p.strip()]
        if len(parts) < 2:
            raise Hold(f"Day {day}: route '{cell(c_route)[:60]}' has no '→'")
        if len(parts) - 2 > MAX_STOPS_PER_DAY:
            warnings.append(f"Day {day}: only the first {MAX_STOPS_PER_DAY} stops are mapped")
            parts = parts[:MAX_STOPS_PER_DAY + 1] + parts[-1:]
        if start is None:
            start = Place(parts[0], "start", 0)
        elif prev_overnight and not _same_place(parts[0], prev_overnight):
            warnings.append(f"Day {day} starts at '{Place(parts[0], 'stop', 0).name}' but "
                            f"day {day - 1} ends at '{Place(prev_overnight, 'stop', 0).name}'")
        lodging = cell(c_lodge)
        overnight = Place(parts[-1], "overnight", day)
        if re.search(r"\bbooked\b", lodging, re.I) and not NOT_BOOKED_RE.search(lodging):
            overnight.status = "booked"
        stops = [Place(p, "stop", day) for p in parts[1:-1]]     # written order kept
        extras = []
        hike_cell = cell(c_hike)
        first = re.split(r"\s+·\s+|;", hike_cell, maxsplit=1)[0].strip()
        if first and not TBD_RE.search(first) and first not in ("—", "-"):
            rest = hike_cell[len(first):].strip(" ·;") or None
            extras.append(Place(first, "hike", day, note=rest))
        days[day] = {"overnight": overnight, "stops": stops, "extras": extras}
        prev_overnight = parts[-1]
        if year and c_date is not None:
            d = _date_in(cell(c_date), year)
            if d:
                dates[day] = d

    if not days:
        raise Hold("the itinerary table has no day rows")
    if len(days) > MAX_DAYS:
        raise Hold(f"the itinerary has more than {MAX_DAYS} days")
    if not dates:
        raise Hold("no dates in the itinerary (e.g. 'Fri Jan 29' under 'Date (2027)')")
    first_day = min(dates)
    start_date = dates[first_day] - dt.timedelta(days=first_day - 1)
    # Dates must agree with the day numbers (one day apart, in order).
    for day, d in sorted(dates.items()):
        if d != start_date + dt.timedelta(days=day - 1):
            raise Hold(f"Day {day} is dated {d:%a %b %-d} but should be "
                       f"{start_date + dt.timedelta(days=day - 1):%a %b %-d} "
                       f"(Day {first_day} is {dates[first_day]:%b %-d})")
    by_date = {v: k for k, v in dates.items()}

    if souvenirs:
        sh = souvenirs[0]
        c_when = _col(sh, lambda h: h.startswith("date"))
        c_place = _col(sh, lambda h: "place" in h)
        c_town = _col(sh, lambda h: "town" in h)
        c_magnet = _col(sh, lambda h: "magnet" in h)
        rows = souvenirs[1:]
        if len(rows) > MAX_SOUVENIR_ROWS:
            warnings.append(f"Only the first {MAX_SOUVENIR_ROWS} souvenir rows are mapped")
            rows = rows[:MAX_SOUVENIR_ROWS]
        for row in rows:
            cell = lambda i: row[i] if i is not None and i < len(row) else ""  # noqa: E731
            place = cell(c_place)
            if not place or TBD_RE.search(place):
                continue
            when = cell(c_when)
            m = re.search(r"\bday\s*(\d{1,2})\b", when, re.I)
            day = int(m.group(1)) if m else by_date.get(_date_in(when, start_date.year))
            label = Place(place, "magnet", 0).name
            if day not in days:
                warnings.append(f"Souvenir stop '{label}': set 'Date / day' to 'Day N' or an "
                                f"itinerary date to show it")
                continue
            if len(days[day]["extras"]) + len(days[day]["stops"]) >= MAX_STOPS_PER_DAY:
                warnings.append(f"Day {day}: too many stops; '{label}' not mapped")
                continue
            town = cell(c_town)
            text = place if not town or TBD_RE.search(town) or PIN_RE.search(place) \
                else f"{place}, {town}"
            collected = any(ch in cell(c_magnet) for ch in "☑✓✔xX")
            days[day]["extras"].append(Place(text, "magnet", day,
                                             note="Magnet collected" if collected else None))
    return start, start_date, days, warnings


# --------------------------------------------------------------- geocoding --

class Geocoder:
    """Nominatim lookups: cached, spaced, persisted, bounded per run."""

    def __init__(self, state_dir: Path):
        self.path = state_dir / f"geocode-cache-v{CACHE_FORMAT}.json"
        try:
            self.cache = json.loads(self.path.read_text())
            assert isinstance(self.cache, dict)
        except (FileNotFoundError, ValueError, AssertionError):
            self.cache = {}
        self.t0 = time.time()
        self.dirty = False
        self.used: set[str] = set()
        self.backing_off = False          # a network failure paused lookups

    @staticmethod
    def _key(query: str, box, town: bool) -> str:
        return query.lower() + (f"|{box[0]:.1f},{box[1]:.1f},{box[2]:.1f},{box[3]:.1f}"
                                if box else "|us") + ("|town" if town else "")

    def lookup(self, query: str, box=None, town: bool = False):
        """-> (lat, lon) | None (not found) | "pending" (not looked up yet)."""
        key = self._key(query, box, town)
        self.used.add(key)
        hit = self.cache.get(key)
        now = time.time()
        if hit and "lat" in hit:
            return hit["lat"], hit["lon"]
        if hit and hit.get("miss") and now - hit["at"] < MISS_RETRY_SECONDS:
            return None
        if not GEOCODE_ENABLED:
            return "disabled"
        if now - self.cache.get("_failed_at", 0) < FAILURE_BACKOFF_SECONDS:
            self.backing_off = True
            return "pending"
        # Spacing is persisted, so it also holds across cron runs.
        wait = self.cache.get("_last_request_at", 0) + REQUEST_GAP_SECONDS - now
        if now + max(wait, 0) - self.t0 > TIME_BUDGET_SECONDS:
            return "pending"
        if wait > 0:
            time.sleep(wait)
        now = time.time()
        self.cache["_last_request_at"] = now
        self.dirty = True
        self.save()                       # record the request before making it
        params = {"q": query, "format": "jsonv2", "limit": str(CANDIDATES), "countrycodes": "us"}
        if box:   # (N, W, S, E) -> viewbox=lon1,lat1,lon2,lat2, rounded outward to 0.1
            n, e = (math.ceil(v * 10) / 10 for v in (box[0], box[3]))
            w, s_ = (math.floor(v * 10) / 10 for v in (box[1], box[2]))
            params.update(viewbox=f"{w:.1f},{s_:.1f},{e:.1f},{n:.1f}", bounded="1")
        try:
            req = urllib.request.Request(f"{NOMINATIM_URL}?{urllib.parse.urlencode(params)}",
                                         headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as r:
                    body = r.read(MAX_RESPONSE_BYTES + 1)
            except urllib.error.HTTPError as exc:
                exc.close()
                raise
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("response too large")
            data = json.loads(body)
            if not isinstance(data, list):
                raise ValueError("unexpected response")
        except Exception:                # noqa: BLE001 -- back off, retry later
            self.cache["_failed_at"] = now
            self.backing_off = True
            self.dirty = True
            return "pending"
        hit = _pick(data, town)
        if hit is None:
            self.cache[key] = {"miss": True, "at": now}
            self.dirty = True
            return None
        lat, lon = hit
        self.cache[key] = {"lat": round(lat, 5), "lon": round(lon, 5), "at": now}
        self.dirty = True
        return self.cache[key]["lat"], self.cache[key]["lon"]

    def save(self, prune: bool = False):
        if prune:
            meta = {k for k in self.cache if k.startswith("_")}
            keep = {k: v for k, v in self.cache.items() if k in self.used or k in meta}
            if keep.keys() != self.cache.keys():
                self.cache, self.dirty = keep, True
        if self.dirty:
            _write(self.path, json.dumps(self.cache, separators=(",", ":")))
            self.dirty = False


def _pick(results: list, town: bool):
    """The first usable candidate's (lat, lon), or None. Skips areas, for a
    town anything that isn't a place, and malformed entries."""
    for r in results:
        if not isinstance(r, dict):
            continue
        meta = [r.get(k) for k in ("addresstype", "type", "category")]
        if not all(v is None or isinstance(v, str) for v in meta):
            continue                     # malformed: lists/objects aren't hashable
        addresstype, kind, category = meta
        if addresstype in AREA_TYPES or kind in AREA_TYPES:
            continue
        if town and category not in TOWN_CATEGORIES:
            continue
        coords = r.get("lat"), r.get("lon")
        if not all(isinstance(v, (str, int, float)) and not isinstance(v, bool)
                   for v in coords):
            continue                     # missing, or JSON true/false
        try:
            lat, lon = float(coords[0]), float(coords[1])
        except (ValueError, OverflowError):
            continue
        if -90 <= lat <= 90 and -180 <= lon <= 180:     # also rejects NaN
            return lat, lon
    return None


def _box(points, pad=NEARBY_PAD_DEGREES):
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return (max(lats) + pad, min(lons) - pad, min(lats) - pad, max(lons) + pad)  # N W S E


def _dist(a, b) -> float:
    # Equirectangular is plenty for ordering stops.
    x = math.radians(b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) / 2))
    y = math.radians(b[0] - a[0])
    return math.hypot(x, y)


def _insert_cheapest(route: list, place) -> None:
    """Insert place into route (ends fixed) where it adds the least distance."""
    p = (place.lat, place.lon)
    best, at = None, 1
    for i in range(1, len(route)):
        a, b = (route[i - 1].lat, route[i - 1].lon), (route[i].lat, route[i].lon)
        cost = _dist(a, p) + _dist(p, b) - _dist(a, b)
        if best is None or cost < best:
            best, at = cost, i
    route.insert(at, place)


def _locate(place: Place, geo: Geocoder, box) -> str | None:
    """Set place.lat/lon. -> None if placed, else a human-readable reason."""
    if place.pin:
        lat, lon = place.pin
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return "its pinned coordinates are out of range"
        place.lat, place.lon = lat, lon
        return None
    if not place.name:
        return "it has no name"
    problem = place.query_problem()
    if problem:
        return f"it {problem}; pin it with [lat, lon]"
    use_box = None if place.has_state and place.kind != "hike" else box
    if use_box is None and not place.has_state:
        return "it has no state and the day's route isn't placed yet"
    res = geo.lookup(place.query, use_box, town=place.required)
    if res == "disabled":
        return "lookups are turned off (TRIP_GEOCODE=off); pin it with [lat, lon]"
    if res == "pending":
        return PENDING
    if res is None:
        where = "in the US" if use_box is None else "near that day's route"
        return f"it couldn't be found {where}; pin it with [lat, lon]"
    place.lat, place.lon = res
    return None


# -------------------------------------------------------------- generating --

PENDING = "pending"     # _locate: not looked up yet (spaced out, or paused)


def _pending_summary(n: int, geo: Geocoder, what: str) -> str:
    """One line for n places still waiting for a lookup."""
    places = f"{n} place{'s' if n != 1 else ''}"
    if geo.backing_off:
        return (f"place lookups are paused after a network error and retry within "
                f"{FAILURE_BACKOFF_SECONDS // 60} minutes ({places} left{what})")
    per_run = max(1, TIME_BUDGET_SECONDS // max(REQUEST_GAP_SECONDS, 1))
    minutes = math.ceil(n / per_run) * SYNC_INTERVAL_MINUTES
    return f"looking up places: {places} left{what}, about {minutes} minutes"


def generate(md: str, geo: Geocoder) -> tuple[dict, list[str]]:
    """-> (waypoints doc, warnings). Raises Hold to keep the last good map."""
    start, start_date, days, warnings = parse(md)

    # 1. The skeleton: start and every overnight, all required.
    # Real problems are listed by name; places merely waiting for a lookup
    # are summarised as a count, so the notice stays short.
    missing, pending = [], 0
    for p in [start] + [days[d]["overnight"] for d in sorted(days)]:
        why = _locate(p, geo, None)
        if why == PENDING:
            pending += 1
        elif why:
            label = "the start" if p.kind == "start" else f"Day {p.day}'s overnight"
            missing.append(f"{label} '{p.name}': {why}")
    if missing or pending:
        geo.save()
        parts = missing[:10]
        if len(missing) > 10:
            parts.append(f"and {len(missing) - 10} more")
        if pending:
            parts.append(_pending_summary(pending, geo, ""))
        raise Hold("; ".join(parts))

    # 2. Optional places, near each day's route.
    waypoints = [start]
    prev = start
    pending = 0
    for day in sorted(days):
        d = days[day]
        box = _box([(prev.lat, prev.lon), (d["overnight"].lat, d["overnight"].lon)])
        route = [prev]
        for s in d["stops"]:                       # written order
            why = _locate(s, geo, box)
            if why == PENDING:
                pending += 1
            elif why:
                warnings.append(f"Day {day}: '{s.name}' left off the map: {why}")
            else:
                route.append(s)
        route.append(d["overnight"])
        for s in d["extras"]:                      # fitted in where cheapest
            why = _locate(s, geo, box)
            if why == PENDING:
                pending += 1
            elif why:
                warnings.append(f"Day {day}: '{s.name}' left off the map: {why}")
            else:
                _insert_cheapest(route, s)
        waypoints += route[1:]
        prev = d["overnight"]
    if pending:
        line = _pending_summary(pending, geo, " to add to the map")
        warnings.insert(0, line[0].upper() + line[1:])
    geo.save(prune=True)

    doc = {
        "_about": "Generated from trip-tracker.md on every sync; edit the tracker, not this.",
        "start_date": start_date.isoformat(),
        "drive_target_hours": 6,
        "waypoints": [
            {"day": p.day, "kind": p.kind, "name": p.name[:100] or "?",
             "lat": round(p.lat, 5), "lon": round(p.lon, 5), "status": p.status,
             **({"note": p.note} if p.note else {})}
            for p in waypoints
        ],
    }
    if len(doc["waypoints"]) > trip_route.MAX_WAYPOINTS:
        raise Hold(f"more than {trip_route.MAX_WAYPOINTS} places on the map")
    return doc, warnings


def _write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _write_if_changed(path: Path, text: str) -> bool:
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except FileNotFoundError:
        pass
    _write(path, text)
    return True


def status_path(out: Path) -> Path:
    return out.with_name(out.stem + "-status.json")


def run(tracker: Path, out: Path, state_dir: Path) -> int:
    md = tracker.read_text(encoding="utf-8")
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    geo = Geocoder(state_dir)
    try:
        doc, warnings = generate(md, geo)
        held = None
    except Hold as exc:
        doc, warnings, held = None, [], str(exc)

    status = {"held": held, "warnings": warnings[:50]}
    if doc is not None:
        trip_route.validate(doc)     # our own output; a failure here is a bug
        text = json.dumps(doc, indent=1, ensure_ascii=False, allow_nan=False) + "\n"
        if _write_if_changed(out, text):
            print(f"{stamp} waypoints: generated {len(doc['waypoints'])}"
                  + (f" ({len(warnings)} warnings)" if warnings else ""))
    if _write_if_changed(status_path(out), json.dumps(status, ensure_ascii=False) + "\n") \
            and held:
        print(f"{stamp} waypoints: held (last good map kept): {held}"[:400])
    return 0


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 4 and argv[0] == "generate":
            return run(Path(argv[1]), Path(argv[2]), Path(argv[3]))
        print(__doc__, file=sys.stderr)
        return 2
    except Exception as exc:             # noqa: BLE001 -- operational: retry next run
        print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} waypoints: failed: "
              f"{type(exc).__name__}: {exc}"[:300])
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
