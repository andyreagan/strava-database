#!/usr/bin/env python3
"""
strava_db.py  –  Build and maintain a local SQLite metadata database of
                 your Strava activities.

MODES
-----
  build-archive   Build the database from a Strava bulk-export archive ZIP.
                  Usage: python strava_db.py build-archive <path/to/export.zip>

  build-api       Pull every activity from the API (slow – respects rate limits).
                  Usage: python strava_db.py build-api

  update          Pull only activities newer than the most-recent one in the DB,
                  then re-verify the last ~30 days already stored.
                  Usage: python strava_db.py update

STREAMS (time series for the activity viewer; stored in streams.db)
-------
  update also fetches streams for up to --streams-budget (default 80)
  activities that have none, newest first, so new activities get charts
  and any backlog drains slowly within the daily rate limit.

  backfill-streams  Fetch streams for missing activities via the API,
                    sleeping through rate-limit windows.
                    Usage: python strava_db.py backfill-streams [--streams-budget 900]

  import-streams    Load original .fit/.gpx/.tcx files from a Strava export
                    (ZIP or extracted dir) into streams.db. Fast; no API use.
                    Usage: python strava_db.py import-streams <export.zip|dir> [--force]

QUERIES (convenience)
---------------------
  stats           Print a quick summary to stdout.
                  Usage: python strava_db.py stats

  backfill-detail Fetch the full detail endpoint for activities that are
                  missing workout_type (race / long run / workout flag).
                  Safe to interrupt and re-run — skips already-filled rows.
                  Use --sport-types Run Ride to limit scope.
                  NOTE: costs 1 req/activity; at the Read limit of
                  1 000 req/day, 9 000 activities takes ~9 days.
                  See GitHub issue #2.
                  Usage: python strava_db.py backfill-detail [--sport-types Run Ride]

RATE LIMITS
-----------
  Strava API rate limits (as of 2026):
    Overall : 200 requests / 15 min,  2 000 requests / day
    Read    : 100 requests / 15 min,  1 000 requests / day

  This script only makes read requests, so the tighter Read limits apply.
  The script sleeps automatically when it approaches the short-term limit.

ENV / .env
----------
  STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET,
  STRAVA_ACCESS_TOKEN, STRAVA_REFRESH_TOKEN,
  DB_PATH  (default: strava.db)
  STREAMS_DB_PATH  (default: streams.db)
"""

import argparse
import csv
import io
import os
import re
import sqlite3
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests
from dotenv import load_dotenv, set_key

import streams


def write_dotenv_tokens(access: str, refresh: str, path: Path = Path(".env")) -> None:
    """Persist refreshed tokens back into the .env file."""
    set_key(str(path), "STRAVA_ACCESS_TOKEN",  access)
    set_key(str(path), "STRAVA_REFRESH_TOKEN", refresh)


# ---------------------------------------------------------------------------
# Strava OAuth helper
# ---------------------------------------------------------------------------

STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
# Strava is moving the API to https://v3.api.strava.com in early 2027 (date
# TBA as of 2026-12; the earlier api-v3.strava.com / 2027-01-04 plan was
# withdrawn and that host will never exist). Keep this until they confirm.
STRAVA_API_BASE  = "https://www.strava.com/api/v3"

# Short-term: 100 req / 15 min.  We back off at 90 to stay safe.
_SHORT_TERM_LIMIT = 90
_SHORT_TERM_WINDOW_SECS = 15 * 60  # 15 minutes
# (connect, read) seconds. Without this a stalled response blocks forever.
_HTTP_TIMEOUT = (10, 60)

_request_times: list[float] = []   # timestamps of recent requests


def _record_request() -> None:
    now = time.monotonic()
    _request_times.append(now)
    # Drop entries older than the window
    cutoff = now - _SHORT_TERM_WINDOW_SECS
    while _request_times and _request_times[0] < cutoff:
        _request_times.pop(0)


def _maybe_sleep() -> None:
    """Sleep if we're close to the short-term rate limit."""
    if len(_request_times) >= _SHORT_TERM_LIMIT:
        oldest = _request_times[0]
        sleep_for = _SHORT_TERM_WINDOW_SECS - (time.monotonic() - oldest) + 2
        if sleep_for > 0:
            print(f"  [rate-limit] sleeping {sleep_for:.0f}s …", flush=True)
            time.sleep(sleep_for)
            # Clear stale entries
            cutoff = time.monotonic() - _SHORT_TERM_WINDOW_SECS
            while _request_times and _request_times[0] < cutoff:
                _request_times.pop(0)


class StravaClient:
    def __init__(self, client_id: str, client_secret: str,
                 access_token: str, refresh_token: str,
                 env_path: Path = Path(".env")):
        self.client_id     = client_id
        self.client_secret = client_secret
        self.access_token  = access_token
        self.refresh_token = refresh_token
        self.env_path      = env_path
        self.session       = requests.Session()

    # ------------------------------------------------------------------
    # Token management
    # ------------------------------------------------------------------

    def _refresh(self) -> None:
        print("  [auth] refreshing access token …", flush=True)
        resp = self.session.post(STRAVA_TOKEN_URL, data={
            "client_id":     self.client_id,
            "client_secret": self.client_secret,
            "grant_type":    "refresh_token",
            "refresh_token": self.refresh_token,
        }, timeout=_HTTP_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        self.access_token  = data["access_token"]
        self.refresh_token = data["refresh_token"]
        write_dotenv_tokens(self.access_token, self.refresh_token, self.env_path)
        print("  [auth] tokens updated.", flush=True)

    def _get(self, path: str, params: Optional[dict] = None,
             retry: bool = True) -> Any:
        _maybe_sleep()
        url = f"{STRAVA_API_BASE}{path}"
        headers = {"Authorization": f"Bearer {self.access_token}"}
        resp = self.session.get(url, headers=headers, params=params or {},
                                timeout=_HTTP_TIMEOUT)
        _record_request()

        if resp.status_code == 401 and retry:
            self._refresh()
            return self._get(path, params, retry=False)

        if resp.status_code == 429:
            # Hard rate-limit hit – back off for the full window
            print("  [rate-limit] 429 received – sleeping 15 min …", flush=True)
            time.sleep(_SHORT_TERM_WINDOW_SECS + 5)
            return self._get(path, params, retry=False)

        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # API helpers
    # ------------------------------------------------------------------

    def get_athlete(self) -> dict:
        return self._get("/athlete")

    def list_activities(self, page: int = 1, per_page: int = 100,
                        after: Optional[int] = None,
                        before: Optional[int] = None) -> list[dict]:
        params: dict = {"page": page, "per_page": per_page}
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before
        return self._get("/athlete/activities", params=params)

    def iter_all_activities(self, after: Optional[int] = None,
                            before: Optional[int] = None):
        """Yield every activity summary, handling pagination."""
        page = 1
        total = 0
        while True:
            batch = self.list_activities(page=page, per_page=100,
                                         after=after, before=before)
            if not batch:
                break
            for act in batch:
                yield act
                total += 1
            print(f"  fetched page {page} ({len(batch)} activities, "
                  f"{total} total) …", flush=True)
            page += 1
            if len(batch) < 100:
                break


# ---------------------------------------------------------------------------
# Schema & DB helpers
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    id                  INTEGER PRIMARY KEY,
    name                TEXT,
    sport_type          TEXT,   -- e.g. Ride, Run, Walk, Swim …
    type                TEXT,   -- legacy field kept for compat
    start_date          TEXT,   -- ISO-8601 UTC
    start_date_local    TEXT,   -- ISO-8601 local time
    timezone            TEXT,
    distance_m          REAL,   -- metres
    moving_time_s       INTEGER,-- seconds
    elapsed_time_s      INTEGER,-- seconds
    total_elevation_m   REAL,   -- metres
    average_speed_ms    REAL,   -- m/s
    max_speed_ms        REAL,
    average_heartrate   REAL,
    max_heartrate       REAL,
    average_watts       REAL,
    device_watts        INTEGER,-- boolean
    average_cadence     REAL,
    suffer_score        REAL,
    calories            REAL,
    gear_id             TEXT,
    gear_name           TEXT,
    commute             INTEGER,-- boolean
    trainer             INTEGER,-- boolean
    manual              INTEGER,-- boolean
    flagged             INTEGER,-- boolean
    visibility          TEXT,
    map_summary_polyline TEXT,
    achievement_count   INTEGER,
    kudos_count         INTEGER,
    comment_count       INTEGER,
    athlete_count       INTEGER,
    photo_count         INTEGER,
    pr_count            INTEGER,
    workout_type        INTEGER,-- 0=default,1=race,2=long run,3=workout (run)
                                -- 10=default,11=race,12=workout (ride); NULL=unknown
    source              TEXT,   -- "archive" | "api"
    fetched_at          TEXT    -- ISO-8601 UTC when we wrote this row
);

CREATE TABLE IF NOT EXISTS gear (
    id      TEXT PRIMARY KEY,
    name    TEXT,
    brand   TEXT,
    model   TEXT,
    distance_m REAL
);

CREATE TABLE IF NOT EXISTS meta (
    key     TEXT PRIMARY KEY,
    value   TEXT
);

CREATE TABLE IF NOT EXISTS components (
    id      TEXT PRIMARY KEY,   -- short slug, e.g. 'chain-a', 'zipp-303'
    type    TEXT NOT NULL,      -- chain | cassette | tires | wheelset | …
    name    TEXT,               -- free-form description
    notes   TEXT,
    created TEXT
);

CREATE TABLE IF NOT EXISTS component_installs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    component_id TEXT NOT NULL REFERENCES components(id),
    gear_id      TEXT,           -- bike parent (references gear(id)), or …
    parent_component_id TEXT REFERENCES components(id),  -- … component parent
    position     TEXT,           -- optional, e.g. 'front' / 'rear'
    start_date   TEXT NOT NULL,  -- ISO date (local)
    end_date     TEXT,           -- NULL = currently installed
    notes        TEXT,
    CHECK ((gear_id IS NULL) <> (parent_component_id IS NULL))
);

CREATE TABLE IF NOT EXISTS component_measurements (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    component_id TEXT NOT NULL REFERENCES components(id),
    date         TEXT NOT NULL,
    metric       TEXT NOT NULL,  -- e.g. 'wear-mm', 'tread-mm'
    value        REAL NOT NULL,
    notes        TEXT
);
"""

MIGRATE_INSTALL_PARENTS = """
ALTER TABLE component_installs RENAME TO _ci_old;
CREATE TABLE component_installs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    component_id TEXT NOT NULL REFERENCES components(id),
    gear_id      TEXT,
    parent_component_id TEXT REFERENCES components(id),
    position     TEXT,
    start_date   TEXT NOT NULL,
    end_date     TEXT,
    notes        TEXT,
    CHECK ((gear_id IS NULL) <> (parent_component_id IS NULL))
);
INSERT INTO component_installs
    (id, component_id, gear_id, position, start_date, end_date, notes)
    SELECT id, component_id, gear_id, position, start_date, end_date, notes
    FROM _ci_old;
DROP TABLE _ci_old;
"""


def open_db(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    cols = [r["name"] for r in con.execute("PRAGMA table_info(component_installs)")]
    if cols and "parent_component_id" not in cols:
        con.executescript(MIGRATE_INSTALL_PARENTS)
    con.commit()
    return con


def upsert_activity(con: sqlite3.Connection, row: dict) -> None:
    cols = list(row.keys())
    placeholders = ", ".join("?" * len(cols))
    col_names = ", ".join(cols)
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "id")
    sql = (f"INSERT INTO activities ({col_names}) VALUES ({placeholders}) "
           f"ON CONFLICT(id) DO UPDATE SET {updates}")
    con.execute(sql, list(row.values()))


def upsert_gear(con: sqlite3.Connection, row: dict) -> None:
    con.execute(
        "INSERT INTO gear (id, name, brand, model, distance_m) "
        "VALUES (:id, :name, :brand, :model, :distance_m) "
        "ON CONFLICT(id) DO UPDATE SET "
        "  name=excluded.name, brand=excluded.brand, "
        "  model=excluded.model, distance_m=excluded.distance_m",
        row)


def set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))


def get_meta(con: sqlite3.Connection, key: str) -> Optional[str]:
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Activity dict → DB row
# ---------------------------------------------------------------------------

def _s(d: dict, *keys):
    """Safely fetch a nested value from a dict."""
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def activity_to_row(act: dict, source: str = "api") -> dict:
    return {
        "id":                   act.get("id"),
        "name":                 act.get("name"),
        "sport_type":           act.get("sport_type") or act.get("type"),
        "type":                 act.get("type"),
        "start_date":           act.get("start_date"),
        "start_date_local":     act.get("start_date_local"),
        "timezone":             act.get("timezone"),
        "distance_m":           act.get("distance"),
        "moving_time_s":        act.get("moving_time"),
        "elapsed_time_s":       act.get("elapsed_time"),
        "total_elevation_m":    act.get("total_elevation_gain"),
        "average_speed_ms":     act.get("average_speed"),
        "max_speed_ms":         act.get("max_speed"),
        "average_heartrate":    act.get("average_heartrate"),
        "max_heartrate":        act.get("max_heartrate"),
        "average_watts":        act.get("average_watts"),
        "device_watts":         int(bool(act.get("device_watts"))),
        "average_cadence":      act.get("average_cadence"),
        "suffer_score":         act.get("suffer_score"),
        "calories":             act.get("calories"),
        "gear_id":              act.get("gear_id"),
        "gear_name":            _s(act, "gear", "name"),
        "commute":              int(bool(act.get("commute"))),
        "trainer":              int(bool(act.get("trainer"))),
        "manual":               int(bool(act.get("manual"))),
        "flagged":              int(bool(act.get("flagged"))),
        "visibility":           act.get("visibility"),
        "map_summary_polyline": _s(act, "map", "summary_polyline"),
        "achievement_count":    act.get("achievement_count"),
        "kudos_count":          act.get("kudos_count"),
        "comment_count":        act.get("comment_count"),
        "athlete_count":        act.get("athlete_count"),
        "photo_count":          act.get("total_photo_count"),
        "pr_count":             act.get("pr_count"),
        "workout_type":         act.get("workout_type"),  # None from summary; int from detail
        "source":               source,
        "fetched_at":           now_utc(),
    }


# ---------------------------------------------------------------------------
# Archive (ZIP) import
# ---------------------------------------------------------------------------

def import_archive(zip_path: str, db_path: str) -> None:
    """
    Import activities from a Strava bulk-export ZIP.

    The archive contains:
      activities.csv          – one row per activity (summary metadata)
      activities/<id>.gpx     – optional GPS tracks (we skip these)
    """
    print(f"Opening archive: {zip_path}", flush=True)
    con = open_db(db_path)
    count = 0

    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()

        # --- activities.csv ---
        csv_names = [n for n in names if n.lower().endswith("activities.csv")]
        if not csv_names:
            sys.exit("ERROR: No activities.csv found in the archive.")
        csv_name = csv_names[0]
        print(f"  Parsing {csv_name} …", flush=True)

        with zf.open(csv_name) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8-sig")
            reader = csv.DictReader(text)
            for csv_row in reader:
                row = _csv_row_to_db(csv_row)
                if row["id"] is None:
                    continue
                upsert_activity(con, row)
                count += 1
                if count % 500 == 0:
                    print(f"  … {count} activities imported", flush=True)

        con.commit()
        set_meta(con, "last_archive_import", now_utc())
        set_meta(con, "source", "archive")
        con.commit()

    print(f"Done. Imported {count} activities from archive → {db_path}")


def _csv_row_to_db(r: dict) -> dict:
    """Map a Strava export CSV row to our DB schema."""

    def _float(v):
        try:
            return float(v) if v not in (None, "", "—") else None
        except (TypeError, ValueError):
            return None

    def _int(v):
        try:
            return int(v) if v not in (None, "", "—") else None
        except (TypeError, ValueError):
            return None

    def _bool(v):
        return 1 if str(v).strip().lower() in ("true", "1", "yes") else 0

    # The CSV uses column names like "Activity ID", "Activity Name", etc.
    # Map the known columns; anything else is ignored.
    act_id   = _int(r.get("Activity ID") or r.get("id"))
    dist_raw = _float(r.get("Distance") or r.get("distance"))          # km in CSV
    # Moving/elapsed times are stored as "H:MM:SS" strings in the archive
    moving   = _hms_to_seconds(r.get("Moving Time") or r.get("moving_time", ""))
    elapsed  = _hms_to_seconds(r.get("Elapsed Time") or r.get("elapsed_time", ""))
    # Elevation: metres
    elev_raw = _float(r.get("Elevation Gain") or r.get("total_elevation_gain"))

    return {
        "id":                   act_id,
        "name":                 r.get("Activity Name") or r.get("name"),
        "sport_type":           r.get("Activity Type") or r.get("sport_type") or r.get("type"),
        "type":                 r.get("Activity Type") or r.get("type"),
        "start_date":           _iso(r.get("Activity Date") or r.get("start_date")),
        "start_date_local":     _iso(r.get("Activity Date") or r.get("start_date_local")),
        "timezone":             r.get("timezone"),
        "distance_m":           dist_raw * 1000 if dist_raw is not None else None,
        "moving_time_s":        moving,
        "elapsed_time_s":       elapsed,
        "total_elevation_m":    elev_raw,
        "average_speed_ms":     _float(r.get("Average Speed") or r.get("average_speed")),
        "max_speed_ms":         _float(r.get("Max Speed")     or r.get("max_speed")),
        "average_heartrate":    _float(r.get("Average Heart Rate") or r.get("average_heartrate")),
        "max_heartrate":        _float(r.get("Max Heart Rate")     or r.get("max_heartrate")),
        "average_watts":        _float(r.get("Average Watts")      or r.get("average_watts")),
        "device_watts":         _bool(r.get("device_watts", 0)),
        "average_cadence":      _float(r.get("Average Cadence")    or r.get("average_cadence")),
        "suffer_score":         _float(r.get("Relative Effort")    or r.get("suffer_score")),
        "calories":             _float(r.get("Calories")           or r.get("calories")),
        "gear_id":              r.get("gear_id"),
        "gear_name":            r.get("Gear") or r.get("gear_name"),
        "commute":              _bool(r.get("Commute") or r.get("commute", 0)),
        "trainer":              _bool(r.get("trainer", 0)),
        "manual":               _bool(r.get("manual", 0)),
        "flagged":              _bool(r.get("flagged", 0)),
        "visibility":           r.get("visibility"),
        "map_summary_polyline": r.get("map_summary_polyline"),
        "achievement_count":    _int(r.get("achievement_count")),
        "kudos_count":          _int(r.get("kudos_count")),
        "comment_count":        _int(r.get("comment_count")),
        "athlete_count":        _int(r.get("athlete_count")),
        "photo_count":          _int(r.get("photo_count")),
        "pr_count":             _int(r.get("pr_count")),
        "source":               "archive",
        "fetched_at":           now_utc(),
    }


def _hms_to_seconds(v: str) -> Optional[int]:
    """Convert 'H:MM:SS' or 'MM:SS' or bare seconds to int seconds."""
    if not v:
        return None
    v = str(v).strip()
    # Already an integer string?
    try:
        return int(v)
    except ValueError:
        pass
    parts = v.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        pass
    return None


def _iso(v: str) -> Optional[str]:
    """Best-effort parse of various date strings to ISO-8601."""
    if not v:
        return None
    # Already ISO
    if re.match(r"\d{4}-\d{2}-\d{2}T", v):
        return v
    # "Mar 15, 2025, 7:30:00 AM" (Strava export format)
    for fmt in (
        "%b %d, %Y, %I:%M:%S %p",
        "%b %d, %Y, %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(v, fmt).isoformat()
        except ValueError:
            pass
    return v  # pass through as-is


# ---------------------------------------------------------------------------
# API import
# ---------------------------------------------------------------------------

def build_from_api(client: StravaClient, con: sqlite3.Connection,
                   after: Optional[int] = None) -> int:
    """Fetch all (or post-`after`) activities from the API. Returns count."""
    count = 0
    for act in client.iter_all_activities(after=after):
        row = activity_to_row(act, source="api")
        upsert_activity(con, row)
        count += 1
        if count % 50 == 0:
            con.commit()
    con.commit()
    return count


def do_build_api(client: StravaClient, db_path: str) -> None:
    con = open_db(db_path)
    print("Pulling all activities from Strava API …", flush=True)
    print("(This may take a long time and will pause for rate limits.)\n",
          flush=True)
    n = build_from_api(client, con)
    set_meta(con, "last_full_pull", now_utc())
    con.commit()
    print(f"\nDone. {n} activities written to {db_path}")


def do_update(client: StravaClient, db_path: str,
              verify_days: int = 30) -> None:
    """
    1. Fetch activities newer than the most-recent row in the DB.
    2. Re-fetch and re-verify the last `verify_days` days already stored.
    """
    con = open_db(db_path)

    # ---- Step 1: new activities ----
    row = con.execute(
        "SELECT MAX(start_date) as md FROM activities"
    ).fetchone()
    latest_date = row["md"] if row and row["md"] else None

    if latest_date:
        # Convert ISO string to Unix timestamp
        # Handle both with and without timezone suffix
        dt_str = latest_date.rstrip("Z")
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(dt_str, fmt.rstrip("z").rstrip("%z"))
                break
            except ValueError:
                continue
        else:
            dt = datetime.fromisoformat(dt_str)
        after_ts = int(dt.timestamp())
        print(f"Most recent activity in DB: {latest_date}")
        print(f"Fetching activities after {latest_date} …", flush=True)
    else:
        after_ts = None
        print("DB is empty – fetching everything …", flush=True)

    n_new = build_from_api(client, con, after=after_ts)
    print(f"  {n_new} new activities added.", flush=True)

    # ---- Step 2: verify recent window ----
    cutoff_dt = datetime.now(timezone.utc)
    cutoff_ts = int(cutoff_dt.timestamp())
    window_start_ts = cutoff_ts - verify_days * 86400

    print(f"\nRe-verifying the last {verify_days} days …", flush=True)
    # Fetch from API for the verification window
    api_acts: dict[int, dict] = {}
    for act in client.iter_all_activities(after=window_start_ts):
        api_acts[act["id"]] = act

    # Compare with what we have stored
    rows = con.execute(
        "SELECT id FROM activities WHERE start_date >= ?",
        (datetime.utcfromtimestamp(window_start_ts).isoformat(),)
    ).fetchall()
    db_ids = {r["id"] for r in rows}

    missing = set(api_acts.keys()) - db_ids
    extra   = db_ids - set(api_acts.keys())

    if missing:
        print(f"  Found {len(missing)} activities in API but not in DB "
              f"– inserting …", flush=True)
        for act_id in missing:
            upsert_activity(con, activity_to_row(api_acts[act_id], "api"))

    if extra:
        print(f"  WARNING: {len(extra)} activity IDs in DB not found via "
              f"API (possibly deleted or private): {extra}")

    # Overwrite all rows in the window with fresh API data
    for act in api_acts.values():
        upsert_activity(con, activity_to_row(act, "api"))

    # ---- Step 3: resolve gear names ----
    resolve_gear_names(client, con)

    con.commit()
    set_meta(con, "last_update", now_utc())
    con.commit()
    print(f"\nUpdate complete. DB: {db_path}")


def resolve_gear_names(client: StravaClient, con: sqlite3.Connection) -> None:
    """
    Fill activities.gear_name from the gear table.

    The activity-list endpoint returns gear_id but not the gear name, so any
    gear_id not yet in the gear table is fetched once via /gear/{id} — one
    request per new bike/shoe, instead of one per activity.
    """
    ids = [r["gear_id"] for r in con.execute(
        "SELECT DISTINCT gear_id FROM activities "
        "WHERE gear_id IS NOT NULL AND gear_name IS NULL"
    )]
    if not ids:
        return

    known = {r["id"] for r in con.execute("SELECT id FROM gear")}
    for gid in ids:
        if gid in known:
            continue
        try:
            g = client._get(f"/gear/{gid}")
        except Exception as exc:
            print(f"  [gear] {gid}: ERROR {exc}")
            continue
        name = g.get("name") or " ".join(
            filter(None, [g.get("brand_name"), g.get("model_name")]))
        upsert_gear(con, {
            "id":         gid,
            "name":       name,
            "brand":      g.get("brand_name"),
            "model":      g.get("model_name"),
            # gear.distance_m holds Strava's converted_distance (miles),
            # matching the rows imported from the archive export
            "distance_m": g.get("converted_distance"),
        })
        print(f"  [gear] fetched {gid}: {name}", flush=True)

    n = con.execute(
        "UPDATE activities SET gear_name = "
        "  (SELECT name FROM gear WHERE gear.id = activities.gear_id) "
        "WHERE gear_id IS NOT NULL AND gear_name IS NULL "
        "  AND gear_id IN (SELECT id FROM gear)"
    ).rowcount
    if n:
        print(f"  [gear] filled gear_name on {n} activities.")
    con.commit()


# ---------------------------------------------------------------------------
# Backfill detail fields (workout_type, gear_name) — issue #2
# ---------------------------------------------------------------------------

WORKOUT_TYPE_LABELS = {
    0: "Default", 1: "Race", 2: "Long Run", 3: "Workout",
    10: "Default", 11: "Race", 12: "Workout",
}


def do_backfill_detail(client: StravaClient, db_path: str,
                       sport_types: Optional[list[str]] = None) -> None:
    """
    Fetch the full detail endpoint for activities where workout_type IS NULL,
    storing workout_type and refreshing gear_name.

    Respects the Read rate limit (100 req / 15 min, 1 000 req / day).
    Safe to interrupt and re-run — already-filled rows are skipped.
    """
    con = open_db(db_path)

    where_types = ""
    params: list = []
    if sport_types:
        placeholders = ",".join("?" * len(sport_types))
        where_types = f"AND sport_type IN ({placeholders})"
        params = sport_types

    rows = con.execute(
        f"SELECT id, sport_type FROM activities "
        f"WHERE workout_type IS NULL {where_types} "
        f"ORDER BY start_date_local DESC",
        params,
    ).fetchall()

    total = len(rows)
    print(f"Backfilling detail for {total} activities "
          f"(workout_type IS NULL{', sport_types=' + str(sport_types) if sport_types else ''}) …")
    print(f"At 1 000 req/day this will take ≥ {total / 1000:.1f} days.\n")

    for i, row in enumerate(rows, 1):
        act_id, sport_type = row["id"], row["sport_type"]
        try:
            detail = client._get(f"/activities/{act_id}")
        except Exception as exc:
            print(f"  [{i}/{total}] {act_id}: ERROR {exc}")
            continue

        wt        = detail.get("workout_type")
        gear_name = _s(detail, "gear", "name")

        con.execute(
            "UPDATE activities SET workout_type=?, gear_name=COALESCE(?, gear_name) "
            "WHERE id=?",
            (wt, gear_name, act_id),
        )
        if i % 50 == 0:
            con.commit()

        label = WORKOUT_TYPE_LABELS.get(wt, "—") if wt is not None else "—"
        print(f"  [{i}/{total}] {act_id}  {(sport_type or ''):<16} "
              f"workout_type={wt} ({label})  gear={gear_name or '—'}")

    con.commit()
    set_meta(con, "last_backfill_detail", now_utc())
    con.commit()
    print(f"\nBackfill complete. {total} activities processed.")


# ---------------------------------------------------------------------------
# Component log — swaps, state snapshots, and wear measurements
# ---------------------------------------------------------------------------

def _today() -> str:
    return datetime.now().date().isoformat()


def _now() -> str:
    return datetime.now().isoformat(timespec="minutes")


def resolve_bike(con: sqlite3.Connection, s: str) -> str:
    """Resolve a bike by gear id ('b…') or case-insensitive name substring."""
    row = con.execute("SELECT id FROM gear WHERE id = ?", (s,)).fetchone()
    if row:
        return row["id"]
    matches = con.execute(
        "SELECT id, name FROM gear WHERE id LIKE 'b%' AND name LIKE ?",
        (f"%{s}%",)).fetchall()
    if len(matches) == 1:
        return matches[0]["id"]
    if not matches:
        sys.exit(f"No bike matching '{s}'. Known bikes:\n" + "\n".join(
            f"  {r['id']}  {r['name']}" for r in
            con.execute("SELECT id, name FROM gear WHERE id LIKE 'b%'")))
    sys.exit(f"Ambiguous bike '{s}': " +
             ", ".join(f"{r['name']} ({r['id']})" for r in matches))


# Which rides wear a component of this type: 'outdoor' excludes trainer
# (VirtualRide) miles, 'virtual' counts only them, default is all rides.
# Anything mounted under a 'trainer' component is forced to 'virtual'.
SPORT_SCOPE = {
    "wheelset": "outdoor",
    "tires":    "outdoor",
    "cassette": "outdoor",
    "trainer":  "virtual",
}


def resolve_target(con: sqlite3.Connection, s: str):
    """Resolve an install target: an existing component id, else a bike."""
    row = con.execute("SELECT id FROM components WHERE id = ?",
                      (s.lower(),)).fetchone()
    if row:
        return "component", row["id"]
    return "gear", resolve_bike(con, s)


def _component_type(con: sqlite3.Connection, comp: str) -> str:
    return con.execute("SELECT type FROM components WHERE id=?",
                       (comp,)).fetchone()["type"]


def _get_component(con: sqlite3.Connection, spec: str,
                   ctype: Optional[str] = None,
                   name: Optional[str] = None) -> str:
    """
    Fetch or create a component.  `spec` is a slug, optionally 'slug:type'
    to create on the fly (e.g. 'nx-chain:chain').
    """
    slug, _, inline_type = spec.partition(":")
    slug = slug.lower()
    ctype = inline_type or ctype
    row = con.execute("SELECT id FROM components WHERE id = ?", (slug,)).fetchone()
    if row:
        return slug
    if not ctype:
        sys.exit(f"Unknown component '{slug}'. Create it by giving a type: "
                 f"'{slug}:chain' or --type chain")
    con.execute("INSERT INTO components (id, type, name, created) VALUES (?,?,?,?)",
                (slug, ctype, name, _today()))
    print(f"  created component '{slug}' (type: {ctype})")
    return slug


def _close_install(con: sqlite3.Connection, install_id: int, date: str) -> None:
    con.execute("UPDATE component_installs SET end_date=? WHERE id=?",
                (date, install_id))


def _open_installs(con: sqlite3.Connection, *, component_id=None, gear_id=None,
                   parent_id=None):
    q = ("SELECT ci.*, c.type, c.name AS cname FROM component_installs ci "
         "JOIN components c ON c.id = ci.component_id WHERE ci.end_date IS NULL")
    params = []
    if component_id:
        q += " AND ci.component_id = ?"; params.append(component_id)
    if gear_id:
        q += " AND ci.gear_id = ?"; params.append(gear_id)
    if parent_id:
        q += " AND ci.parent_component_id = ?"; params.append(parent_id)
    return con.execute(q, params).fetchall()


def _installs_of(con: sqlite3.Connection, comp: str):
    return con.execute(
        "SELECT ci.*, c.type FROM component_installs ci "
        "JOIN components c ON c.id = ci.component_id "
        "WHERE ci.component_id = ? ORDER BY ci.start_date", (comp,)).fetchall()


def _mounted_on(con: sqlite3.Connection, inst) -> str:
    return (gear_name_of(con, inst["gear_id"]) if inst["gear_id"]
            else inst["parent_component_id"])


def _install(con: sqlite3.Connection, comp: str, kind: str, target_id: str,
             date: str, position: Optional[str] = None,
             notes: Optional[str] = None) -> None:
    """Mount `comp` on a bike or component, displacing same-type/position."""
    ctype = _component_type(con, comp)
    tname = gear_name_of(con, target_id) if kind == "gear" else target_id
    for inst in _open_installs(con, component_id=comp):
        _close_install(con, inst["id"], date)
        print(f"  {comp} removed from {_mounted_on(con, inst)} as of {date}")
    siblings = (_open_installs(con, gear_id=target_id) if kind == "gear"
                else _open_installs(con, parent_id=target_id))
    for inst in siblings:
        if inst["type"] == ctype and (inst["position"] or None) == (position or None):
            _close_install(con, inst["id"], date)
            print(f"  {inst['component_id']} displaced from {tname} as of {date}")
    con.execute(
        "INSERT INTO component_installs (component_id, gear_id, "
        "parent_component_id, position, start_date, notes) VALUES (?,?,?,?,?,?)",
        (comp, target_id if kind == "gear" else None,
         target_id if kind == "component" else None, position, date, notes))
    pos = f" ({position})" if position else ""
    print(f"  {comp}{pos} installed on {tname} as of {date}")


def gear_name_of(con: sqlite3.Connection, gear_id: str) -> str:
    row = con.execute("SELECT name FROM gear WHERE id=?", (gear_id,)).fetchone()
    return row["name"] if row and row["name"] else gear_id


def _bike_windows(con: sqlite3.Connection, inst) -> list:
    """
    Resolve an install to concrete (bike, start, end, via_trainer) windows.
    A component mounted on another component inherits that parent's bike
    windows, intersected with its own mount dates.
    """
    if inst["gear_id"]:
        return [(inst["gear_id"], inst["start_date"], inst["end_date"], False)]
    parent = inst["parent_component_id"]
    p_is_trainer = _component_type(con, parent) == "trainer"
    out = []
    for pi in _installs_of(con, parent):
        for g, s, e, vt in _bike_windows(con, pi):
            s2 = max(inst["start_date"], s)
            ends = [x for x in (inst["end_date"], e) if x is not None]
            e2 = min(ends) if ends else None
            if e2 is None or s2 < e2:
                out.append((g, s2, e2, vt or p_is_trainer))
    return out


def _install_miles(con: sqlite3.Connection, inst,
                   ctype: Optional[str] = None,
                   gear_id: Optional[str] = None) -> float:
    """
    Miles this install accrued: rides on the resolved bike(s) during the
    mount window(s), filtered by what actually wears this component type
    (trainer rides don't wear wheels/tires/cassettes, and only trainer
    rides wear the trainer and whatever is mounted on it). With `gear_id`,
    only rides on that bike count.
    """
    ctype = ctype or _component_type(con, inst["component_id"])
    total = 0.0
    for g, s, e, via_trainer in _bike_windows(con, inst):
        if gear_id and g != gear_id:
            continue
        scope = "virtual" if via_trainer else SPORT_SCOPE.get(ctype, "all")
        # Half-open window [on, off): a date-only boundary means midnight,
        # so contiguous installs never double-count a swap-day ride.
        q = ("SELECT COALESCE(SUM(distance_m),0) AS d FROM activities "
             "WHERE gear_id = ? AND datetime(start_date_local) >= datetime(?) ")
        params = [g, s]
        if e is not None:
            q += "AND datetime(start_date_local) < datetime(?) "
            params.append(e)
        if scope == "virtual":
            q += "AND sport_type = 'VirtualRide' "
        elif scope == "outdoor":
            q += "AND sport_type <> 'VirtualRide' "
        total += con.execute(q, params).fetchone()["d"]
    return total * M_TO_MILES


def _component_lifetime_miles(con: sqlite3.Connection, comp: str) -> float:
    return sum(_install_miles(con, i, i["type"]) for i in _installs_of(con, comp))


def _current_bike(con: sqlite3.Connection, comp: str) -> Optional[str]:
    for inst in _open_installs(con, component_id=comp):
        if inst["gear_id"]:
            return inst["gear_id"]
        return _current_bike(con, inst["parent_component_id"])
    return None


def do_component(db_path: str, action: str, rest: list, args) -> None:
    con = open_db(db_path)
    # Boundaries are timestamps: default is now-with-time, so a swap logged
    # between two same-day rides attributes each ride correctly. A date-only
    # value means midnight (start of that day).
    date = (args.date or _now()).replace(" ", "T")

    if action == "install":
        if len(rest) != 2:
            sys.exit("usage: strava-db component install <component[:type]> "
                     "<bike-or-component> [--type TYPE] [--position POS] "
                     "[--date YYYY-MM-DD]")
        comp = _get_component(con, rest[0], ctype=args.type, name=args.name)
        kind, target_id = resolve_target(con, rest[1])
        if target_id == comp:
            sys.exit(f"Cannot install {comp} on itself.")
        _install(con, comp, kind, target_id, date,
                 position=args.position, notes=args.notes)

    elif action == "remove":
        if len(rest) != 1:
            sys.exit("usage: strava-db component remove <component> [--date …]")
        comp = _get_component(con, rest[0])
        installs = _open_installs(con, component_id=comp)
        if not installs:
            sys.exit(f"{comp} is not currently installed on anything.")
        for inst in installs:
            _close_install(con, inst["id"], date)
            print(f"  {comp} removed from {_mounted_on(con, inst)} as of {date}")

    elif action == "state":
        # Declare the bike's full current setup (recover from missed swaps,
        # or seed a new bike's stock build).  Declared components already on
        # the bike are left untouched; others are (re)installed; open installs
        # on the bike NOT in the list are closed.
        if len(rest) < 2:
            sys.exit("usage: strava-db component state <bike> <comp[:type]> … "
                     "[--date YYYY-MM-DD]")
        gear_id = resolve_bike(con, rest[0])
        comps = [_get_component(con, spec, ctype=args.type) for spec in rest[1:]]
        current = {i["component_id"]: i for i in _open_installs(con, gear_id=gear_id)}
        for stale in set(current) - set(comps):
            _close_install(con, current[stale]["id"], date)
            print(f"  {stale} removed from {gear_name_of(con, gear_id)} "
                  f"as of {date}")
        for comp in comps:
            if comp in current:
                print(f"  {comp} unchanged (on since {current[comp]['start_date']})")
            else:
                _install(con, comp, "gear", gear_id, date)

    elif action == "measure":
        if len(rest) != 2:
            sys.exit("usage: strava-db component measure <component> <value> "
                     "[--metric wear-mm] [--date …] [--notes …]")
        comp = _get_component(con, rest[0])
        con.execute(
            "INSERT INTO component_measurements "
            "(component_id, date, metric, value, notes) VALUES (?,?,?,?,?)",
            (comp, date, args.metric, float(rest[1]), args.notes))
        miles = _component_lifetime_miles(con, comp)
        print(f"  {comp}: {args.metric} = {rest[1]} on {date} "
              f"({miles:,.0f} lifetime mi)")

    elif action == "status":
        gear_filter = resolve_bike(con, rest[0]) if rest else None
        opens = _open_installs(con)
        if not opens:
            print("Nothing installed. Log with: strava-db component install …")
        kids: dict[str, list] = {}
        roots: dict[str, list] = {}
        for inst in opens:
            if inst["gear_id"]:
                roots.setdefault(inst["gear_id"], []).append(inst)
            else:
                kids.setdefault(inst["parent_component_id"], []).append(inst)

        def show(inst, depth: int) -> None:
            comp = inst["component_id"]
            pos = f" [{inst['position']}]" if inst["position"] else ""
            since = _install_miles(con, inst, inst["type"])
            life = _component_lifetime_miles(con, comp)
            m = con.execute(
                "SELECT date, metric, value FROM component_measurements "
                "WHERE component_id=? ORDER BY date DESC LIMIT 1",
                (comp,)).fetchone()
            meas = f"  last: {m['metric']}={m['value']} ({m['date']})" if m else ""
            pad = "  " * (depth + 1)
            print(f"{pad}{inst['type']:<9} {comp + pos:<20} "
                  f"since {inst['start_date']}  "
                  f"{since:7,.0f} mi install  "
                  f"{life:7,.0f} mi lifetime{meas}")
            for k in sorted(kids.get(comp, []), key=lambda i: i["type"]):
                show(k, depth + 1)

        for gid in sorted(roots, key=lambda g: gear_name_of(con, g)):
            if gear_filter and gid != gear_filter:
                continue
            print(f"\n{gear_name_of(con, gid)} ({gid})")
            for inst in sorted(roots[gid], key=lambda i: i["type"]):
                show(inst, 0)

        if not gear_filter:
            open_ids = {i["component_id"] for i in opens}
            parked = [p for p in kids if p not in open_ids]
            if parked:
                print("\nNot currently mounted:")
                for p in sorted(parked):
                    last = con.execute(
                        "SELECT * FROM component_installs WHERE component_id=? "
                        "AND gear_id IS NOT NULL ORDER BY end_date DESC LIMIT 1",
                        (p,)).fetchone()
                    where = (f" — last on {gear_name_of(con, last['gear_id'])} "
                             f"until {last['end_date']}" if last else "")
                    print(f"  {_component_type(con, p):<9} {p}{where}")
                    for k in sorted(kids[p], key=lambda i: i["type"]):
                        show(k, 1)

    elif action == "inventory":
        rows = con.execute(
            "SELECT id, type, name FROM components ORDER BY type, id").fetchall()
        if not rows:
            print("No components yet. Log with: strava-db component install …")
        mounted, parked, retired = [], [], []
        for c in rows:
            comp = c["id"]
            life = _component_lifetime_miles(con, comp)
            m = con.execute(
                "SELECT date, metric, value FROM component_measurements "
                "WHERE component_id=? ORDER BY date DESC LIMIT 1",
                (comp,)).fetchone()
            meas = f"  last: {m['metric']}={m['value']} ({m['date']})" if m else ""
            opens = _open_installs(con, component_id=comp)
            if opens:
                inst = opens[0]
                path, cur, on_bike = [], inst, False
                while True:
                    if cur["gear_id"]:
                        path.append(gear_name_of(con, cur["gear_id"]))
                        on_bike = True
                        break
                    path.append(cur["parent_component_id"])
                    up = _open_installs(con,
                                        component_id=cur["parent_component_id"])
                    if not up:
                        break
                    cur = up[0]
                pos = f" [{inst['position']}]" if inst["position"] else ""
                entry = (f"  {c['type']:<9} {comp + pos:<22} on "
                         f"{' → '.join(path):<32} since {inst['start_date']}  "
                         f"{life:7,.0f} mi{meas}")
                (mounted if on_bike else parked).append(entry)
            else:
                last = con.execute(
                    "SELECT * FROM component_installs WHERE component_id=? "
                    "ORDER BY COALESCE(end_date, start_date) DESC LIMIT 1",
                    (comp,)).fetchone()
                where = (f"last on {_mounted_on(con, last)} "
                         f"until {last['end_date'] or '?'}" if last
                         else "never installed")
                retired.append(f"  {c['type']:<9} {comp:<22} {where:<40} "
                               f"{life:7,.0f} mi{meas}")
        for title, entries in (("Mounted:", mounted),
                               ("Parked (on an unmounted parent):", parked),
                               ("Retired / off:", retired)):
            if entries:
                print(f"\n{title}")
                for e in entries:
                    print(e)

    elif action == "history":
        if len(rest) != 1:
            sys.exit("usage: strava-db component history <component>")
        comp = _get_component(con, rest[0])
        print(f"{comp} — installs:")
        for inst in _installs_of(con, comp):
            end = inst["end_date"] or "now"
            print(f"  {inst['start_date']} → {end:<10}  "
                  f"{_mounted_on(con, inst):<20} "
                  f"{_install_miles(con, inst, inst['type']):7,.0f} mi")
        rows = con.execute(
            "SELECT * FROM component_measurements WHERE component_id=? "
            "ORDER BY date", (comp,)).fetchall()
        if rows:
            print(f"{comp} — measurements:")
            for m in rows:
                notes = f"  ({m['notes']})" if m["notes"] else ""
                print(f"  {m['date']}  {m['metric']} = {m['value']}{notes}")

    elif action == "org":
        # Org-mode tables for a bike's page in ~/brain: the current setup
        # (nested parts indented under their parent) and every part that
        # has come off it. Evaluated by the blog build, see firefly1169.org.
        if len(rest) != 1:
            sys.exit("usage: strava-db component org <bike>")
        gear_id = resolve_bike(con, rest[0])

        def last_meas(comp: str) -> str:
            m = con.execute(
                "SELECT date, metric, value FROM component_measurements "
                "WHERE component_id=? ORDER BY date DESC LIMIT 1",
                (comp,)).fetchone()
            return f"{m['metric']} {m['value']:g} ({m['date'][:10]})" if m else ""

        def label(inst) -> str:
            c = con.execute("SELECT name FROM components WHERE id=?",
                            (inst["component_id"],)).fetchone()
            pos = f" ({inst['position']})" if inst["position"] else ""
            return (c["name"] or inst["component_id"]) + pos

        rows = []

        def walk(inst, depth: int) -> None:
            comp = inst["component_id"]
            rows.append((("↳ " * depth) + inst["type"], label(inst),
                         inst["start_date"][:10],
                         _install_miles(con, inst, inst["type"], gear_id),
                         _component_lifetime_miles(con, comp), last_meas(comp)))
            for k in sorted(_open_installs(con, parent_id=comp),
                            key=lambda i: i["type"]):
                walk(k, depth + 1)

        for inst in sorted(_open_installs(con, gear_id=gear_id),
                           key=lambda i: i["type"]):
            walk(inst, 0)

        print(f"Current setup on {gear_name_of(con, gear_id)}, "
              f"as of {_today()}:\n")
        if rows:
            measured = any(r[5] for r in rows)
            print("| Part | Component | Since | Miles here | Lifetime miles |"
                  + (" Last measured |" if measured else ""))
            print("|-")
            for r in rows:
                print(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]:.0f} | {r[4]:.0f} |"
                      + (f" {r[5]} |" if measured else ""))
        else:
            print("No components logged.")

        past = []
        for inst in con.execute(
                "SELECT ci.*, c.type FROM component_installs ci "
                "JOIN components c ON c.id = ci.component_id "
                "WHERE ci.end_date IS NOT NULL ORDER BY ci.start_date").fetchall():
            # On/off are when it was on *this* bike: a part riding on a
            # trainer or wheelset that moved between bikes has one window each.
            wins = [(s, e) for g, s, e, _ in _bike_windows(con, inst)
                    if g == gear_id]
            if wins:
                ends = [e for _, e in wins]
                off = None if None in ends else max(ends)
                past.append((inst["type"], label(inst),
                             min(s for s, _ in wins)[:10],
                             off[:10] if off else "",
                             _install_miles(con, inst, inst["type"], gear_id),
                             _component_lifetime_miles(con, inst["component_id"])))
        if past:
            print("\nPast components:\n")
            print("| Part | Component | On | Off | Miles here | Lifetime miles |")
            print("|-")
            for r in past:
                print(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]} | {r[4]:.0f} "
                      f"| {r[5]:.0f} |")

    else:
        sys.exit(f"Unknown component action '{action}'. Use: install | remove "
                 "| state | measure | status | inventory | history | org")

    con.commit()


# ---------------------------------------------------------------------------
# Interactive TUI — same operations, menu-driven; echoes the pure-CLI
# equivalent of every action so the commands stay learnable.
# ---------------------------------------------------------------------------

def _cli_args(**kw) -> argparse.Namespace:
    base = dict(date=None, type=None, position=None, name=None,
                metric="wear-mm", notes=None)
    base.update(kw)
    return argparse.Namespace(**base)


def _choose(prompt: str, options: list):
    """Numbered menu. `options` is a list of (label, value)."""
    print(f"\n{prompt}")
    for i, (label, _) in enumerate(options, 1):
        print(f"  {i}) {label}")
    while True:
        raw = input("> [1] ").strip()
        if not raw:
            return options[0][1]
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][1]
        print("  pick a number from the list")


def _ask(prompt: str, default: str = "") -> str:
    raw = input(f"{prompt} [{default}] ").strip()
    return raw or default


def _run_cli(db_path: str, action: str, rest: list, args) -> None:
    """Echo the pure-CLI equivalent, then run it (errors don't kill the TUI)."""
    cmd = f"uv run strava-db component {action} " + " ".join(rest)
    for flag in ("date", "position", "type", "metric", "notes", "name"):
        v = getattr(args, flag, None)
        if v and not (flag == "metric" and v == "wear-mm"):
            cmd += f" --{flag} \"{v}\"" if " " in str(v) else f" --{flag} {v}"
    print(f"\n  $ {cmd}")
    try:
        do_component(db_path, action, rest, args)
    except SystemExit as e:
        print(f"  (error: {e})")


def do_tui(db_path: str) -> None:
    con = open_db(db_path)
    bikes = con.execute(
        "SELECT g.id, g.name FROM gear g "
        "JOIN (SELECT gear_id, MAX(start_date_local) AS md FROM activities "
        "      GROUP BY gear_id) a ON a.gear_id = g.id "
        "WHERE g.id LIKE 'b%' AND g.name IS NOT NULL "
        "ORDER BY a.md DESC").fetchall()
    try:
        while True:
            bike = _choose("Which bike?",
                           [(r["name"], r["id"]) for r in bikes] +
                           [("(full gear inventory)", "__inv__"), ("(quit)", None)])
            if bike is None:
                return
            if bike == "__inv__":
                _run_cli(db_path, "inventory", [], _cli_args())
                continue
            _run_cli(db_path, "status", [bike], _cli_args())
            while True:
                act = _choose("Action?", [
                    ("Install / swap a part", "install"),
                    ("Remove a part", "remove"),
                    ("Log a wear measurement", "measure"),
                    ("Part history", "history"),
                    ("Show status again", "status"),
                    ("Switch bike", "back"),
                    ("Quit", "quit"),
                ])
                if act == "back":
                    break
                if act == "quit":
                    return
                if act == "status":
                    _run_cli(db_path, "status", [bike], _cli_args())
                    continue

                comps = con.execute(
                    "SELECT id, type FROM components ORDER BY type, id").fetchall()
                comp_opts = [(f"{r['type']:<9} {r['id']}", r["id"]) for r in comps]

                if act == "install":
                    spec = _choose("Which part?",
                                   [("(new part…)", "__new__")] + comp_opts)
                    if spec == "__new__":
                        slug = _ask("New part slug (e.g. chain-b)")
                        if not slug:
                            continue
                        ctype = _ask("Type (chain/cassette/tires/wheelset/trainer/…)",
                                     "chain")
                        spec = f"{slug}:{ctype}"
                    parents = _open_installs(con, gear_id=bike)
                    target_opts = [(f"the bike itself", bike)] + [
                        (f"{p['type']:<9} {p['component_id']}", p["component_id"])
                        for p in parents if p["type"] in ("wheelset", "trainer")]
                    target = _choose("Mount where?", target_opts)
                    pos = _ask("Position (blank / front / rear)")
                    date = _ask("Date/time", _now())
                    _run_cli(db_path, "install", [spec, target],
                             _cli_args(date=date, position=pos or None))
                elif act == "remove":
                    comp = _choose("Remove which part?", comp_opts)
                    date = _ask("Date/time", _now())
                    _run_cli(db_path, "remove", [comp], _cli_args(date=date))
                elif act == "measure":
                    comp = _choose("Measure which part?", comp_opts)
                    value = _ask("Value (e.g. 0.32)")
                    if not value:
                        continue
                    metric = _ask("Metric", "wear-mm")
                    notes = _ask("Notes")
                    _run_cli(db_path, "measure", [comp, value],
                             _cli_args(metric=metric, notes=notes or None))
                elif act == "history":
                    comp = _choose("History of which part?", comp_opts)
                    _run_cli(db_path, "history", [comp], _cli_args())
    except (EOFError, KeyboardInterrupt):
        print()
        return


# ---------------------------------------------------------------------------
# Stats / reporting
# ---------------------------------------------------------------------------

M_TO_MILES = 0.000621371
M_TO_KM    = 0.001


def _fmt_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s   = divmod(rem, 60)
    return f"{h}h {m:02d}m"


def do_stats(db_path: str) -> None:
    if not Path(db_path).exists():
        sys.exit(f"Database not found: {db_path}  (run build-api or build-archive first)")

    con = open_db(db_path)

    total = con.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
    print(f"\n{'='*60}")
    print(f"  Strava Activity Database  —  {db_path}")
    print(f"{'='*60}")
    print(f"  Total activities: {total}")
    last_update = get_meta(con, "last_update") or get_meta(con, "last_full_pull") \
                  or get_meta(con, "last_archive_import")
    print(f"  Last sync:        {last_update or 'never'}")

    # Date range
    rng = con.execute(
        "SELECT MIN(start_date), MAX(start_date) FROM activities"
    ).fetchone()
    print(f"  Date range:       {rng[0][:10] if rng[0] else '?'} → "
          f"{rng[1][:10] if rng[1] else '?'}")

    print()
    print("── By sport type ─────────────────────────────────────────")
    rows = con.execute("""
        SELECT sport_type,
               COUNT(*) AS n,
               ROUND(SUM(distance_m) * ?, 1) AS miles,
               SUM(moving_time_s)              AS secs
        FROM activities
        GROUP BY sport_type
        ORDER BY n DESC
    """, (M_TO_MILES,)).fetchall()
    for r in rows:
        print(f"  {(r[0] or 'Unknown'):<18}  {r[1]:>5} activities  "
              f"{r[2] or 0:>8.1f} mi  "
              f"{_fmt_duration(r[3]):>10}")

    print()
    print("── Rides: miles per bike (gear) ──────────────────────────")
    rows = con.execute("""
        SELECT COALESCE(gear_name, gear_id, 'Unknown') AS bike,
               COUNT(*) AS n,
               ROUND(SUM(distance_m) * ?, 1)   AS miles,
               SUM(moving_time_s)                AS secs,
               SUM(commute)                      AS commutes
        FROM activities
        WHERE sport_type IN ('Ride','VirtualRide','EBikeRide','GravelRide',
                             'MountainBikeRide','Velomobile')
           OR type IN ('Ride','VirtualRide','EBikeRide')
        GROUP BY bike
        ORDER BY miles DESC
    """, (M_TO_MILES,)).fetchall()
    if rows:
        for r in rows:
            print(f"  {(r[0]):<28}  {r[1]:>4} rides  "
                  f"{r[2] or 0:>8.1f} mi  "
                  f"{_fmt_duration(r[3]):>9}  "
                  f"({r[4]} commutes)")
    else:
        print("  (no ride data)")

    print()
    print("── Weekly run mileage (last 12 weeks) ────────────────────")
    rows = con.execute("""
        SELECT strftime('%Y-W%W', start_date_local) AS week,
               COUNT(*) AS runs,
               ROUND(SUM(distance_m) * ?, 2) AS miles,
               SUM(moving_time_s) AS secs
        FROM activities
        WHERE sport_type IN ('Run','TrailRun','VirtualRun')
           OR type = 'Run'
        GROUP BY week
        ORDER BY week DESC
        LIMIT 12
    """, (M_TO_MILES,)).fetchall()
    if rows:
        for r in rows:
            print(f"  {r[0]}   {r[1]:>2} runs  "
                  f"{r[2] or 0:>6.1f} mi  {_fmt_duration(r[3])}")
    else:
        print("  (no run data)")

    print()
    print("── Weekly workout time (last 12 weeks, all types) ────────")
    rows = con.execute("""
        SELECT strftime('%Y-W%W', start_date_local) AS week,
               COUNT(*) AS acts,
               SUM(moving_time_s) AS secs
        FROM activities
        GROUP BY week
        ORDER BY week DESC
        LIMIT 12
    """).fetchall()
    if rows:
        for r in rows:
            print(f"  {r[0]}   {r[1]:>2} activities  "
                  f"{_fmt_duration(r[2])}")
    else:
        print("  (no data)")

    print()
    print("── Commute rides (all time) ──────────────────────────────")
    rows = con.execute("""
        SELECT strftime('%Y', start_date_local) AS yr,
               COUNT(*) AS n,
               ROUND(SUM(distance_m) * ?, 1) AS miles
        FROM activities
        WHERE commute = 1
          AND (sport_type LIKE '%Ride%' OR type LIKE '%Ride%')
        GROUP BY yr
        ORDER BY yr DESC
    """, (M_TO_MILES,)).fetchall()
    if rows:
        for r in rows:
            print(f"  {r[0]}   {r[1]:>3} commutes   {r[2] or 0:>7.1f} mi")
    else:
        print("  (no commute rides)")

    print(f"\n{'='*60}\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def make_client(env_path: Path) -> StravaClient:
    client_id     = os.environ.get("STRAVA_CLIENT_ID", "")
    client_secret = os.environ.get("STRAVA_CLIENT_SECRET", "")
    access_token  = os.environ.get("STRAVA_ACCESS_TOKEN", "")
    refresh_token = os.environ.get("STRAVA_REFRESH_TOKEN", "")
    if not all([client_id, client_secret, refresh_token]):
        sys.exit(
            "Missing Strava credentials.  Copy .env.example → .env and fill in "
            "STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET, and STRAVA_REFRESH_TOKEN."
        )
    return StravaClient(client_id, client_secret, access_token, refresh_token,
                        env_path=env_path)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build / update a local SQLite metadata DB of Strava activities.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("mode", choices=["build-archive", "build-api",
                                         "update", "stats",
                                         "backfill-detail", "component",
                                         "status", "tui",
                                         "backfill-streams", "import-streams"],
                        help="Operation to perform")
    parser.add_argument("archive", nargs="?",
                        help="(build-archive / import-streams) Path to Strava "
                             "export ZIP (import-streams also takes a dir); "
                             "(component) action: install | remove | state | "
                             "measure | status | inventory | history; "
                             "(status) optional bike")
    parser.add_argument("rest", nargs="*",
                        help="(component) action arguments, e.g. component "
                             "slug and bike")
    parser.add_argument("--db", default=None,
                        help="Override DB_PATH from .env")
    parser.add_argument("--verify-days", type=int, default=30,
                        help="(update) Days to re-verify (default: 30)")
    parser.add_argument("--sport-types", nargs="+", default=None,
                        metavar="TYPE",
                        help="(backfill-detail) Limit to these sport types, "
                             "e.g. --sport-types Run Ride")
    parser.add_argument("--streams-budget", type=int, default=None,
                        help="(update / backfill-streams) Max activities to "
                             "fetch streams for (default: 80 for update, "
                             "900 for backfill-streams; 0 disables)")
    parser.add_argument("--force", action="store_true",
                        help="(import-streams) Replace streams already stored")
    parser.add_argument("--env", default=".env",
                        help="Path to .env file (default: .env)")
    parser.add_argument("--date", default=None, metavar="YYYY-MM-DD",
                        help="(component) Effective date (default: today)")
    parser.add_argument("--type", default=None,
                        help="(component install/state) Type for a new "
                             "component: chain, cassette, tires, wheelset, …")
    parser.add_argument("--position", default=None,
                        help="(component install) e.g. front / rear")
    parser.add_argument("--name", default=None,
                        help="(component install) Free-form description")
    parser.add_argument("--metric", default="wear-mm",
                        help="(component measure) Metric name (default: wear-mm)")
    parser.add_argument("--notes", default=None,
                        help="(component) Free-form notes on the event")
    args = parser.parse_args()

    env_path = Path(args.env)
    load_dotenv(env_path, override=False)  # populate os.environ from .env

    db_path = args.db or os.environ.get("DB_PATH", "strava.db")
    streams_path = os.environ.get("STREAMS_DB_PATH", "streams.db")

    # ---- dispatch ----
    if args.mode == "build-archive":
        if not args.archive:
            parser.error("build-archive requires the path to a Strava export ZIP")
        import_archive(args.archive, db_path)

    elif args.mode == "build-api":
        client = make_client(env_path)
        do_build_api(client, db_path)

    elif args.mode == "update":
        client = make_client(env_path)
        do_update(client, db_path, verify_days=args.verify_days)
        budget = 80 if args.streams_budget is None else args.streams_budget
        if budget > 0:
            streams.fetch_missing(client, open_db(db_path),
                                  streams.open_streams_db(streams_path), budget)

    elif args.mode == "backfill-streams":
        client = make_client(env_path)
        budget = 900 if args.streams_budget is None else args.streams_budget
        streams.fetch_missing(client, open_db(db_path),
                              streams.open_streams_db(streams_path), budget)

    elif args.mode == "import-streams":
        if not args.archive:
            parser.error("import-streams requires a Strava export ZIP or directory")
        streams.import_archive(args.archive, open_db(db_path),
                               streams.open_streams_db(streams_path),
                               force=args.force)

    elif args.mode == "backfill-detail":
        client = make_client(env_path)
        do_backfill_detail(client, db_path, sport_types=args.sport_types)

    elif args.mode == "stats":
        do_stats(db_path)

    elif args.mode == "component":
        if not args.archive:
            parser.error("component requires an action: install | remove | "
                         "state | measure | status | inventory | history")
        do_component(db_path, args.archive, args.rest, args)

    elif args.mode == "status":
        do_component(db_path, "status",
                     [args.archive] if args.archive else [], args)

    elif args.mode == "tui":
        do_tui(db_path)


if __name__ == "__main__":
    main()
