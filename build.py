#!/usr/bin/env python3
"""
Build script for House 5 TinyTag logger dashboard.

To update with new data:
  1. Add/replace .xlsx files in data/house5/, data/schoolteacher/ or data/muha/
  2. Run: python build.py
  3. git add index.html && git commit -m "update data" && git push

Output: index.html

NOTE FOR CLAUDE: After making any changes to this file or index.html,
add an entry to the Changelog in CHANGELOG.md. The heading must include
date and time to the second in CST (Taiwan, UTC+8) - always run `date`
first to get the real time: ### YYYY-MM-DD HH:MM:SS CST
"""

import argparse
import base64
import json
import math
import re
import struct
import sys
from collections import Counter
from datetime import datetime, date, timedelta
from pathlib import Path

import pandas as pd
import pytz

DATA_FOLDER = Path("data")
OPENMETEO_DIR = DATA_FOLDER / "openmeteo"
OMNISENSE_DIR = DATA_FOLDER / "omnisense"
OMNISENSE_UK_DIR = DATA_FOLDER / "omnisense_uk"
CYCLES_DIR = DATA_FOLDER / "cycles"
SNAPSHOT_PATH = DATA_FOLDER / "sensor_snapshot.json"

# ── Configuration ──────────────────────────────────────────────────────────────
# Default timezone. Every dataset declares its own "timezone" below; this is the
# fallback used for anything not tied to a specific dataset.
TIMEZONE = pytz.timezone("Africa/Dar_es_Salaam")
OUTPUT_FILE = Path("index.html")

def dataset_tz(key):
    """pytz timezone for a dataset, falling back to the Tanzanian default."""
    return pytz.timezone(DATASETS[key].get("timezone", "Africa/Dar_es_Salaam"))


def localize(series, tz):
    """Localise naive sensor timestamps to a site's local timezone.

    Logger exports record wall-clock time at the site, so the naive value is
    localised (not converted). ambiguous="NaT" drops the hour repeated by a
    DST fall-back rather than guessing which of the two it was.
    """
    return series.dt.tz_localize(tz, nonexistent="shift_forward", ambiguous="NaT")


# ── Omnisense sources ─────────────────────────────────────────────────────────
# Each Omnisense account/site exports one multi-block CSV covering every sensor
# on it. A dataset names the source it draws from plus the sensor IDs it wants.
OMNISENSE_SOURCES = {
    "tz": {"dir": OMNISENSE_DIR,    "glob": "omnisense_*.csv"},
    "uk": {"dir": OMNISENSE_UK_DIR, "glob": "omnisense_uk_*.csv"},
}

OMNISENSE_T_H_SENSORS = {
    "320E02D1", "327601CB", "32760371", "3276012B", "32760164",
    "3276003D", "327601CD", "32760205", "3276028A", "32760208",
    "32760048",
}

# Omnisense sensors with a surface probe. Each reports two temperatures:
#   surface_temp - the magnetic probe on the surface it is fixed to (for
#                  32760048, the underside of the metal roof sheet)
#   temperature  - the sensor body hanging just below it, i.e. the air
#                  adjacent to that surface (this is where humidity is read)
# Omnisense's own derived columns confirm the split: t_delta = surface_temp -
# temperature and t_diff = surface_temp - dew_point. RULE: roof/surface
# analysis must use surface_temp; the body reading runs up to ~9 °C below the
# metal by day. The probe is emitted as its own temperature-only series,
# "<sensorId>_surface", with humidity left empty (null).
OMNISENSE_SURFACE_SENSORS = {
    "32760048": "32760048_surface",
}
SURFACE_SERIES_IDS = set(OMNISENSE_SURFACE_SENSORS.values())
SURFACE_SERIES_COLOR = "#8b0000"   # fixed, so adding the series shifts no other logger's colour


def omnisense_series_ids(sensors):
    """Logger IDs an Omnisense sensor set produces: the sensors themselves plus
    any derived surface-probe series."""
    return set(sensors) | {OMNISENSE_SURFACE_SENSORS[s] for s in sensors if s in OMNISENSE_SURFACE_SENSORS}


def json_values(series):
    """Round to 2 dp and emit NaN as None, so it serialises as JSON null
    (json.dumps would otherwise write a bare NaN)."""
    return [None if pd.isna(v) else v for v in series.round(2).tolist()]

GROVE_SENSORS = {"1C290049", "169502D1"}
HOLYWELL_SENSORS = {"19550131", "0E3C12EC"}


# ── Shared comfort file ──────────────────────────────────────────────────────
# comfort_method.json is the single definition of the adaptive-comfort method,
# each region's seasons and the comfort explanation texts. ARC Pattern Lab keeps a
# read-only copy and never edits it: every change is made here first. This file
# used to hold these as constants (seasons were even written out twice, once in
# Python and once in the JS template); both now come from the one file.
COMFORT_METHOD_FILE = Path("comfort_method.json")

_SEASON_FIELDS = ("monthIdx", "labels", "labelsSw", "short", "months",
                  "midpoints", "bounds", "boundsShort")


def _strip_notes(d):
    """Drop '_note'-style keys, which exist only to document the JSON."""
    return {k: v for k, v in d.items() if not k.startswith("_")}


def load_comfort_method(path=COMFORT_METHOD_FILE):
    """Read and sanity-check the shared comfort file, failing loudly rather than
    letting a typo ship a silently wrong dashboard."""
    if not path.exists():
        sys.exit(f"ERROR: {path} not found. It is the shared comfort definition "
                 f"and build.py cannot run without it.")
    raw = json.loads(path.read_text(encoding="utf-8"))
    method = _strip_notes(raw["method"])
    seasons = _strip_notes(raw["seasons"])
    info = {lang: raw["infoTexts"][lang] for lang in ("en", "sw")}

    for key in ("runningMeanAlpha", "tpmaRange", "defaultModelByRegion",
                "models", "airSpeedDt", "airSpeedGateC"):
        if key not in method:
            sys.exit(f"ERROR: {path}: method.{key} is missing")
    for region, model in method["defaultModelByRegion"].items():
        if model not in method["models"]:
            sys.exit(f"ERROR: {path}: default model '{model}' for region "
                     f"'{region}' is not in method.models")
    for name, sc in seasons.items():
        missing = [f for f in _SEASON_FIELDS if f not in sc]
        if missing:
            sys.exit(f"ERROR: {path}: seasons.{name} is missing {missing}")
        if len(sc["monthIdx"]) != 12:
            sys.exit(f"ERROR: {path}: seasons.{name}.monthIdx must have 12 entries")
        n = len(sc["labels"])
        for f in ("labelsSw", "short", "months", "midpoints"):
            if len(sc[f]) != n:
                sys.exit(f"ERROR: {path}: seasons.{name}.{f} has {len(sc[f])} "
                         f"entries but there are {n} season labels")
    if set(info["en"]) != set(info["sw"]):
        diff = sorted(set(info["en"]) ^ set(info["sw"]))
        sys.exit(f"ERROR: {path}: infoTexts en/sw keys differ: {diff}")
    return {"method": method, "seasons": seasons, "infoTexts": info}


COMFORT = load_comfort_method()


def js_literal(obj):
    """JSON for embedding in the HTML template. '</' is escaped so a text can
    never close the surrounding <script> block."""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


# ── Logger location codes ─────────────────────────────────────────────────────
# logger_locations.json is the master list of location codes (agreed with Andrew
# Simmonds 20-11-2026). A code names a place, not a device, so each logger has
# periods: a moved logger gets a new period with its new code and dates.
# build.py validates the file and writes data/logger_register.csv, the export
# that ARC Pattern Lab's logger register reads.
LOGGER_LOCATIONS_FILE = Path("logger_locations.json")
LOGGER_REGISTER_CSV = DATA_FOLDER / "logger_register.csv"
_LOC_NAME = r"[A-Z0-9]+(?:-[A-Z0-9]+)*"
LOCATION_CODE_RE = re.compile(
    r"^(?:WEATHER-STATION"
    r"|BUILDING-(?:INTERIOR|EXTERIOR|ROOFSPACE|SURFACE)-" + _LOC_NAME +
    r"|LANDSCAPE-(?:OPEN-GROUND|PAVED|WATER|TREE-CANOPY-(?:LIGHT|MEDIUM|DENSE))-" + _LOC_NAME +
    r")(?:-H\d+)?$")
LOCATION_STATUSES = ("confirmed", "suggested", "needs-code")


def load_logger_locations(path=LOGGER_LOCATIONS_FILE):
    """Read and check the location-code master list; fail loudly on a bad code."""
    if not path.exists():
        sys.exit(f"ERROR: {path} not found (master list of logger location codes).")
    raw = json.loads(path.read_text(encoding="utf-8"))
    for ds, loggers in raw["loggers"].items():
        for lid, entry in loggers.items():
            last_to = None
            for i, per in enumerate(entry["periods"]):
                where = f"{path}: {ds}/{lid} period {i + 1}"
                status, code, sug = per.get("status"), per.get("code"), per.get("suggested")
                if status not in LOCATION_STATUSES:
                    sys.exit(f"ERROR: {where}: status must be one of {LOCATION_STATUSES}")
                if status == "confirmed":
                    if not code or not LOCATION_CODE_RE.match(code):
                        sys.exit(f"ERROR: {where}: '{code}' is not a valid location code")
                elif code is not None:
                    sys.exit(f"ERROR: {where}: only a confirmed period may carry a code "
                             f"(put a guess in 'suggested')")
                if sug is not None and not LOCATION_CODE_RE.match(sug):
                    sys.exit(f"ERROR: {where}: suggested code '{sug}' is not a valid location code")
                frm, to = per.get("from"), per.get("to")
                if frm and to and frm >= to:
                    sys.exit(f"ERROR: {where}: 'from' must be before 'to'")
                if frm and last_to and frm < last_to:
                    sys.exit(f"ERROR: {where}: overlaps the previous period")
                last_to = to or last_to
    return raw


REGISTER_GAP = pd.Timedelta(days=1)   # a silence longer than this is listed as missing data
REGISTER_LOGGING_WINDOW = pd.Timedelta(days=3)   # last reading this close to the build = still logging


def _reading_summary(key, df, lid, frm, to, build_end):
    """First/last reading, count, status and gaps (> REGISTER_GAP) for one logger
    within one position period, in the dataset's local wall-clock time."""
    if df is None or df.empty or "logger_id" not in df.columns:
        return ["", "", 0, "no data on the website", "", ""]
    sub = df[df["logger_id"] == lid]
    cols = [c for c in ("temperature", "humidity") if c in sub.columns]
    if cols:
        sub = sub[sub[cols].notna().any(axis=1)]
    idx = sub.index
    if len(idx) and idx.tz is not None:
        idx = idx.tz_convert(dataset_tz(key)).tz_localize(None)
    idx = idx.sort_values()
    if frm:
        idx = idx[idx >= pd.Timestamp(frm)]
    if to:
        idx = idx[idx < pd.Timestamp(to)]
    if len(idx) == 0:
        return ["", "", 0, "no data on the website for this position", "", ""]
    first, last = idx[0], idx[-1]
    if to:
        status = "position ended"
    elif build_end is not None and build_end - last <= REGISTER_LOGGING_WINDOW:
        status = "live (updating)"
    else:
        status = "no recent data"
    steps = idx.to_series().diff()
    gaps = steps[steps > REGISTER_GAP]
    days = lambda td: td.total_seconds() / 86400
    parts = [f"{(t - g).strftime('%Y-%m-%d')} to {t.strftime('%Y-%m-%d')} ({days(g):.1f} days)"
             for t, g in gaps.items()]
    missing = round(sum(days(g) for g in gaps), 1) if len(gaps) else 0
    fmt = "%Y-%m-%d %H:%M"
    return [first.strftime(fmt), last.strftime(fmt), len(idx), status, missing, "; ".join(parts)]


def write_logger_register(manifest, datasets_dfs=None, path=LOGGER_REGISTER_CSV):
    """Export one row per logger per position period, with the readings the website
    holds for that period (first, last, count, status, gaps over a day). Only
    confirmed codes go in the location_code column, so a guess can never be read
    as a fact; a logger with no confirmed code reads as 'location not stated' in
    Pattern Lab. Returns the CSV text, which the page also offers as a download."""
    import csv, io
    datasets_dfs = datasets_dfs or {}
    locs = load_logger_locations()["loggers"]
    rows, missing, extra = [], [], []

    def local_end(ds):
        # "now" at the site: the dataset's own index runs into the future (forecast)
        return pd.Timestamp.now(tz=dataset_tz(ds)).tz_localize(None)

    def readings(ds, lid, per):
        return _reading_summary(ds, datasets_dfs.get(ds), lid, per.get("from"), per.get("to"),
                                local_end(ds))

    for ds, info in manifest.items():
        known = locs.get(ds, {})
        for lg in info["loggers"]:
            if lg.get("source") == "Open-Meteo":
                continue
            entry = known.get(lg["id"])
            if entry is None:
                missing.append(f"{ds}/{lg['id']}")
                periods = [{"status": "missing", "code": None, "from": None, "to": None}]
            else:
                periods = entry["periods"]
            for per in periods:
                rows.append([ds, lg["id"], lg.get("name", ""), lg.get("source", ""),
                             lg.get("section", ""), per.get("code") or "", per.get("status"),
                             per.get("suggested") or "", per.get("from") or "", per.get("to") or ""]
                            + readings(ds, lg["id"], per) + [per.get("note") or ""])
    in_manifest = {(ds, lg["id"]) for ds, i in manifest.items() for lg in i["loggers"]}
    for ds, loggers in locs.items():
        for lid in loggers:
            if (ds, lid) not in in_manifest:
                extra.append(f"{ds}/{lid}")
                for per in loggers[lid]["periods"]:
                    rows.append([ds, lid, "(not in the dashboard data)", "", "",
                                 per.get("code") or "", per.get("status"),
                                 per.get("suggested") or "", per.get("from") or "",
                                 per.get("to") or "", "", "", 0, "no data on the website", "", "",
                                 per.get("note") or ""])
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["dataset", "logger_id", "name", "make", "section",
                "location_code", "code_status", "suggested_code", "position_from", "position_to",
                "first_reading", "last_reading", "readings", "status", "days_missing",
                "gaps_over_1_day", "note"])
    w.writerows(rows)
    text = buf.getvalue()
    path.write_text(text, encoding="utf-8")
    confirmed = sum(1 for r in rows if r[6] == "confirmed")
    print(f"  Saved logger register → {path} ({len(rows)} rows, {confirmed} with a confirmed code)")
    if missing:
        print(f"  NOTE: loggers with no entry in {LOGGER_LOCATIONS_FILE}: {', '.join(missing)}")
    if extra:
        print(f"  NOTE: in {LOGGER_LOCATIONS_FILE} but not in the dashboard data: {', '.join(extra)}")
    return text


# ── Season schemes ────────────────────────────────────────────────────────────
# Seasons are per-region and defined in comfort_method.json. Each scheme maps
# every calendar month to a season index; a season may occupy more than one
# block of the year, so indices are not in month order and there may be more
# than four of them. Every block must be a contiguous run of months within a
# single calendar year - the period selector derives a season's date range from
# "months", and the charts position seasons on a month-scale axis.
SEASON_SCHEMES = COMFORT["seasons"]


# The Open-Meteo feed covers one location, Dar es Salaam (see fetch_openmeteo.py
# LOCATIONS). Its CSVs carry local time for that zone, so they are localised with
# it rather than with the consuming dataset's zone - which is the same thing
# today, since only the Tanzanian datasets use Open-Meteo, but would not be once
# a UK location is added.
OPENMETEO_TZ = pytz.timezone("Africa/Dar_es_Salaam")

# Each feed's CSV carries local time for its own location (the API is asked for
# that zone), so each is localised with its own, not with one global default.
OPENMETEO_FEED_TZ = {
    "tz": "Africa/Dar_es_Salaam",
    "grove": "Europe/London",
    "holywell": "Europe/London",
}

# Default adaptive comfort band per region.
#
# Tanzania uses a Vellei et al. humidity model: those regressions exist to correct
# for how people adapt in humid tropical conditions, which is the case at Mkuranga.
# The UK is not that case - there is no humidity correction to make - and the
# Vellei slope of 0.53 (against ASHRAE's 0.31) makes the band very sensitive to
# the running mean at the cool end of the range, where UK data sits. So the UK
# defaults to ASHRAE 55's 80% acceptability band, which is the compliance limit
# and the figure to quote. Either default is still user-selectable per session.
COMFORT_MODEL_TZ = COMFORT["method"]["defaultModelByRegion"]["tz"]
COMFORT_MODEL_UK = COMFORT["method"]["defaultModelByRegion"]["uk"]

# Overheating threshold band drawn on the line, histogram and averages charts.
# 32-35 C is a Mkuranga heat-stress range; it means nothing against UK data that
# peaks near 29 C, so the UK declares none and the control is hidden there.
# A UK figure should come from CIBSE TM52/TM59 once the criterion is chosen -
# those are per-room-type (TM59 uses 26 C for bedrooms), so it is not a single
# number that can be assumed here.
THRESHOLD_TZ = {"low": 32, "high": 35}
THRESHOLD_UK = None

# ASHRAE 55-2020 Section 5.4.1(d): the adaptive method is only validated for a
# prevailing mean outdoor temperature in this range. Mkuranga sits inside it
# year-round; UK winters do not.
# Copernicus ERA5 / CMIP6 series for Long-Term Mode. These are drawn for one
# user-defined region in the Copernicus Interactive Climate Atlas, so they are
# location-specific and must never be shown under a building somewhere else -
# the Tanzanian series average about 25 C, which is nonsense over Herefordshire.
# A dataset with no entry here simply has no Long-Term Mode.
#
# To add the UK: draw the region in the Climate Atlas, export the ERA5 and CMIP6
# SSP timeseries as CSV into a new folder, and add an entry below.
CLIMATE_REGIONS = {
    "tz": {"folder": DATA_FOLDER / "hist_proj",    "label": "Dar es Salaam"},
    # Drawn for the whole United Kingdom rather than a free-draw region around
    # the buildings. Defensible for climate projections, whose grids are far
    # coarser than weather, and it means one region serves both Grove Cottage
    # and Holywell Barn despite the 150 km between them.
    "uk": {"folder": DATA_FOLDER / "hist_proj_uk", "label": "United Kingdom"},
}

COMFORT_TPMA_MIN = COMFORT["method"]["tpmaRange"]["min"]
COMFORT_TPMA_MAX = COMFORT["method"]["tpmaRange"]["max"]

# ASHRAE 55 Section 5.4.1(a) also requires that no heating system is in
# operation. Unlike the temperature limits, that cannot be checked against the
# data -- nothing at any site records whether the heating was on. At Mkuranga
# the buildings have no heating, so the criterion is met by construction. In the
# UK it is genuinely unknown, and the chart says so rather than assuming it.
HEATING_UNVERIFIED_TZ = False
HEATING_UNVERIFIED_UK = True

# ── Open-Meteo feeds ──────────────────────────────────────────────────────────
# One feed per location, each with its own logger IDs and output directory, so a
# region covering several sites can show every site's external temperature at
# once. The Tanzanian IDs keep their original names: they are baked into
# data/config.json, data/sensor_snapshot.json and every saved user override.
OPENMETEO_FEEDS = {
    "tz": {
        "dir": OPENMETEO_DIR,
        "historical": "External Historical (Open-Meteo)",
        "forecast":   "External Forecast (Open-Meteo)",
    },
    "grove": {
        "dir": DATA_FOLDER / "openmeteo_grove",
        "historical": "Grove Historical (Open-Meteo)",
        "forecast":   "Grove Forecast (Open-Meteo)",
    },
    "holywell": {
        "dir": DATA_FOLDER / "openmeteo_holywell",
        "historical": "Holywell Historical (Open-Meteo)",
        "forecast":   "Holywell Forecast (Open-Meteo)",
    },
}

OPENMETEO_HISTORICAL_ID = "External Historical (Open-Meteo)"
OPENMETEO_FORECAST_ID = "External Forecast (Open-Meteo)"
OPENMETEO_LEGACY_ID = "External (Open-Meteo)"  # backward-compat with old single CSV

# ── Datasets ──────────────────────────────────────────────────────────────────
# Keys are ordered as they appear in the building selector. A dataset is either
# a building (has data of its own) or a region (has "combine": [...] and is the
# union of its member buildings). Regions appear in the dropdown above their
# members and are selectable in their own right.
#
# Per-dataset keys that vary by site:
#   region        i18n key of the region this building belongs to
#   building      i18n key of the building itself (regions omit this)
#   timezone      IANA zone the loggers record wall-clock time in
#   tz_label      how that zone is annotated on chart axes
#   season_scheme key into SEASON_SCHEMES
#   omnisense     {"source": key into OMNISENSE_SOURCES, "sensors": {...}}
DATASETS = {
    "arc_tz": {
        "label": "ARC Tanzania",
        "region": "regionTz",
        "combine": ["house5", "schoolteacher", "muha"],
        "timezone": "Africa/Dar_es_Salaam",
        "tz_label": "EAT, UTC+03:00",
        "season_scheme": "tz",
        "climate_region": "tz",
        "openmeteo_feed": "tz",
        "comfort_model": COMFORT_MODEL_TZ,
        "heating_unverified": HEATING_UNVERIFIED_TZ,
        "threshold": THRESHOLD_TZ,
        "external_logger": OPENMETEO_HISTORICAL_ID,
    },
    "house5": {
        "label": "House 5",
        "region": "regionTz",
        "building": "house5",
        "timezone": "Africa/Dar_es_Salaam",
        "tz_label": "EAT, UTC+03:00",
        "season_scheme": "tz",
        "climate_region": "tz",
        "openmeteo_feed": "tz",
        "comfort_model": COMFORT_MODEL_TZ,
        "heating_unverified": HEATING_UNVERIFIED_TZ,
        "threshold": THRESHOLD_TZ,
        "omnisense": {"source": "tz", "sensors": OMNISENSE_T_H_SENSORS},
        "folder": Path("data/house5"),
        "skip_rows": 350,
        "external_logger": OPENMETEO_HISTORICAL_ID,
        "external_sensors": [OPENMETEO_HISTORICAL_ID, OPENMETEO_FORECAST_ID, "861011", "320E02D1"],
        "exclude_loggers": set(),
        "room_loggers": ["780981","639148","759522","759521","759209",
                         "759492",
                         "327601CD","3276003D","3276028A","32760205",
                         "32760208","327601CB","32760371","3276012B"],
        "structural_loggers": ["759493","861004","861034","759489","32760164","32760048_surface","32760048"],
        # Per-logger date filters: only keep data within [from, before) for that logger
        "logger_date_filters": {
            "759498": {"before": "2024-06-01"},  # moved to Schoolteacher's on 1 Jun; drop Jun 1 entirely
            "861011": {"before": "2024-05-07 12:00:00"},  # erroneous data from 12pm EAT 7 May 2024 onward
        },
        "anomalous_ranges": {
            "3276012B": {"before": "2026-02-12", "reason": "Data before 12 Feb 2026 is anomalous. A third bunk bed placed across the bay window, accomodating six occupants instead of the intended four, combined with drawn curtains, is suspected to have blocked natural airflow and trapped warm air inside. Subject to further investigation."},
        },
        # Sidebar display order: external first, then interleaved by room
        "sidebar_order": [
            OPENMETEO_HISTORICAL_ID, OPENMETEO_FORECAST_ID,       # Open-Meteo
            "861011", "320E02D1",                                  # other external
            # Living Room
            "780981",                                             # Living Room (TinyTag)
            "759493",                                             # Living Room above ceiling (TinyTag)
            "861968",                                             # Living Room below metal (TinyTag)
            "327601CD",                                           # Living Room (Omnisense)
            # Kitchen
            "3276003D",                                           # Kitchen (Omnisense)
            # Study
            "639148",                                             # Study (TinyTag)
            "3276028A",                                           # Study (Omnisense)
            # Bedroom 1
            "759522",                                             # Bedroom 1 (TinyTag)
            "32760205",                                           # Bedroom 1 (Omnisense)
            # Bedroom 2
            "759521",                                             # Bedroom 2 (TinyTag)
            "327601CB",                                           # Bedroom 2 (Omnisense)
            # Bedroom 3
            "759209",                                             # Bedroom 3 (TinyTag)
            "759498",                                             # Bedroom 3 below metal roof (TinyTag, data until Jun 2024)
            "861004",                                             # Bedroom 3 above ceiling, below insulation (TinyTag)
            "861034",                                             # Bedroom 3 above ceiling, above insulation (TinyTag)
            "32760371",                                           # Bedroom 3 (Omnisense)
            # Bedroom 4
            "759492",                                             # Bedroom 4 (TinyTag)
            "759489",                                             # Bedroom 4 above ceiling (TinyTag)
            "759519",                                             # Bedroom 4 below metal (TinyTag)
            "3276012B",                                           # Bedroom 4 (Omnisense)
            "32760164",                                           # Bedroom 4 above ceiling (Omnisense)
            "32760048_surface",                                   # Bedroom 4 metal roof surface probe (Omnisense surface_temp)
            "32760048",                                           # Bedroom 4 air adjacent to metal roof (Omnisense sensor body)
            # Washrooms
            "32760208",                                           # Washrooms area (Omnisense)
        ],
    },
    "schoolteacher": {
        "label": "Schoolteacher's House",
        "region": "regionTz",
        "building": "schoolteacher",
        "timezone": "Africa/Dar_es_Salaam",
        "tz_label": "EAT, UTC+03:00",
        "season_scheme": "tz",
        "climate_region": "tz",
        "openmeteo_feed": "tz",
        "comfort_model": COMFORT_MODEL_TZ,
        "heating_unverified": HEATING_UNVERIFIED_TZ,
        "threshold": THRESHOLD_TZ,
        "folder": Path("data/schoolteacher"),
        "skip_rows": 7,
        "external_logger": OPENMETEO_HISTORICAL_ID,
        "external_sensors": [OPENMETEO_HISTORICAL_ID],
        "room_loggers": None,
        "sidebar_order": [OPENMETEO_HISTORICAL_ID, "tinytag", "govee"],
        # Per-logger date filters - historical Open-Meteo scoped to monitoring period
        "logger_date_filters": {
            "tinytag": {"from": "2024-06-02"},  # arrived from House 5 on 2 Jun; drop Jun 1 entirely
            OPENMETEO_HISTORICAL_ID: {"from": "2024-06-02", "before": "2026-06-16"},
        },
        # Per-dataset name overrides
        "logger_name_overrides": {"tinytag": "Bedroom 1"},
    },
    "muha": {
        "label": "Muha House",
        "region": "regionTz",
        "building": "muha",
        "timezone": "Africa/Dar_es_Salaam",
        "tz_label": "EAT, UTC+03:00",
        "season_scheme": "tz",
        "climate_region": "tz",
        "openmeteo_feed": "tz",   # near the ecovillage, so the Tanzania feed applies
        "comfort_model": COMFORT_MODEL_TZ,
        "heating_unverified": HEATING_UNVERIFIED_TZ,
        "threshold": THRESHOLD_TZ,
        # One TinyTag (S/N 663451, TGP-4500), file named by serial like House 5's.
        # Newer TinyTag Explorer export: header on row 1, serial on a separate
        # Statistics sheet, so only one row to skip.
        "folder": Path("data/muha"),
        "skip_rows": 1,
        "external_logger": OPENMETEO_HISTORICAL_ID,
        "external_sensors": [OPENMETEO_HISTORICAL_ID],
        "room_loggers": None,
        "sidebar_order": [OPENMETEO_HISTORICAL_ID, "663451"],
        # Historical Open-Meteo scoped to the monitoring period (first reading
        # 25 Nov 2026 13:04 EAT); open-ended so later offloads extend it.
        "logger_date_filters": {
            OPENMETEO_HISTORICAL_ID: {"from": "2026-11-25"},
        },
    },
    "arc_uk": {
        "label": "ARC UK",
        "region": "regionUk",
        "combine": ["grove", "holywell"],
        "timezone": "Europe/London",
        "tz_label": "GMT/BST",
        "season_scheme": "uk",
        "climate_region": "uk",
        "openmeteo_feeds": ["grove", "holywell"],
        "default_off": ["Grove Historical (Open-Meteo)", "Grove Forecast (Open-Meteo)",
                        "Holywell Historical (Open-Meteo)", "Holywell Forecast (Open-Meteo)"],
        "comfort_model": COMFORT_MODEL_UK,
        "heating_unverified": HEATING_UNVERIFIED_UK,
        "threshold": THRESHOLD_UK,
        # Grove and Holywell are ~150 km apart, so each has its own feed and
        # both appear on the region chart. Each logger keeps its own building's
        # source (see default_ext_for), so there is no single region default.
        "external_logger": None,
    },
    "grove": {
        "label": "Grove Cottage",
        "region": "regionUk",
        "building": "grove",
        "timezone": "Europe/London",
        "tz_label": "GMT/BST",
        "season_scheme": "uk",
        "climate_region": "uk",
        "openmeteo_feed": "grove",
        # Available but unticked: the on-site sensors are the subject,
        # and the model series are reference and running-mean fallback.
        "default_off": ["Grove Historical (Open-Meteo)",
                        "Grove Forecast (Open-Meteo)"],
        "comfort_model": COMFORT_MODEL_UK,
        "heating_unverified": HEATING_UNVERIFIED_UK,
        "threshold": THRESHOLD_UK,
        "omnisense": {"source": "uk", "sensors": GROVE_SENSORS},
        # The on-site external ambient drives the running mean; Open-Meteo
        # fills days it is missing, including the 30-day run-up before the
        # sensor was installed (see compute_exponential_running_mean).
        "external_logger": "1C290049",
        "external_sensors": ["Grove Historical (Open-Meteo)",
                             "Grove Forecast (Open-Meteo)", "1C290049"],
        "room_loggers": ["169502D1"],
        "sidebar_order": ["Grove Historical (Open-Meteo)",
                          "Grove Forecast (Open-Meteo)", "1C290049", "169502D1"],
    },
    "holywell": {
        "label": "Holywell Barn",
        "region": "regionUk",
        "building": "holywell",
        "timezone": "Europe/London",
        "tz_label": "GMT/BST",
        "season_scheme": "uk",
        "climate_region": "uk",
        "openmeteo_feed": "holywell",
        # Available but unticked: the on-site sensors are the subject,
        # and the model series are reference and running-mean fallback.
        "default_off": ["Holywell Historical (Open-Meteo)",
                        "Holywell Forecast (Open-Meteo)"],
        "comfort_model": COMFORT_MODEL_UK,
        "heating_unverified": HEATING_UNVERIFIED_UK,
        "threshold": THRESHOLD_UK,
        "omnisense": {"source": "uk", "sensors": HOLYWELL_SENSORS},
        "external_logger": "19550131",
        "external_sensors": ["Holywell Historical (Open-Meteo)",
                             "Holywell Forecast (Open-Meteo)", "19550131"],
        "room_loggers": ["0E3C12EC"],
        "sidebar_order": ["Holywell Historical (Open-Meteo)",
                          "Holywell Forecast (Open-Meteo)", "19550131", "0E3C12EC"],
    },
}

# Dataset keys that are regions (unions of member buildings) vs real buildings.
COMBINED_KEYS = [k for k, c in DATASETS.items() if c.get("combine")]
BUILDING_KEYS = [k for k, c in DATASETS.items() if not c.get("combine")]

LOGGER_NAMES = {
    # TinyTag loggers
    "861011": "External Ambient",
    "780981": "Living Room",
    "639148": "Study",
    "759522": "Bedroom 1",
    "759521": "Bedroom 2",
    "759209": "Bedroom 3",
    "759492": "Bedroom 4",
    "861968": "Living Room (below metal roof)",
    "759493": "Living Room (above ceiling)",
    "759498": "Bedroom 3 (below metal roof)",
    "861004": "Bedroom 3 (above ceiling, below insulation)",
    "861034": "Bedroom 3 (above ceiling, above insulation)",
    "759519": "Bedroom 4 (below metal roof)",
    "759489": "Bedroom 4 (above ceiling)",
    "tinytag": "Bedroom 1",           # Schoolteacher's House TinyTag (data/schoolteacher/tinytag.xlsx)
    "govee":  "Living Space",
    "663451": "Bedroom",              # Muha House TinyTag (data/muha/663451.xlsx): 1.5 m above FFL, centred on the internal rear wall, above the bed (Andy)
    # Omnisense sensors
    "320E02D1": "Weather Station T&RH",
    "327601CB": "Bedroom 2",
    "32760371": "Bedroom 3",
    "3276012B": "Bedroom 4",
    "32760164": "Bedroom 4 (above ceiling)",
    "32760048_surface": "Bedroom 4 (below metal roof) – Surface temperature",
    "32760048": "Bedroom 4 (below metal roof) – Ambient adjacent surface",
    "3276003D": "Kitchen",
    "327601CD": "Living Room",
    "32760205": "Bedroom 1",
    "3276028A": "Study",
    "32760208": "Washrooms area",
    # Omnisense sensors - ARC UK
    "1C290049": "External Ambient",              # Grove Cottage, Hereford
    "169502D1": "Living Room (No. 57)",
    "19550131": "External Ambient (full shade)",  # Holywell Barn, Criccieth
    "0E3C12EC": "Living Room",        # Omnisense desc: "Holywell i-ambient replacement"
    OPENMETEO_HISTORICAL_ID: "Historical Temperature",
    OPENMETEO_FORECAST_ID: "Forecast Temperature",
    "Grove Historical (Open-Meteo)": "Historical Temperature (Grove)",
    "Grove Forecast (Open-Meteo)":   "Forecast Temperature (Grove)",
    "Holywell Historical (Open-Meteo)": "Historical Temperature (Holywell)",
    "Holywell Forecast (Open-Meteo)":   "Forecast Temperature (Holywell)",
    OPENMETEO_LEGACY_ID: "External Temperature",  # backward compat
}

LOGGER_NAMES_SW = {
    "861011": "Nje (Mazingira)",
    "780981": "Sebule",
    "639148": "Chumba cha kusoma",
    "759522": "Chumba cha kulala 1",
    "759521": "Chumba cha kulala 2",
    "759209": "Chumba cha kulala 3",
    "759492": "Chumba cha kulala 4",
    "861968": "Sebule (chini ya paa la bati)",
    "759493": "Sebule (juu ya dari)",
    "759498": "Chumba cha kulala 3 (chini ya paa la bati)",
    "861004": "Chumba cha kulala 3 (juu ya dari, chini ya insulation)",
    "861034": "Chumba cha kulala 3 (juu ya dari, juu ya insulation)",
    "759519": "Chumba cha kulala 4 (chini ya paa la bati)",
    "759489": "Chumba cha kulala 4 (juu ya dari)",
    "tinytag": "Chumba cha kulala 1",
    "govee": "Eneo la kuishi",
    "663451": "Chumba cha kulala",
    "320E02D1": "Kituo cha Hali ya Hewa T&RH",
    "327601CB": "Chumba cha kulala 2",
    "32760371": "Chumba cha kulala 3",
    "3276012B": "Chumba cha kulala 4",
    "32760164": "Chumba cha kulala 4 (juu ya dari)",
    "32760048_surface": "Chumba cha kulala 4 (chini ya paa la bati) – Joto la uso wa bati",
    "32760048": "Chumba cha kulala 4 (chini ya paa la bati) – Hewa iliyo karibu na uso",
    "3276003D": "Jikoni",
    "327601CD": "Sebule",
    "32760205": "Chumba cha kulala 1",
    "3276028A": "Chumba cha kusoma",
    "32760208": "Eneo la vyoo",
    "1C290049": "Nje (Mazingira)",
    "169502D1": "Sebule (Na. 57)",
    "19550131": "Nje (Mazingira, kivulini)",
    "0E3C12EC": "Sebule",
    OPENMETEO_HISTORICAL_ID: "Joto la Kihistoria",
    OPENMETEO_FORECAST_ID: "Joto la Utabiri",
    "Grove Historical (Open-Meteo)": "Joto la Kihistoria (Grove)",
    "Grove Forecast (Open-Meteo)":   "Joto la Utabiri (Grove)",
    "Holywell Historical (Open-Meteo)": "Joto la Kihistoria (Holywell)",
    "Holywell Forecast (Open-Meteo)":   "Joto la Utabiri (Holywell)",
    OPENMETEO_LEGACY_ID: "Joto la Nje",
}

LOGGER_SOURCES = {
    "861011": "TinyTag", "780981": "TinyTag", "639148": "TinyTag",
    "759522": "TinyTag", "759521": "TinyTag", "759209": "TinyTag",
    "759492": "TinyTag", "861968": "TinyTag", "759493": "TinyTag",
    "759498": "TinyTag", "861004": "TinyTag", "861034": "TinyTag",
    "759519": "TinyTag", "759489": "TinyTag", "tinytag": "TinyTag",
    "663451": "TinyTag",
    "govee": "Govee Smart Hygrometer",
    "320E02D1": "Omnisense", "327601CB": "Omnisense", "32760371": "Omnisense",
    "3276012B": "Omnisense", "32760164": "Omnisense", "3276003D": "Omnisense",
    "327601CD": "Omnisense", "32760205": "Omnisense", "3276028A": "Omnisense",
    "32760208": "Omnisense", "32760048": "Omnisense", "32760048_surface": "Omnisense",
    "1C290049": "Omnisense", "169502D1": "Omnisense",
    "19550131": "Omnisense", "0E3C12EC": "Omnisense",
    OPENMETEO_HISTORICAL_ID: "Open-Meteo",
    OPENMETEO_FORECAST_ID: "Open-Meteo",
    OPENMETEO_LEGACY_ID: "Open-Meteo",
    "Grove Historical (Open-Meteo)": "Open-Meteo",
    "Grove Forecast (Open-Meteo)":   "Open-Meteo",
    "Holywell Historical (Open-Meteo)": "Open-Meteo",
    "Holywell Forecast (Open-Meteo)":   "Open-Meteo",
}

COLORS = [
    "#1f77b4","#ff7f0e","#2ca02c","#d62728","#9467bd",
    "#8c564b","#e377c2","#7f7f7f","#bcbd22","#17becf",
    "#aec7e8","#ffbb78","#98df8a","#ff9896","#c5b0d5",
    "#c49c94","#f7b6d3","#c7c7c7","#dbdb8d","#9edae5",
    "#393b79","#637939","#8c6d31","#843c39",
]

MONTH_NAMES = [
    "January","February","March","April","May","June",
    "July","August","September","October","November","December"
]

# ── Fetch-time helpers ─────────────────────────────────────────────────────────
def _ordinal(n):
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1:'st',2:'nd',3:'rd'}.get(n % 10,'th')}"

def parse_fetch_time(path):
    """Extract UTC datetime from a filename like foo_YYYYMMDD_HHMM.csv."""
    m = re.search(r'_(\d{8})_(\d{4})\.csv$', path.name)
    if not m:
        return None
    return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M")

def format_fetch_time(dt):
    """Format a UTC datetime as '7th March 2026 at 04:32 UTC'."""
    if dt is None:
        return None
    return f"{_ordinal(dt.day)} {dt.strftime('%B %Y')} at {dt.strftime('%H:%M')} UTC"

# ── Cycle phase generation ────────────────────────────────────────────────────

def parse_enso_oni(path):
    """Parse NOAA ONI CSV → dict of 'YYYY-MM' → phase index (0=La Niña, 1=Neutral, 2=El Niño).
    ONI thresholds: ≤ -0.5 La Niña, ≥ 0.5 El Niño, else Neutral.
    Uses 5 consecutive overlapping 3-month running mean seasons per standard CPC definition."""
    phases = {}
    if not path.exists():
        print(f"  Warning: {path} not found, ENSO phases will be empty")
        return phases
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("Date"):
            continue
        parts = line.split(",")
        if len(parts) < 2:
            continue
        date_str = parts[0].strip()
        val_str = parts[1].strip()
        try:
            val = float(val_str)
        except ValueError:
            continue
        if val <= -99:  # missing value sentinel (-9999 or -99.9)
            continue
        # date_str like "1950-01-01"
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            continue
        key = f"{dt.year}-{dt.month:02d}"
        if val <= -0.5:
            phases[key] = 0  # La Niña
        elif val >= 0.5:
            phases[key] = 2  # El Niño
        else:
            phases[key] = 1  # Neutral
    print(f"  ENSO: {len(phases)} months parsed")
    return phases


def parse_iod_dmi(path):
    """Parse BoM IOD weekly DMI → dict of 'YYYY-MM' → phase index (0=Negative, 1=Neutral, 2=Positive).
    DMI thresholds: ≤ -0.4 Negative, ≥ 0.4 Positive, else Neutral.
    Weekly values are averaged per month, then classified."""
    monthly_vals = {}  # 'YYYY-MM' → list of DMI values
    if not path.exists():
        print(f"  Warning: {path} not found, IOD phases will be empty")
        return {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 3:
            continue
        try:
            start_str = parts[0].strip()
            dmi = float(parts[2].strip())
            # start date is YYYYMMDD
            dt = datetime.strptime(start_str, "%Y%m%d")
        except (ValueError, IndexError):
            continue
        key = f"{dt.year}-{dt.month:02d}"
        monthly_vals.setdefault(key, []).append(dmi)

    phases = {}
    for key, vals in monthly_vals.items():
        avg = sum(vals) / len(vals)
        if avg <= -0.4:
            phases[key] = 0  # Negative IOD
        elif avg >= 0.4:
            phases[key] = 2  # Positive IOD
        else:
            phases[key] = 1  # Neutral
    print(f"  IOD: {len(phases)} months parsed")
    return phases


def _iso_week(dt):
    """Return ISO week string 'YYYY-Www' for a date."""
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _romi_to_phase(rmm1, rmm2):
    """Convert ROMI RMM1/RMM2 components to MJO phase (1-8) using Wheeler-Hendon convention.
    Returns phase number 1-8 based on angle in RMM1-RMM2 plane."""
    angle = math.degrees(math.atan2(rmm2, rmm1)) % 360
    # Sector mapping: 0°-45°→Phase5, 45°-90°→Phase6, ... 315°-360°→Phase4
    sector = int(angle / 45) % 8
    phase_map = [5, 6, 7, 8, 1, 2, 3, 4]
    return phase_map[sector]


def parse_mjo_romi(path):
    """Parse NOAA ROMI data → dict of 'YYYY-Www' → phase index (0-7, or -1 for weak).
    Converts ROMI (RMM1/RMM2) to standard RMM phases.
    Daily data aggregated to ISO weeks by majority phase; amplitude < 1.0 → weak (-1)."""
    weekly_phases = {}  # 'YYYY-Www' → list of (phase_index_or_neg1)
    if not path.exists():
        print(f"  Warning: {path} not found, MJO phases will be empty")
        return {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 7:
            continue
        try:
            yr, mo, dy = int(parts[0]), int(parts[1]), int(parts[2])
            rmm1 = float(parts[4])
            rmm2 = float(parts[5])
            amplitude = float(parts[6])
        except (ValueError, IndexError):
            continue
        try:
            dt = date(yr, mo, dy)
        except ValueError:
            continue
        wk = _iso_week(dt)
        if amplitude < 1.0:
            phase_idx = -1  # weak/inactive
        else:
            phase_num = _romi_to_phase(rmm1, rmm2)
            phase_idx = phase_num - 1  # 0-indexed
        weekly_phases.setdefault(wk, []).append(phase_idx)

    # For each week, pick the majority phase (excluding weak days for mode,
    # but if majority of days are weak, mark week as weak)
    phases = {}
    for wk, daily in weekly_phases.items():
        counts = Counter(daily)
        # If more than half the days are weak, mark week as weak
        n_weak = counts.get(-1, 0)
        if n_weak > len(daily) / 2:
            phases[wk] = -1
        else:
            # Mode of non-weak phases
            non_weak = {k: v for k, v in counts.items() if k >= 0}
            if non_weak:
                phases[wk] = max(non_weak, key=non_weak.get)
            else:
                phases[wk] = -1
    print(f"  MJO: {len(phases)} weeks parsed (from ROMI data)")
    return phases


def generate_cycle_phases_js():
    """Parse cycle data files and return JavaScript code for phase lookup tables."""
    print("Parsing climate cycle data...")
    enso = parse_enso_oni(CYCLES_DIR / "enso" / "oni.csv")
    iod = parse_iod_dmi(CYCLES_DIR / "iod" / "iod_1.txt")
    mjo = parse_mjo_romi(CYCLES_DIR / "mjo" / "romi.cpcolr.1x.txt")

    def dict_to_js(d, per_line=6):
        """Format a dict as compact JS object literal."""
        items = [f"'{k}':{v}" for k, v in sorted(d.items())]
        lines = []
        for i in range(0, len(items), per_line):
            lines.append("  " + ",".join(items[i:i+per_line]) + ",")
        return "{\n" + "\n".join(lines) + "\n}" if lines else "{}"

    js = []
    js.append("// Climate oscillation phase lookup tables (auto-generated from cycle data files)")
    js.append("// ENSO: ONI-based. 0=La Ni\\u00f1a, 1=Neutral, 2=El Ni\\u00f1o")
    js.append("const ENSO_LABELS = ['La Ni\\u00f1a', 'Neutral', 'El Ni\\u00f1o'];")
    js.append(f"const ENSO_PHASES = {dict_to_js(enso)};")
    js.append("// IOD: DMI-based. 0=Negative, 1=Neutral, 2=Positive")
    js.append("const IOD_LABELS = ['Negative IOD', 'Neutral', 'Positive IOD'];")
    js.append(f"const IOD_PHASES = {dict_to_js(iod)};")
    js.append("// MJO: Phase by week (YYYY-Www \\u2192 phase 0-7, or -1 for weak/inactive)")
    js.append("// Derived from ROMI (Real-time OLR-based MJO Index) converted to RMM phases")
    js.append("const MJO_LABELS = ['Phase 1 (W. Hem/Africa)','Phase 2 (Indian Ocean)','Phase 3 (E. Indian Ocean)',")
    js.append("  'Phase 4 (Maritime Continent)','Phase 5 (W. Pacific)','Phase 6 (W. Pacific/Dateline)',")
    js.append("  'Phase 7 (E. Pacific)','Phase 8 (W. Hem/Africa)'];")
    js.append(f"const MJO_PHASES = {dict_to_js(mjo)};")
    return "\n".join(js)


# ── Data loading ───────────────────────────────────────────────────────────────
def load_logger_excel(path, skip_rows):
    try:
        df = pd.read_excel(path, skiprows=skip_rows, usecols=[1, 2, 3], header=None)
        df.columns = ["datetime", "temperature", "humidity"]
        df["logger_id"] = path.stem
        df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
        df["temperature"] = pd.to_numeric(df["temperature"], errors="coerce")
        df["humidity"] = pd.to_numeric(df["humidity"], errors="coerce")
        df = df.dropna(subset=["datetime", "temperature", "humidity"])
        return df
    except Exception as e:
        print(f"  Warning: could not load {path.name}: {e}")
        return pd.DataFrame()


def load_copernicus_climate_data(region):
    """Load one region's Copernicus ERA5 historic + CMIP6 SSP projection CSVs."""
    hist_folder = CLIMATE_REGIONS[region]["folder"]
    era5_path = hist_folder / "t-ERA5_timeseries_historic.csv"
    if not era5_path.exists():
        print(f"  No {era5_path} found, skipping climate data for '{region}'")
        return None

    result = {"label": CLIMATE_REGIONS[region]["label"], "series": []}

    # Load ERA5 historic
    df = pd.read_csv(era5_path, comment="#")
    years = df.iloc[:, 0].astype(int).tolist()
    temps = df.iloc[:, 1].astype(float).tolist()
    era5_end_year = max(years)
    result["series"].append({
        "id": "ERA5",
        "label": "ERA5 Historic",
        "timestamps": [f"{y}-01-01" for y in years],
        "values": temps,
    })
    print(f"  ERA5 Historic: {len(years)} years ({years[0]}-{era5_end_year})")

    # Load SSP projection files - truncated to start after ERA5 ends
    ssp_files = sorted(hist_folder.glob("t-CMIP6_timeseries_SSP*.csv"))
    for path in ssp_files:
        # Extract SSP name from filename: t-CMIP6_timeseries_SSP2-4.5.csv → SSP2-4.5
        ssp_name = path.stem.replace("t-CMIP6_timeseries_", "")
        df = pd.read_csv(path, comment="#")
        years = df.iloc[:, 0].astype(int).tolist()
        # Compute ensemble mean across all model columns (skip Year column)
        model_cols = df.iloc[:, 1:]
        model_cols = model_cols.replace("-", float("nan")).astype(float)
        ensemble_mean = model_cols.mean(axis=1).round(5).tolist()
        n_models = len(model_cols.columns)
        # Truncate to start from 2022
        pairs = [(y, v) for y, v in zip(years, ensemble_mean) if y >= 2022]
        years = [p[0] for p in pairs]
        ensemble_mean = [p[1] for p in pairs]
        result["series"].append({
            "id": ssp_name,
            "label": ssp_name,
            "timestamps": [f"{y}-01-01" for y in years],
            "values": ensemble_mean,
        })
        print(f"  {ssp_name}: {len(years)} years ({years[0]}-{years[-1]}), {n_models} models")

    return result


def _load_openmeteo_csv(path, logger_id):
    """Load a single Open-Meteo CSV file and assign the given logger_id."""
    df = pd.read_csv(path, skiprows=3)
    df = df.rename(columns={
        "time": "datetime",
        "temperature_2m (°C)": "temperature",
        "relative_humidity_2m (%)": "humidity",
    })
    df["logger_id"] = logger_id
    df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
    df["temperature"] = pd.to_numeric(df["temperature"], errors="coerce")
    df["humidity"] = pd.to_numeric(df["humidity"], errors="coerce")
    df = df.dropna(subset=["datetime", "temperature", "humidity"])
    return df[["datetime", "temperature", "humidity", "logger_id"]]


def dataset_feeds(key):
    """Open-Meteo feeds a dataset draws on. A region lists its members'."""
    cfg = DATASETS[key]
    if cfg.get("openmeteo_feeds"):
        return cfg["openmeteo_feeds"]
    return [cfg["openmeteo_feed"]] if cfg.get("openmeteo_feed") else []


def load_external_temperature(feed="tz"):
    """Load one Open-Meteo feed's historical + forecast CSVs.

    Falls back to the legacy single open-meteo*.csv in data/ for the Tanzanian
    feed only, since that is the only one that ever had a pre-split layout.
    """
    cfg = OPENMETEO_FEEDS[feed]
    dfs = []

    hist_files = sorted(cfg["dir"].glob("historical_*.csv"))
    forecast_files = sorted(cfg["dir"].glob("forecast_*.csv"))

    if hist_files:
        hist_file = hist_files[-1]
        print(f"  Using historical Open-Meteo [{feed}]: {hist_file.name}")
        hist_df = _load_openmeteo_csv(hist_file, cfg["historical"])
        if not hist_df.empty:
            dfs.append(hist_df)
            print(f"    {len(hist_df):,} records")
    if forecast_files:
        fc_file = forecast_files[-1]
        print(f"  Using forecast Open-Meteo [{feed}]: {fc_file.name}")
        fc_df = _load_openmeteo_csv(fc_file, cfg["forecast"])
        if not fc_df.empty:
            dfs.append(fc_df)
            print(f"    {len(fc_df):,} records")

    if dfs:
        return pd.concat(dfs, ignore_index=True)

    if feed != "tz":
        print(f"  No Open-Meteo data for feed '{feed}' yet - run fetch_openmeteo.py --location {feed}")
        return pd.DataFrame()

    # Fallback: legacy single CSV
    matches = sorted(DATA_FOLDER.glob("open-meteo*.csv"))
    if not matches:
        print(f"  Warning: no Open-Meteo data found, skipping external temperature")
        return pd.DataFrame()
    if len(matches) > 1:
        print(f"  Warning: multiple Open-Meteo files found - using {matches[-1].name}")
    ext_file = matches[-1]
    print(f"  Using legacy external temperature: {ext_file.name}")
    return _load_openmeteo_csv(ext_file, OPENMETEO_HISTORICAL_ID)


def load_omnisense_csv(path, sensor_filter=None):
    """Parse a multi-block Omnisense CSV.
    sensor_filter: set of sensorId strings to include (None = include all).
    """
    with open(path) as f:
        lines = f.readlines()
    if len(lines) < 4:
        print(f"  ⚠ Omnisense CSV is empty or too short ({len(lines)} lines), skipping")
        return []
    all_dfs = []
    i = 0
    while i < len(lines):
        if "sensor_desc,site_name" in lines[i]:
            if i + 2 >= len(lines):
                i += 1
                continue
            col_headers = lines[i + 2].strip().split(",")
            if "temperature" not in col_headers or "humidity" not in col_headers:
                i += 1
                continue
            sensor_id_idx = col_headers.index("sensorId") if "sensorId" in col_headers else 0
            temp_idx = col_headers.index("temperature")
            humidity_idx = col_headers.index("humidity")
            surface_idx = col_headers.index("surface_temp") if "surface_temp" in col_headers else None
            date_col, date_idx = None, None
            for col in ["read_date", "datetime", "date", "time"]:
                if col in col_headers:
                    date_col, date_idx = col, col_headers.index(col)
                    break
            if date_col is None:
                i += 1
                continue
            data_start = i + 3
            data_end = data_start
            for j in range(data_start, len(lines)):
                if "sensor_desc,site_name" in lines[j]:
                    data_end = j
                    break
                data_end = j + 1
            data_rows = []
            for row_line in lines[data_start:data_end]:
                row = row_line.strip().split(",")
                if len(row) > max(sensor_id_idx, temp_idx, humidity_idx, date_idx):
                    sensor_id = row[sensor_id_idx].strip()
                    if sensor_filter and sensor_id not in sensor_filter:
                        continue
                    try:
                        data_rows.append({
                            "datetime": row[date_idx],
                            "temperature": row[temp_idx],
                            "humidity": row[humidity_idx],
                            "logger_id": sensor_id,
                        })
                        # Surface-probe sensors: the probe becomes its own
                        # temperature-only series (no humidity at a surface).
                        if surface_idx is not None and sensor_id in OMNISENSE_SURFACE_SENSORS:
                            data_rows.append({
                                "datetime": row[date_idx],
                                "temperature": row[surface_idx],
                                "humidity": None,
                                "logger_id": OMNISENSE_SURFACE_SENSORS[sensor_id],
                            })
                    except (IndexError, ValueError):
                        continue
            if data_rows:
                df = pd.DataFrame(data_rows)
                # Detect dd/mm/yyyy format (manual exports) vs yyyy-mm-dd (automated SE format)
                sample = df["datetime"].iloc[0] if not df.empty else ""
                dayfirst = bool(re.match(r"\d{2}/\d{2}/\d{4}", str(sample)))
                df["datetime"] = pd.to_datetime(df["datetime"], dayfirst=dayfirst, errors="coerce")
                df["temperature"] = pd.to_numeric(df["temperature"], errors="coerce")
                df["humidity"] = pd.to_numeric(df["humidity"], errors="coerce")
                # Every series needs a time and a temperature; humidity is
                # required too except on surface-probe series, which have none.
                df = df.dropna(subset=["datetime", "temperature"])
                df = df[df["humidity"].notna() | df["logger_id"].isin(SURFACE_SERIES_IDS)]
                if not df.empty:
                    all_dfs.append(df)
            i = data_end
        else:
            i += 1
    return pd.concat(all_dfs, ignore_index=True) if all_dfs else pd.DataFrame()


def find_omnisense_csv(key):
    """Newest Omnisense export for a dataset's configured source, or None."""
    om = DATASETS[key].get("omnisense")
    if not om:
        return None
    src = OMNISENSE_SOURCES[om["source"]]
    files = sorted(src["dir"].glob(src["glob"]))
    if not files and om["source"] == "tz":
        # Legacy location: exports used to land directly in data/
        files = sorted(DATA_FOLDER.glob("omnisense_*.csv"))
    return files[-1] if files else None


def load_dataset_omnisense(key):
    """Load a dataset's Omnisense sensors, with per-sensor reliability cutoffs
    applied while timestamps are still naive site-local values."""
    cfg = DATASETS[key]
    om = cfg.get("omnisense")
    path = find_omnisense_csv(key)
    if not om or path is None:
        return pd.DataFrame()
    print(f"  Loading Omnisense CSV: {path.name}")
    os_df = load_omnisense_csv(path, sensor_filter=om["sensors"])
    if os_df.empty:
        return os_df
    # House 5's Weather Station T&RH (320E02D1) only became reliable partway
    # through. Omnisense timestamps are naive site-local, so compare naively.
    cutoff = pd.Timestamp("2026-02-17 12:00:00")
    os_df = os_df[~((os_df["logger_id"] == "320E02D1") & (os_df["datetime"] < cutoff))]
    print(f"  Omnisense: {len(os_df):,} records")
    return os_df


def apply_date_filters(key, df):
    """Drop data outside each logger's configured [from, before) window."""
    tz = dataset_tz(key)
    for logger_id, filt in DATASETS[key].get("logger_date_filters", {}).items():
        if "before" in filt:
            cutoff = pd.Timestamp(filt["before"]).tz_localize(tz)
            df = df[~((df["logger_id"] == logger_id) & (df.index >= cutoff))]
        if "from" in filt:
            cutoff = pd.Timestamp(filt["from"]).tz_localize(tz)
            df = df[~((df["logger_id"] == logger_id) & (df.index < cutoff))]
    return df


def add_iso_week(df):
    iso = df.index.isocalendar()
    df["iso_year"] = iso.year.astype(int)
    df["iso_week"] = iso.week.astype(int)
    return df


def combine_datasets(key, member_dfs):
    """Build a region dataset as the union of its member buildings.

    Members share a timezone (a region never spans zones), and their logger IDs
    are disjoint apart from the Open-Meteo series, which is genuinely the same
    data in both - deduplicating on (logger_id, timestamp) collapses it to one
    series covering the union of the members' date filters.
    """
    dfs = [d for d in member_dfs if d is not None and not d.empty]
    if not dfs:
        return pd.DataFrame()
    df = pd.concat(dfs).sort_index()
    df = df[~df.reset_index().duplicated(subset=["datetime", "logger_id"]).values]
    return add_iso_week(df)


def load_dataset(key):
    cfg = DATASETS[key]

    if cfg.get("combine"):
        return combine_datasets(key, [load_dataset(m) for m in cfg["combine"]])

    dfs = []

    folder = cfg.get("folder")
    if folder is not None:
        xlsx_files = sorted(
            p for p in folder.glob("*.xlsx") if not p.name.startswith("~$")
        )
        if not xlsx_files:
            raise ValueError(f"No .xlsx files found in {folder}")
        dfs = [load_logger_excel(f, cfg["skip_rows"]) for f in xlsx_files]
        dfs = [d for d in dfs if not d.empty]
        if not dfs:
            raise ValueError(f"No valid data loaded from {folder}")

    # Import specific loggers from other datasets' folders
    for logger_id, source_key in cfg.get("import_loggers", {}).items():
        source_cfg = DATASETS[source_key]
        source_file = source_cfg["folder"] / f"{logger_id}.xlsx"
        if source_file.exists():
            imported = load_logger_excel(source_file, source_cfg["skip_rows"])
            if not imported.empty:
                dfs.append(imported)
                print(f"  Imported logger {logger_id} from {source_key} ({len(imported):,} records)")

    os_df = load_dataset_omnisense(key)
    if not os_df.empty:
        dfs.append(os_df)

    # Load Open-Meteo external data for any dataset that uses it
    ext_sensors = set(cfg.get("external_sensors", []))
    if ext_sensors & OPENMETEO_IDS:
        for feed in dataset_feeds(key):
            ext_df = load_external_temperature(feed)
            if ext_df.empty:
                continue
            # Only keep Open-Meteo logger IDs that this dataset actually uses
            ext_df = ext_df[ext_df["logger_id"].isin(ext_sensors)]
            if not ext_df.empty:
                dfs.append(ext_df)
                print(f"  Open-Meteo [{feed}]: {len(ext_df):,} records")

    if not dfs:
        raise ValueError(f"No data sources produced any rows for dataset '{key}'")

    df = pd.concat(dfs, ignore_index=True).sort_values("datetime")

    # Exclude loggers not belonging to this dataset
    exclude = cfg.get("exclude_loggers", set())
    if exclude:
        df = df[~df["logger_id"].isin(exclude)]

    df["datetime"] = localize(pd.to_datetime(df["datetime"], errors="coerce"), dataset_tz(key))
    df = df.dropna(subset=["datetime"]).set_index("datetime").sort_index()

    df = apply_date_filters(key, df)
    return add_iso_week(df)


# ── Running mean ───────────────────────────────────────────────────────────────
def compute_exponential_running_mean(df, primary_logger, fallback_loggers,
                                     alpha=COMFORT["method"]["runningMeanAlpha"]):
    """EN16798-1 exponential running mean of daily external temperatures.
    Uses primary_logger for daily means, falling back to fallback_loggers for missing days.
    Returns (hourly_running_mean_series, source_spans) where source_spans is a list of
    {"source": logger_id, "from": "YYYY-MM-DD", "to": "YYYY-MM-DD"} dicts."""

    # Get primary daily means
    prim_df = df[df["logger_id"] == primary_logger]
    if prim_df.empty:
        prim_daily = pd.Series(dtype=float)
    else:
        # Select numeric column before mean to avoid TypeError with logger_id strings
        prim_daily = prim_df["temperature"].resample("D").mean().dropna()

    # Get fallback daily means (merge all fallbacks first)
    fb_df = df[df["logger_id"].isin(fallback_loggers)]
    if fb_df.empty:
        fb_daily = pd.Series(dtype=float)
    else:
        fb_daily = fb_df["temperature"].resample("D").mean().dropna()

    if prim_daily.empty and fb_daily.empty:
        return pd.Series(dtype=float), []

    # Combine: use primary if available, else fallback
    # Track which source each day came from
    if prim_daily.empty:
        combined = fb_daily
        day_sources = pd.Series("fallback", index=fb_daily.index)
    elif fb_daily.empty:
        combined = prim_daily
        day_sources = pd.Series("primary", index=prim_daily.index)
    else:
        all_days = prim_daily.index.union(fb_daily.index)
        combined = pd.Series(index=all_days, dtype=float)
        day_sources = pd.Series(index=all_days, dtype=object)
        # Fill with fallback first, then overwrite with primary where available
        combined.update(fb_daily)
        day_sources.update(pd.Series("fallback", index=fb_daily.index))
        combined.update(prim_daily)
        day_sources.update(pd.Series("primary", index=prim_daily.index))

    combined = combined.dropna()
    day_sources = day_sources.reindex(combined.index).dropna()

    if len(combined) == 0:
        return pd.Series(dtype=float), []

    trm = [combined.iloc[0]]
    for i in range(1, len(combined)):
        trm.append((1 - alpha) * combined.iloc[i - 1] + alpha * trm[-1])

    trm_series = pd.Series(trm, index=combined.index, name="running_mean")

    # Build source spans: consecutive runs of same source
    source_spans = []
    fb_label = fallback_loggers[0] if fallback_loggers else "fallback"
    if len(day_sources) > 0:
        cur_src = day_sources.iloc[0]
        cur_start = day_sources.index[0]
        for i in range(1, len(day_sources)):
            if day_sources.iloc[i] != cur_src:
                source_spans.append({
                    "source": primary_logger if cur_src == "primary" else fb_label,
                    "from": cur_start.strftime("%Y-%m-%d"),
                    "to": day_sources.index[i - 1].strftime("%Y-%m-%d"),
                })
                cur_src = day_sources.iloc[i]
                cur_start = day_sources.index[i]
        source_spans.append({
            "source": primary_logger if cur_src == "primary" else fb_label,
            "from": cur_start.strftime("%Y-%m-%d"),
            "to": day_sources.index[-1].strftime("%Y-%m-%d"),
        })

    return trm_series.resample("h").ffill(), source_spans


# ── JSON builder ───────────────────────────────────────────────────────────────
GRANULARITY_MAP = {
    "5min": "5min", "10min": "10min", "15min": "15min", "30min": "30min",
    "1h": "1h", "2h": "2h", "3h": "3h", "6h": "6h", "12h": "12h", "1d": "1D",
}

def _dedupe(seq):
    """Order-preserving de-duplication."""
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def resolve_cfg(key, member_data=None):
    """Effective config for a dataset.

    Building datasets are returned as-is. A region's logger layout is taken from
    its members' *built* metadata rather than their raw config, because a member
    may leave its room list to be derived (Schoolteacher's House does). Every
    member's externals come first - so the shared Open-Meteo series sits once at
    the top - then rooms building by building, then structurals. That ordering
    is what produces the sidebar's building blocks.
    """
    cfg = DATASETS[key]
    members = cfg.get("combine")
    if not members:
        return cfg
    member_data = member_data or {}

    # A region carries no date filters of its own: combine_datasets unions data
    # its members have already filtered, so each logger arrives with its own
    # building's window applied. A logger both members hold (Open-Meteo) ends up
    # covering the union of their windows, which is what a region should show.
    ext, rooms, structural = [], [], []
    anomalous, name_overrides = {}, {}
    for m in members:
        mc = DATASETS[m]
        meta = (member_data.get(m) or {}).get("meta")
        if meta:
            ext += meta["externalLoggers"]
            rooms += meta["roomLoggers"]
            structural += meta["structuralLoggers"]
        else:
            ext += mc.get("external_sensors", [])
            rooms += mc.get("room_loggers") or []
            structural += mc.get("structural_loggers", [])
        anomalous.update(mc.get("anomalous_ranges", {}))
        name_overrides.update(mc.get("logger_name_overrides", {}))

    ext, rooms, structural = _dedupe(ext), _dedupe(rooms), _dedupe(structural)
    # Sections are already in member order; keep each member's internal ordering
    order = ext + rooms + structural

    return {
        **cfg,
        "external_sensors": ext,
        "room_loggers": rooms,
        "structural_loggers": structural,
        "sidebar_order": order,
        "anomalous_ranges": anomalous,
        "logger_name_overrides": name_overrides,
    }


def member_of(key, logger_id, member_data=None):
    """For a region, which member building a logger belongs to.

    Returns None only for something no single member owns, which then gets no
    building heading in the sidebar. Open-Meteo is decided by feed rather than
    by logger: ARC Tanzania's two buildings share one feed, so it is genuinely
    shared and stays unheaded, while ARC UK's buildings have a feed each, so
    each belongs to its own building and must be headed as such. Treating all
    Open-Meteo as shared put Holywell's weather under the Grove heading.
    """
    members = DATASETS[key].get("combine")
    if not members:
        return None
    if logger_id in OPENMETEO_IDS:
        owners = [m for m in members
                  if logger_id in set(DATASETS[m].get("external_sensors", []))]
        return owners[0] if len(owners) == 1 else None
    member_data = member_data or {}
    owners = []
    for m in members:
        meta = (member_data.get(m) or {}).get("meta")
        if meta:
            owned = set(meta["loggers"])
        else:
            owned = (set(DATASETS[m].get("external_sensors", []))
                     | set(DATASETS[m].get("room_loggers") or [])
                     | set(DATASETS[m].get("structural_loggers", [])))
        if logger_id in owned:
            owners.append(m)
    return owners[0] if len(owners) == 1 else None


def build_dataset_json(key, df, logger_overrides=None, member_data=None):
    member_data = member_data or {}
    cfg = resolve_cfg(key, member_data)
    logger_overrides = logger_overrides or {}
    tz = dataset_tz(key)
    season = SEASON_SCHEMES[cfg.get("season_scheme", "tz")]

    # Default external source for the dataset
    default_external_logger = cfg.get("external_logger")
    # In a region, each logger keeps the external source its own building uses
    default_ext_for = {}
    for m in cfg.get("combine", []):
        m_default = DATASETS[m].get("external_logger")
        for lid, entry in (member_data.get(m) or {}).get("series", {}).items():
            default_ext_for[lid] = entry.get("extSource", m_default)

    # Fallback loggers are always the Open-Meteo set
    # Days the primary external source is missing are filled from Open-Meteo.
    # In a region that has to stay within one building: Grove and Holywell are
    # ~150 km apart, so falling back from one to the other would silently mix
    # two locations' weather into a single running mean.
    def feed_ids(feeds):
        out = []
        for f in feeds:
            out += [OPENMETEO_FEEDS[f]["historical"]]
        return out

    fallbacks_by_member = {}
    for m in cfg.get("combine", []):
        fallbacks_by_member[m] = [l for l in feed_ids(dataset_feeds(m))
                                  if l in set(DATASETS[m].get("external_sensors", []))]

    # Historical only. The forecast series runs 16 days into the future, and a
    # running mean is a statement about days already past.
    forecast_ids = {f["forecast"] for f in OPENMETEO_FEEDS.values()}
    fallback_loggers = [l for l in cfg.get("external_sensors", [])
                        if l in OPENMETEO_IDS and l not in forecast_ids]
    if not fallback_loggers and default_external_logger in OPENMETEO_IDS:
        fallback_loggers = [default_external_logger]

    def fallbacks_for(logger_id):
        """Open-Meteo fallbacks for one logger, scoped to its own building."""
        if not cfg.get("combine"):
            return fallback_loggers
        owner = member_of(key, logger_id, member_data)
        return fallbacks_by_member.get(owner, []) or fallback_loggers

    ext_sensor_set = set(cfg.get("external_sensors", [default_external_logger] if default_external_logger else []))
    unique_loggers = sorted(df["logger_id"].unique())
    sidebar_order = cfg.get("sidebar_order", [])
    if sidebar_order:
        order_map = {l: i for i, l in enumerate(sidebar_order)}
        unique_loggers = sorted(unique_loggers, key=lambda l: order_map.get(l, 9999))

    # Room loggers (ordered by sidebar_order if available)
    if cfg.get("room_loggers") is not None:
        room_loggers = [l for l in cfg["room_loggers"] if l in unique_loggers]
    else:
        room_loggers = [l for l in unique_loggers if l != default_external_logger]
    if sidebar_order:
        room_loggers = sorted(room_loggers, key=lambda l: order_map.get(l, 9999))

    # Structural loggers (above-ceiling etc) - also used in adaptive comfort
    structural_cfg = cfg.get("structural_loggers", [])
    structural_loggers = [l for l in structural_cfg if l in unique_loggers]
    if sidebar_order:
        structural_loggers = sorted(structural_loggers, key=lambda l: order_map.get(l, 9999))

    # comfort_loggers = room only (for adaptive comfort graph; no structurals)
    comfort_logger_set = set(room_loggers)
    comfort_loggers = [l for l in unique_loggers if l in comfort_logger_set]

    # Anomalous data ranges
    anomalous_cfg = cfg.get("anomalous_ranges", {})
    anomalous_ranges_js = {}
    for lid, rng in anomalous_cfg.items():
        if lid in unique_loggers:
            entry = {}
            if "before" in rng:
                dt = pd.Timestamp(rng["before"]).tz_localize(tz)
                entry["before"] = int(dt.timestamp() * 1000)
            if "after" in rng:
                dt = pd.Timestamp(rng["after"]).tz_localize(tz)
                entry["after"] = int(dt.timestamp() * 1000)
            if "reason" in rng:
                entry["reason"] = rng["reason"]
            if entry:
                anomalous_ranges_js[lid] = entry

    # Surface-probe series take a fixed colour and are left out of the index
    # count, so adding one does not shift the colour of any existing logger.
    _colored = [l for l in unique_loggers if l not in SURFACE_SERIES_IDS]
    color_map = {l: COLORS[i % len(COLORS)] for i, l in enumerate(_colored)}
    for l in unique_loggers:
        if l in SURFACE_SERIES_IDS:
            color_map[l] = SURFACE_SERIES_COLOR
    # Give Open-Meteo Historical the light cyan, Forecast a blue-grey
    cyan = "#17becf"
    forecast_color = "#7fafcf"
    for om_key, om_color in [(OPENMETEO_HISTORICAL_ID, cyan), (OPENMETEO_FORECAST_ID, forecast_color),
                              (OPENMETEO_LEGACY_ID, cyan)]:
        if om_key in color_map:
            for k, v in list(color_map.items()):
                if v == om_color and k != om_key:
                    color_map[k] = color_map.get(om_key, COLORS[0])
                    break
            color_map[om_key] = om_color
    name_overrides = cfg.get("logger_name_overrides", {})
    logger_names = {l: name_overrides.get(l, LOGGER_NAMES.get(l, l)) for l in unique_loggers}
    logger_sources = {l: LOGGER_SOURCES.get(l, "Unknown") for l in unique_loggers}

    # External data date range (for stale-data warning)
    om_ids = [l for l in unique_loggers if l in OPENMETEO_IDS]
    ext_data = df[df["logger_id"].isin(om_ids)] if om_ids else (
        df[df["logger_id"] == default_external_logger] if default_external_logger else pd.DataFrame()
    )
    ext_date_range = None
    if not ext_data.empty:
        ext_date_range = {
            "min": int(ext_data.index.min().timestamp() * 1000),
            "max": int(ext_data.index.max().timestamp() * 1000),
        }

    # Cache for running means to avoid redundant calculations
    running_mean_cache = {}

    available_years  = sorted(int(y) for y in df.index.year.unique())
    available_months = sorted({(int(y), int(m)) for y, m in zip(df.index.year, df.index.month)})
    available_weeks  = sorted({(int(y), int(w)) for y, w in zip(df["iso_year"], df["iso_week"])})
    available_days   = sorted(df.index.normalize().unique())
    # Seasons follow the dataset's regional scheme (see SEASON_SCHEMES)
    available_seasons = sorted({(int(y), season["monthIdx"][int(m) - 1])
                                for y, m in zip(df.index.year, df.index.month)})

    series = {}
    for logger_id in unique_loggers:
        ldf = df[df["logger_id"] == logger_id].copy()
        if ldf.empty:
            continue
        # Resample to configured per-logger granularity (default 1h)
        logger_granularity = logger_overrides.get(logger_id, {}).get("granularity", "1h")
        resample_rule = GRANULARITY_MAP.get(logger_granularity, "1h")
        ldf = ldf[["temperature", "humidity"]].resample(resample_rule).mean().dropna(how="all")
        ts_ms = [int(t.timestamp() * 1000) for t in ldf.index]
        entry = {
            "timestamps":  ts_ms,
            "temperature": json_values(ldf["temperature"]),
            "humidity":    json_values(ldf["humidity"]),
        }

        # Adaptive comfort running mean for THIS logger
        if logger_id not in ext_sensor_set:
            own_default = default_ext_for.get(logger_id, default_external_logger)
            source_id = logger_overrides.get(logger_id, {}).get("external_source", own_default)
            # Ensure the source exists in data and isn't forecast
            if source_id not in unique_loggers or source_id == OPENMETEO_FORECAST_ID:
                source_id = default_external_logger
                if source_id == OPENMETEO_FORECAST_ID:
                    # Fallback if default is also forecast (unlikely)
                    source_id = OPENMETEO_HISTORICAL_ID if OPENMETEO_HISTORICAL_ID in unique_loggers else None

            if source_id:
                fbs = fallbacks_for(logger_id)
                cache_key = (source_id, tuple(fbs))
                if cache_key not in running_mean_cache:
                    running_mean_cache[cache_key] = compute_exponential_running_mean(df, source_id, fbs)

                rm, src_spans = running_mean_cache[cache_key]
                if not rm.empty:
                    merged = pd.merge_asof(
                        ldf[[]].reset_index().rename(columns={"datetime": "dt"}),
                        rm.reset_index().rename(columns={"datetime": "dt", "running_mean": "ext"}),
                        on="dt", direction="nearest",
                    )
                    entry["extTemp"] = merged["ext"].round(2).tolist()
                    entry["extSource"] = source_id
                    entry["extSourceSpans"] = src_spans

        series[logger_id] = entry

    # Which building each logger belongs to, for the sidebar's sub-headings in a
    # region view. Loggers shared between buildings (Open-Meteo) get no entry.
    logger_building = {}
    if cfg.get("combine"):
        for lid in unique_loggers:
            owner = member_of(key, lid, member_data)
            if owner and DATASETS[owner].get("building"):
                logger_building[lid] = DATASETS[owner]["building"]

    return {
        "meta": {
            "label":        cfg["label"],
            "region":       cfg.get("region"),
            "building":     cfg.get("building"),
            "isCombined":   bool(cfg.get("combine")),
            "members":      cfg.get("combine", []),
            "loggerBuilding": logger_building,
            "timezone":     cfg.get("timezone", "Africa/Dar_es_Salaam"),
            "tzLabel":      cfg.get("tz_label", "EAT, UTC+03:00"),
            "seasonScheme": cfg.get("season_scheme", "tz"),
            "climateRegion": cfg.get("climate_region"),
            "defaultOff":   [l for l in cfg.get("default_off", []) if l in unique_loggers],
            "comfortModel": cfg.get("comfort_model", COMFORT_MODEL_TZ),
            "threshold":    cfg.get("threshold", THRESHOLD_TZ),
            "comfortTpmaRange": {"min": COMFORT_TPMA_MIN, "max": COMFORT_TPMA_MAX},
            "heatingUnverified": cfg.get("heating_unverified", False),
            "loggers":      unique_loggers,
            "loggerNames":  logger_names,
            "loggerNamesSw": {k: LOGGER_NAMES_SW.get(k, v) for k, v in logger_names.items()},
            "loggerSources": logger_sources,
            "externalLogger": default_external_logger,
            "externalLoggers": [l for l in unique_loggers if l in ext_sensor_set],
            "forecastLoggers": [l for l in unique_loggers if l == OPENMETEO_FORECAST_ID],
            "roomLoggers":  room_loggers,
            "structuralLoggers": structural_loggers,
            "comfortLoggers": comfort_loggers,
            "lineLoggers":  unique_loggers,
            "histogramLoggers": unique_loggers,
            "periodicLoggers": unique_loggers,
            "colors":       color_map,
            "availableYears": available_years,
            "availableMonths": [
                {"label": f"{MONTH_NAMES[m-1]} {y}", "year": y, "month": m}
                for y, m in available_months
            ],
            "availableSeasons": [
                {"label": f"{season['labels'][s]} {y}", "year": y, "season": s}
                for y, s in available_seasons
            ],
            "availableWeeks": [
                {"label": "W/s " + date.fromisocalendar(y, w, 1).strftime("%d/%m/%y"), "year": y, "week": w}
                for y, w in available_weeks
            ],
            "availableDays": [
                {"label": d.strftime("%d %b %Y"), "ts": int(d.timestamp() * 1000)}
                for d in available_days
            ],
            "totalReadings": len(df),
            "dateRange": {
                "min": int(df.index.min().timestamp() * 1000),
                "max": int(df.index.max().timestamp() * 1000),
            },
            "extDateRange": ext_date_range,
            "anomalousRanges": anomalous_ranges_js,
        },
        "series": series,
    }


# ── HTML template ──────────────────────────────────────────────────────────────

HTML_TEMPLATE = r"""<!DOCTYPE html>
<!-- NOTE FOR CLAUDE: After making any changes to this file or build.py,
     add an entry to the Changelog in CLAUDE.md. The heading must include
     date and time to the second in CST (Taiwan, UTC+8) - always run `date`
     first to get the real time: ### YYYY-MM-DD HH:MM:SS CST -->
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<script>
// On page load, snap viewport back to scale 1 - handles arriving from a zoomed/rotated page
// (e.g. after a password screen or landscape rotation on iOS).
// Briefly sets maximum-scale=1 to force the browser to scale 1.0, then removes it so
// the user can still pinch-zoom the Plotly chart afterwards.
(function(){var m=document.querySelector('meta[name=viewport]');if(!m)return;var c=m.content;m.content=c+',maximum-scale=1';requestAnimationFrame(function(){m.content=c;});})();
</script>
<title>ARC Temperature &amp; Humidity</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Ubuntu:ital,wght@0,300;0,400;0,500;0,700;1,400&display=swap" rel="stylesheet">
<script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: 'Ubuntu', sans-serif; font-size: 13px; background: #f8f9fa; color: #333; display: flex; flex-direction: column; height: 100vh; height: 100dvh; overflow: hidden; -webkit-text-size-adjust: 100%; text-size-adjust: 100%; }
#header { background: white; border-bottom: 1px solid #ddd; padding: 6px 12px; display: flex; align-items: center; gap: 8px; flex-shrink: 0; flex-wrap: wrap; min-height: 40px; }
#header h1 { font-size: 18px; font-weight: 500; color: #222; margin-right: 2px; white-space: nowrap; }
#logo { height: 32px; width: auto; flex-shrink: 0; vertical-align: middle; }
#header a { display: flex; align-items: center; }
.bar-divider { border-left: 1px solid #ccc; height: 20px; flex-shrink: 0; margin: 0 2px; }
#main { display: flex; flex: 1; overflow: hidden; position: relative; }
#sidebar { width: 330px; background: white; border-right: 1px solid #ddd; overflow-y: auto; padding: 10px; flex-shrink: 0; display: flex; flex-direction: column; gap: 8px; transition: transform 0.2s ease; z-index: 10; }
#chart-area { flex: 1; display: flex; flex-direction: column; overflow: hidden; min-width: 0; position: relative; }
#time-bar { background: white; border-bottom: 1px solid #ddd; padding: 6px 10px; display: flex; flex-direction: column; gap: 4px; flex-shrink: 0; }
#time-bar-top { display: flex; align-items: center; width: 100%; gap: 8px; }
#time-bar-left { flex: 1; display: flex; align-items: center; gap: 8px; }
#bar-title { font-size: 14px; font-weight: 600; color: #222; white-space: nowrap; text-align: center; padding: 0 8px; overflow: hidden; text-overflow: ellipsis; }
#time-bar-right { flex: 1; display: flex; align-items: center; gap: 8px; justify-content: flex-end; flex-wrap: wrap; }
#chart { flex: 1; min-height: 0; }
/* Summary Statistics renders a real HTML table rather than a Plotly trace, so
   that column headers can be clicked to sort and the text renders as text. */
#stats-table-container { flex: 1; min-height: 0; overflow: auto; padding: 8px 12px 24px 12px; }
.stats-caption { font-family: 'Ubuntu', sans-serif; font-size: 13px; font-weight: 600; color: #33526e; margin: 14px 0 6px 2px; }
.stats-caption:first-child { margin-top: 2px; }
.stats-table { border-collapse: separate; border-spacing: 0; font-family: 'Ubuntu', sans-serif; font-size: 12px; width: 100%; }
.stats-table th, .stats-table td { padding: 5px 9px; border-bottom: 1px solid #ececec; white-space: nowrap; text-align: right; }
.stats-table th:first-child, .stats-table td:first-child { text-align: left; white-space: normal; min-width: 190px; }
.stats-table thead th { position: sticky; top: 0; z-index: 2; background: #4a7ba7; color: #fff; font-weight: 500; cursor: pointer; user-select: none; border-bottom: none; }
.stats-table thead th:hover { background: #3d6b95; }
.stats-table thead th .unit { color: #cfe0ee; font-weight: 400; }
.stats-table thead th .arrow { color: #cfe0ee; margin-left: 3px; font-size: 10px; }
.stats-table thead th.sorted { background: #3a6288; }
.stats-table thead th.sorted .arrow { color: #fff; }
.stats-table tbody tr.odd td { background: #fafafa; }
.stats-table tbody tr.group td { background: #eef6ee; color: #1a3a5a; font-weight: 500; }
.stats-table tbody tr.overall td { background: #e4ecf5; color: #1a3a5a; font-weight: 600; }
.stats-table td.low-cov { color: #b06000; }
.stats-note { font-family: 'Ubuntu', sans-serif; font-size: 11px; color: #888; margin: 8px 2px 0 2px; line-height: 1.5; }
#stats-col-tip b { color: #9ec9ee; font-weight: 600; }
#stats-col-tip .tip-hint { display: block; margin-top: 5px; color: #aaa; font-size: 11px; font-style: italic; }
#chart.comfort-mode .annotation { transition: opacity 0.5s !important; }
#chart.comfort-mode .annotation rect { pointer-events: all !important; cursor: default; }
#chart.comfort-mode .annotation:hover { opacity: 0.08 !important; }
#chart.comfort-mode .annotation:hover rect { fill-opacity: 0.08 !important; }
#chart.comfort-mode .annotation:hover text { fill-opacity: 0.08 !important; }
.section-title { font-weight: 600; font-size: 11px; color: #666; margin-bottom: 4px; text-transform: uppercase; letter-spacing: 0.05em; }
.section { display: flex; flex-direction: column; gap: 2px; }
select, button, input { font-family: inherit; }
select { font-size: 12px; padding: 3px 5px; border: 1px solid #ccc; border-radius: 4px; background: white; cursor: pointer; max-width: 100%; }
select:focus { outline: none; border-color: #4a90d9; }
#chart-type option[value="beta"] { color: #c0392b; }
.beta-tag { display:inline-block; background:#c0392b; color:white; font-size:9px; font-weight:700; padding:1px 4px; border-radius:3px; margin-left:4px; vertical-align:middle; letter-spacing:0.03em; }
.cb-label { display: flex; align-items: flex-start; gap: 5px; padding: 1px 0; cursor: pointer; line-height: 1.4; font-size: 12px; }
.cb-label input[type="checkbox"] { flex: 0 0 auto; margin-top: 2px; }
/* The name and its source suffix live in one block so they wrap as continuous
   text. As separate flex items each wrapped on its own, which pushed the
   suffix into a ragged second column beside a wrapped name. */
.cb-text { flex: 1 1 auto; min-width: 0; }
.cb-swatch { flex: 0 0 auto; display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-top: 4px; }
.cb-swatch-sm { width: 8px; height: 8px; margin-top: 4px; }
.cb-label:hover { color: #1f77b4; }
[data-tooltip] { position: relative; }
[data-tooltip]:hover::after { content: attr(data-tooltip); position: absolute; left: 16px; top: 100%; background: #333; color: white; padding: 2px 6px; border-radius: 3px; font-size: 10px; white-space: nowrap; z-index: 100; pointer-events: none; }
.info-i { display: inline-flex; align-items: center; justify-content: center; width: 14px; height: 14px; border-radius: 50%; background: #999; color: white; font-size: 9px; font-style: italic; font-weight: 700; cursor: help; flex-shrink: 0; line-height: 1; font-family: Georgia, 'Times New Roman', serif; }
.info-i:hover { background: #666; }
.anomalous-warn { color: #d4880f; font-size: 13px; cursor: help; vertical-align: middle; margin-left: 2px; }
.stale-warn { color: #d4880f; font-size: 11px; cursor: help; }
#anomalous-fixed-tip { display:none; position:fixed; background:#5a4000; color:white; padding:6px 10px; border-radius:4px; font-size:10px; width:260px; z-index:200; pointer-events:none; line-height:1.4; }
#info-fixed-tip, #chart-info-tip, .info-tip-fixed { display:none; position:fixed; background:#333; color:white; font-size:12px; font-family:'Ubuntu',sans-serif; padding:6px 9px; border-radius:4px; line-height:1.5; width:320px; max-width:90vw; z-index:9999; pointer-events:none; white-space:normal; }
.cb-label input[type=checkbox] { cursor: pointer; margin: 0; flex-shrink: 0; }
.control-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.control-row label { font-size: 12px; color: #666; white-space: nowrap; }
input[type=date] { font-size: 12px; padding: 3px 5px; border: 1px solid #ccc; border-radius: 4px; max-width: 130px; }
/* Applicability limits of the adaptive comfort method. Always visible while the
   comfort chart is selected rather than tucked behind a hover, because the
   method is invalid outside these conditions. */
#comfort-applicability { margin-top: 8px; background: #fff8e6; border: 1px solid #e8c877; border-left: 3px solid #d8a520; border-radius: 4px; padding: 7px 9px; font-size: 10.5px; line-height: 1.45; color: #6a5320; }
#comfort-heating-caveat { display: block; margin-top: 6px; padding-top: 5px; border-top: 1px dashed #d8c48a; font-weight: 600; }
#comfort-applicability b { display: block; margin-bottom: 2px; font-size: 10px; text-transform: uppercase; letter-spacing: 0.05em; color: #8a6d20; }
#comfort-stats { background: #eef6ee; border: 1px solid #b8d4b8; border-radius: 6px; padding: 8px; }
#comfort-overall { font-weight: 600; font-size: 12px; margin-bottom: 6px; }
.room-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; margin-top: 4px; }
.room-item { background: white; border: 1px solid #ddd; border-radius: 4px; padding: 4px 6px; cursor: default; transition: background 0.15s; }
.room-item:hover { background: #eef4ff; border-color: #b8d4f0; }
.room-name { font-size: 10px; color: #666; line-height: 1.2; }
.room-pct { font-weight: 600; font-size: 12px; }
.room-src { font-size: 9px; color: #888; line-height: 1.3; }
#comfort-stats.has-gaps { background: #fff5e6; border: 1px solid #e8a840; }
#hist-stats-box.has-gaps { background: #fff5e6 !important; border-color: #e8a840 !important; }
#periodic-comp-box.has-gaps { background: #fff5e6 !important; border-color: #e8a840 !important; }
.room-item.has-gap { background: #f5d4a0; border-color: #d4a040; }
.room-item.has-gap:hover { background: #f0c880; border-color: #c89030; }
#gap-warning { font-size: 11px; color: #8a6d20; line-height: 1.4; margin-bottom: 6px; }
#gap-dropdown-wrap { margin-bottom: 6px; }
#gap-dropdown { font-size: 11px; width: 100%; padding: 3px 5px; border: 1px solid #d4a040; border-radius: 4px; background: #fffaf0; cursor: pointer; color: #6a5020; }
.gap-tip { display: none; position: fixed; background: #333; color: white; font-size: 11px; padding: 8px 10px; border-radius: 5px; line-height: 1.5; max-width: 280px; z-index: 9999; pointer-events: none; white-space: normal; }
.gap-tip .gap-entry { margin-bottom: 2px; }
.gap-tip .gap-more { color: #ccc; font-style: italic; margin-top: 2px; }
.gap-tip .gap-total { border-top: 1px solid #555; margin-top: 4px; padding-top: 4px; color: #f0c060; font-weight: 600; font-size: 10px; }
.periodic-warning { font-size: 11px; line-height: 1.4; padding: 4px 6px; margin-bottom: 4px; border-radius: 4px; background: #f0f0f0; color: #666; }
.periodic-warning.orange { background: #fff5e6; color: #8a6d20; border: 1px solid #e8a840; }
.periodic-warning.red { background: #fde8e8; color: #a03030; border: 1px solid #e06060; }
.hidden { display: none !important; }
/* ── Advanced Settings (Substratification) ─────────────────────────────── */
#advanced-settings-toggle { display:flex; align-items:center; gap:4px; cursor:pointer; font-size:11px; font-weight:600; color:#666; text-transform:uppercase; letter-spacing:0.05em; padding:2px 0; user-select:none; }
#advanced-settings-toggle:hover { color:#333; }
#advanced-settings-arrow { transition:transform 0.2s; display:inline-block; font-size:9px; }
#advanced-settings-arrow.open { transform:rotate(90deg); }
#advanced-settings-body { display:none; margin-top:6px; }
.wb-sub-label { padding-left:14px; }
.substrat-combine { display:flex; align-items:center; gap:6px; margin-bottom:8px; font-size:11px; }
.substrat-combine label { cursor:pointer; display:flex; align-items:center; gap:3px; }
.substrat-filter { border:1px solid #ddd; border-radius:5px; padding:8px; margin-bottom:6px; position:relative; background:#fafafa; }
.substrat-filter.invalid { border-color:#e06060; background:#fef5f5; }
.substrat-remove { position:absolute; top:4px; right:6px; background:none; border:none; cursor:pointer; font-size:14px; color:#999; line-height:1; padding:0 2px; }
.substrat-remove:hover { color:#e06060; }
.substrat-row { display:flex; align-items:center; gap:6px; margin-bottom:4px; flex-wrap:wrap; }
.substrat-row label { font-size:11px; color:#666; white-space:nowrap; min-width:36px; }
.substrat-row select { font-size:11px; padding:2px 4px; max-width:130px; }
.substrat-range-toggle { font-size:10px; color:#888; cursor:pointer; text-decoration:underline; user-select:none; margin-left:2px; }
.substrat-range-toggle:hover { color:#555; }
.substrat-phases { display:flex; flex-direction:column; gap:2px; margin-top:2px; }
.substrat-phases label { font-size:11px; cursor:pointer; display:flex; align-items:center; gap:3px; }
#substrat-add-btn { font-size:11px; padding:3px 8px; border:1px solid #ccc; border-radius:3px; background:#f5f5f5; cursor:pointer; color:#555; }
#substrat-add-btn:hover { background:#e8e8e8; }
.substrat-no-data { display:none; position:absolute; top:50%; left:50%; transform:translate(-50%,-50%); font-size:14px; color:#999; font-style:italic; z-index:5; pointer-events:none; background:rgba(248,249,250,0.9); padding:8px 16px; border-radius:6px; }
/* ── Compare Mode ─────────────────────────────────────────────────────── */
#compare-body { margin-top:6px; }
.compare-set { border-left:3px solid #999; padding-left:8px; margin-bottom:8px; }
.compare-set-header { cursor:pointer; font-weight:600; font-size:11px; display:flex; align-items:center; gap:4px; user-select:none; padding:2px 0; }
.compare-set-header:hover { filter:brightness(0.8); }
.compare-set-header .cmp-sum { font-weight:400; color:#888; font-size:10px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; min-width:0; flex:1; }
.compare-arrow { transition:transform 0.2s; display:inline-block; font-size:9px; }
.compare-arrow.open { transform:rotate(90deg); }
.compare-set-body { margin-top:4px; }
.compare-set-body .sub-section-title { font-size:9px; }
.compare-set-body .cb-label { font-size:10px; }
.compare-set-body .sel-btn { font-size:9px; padding:0 4px; }
.compare-set-body .substrat-combine { font-size:10px; margin-bottom:4px; }
.compare-set-body .substrat-filter { padding:6px; margin-bottom:4px; }
.compare-set-body .substrat-row select { font-size:10px; }
.compare-add-filter-btn { font-size:10px; padding:2px 6px; border:1px solid #ccc; border-radius:3px; background:#f5f5f5; cursor:pointer; color:#555; margin-top:2px; }
.compare-add-filter-btn:hover { background:#e8e8e8; }
#compare-set-count { font-size:11px; margin-left:4px; padding:1px 3px; }
.compare-loggers-wrap { max-height:180px; overflow-y:auto; border:1px solid #eee; border-radius:3px; padding:2px 4px; margin-bottom:4px; }
.compare-hide-main { display:none !important; }
.sel-btn { font-size: 10px; padding: 1px 6px; border: 1px solid #ccc; border-radius: 3px; background: #f5f5f5; cursor: pointer; color: #555; }
.sel-btn:hover { background: #e8e8e8; }
.lock-btn { font-size: 10px; padding: 1px 6px; border: 1px solid #ccc; border-radius: 3px; background: #f5f5f5; cursor: pointer; color: #555; }
.lock-btn:hover { background: #e8e8e8; }
.lock-btn.locked { color: #fff; background: #888; border-color: #777; }
.lock-indicator { color: #bbb; font-size: 10px; margin-left: 3px; }
.sub-section-title { font-size: 10px; font-weight: 600; color: #999; text-transform: uppercase; letter-spacing: 0.05em; margin: 6px 0 2px; }
/* Building heading inside a section, used only in region (combined) views.
   Sits a step below .sub-section-title so the section still reads as the
   outer grouping. */
.building-sub-title { font-size: 10px; font-weight: 600; color: #777; margin: 5px 0 2px; padding-left: 5px; border-left: 2px solid #ddd; }
.building-sub-title:first-of-type { margin-top: 3px; }
.compare-set-body .building-sub-title { font-size: 9px; }
#room-logger-checkboxes .sub-section-title:first-of-type { margin-top: 0.1px; }
#download-btn { padding: 4px 10px; font-size: 12px; border: none; border-radius: 4px; cursor: pointer; background: #28a745; color: white; font-weight: 500; white-space: nowrap; }
#download-btn:hover { background: #218838; }
#download-btn:disabled { opacity: 0.6; cursor: default; }
#download-menu { padding: 4px 8px; font-size: 12px; border: none; border-radius: 4px; cursor: pointer; background: #28a745; color: white; font-weight: 500; white-space: nowrap; }
#download-menu:hover { background: #218838; }
#download-menu:disabled { opacity: 0.6; cursor: default; }
#dl-spinner { display:none; width:16px; height:16px; border:2px solid rgba(40,167,69,0.3); border-top-color:#28a745; border-radius:50%; animation:dlspin 0.7s linear infinite; flex-shrink:0; }
@keyframes dlspin { to { transform:rotate(360deg); } }
hr.divider { border: none; border-top: 1px solid #eee; margin: 2px 0; }
/* Styled select menus (building selector, chart type). Chrome ignores nearly all
   styling on <option> - it cannot show a region heading that is also selectable,
   nor an italic red entry - so these menus are drawn by hand. The real <select>
   stays in the DOM, hidden, as the source of truth: its change event, its value
   and the data-i18n translation pass all keep working untouched. Without JS the
   native selects render normally, since the class that hides them is added by JS. */
.ds-picker { position: relative; display: inline-block; flex-shrink: 0; }
.ds-picker-native { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
.ds-picker-btn { display: flex; align-items: center; gap: 8px; white-space: nowrap; font-size: 12px; padding: 3px 6px 3px 8px; border: 1px solid #ccc; border-radius: 4px; background: #fff; color: #333; cursor: pointer; }
.ds-picker-btn:hover { background: #f7f7f7; }
.ds-picker-btn[aria-expanded="true"] { border-color: #4a90d9; }
/* The building selector is the primary control on the bar, so it sits heavier */
#dataset-select-picker .ds-picker-btn { font-weight: 600; font-size: 13px; border-color: #aaa; background: #f5f5f5; color: #222; padding: 3px 7px 3px 9px; }
#dataset-select-picker .ds-picker-btn:hover { background: #ededed; }
#dataset-select-picker .ds-picker-btn[aria-expanded="true"] { background: #fff; border-color: #4a90d9; }
.ds-picker-caret { font-size: 9px; color: #888; margin-left: auto; }
.ds-picker-menu { position: absolute; top: calc(100% + 3px); left: 0; min-width: 100%; white-space: nowrap; background: #fff; border: 1px solid #bbb; border-radius: 5px; box-shadow: 0 4px 14px rgba(0,0,0,0.14); padding: 3px; z-index: 400; display: none; }
.ds-picker-menu.open { display: block; }
.ds-opt { display: block; width: 100%; text-align: left; border: 0; background: none; cursor: pointer; border-radius: 3px; color: #333; font-size: 12px; padding: 4px 10px; font-family: inherit; }
.ds-opt:hover, .ds-opt:focus { background: #eef4fb; color: #1f77b4; outline: none; }
/* Region rows: styled as a heading, but selectable in their own right */
.ds-opt-region { font-size: 10px; font-weight: 700; color: #666; text-transform: uppercase; letter-spacing: 0.06em; margin-top: 4px; padding-top: 6px; border-top: 1px solid #eee; }
.ds-picker-menu > .ds-opt-region:first-child { margin-top: 0; padding-top: 4px; border-top: 0; }
.ds-opt-child { padding-left: 22px; }
.ds-opt-selected { background: #e8f0f9; color: #1f77b4; }
.ds-opt-child.ds-opt-selected, .ds-opt-region.ds-opt-selected { font-weight: 600; }
/* Accented entries (Beta Features) - red and italic, in the menu and on the button */
.ds-opt-accent { color: #c0392b; font-style: italic; }
.ds-opt-accent:hover, .ds-opt-accent:focus { background: #fdecea; color: #c0392b; }
.ds-opt-accent.ds-opt-selected { background: #fdecea; color: #c0392b; }
.ds-picker-btn-accent { color: #c0392b; font-style: italic; }
#sidebar-toggle { display: none; background: none; border: 1px solid #ccc; border-radius: 4px; padding: 4px 7px; cursor: pointer; font-size: 16px; line-height: 1; color: #555; flex-shrink: 0; }
#sidebar-toggle:hover { background: #f0f0f0; }
#lang-wrap { position: relative; flex-shrink: 0; }
#lang-btn { background: none; border: 1px solid #ccc; border-radius: 4px; padding: 3px 6px; cursor: pointer; font-size: 16px; line-height: 1; color: #555; display: flex; align-items: center; }
#lang-btn:hover { background: #f0f0f0; border-color: #aaa; }
#lang-menu { display: none; position: absolute; right: 0; top: 100%; margin-top: 4px; background: white; border: 1px solid #ccc; border-radius: 4px; box-shadow: 0 2px 8px rgba(0,0,0,0.12); z-index: 200; min-width: 110px; }
#lang-menu.open { display: block; }
#lang-menu button { display: block; width: 100%; text-align: left; padding: 6px 10px; border: none; background: none; cursor: pointer; font-size: 12px; font-family: inherit; color: #333; }
#lang-menu button:hover { background: #f0f4ff; }
#lang-menu button.active { font-weight: 600; color: #1f77b4; }
#sidebar-backdrop { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.3); z-index: 9; }
@media (max-width: 900px) {
  #sidebar { width: 190px; padding: 8px; }
  #header h1 { font-size: 13px; }
}
@media (max-width: 680px) {
  #sidebar-toggle { display: block; }
  #sidebar { position: absolute; top: 0; left: 0; height: 100%; width: min(300px, 88vw); transform: translateX(-100%); box-shadow: 2px 0 8px rgba(0,0,0,0.15); }
  #sidebar.open { transform: translateX(0); }
  #sidebar-backdrop.open { display: block; }
  #header { padding: 5px 8px; gap: 6px; }
  #header h1 { font-size: 12px; }
  #time-bar { padding: 5px 8px; gap: 4px; }
  #time-bar-top { flex-wrap: wrap; gap: 4px; }
  #time-bar-left { flex: 0 0 100%; }
  #bar-title { display: none; }
  #time-bar-right { flex: 0 0 100%; justify-content: flex-start; gap: 6px; }
  select { font-size: 16px !important; min-height: 32px; }
  input[type=date] { font-size: 16px !important; min-height: 32px; }
  input[type=checkbox] { width: 16px; height: 16px; min-width: 16px; }
  .cb-label { font-size: 13px; padding: 3px 0; gap: 8px; }
}
@media (max-width: 420px) {
  #header h1 { display: none; }
  #download-btn { padding: 5px 8px; }
}
</style>
</head>
<body>

<div id="sidebar-backdrop"></div>
<div id="header">
  <button id="sidebar-toggle" aria-label="Toggle controls">☰</button>
  <a href="https://actionresearchprojects.net"><img id="logo" src="logo/logotrim.png" alt="ARC logo"></a>
  <h1 data-i18n="title">ARC - Temperature &amp; Humidity Graphs</h1>
  <a href="https://actionresearchprojects.net/explainers/arc-temp-humid" target="_blank" class="info-i" id="about-info-icon" title="About this dashboard" style="text-decoration:none;margin-left:auto;">i</a>
  <div id="lang-wrap">
    <button id="lang-btn" onclick="document.getElementById('lang-menu').classList.toggle('open')" title="Language"><svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M2 12h20"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg></button>
    <div id="lang-menu">
      <button onclick="setLanguage('en')">English</button>
      <button onclick="setLanguage('sw')">Kiswahili</button>
    </div>
  </div>
</div>

<div id="main">
  <div id="sidebar">
    <div id="line-controls">
      <div class="section" id="periodic-options" style="display:none">
        <div class="section-title" data-i18n="periodSettings">Period Settings</div>
        <label class="cb-label" style="margin-bottom:6px;">
          Group By
          <select id="period-group-by" style="margin-left:6px;font-size:12px;">
            <option value="hour" data-i18n="hour">Hour</option>
            <option value="synoptic" data-i18n="synopticHours">Synoptic Hours</option>
          </select>
        </label>
        <label class="cb-label" style="margin-bottom:6px;">
          Cycle
          <select id="natural-cycles" style="margin-left:6px;font-size:12px;">
            <option value="day" data-i18n="day">Day</option>
            <option value="year" data-i18n="year">Year</option>
            <option value="mjo">Madden&ndash;Julian Oscillation (MJO)</option>
            <option value="iod">Indian Ocean Dipole (IOD)</option>
            <option value="enso">El Ni&ntilde;o&ndash;Southern Oscillation (ENSO)</option>
          </select>
          <span class="info-i" id="natural-cycles-info" style="display:none;margin-left:4px;">i</span>
        </label>
        <div id="natural-cycles-tip" style="display:none;font-size:11px;color:#666;line-height:1.4;margin-bottom:6px;padding:6px 8px;background:#f5f5f5;border:1px solid #ddd;border-radius:4px;"></div>
        <div id="periodic-warnings" style="margin-top:6px;"></div>
      </div>
      <hr class="divider" id="periodic-divider" style="display:none">
      <div class="section" id="histogram-options" style="display:none">
        <div class="section-title" data-i18n="histogramSettings">Histogram Settings</div>
        <label class="cb-label" style="margin-bottom:6px;">
          Bar Mode
          <select id="histogram-barmode" style="margin-left:6px;font-size:12px;">
            <option value="stack" data-i18n="stacked">Stacked</option>
            <option value="overlay" data-i18n="overlay">Overlay</option>
          </select>
        </label>
      </div>
      <hr class="divider" id="histogram-options-divider" style="display:none">
      <div id="advanced-settings-wrap">
        <div id="advanced-settings-toggle" onclick="toggleAdvancedSettings()">
          <span id="advanced-settings-arrow">&#9654;</span> Advanced Settings
        </div>
        <div id="advanced-settings-body">
          <div class="substrat-combine substrat-only" style="display:none">
            <label><input type="radio" name="substrat-combine" value="all" checked> Match ALL</label>
            <label><input type="radio" name="substrat-combine" value="any"> Match ANY</label>
          </div>
          <div id="substrat-filters" class="substrat-only" style="display:none"></div>
          <button id="substrat-add-btn" class="substrat-only" style="display:none" onclick="addSubstratFilter()" data-i18n="addFilter">+ Add Filter</button>
          <label class="cb-label" id="anomalous-label" style="display:none"><input type="checkbox" id="cb-exclude-anomalous"> Exclude anomalous data</label>
          <div id="wetbulb-adv-wrap" style="display:none">
            <hr class="divider">
            <label class="cb-label"><input type="checkbox" id="cb-wetbulb"> <span data-i18n="wetBulbLabel">Wet Bulb (Tw)</span> <span class="info-i" id="wetbulb-info-icon">i</span></label>
            <div class="info-tip-fixed" id="wetbulb-info-tip"></div>
          </div>
          <hr class="divider" id="compare-divider">
          <label class="cb-label"><input type="checkbox" id="cb-compare"> <b>Compare Mode</b> <span class="info-i" id="compare-info-icon">i</span></label>
          <div class="info-tip-fixed" id="compare-info-tip"></div>
          <div id="compare-body" style="display:none">
            <div style="margin:4px 0 6px">
              <label style="font-size:11px;">Number of sets:
                <select id="compare-set-count">
                  <option value="2">2</option>
                  <option value="3">3</option>
                  <option value="4">4</option>
                </select>
              </label>
            </div>
            <div id="compare-sets"></div>
          </div>
        </div>
        <hr class="divider">
      </div>
      <div class="section">
        <div class="section-title" style="display:flex;align-items:center;justify-content:space-between;">Loggers<button class="sel-btn" id="reset-line-btn">Reset to default</button></div>
        <div id="logger-checkboxes"></div>
        <button class="sel-btn" id="logger-register-btn" data-i18n="downloadLoggerList" style="margin-top:8px;" title="Every ARC logger: room name, logger ID, location code, first and last reading, gaps">Download logger list (CSV)</button>
      </div>
      <hr class="divider">
      <div class="section">
        <div class="section-title" data-i18n="metrics">Metrics</div>
        <label class="cb-label"><input type="checkbox" id="cb-temperature" checked> Temperature</label>
        <label class="cb-label" id="humidity-label"><input type="checkbox" id="cb-humidity" checked> Humidity</label>
        <label class="cb-label" id="delta-label" style="display:none"><input type="checkbox" id="cb-delta"> <span data-i18n="statsVar_delta">Difference from external</span></label>
      </div>
      <hr class="divider">
      <div class="section" id="line-options-section">
        <div class="section-title" data-i18n="options">Options</div>
        <label class="cb-label" id="cb-threshold-label"><input type="checkbox" id="cb-threshold" checked> <span id="cb-threshold-text">32-35°C Threshold</span></label>
        <label class="cb-label"><input type="checkbox" id="cb-seasons" checked> Season Lines</label>
      </div>
      <hr class="divider" id="line-options-divider">
      <div class="section" id="historic-section" style="display:none">
        <label class="cb-label"><input type="checkbox" id="cb-historic-mode"> <b>Long-Term Mode</b> <span class="info-i" id="longterm-info-icon">i</span></label>
        <div class="info-tip-fixed" id="longterm-info-tip"></div>
        <div id="historic-series-checkboxes" style="display:none;margin-top:4px"></div>
        <div style="font-size:10px;color:#888;margin-top:4px;line-height:1.3"><span id="longterm-note-pre" data-i18n="longTermNotePre">Long-term historic and projected future data generated from</span> <a href="https://atlas.climate.copernicus.eu/atlas" target="_blank" style="color:#6a9fd8">Copernicus Climate Change Service</a> <span id="longterm-note-post" data-i18n="longTermNotePost">information 2026.</span></div>
      </div>
      <hr class="divider">
      <div id="periodic-completeness" class="hidden">
        <div id="periodic-comp-box" style="background:#f8f8f8;border:1px solid #ddd;border-radius:6px;padding:8px;">
          <div id="periodic-comp-warning" style="font-size:11px;color:#666;line-height:1.4;margin-bottom:4px;"></div>
          <div id="periodic-comp-dropdown-wrap" class="hidden" style="margin-bottom:4px;"><select id="periodic-comp-dropdown" style="font-size:11px;width:100%;padding:3px 5px;border:1px solid #ccc;border-radius:4px;background:#fafafa;cursor:pointer;color:#555;"></select></div>
          <div id="periodic-comp-grid" class="room-grid"></div>
        </div>
        <div class="gap-tip" id="periodic-comp-tip"></div>
        <hr class="divider">
      </div>
      <div id="histogram-stats" class="hidden">
        <div id="hist-stats-box" style="background:#eef6ee;border:1px solid #b8d4b8;border-radius:6px;padding:8px;">
          <div id="hist-overall" style="font-weight:600;font-size:12px;margin-bottom:6px;">-</div>
          <div id="hist-gap-warning" class="hidden" style="font-size:11px;color:#8a6d20;line-height:1.4;margin-bottom:6px;"></div>
          <div id="hist-gap-dropdown-wrap" class="hidden" style="margin-bottom:6px;"><select id="hist-gap-dropdown" style="font-size:11px;width:100%;padding:3px 5px;border:1px solid #d4a040;border-radius:4px;background:#fffaf0;cursor:pointer;color:#6a5020;"></select></div>
          <div class="room-grid" id="hist-room-grid"></div>
        </div>
        <div class="gap-tip" id="hist-gap-tip"></div>
        <hr class="divider">
      </div>
      <div style="font-size:10px;color:#888;line-height:1.3" id="data-source-notes">
        <span data-i18n="hourlyExtTemp">Hourly external temperature from</span> <a href="https://open-meteo.com/" target="_blank" style="color:#6a9fd8">Open-Meteo</a>. <span data-i18n="forecastNote">Forecast shows the next 16 days.</span>
      </div>
    </div>

    <div id="comfort-controls" class="hidden">
      <div class="section">
        <div class="section-title" data-i18n="options">Options</div>
        <label class="cb-label"><input type="checkbox" id="cb-density" checked> Density Heatmap <span class="info-i" id="density-info-icon">i</span></label>
        <div id="info-fixed-tip"></div>
        <div style="margin-top:6px;margin-bottom:4px;">
          <div style="font-size:11px;color:#666;margin-bottom:3px;"><span data-i18n="comfortBand">Comfort band</span> <span class="info-i" id="en16798-info-icon">i</span></div>
          <div class="info-tip-fixed" id="en16798-info-tip"></div>
          <select id="comfort-model" style="width:100%;font-size:12px;">
            <option value="rh_gt_60" selected>RH&gt;60% (Vellei et al.)</option>
            <option value="rh_40_60">40%&lt;RH≤60% (Vellei et al.)</option>
            <option value="rh_le_40">RH≤40% (Vellei et al.)</option>
            <option value="ashrae_80" data-i18n="comfortModelAshrae80">ASHRAE 55 - 80% acceptability</option>
            <option value="ashrae_90" data-i18n="comfortModelAshrae90">ASHRAE 55 - 90% acceptability</option>
            <option value="none" data-i18n="comfortModelNone">No comfort band</option>
          </select>
          <label class="cb-label" id="comfort-showboth-wrap" style="margin-top:4px;"><input type="checkbox" id="cb-comfort-showboth"> <span data-i18n="showBothBands">Show both 80% and 90% bands</span></label>
        </div>
        <div style="margin-top:6px;margin-bottom:4px;">
          <div style="font-size:11px;color:#666;margin-bottom:3px;"><span data-i18n="airSpeedLabel">Air speed</span> <span class="info-i" id="airspeed-info-icon">i</span></div>
          <div class="info-tip-fixed" id="airspeed-info-tip"></div>
          <select id="comfort-airspeed" style="width:100%;font-size:12px;">
            <option value="0.3" selected>0.3 m/s</option>
            <option value="0.6">0.6 m/s (+1.2 °C)</option>
            <option value="0.9">0.9 m/s (+1.8 °C)</option>
            <option value="1.2">1.2 m/s (+2.2 °C)</option>
          </select>
        </div>
        <div id="comfort-applicability">
          <b data-i18n="comfortApplicabilityLabel">Applicability</b>
          <span data-i18n="comfortApplicability">Method is applicable only for occupant-controlled naturally conditioned spaces that meet all of the following criteria: (a) There is no mechanical cooling system installed. No heating system is in operation; (b) Metabolic rates ranging from 1.0 to 1.5 met; and (c) Occupants are free to adapt their clothing to the indoor and/or outdoor thermal conditions within a range at least as wide as 0.5-1.0 clo.</span>
          <span id="comfort-heating-caveat" data-i18n="comfortHeatingNote" style="display:none"></span>
        </div>
      </div>
      <hr class="divider">
      <div class="section">
        <div class="section-title" style="display:flex;align-items:center;justify-content:space-between;">Room Loggers<button class="sel-btn" id="reset-comfort-btn">Reset to default</button></div>
        <div id="room-logger-checkboxes"></div>
      </div>
      <hr class="divider">
      <div id="comfort-stats">
        <div id="comfort-overall">-</div>
        <div id="gap-warning" class="hidden"></div>
        <div id="gap-dropdown-wrap" class="hidden"><select id="gap-dropdown"></select></div>
        <div class="room-grid" id="comfort-room-grid"></div>
      </div>
      <div class="gap-tip" id="gap-tip"></div>
      <div style="margin-top:8px;margin-bottom:4px;">
        <div style="font-size:11px;color:#666;margin-bottom:3px;">Percentage calculation</div>
        <select id="comfort-pct-mode" style="width:100%;font-size:12px;">
          <option value="below_upper" selected data-i18n="belowUpper">Below upper boundary</option>
          <option value="within" data-i18n="withinComfort">Within comfort zone</option>
          <option value="above_lower" data-i18n="aboveLower">Above lower boundary</option>
        </select>
      </div>
    </div>

    <div style="margin-top:auto;padding-top:8px;border-top:1px solid #eee;">
      <a href="https://actionresearchprojects.net/explainers/data-flow" target="_blank" style="text-decoration:none;display:block;">
        <div id="fetch-time-notes" style="font-size:10px;color:#888;line-height:1.6;cursor:pointer;"></div>
      </a>
      <div id="dataset-reading-count" style="font-size:10px;color:#888;line-height:1.6;margin-top:2px;"></div>
    </div>
  </div>

  <div id="chart-area">
    <div id="time-bar">
      <div id="time-bar-top">
        <div id="time-bar-left">
          <select id="dataset-select" title="Building or region to show">
            <option value="arc_tz" data-i18n="arc_tz" data-opt-group="1">ARC Tanzania</option>
            <option value="house5" data-i18n="house5" data-i18n-indent="1">&nbsp;&nbsp;&nbsp;House 5</option>
            <option value="schoolteacher" data-i18n="schoolteacher" data-i18n-indent="1">&nbsp;&nbsp;&nbsp;Schoolteacher's House</option>
            <option value="muha" data-i18n="muha" data-i18n-indent="1">&nbsp;&nbsp;&nbsp;Muha House</option>
            <option value="arc_uk" data-i18n="arc_uk" data-opt-group="1">ARC UK</option>
            <option value="grove" data-i18n="grove" data-i18n-indent="1">&nbsp;&nbsp;&nbsp;Grove Cottage</option>
            <option value="holywell" data-i18n="holywell" data-i18n-indent="1">&nbsp;&nbsp;&nbsp;Holywell Barn</option>
          </select>
          <select id="chart-type">
            <option value="line" data-i18n="lineGraph">Line Graph</option>
            <option value="comfort" data-i18n="adaptiveComfort">Adaptive Comfort</option>
            <option value="histogram" data-i18n="histogram">Histogram</option>
            <option value="periodic" data-i18n="averageProfiles">Average Profiles</option>
            <option value="beta" style="color:#c0392b" data-opt-accent="1" data-i18n="betaFeatures">Beta Features</option>
          </select>
          <select id="beta-chart-type" style="display:none">
            <option value="beta-diff" data-i18n="betaDiff">Temperature Differential</option>
            <option value="beta-decrement" data-i18n="betaDecrement">Decrement Factor</option>
            <option value="beta-lag" data-i18n="betaLag">Thermal Lag</option>
            <option value="beta-quality" data-i18n="betaQuality">Data Quality</option>
            <option value="beta-stats" data-i18n="betaStats">Summary Statistics</option>
          </select>
          <span class="info-i" id="chart-info-icon">i</span>
          <div id="chart-info-tip"></div>
        </div>
        <span id="bar-title"></span>
        <div id="time-bar-right">
          <div class="control-row">
            <label>Range:</label>
            <select id="time-mode">
              <option value="all" data-i18n="allTime">All time</option>
              <option value="between" data-i18n="betweenDates">Between dates</option>
              <option value="year" data-i18n="year">Year</option>
              <option value="season" data-i18n="season">Season</option>
              <option value="month" data-i18n="month">Month</option>
              <option value="week" data-i18n="week">Week</option>
              <option value="day" data-i18n="day">Day</option>
            </select>
          </div>
          <div id="between-inputs" class="control-row hidden">
            <label>From <input type="date" id="date-start"></label>
            <label>To <input type="date" id="date-end"></label>
          </div>
          <div id="year-input"  class="hidden"><select id="year-select"></select></div>
          <div id="season-input" class="hidden"><select id="season-select"></select></div>
          <div id="month-input" class="hidden"><select id="month-select"></select></div>
          <div id="week-input"  class="hidden"><select id="week-select"></select></div>
          <div id="day-input"   class="hidden"><select id="day-select"></select></div>
          <select id="download-menu" title="Export">
            <option value="" data-i18n="downloadMenu">Download…</option>
            <option value="png" data-i18n="downloadPng">Download PNG</option>
            <option value="csv" data-i18n="downloadCsv">Export CSV</option>
            <option value="xlsx" data-i18n="downloadXlsx">Export XLSX</option>
          </select>
          <button id="download-btn" data-i18n="downloadPng" style="display:none">Download PNG</button>
          <div id="dl-spinner"></div>
        </div>
      </div>
    </div>
    <div id="ext-data-warning" class="hidden" style="background:#fff3cd;border:1px solid #ffc107;border-radius:4px;padding:6px 10px;margin:4px 10px;font-size:12px;color:#856404;flex-shrink:0;">
      &#9888; <span id="ext-data-warning-pre">Open-Meteo external temperature data only covers to</span> <b id="ext-data-end"></b><span id="ext-data-warning-post">. Update <code>open-meteo</code> CSV to see adaptive comfort for recent dates.</span>
    </div>
    <div id="chart"></div>
    <div id="stats-table-container" style="display:none"></div>
    <div class="info-tip-fixed" id="stats-col-tip"></div>
    <span class="info-i" id="rm-xaxis-info-icon" style="display:none;position:fixed;z-index:60;">i</span>
    <div class="info-tip-fixed" id="rm-xaxis-info-tip"></div>
    <div id="hist-hover-tip" style="display:none;position:absolute;z-index:100;pointer-events:none;background:rgba(30,30,30,0.92);color:#fff;font-family:'Ubuntu',sans-serif;font-size:12px;padding:6px 10px;border-radius:4px;white-space:nowrap;box-shadow:0 2px 8px rgba(0,0,0,0.25);"></div>
    <div class="substrat-no-data" id="substrat-no-data" data-i18n="noDataFilter">No data matches the selected filter</div>
    <div id="chart-loading" style="display:none;position:absolute;inset:0;background:rgba(255,255,255,0.82);z-index:50;flex-direction:column;align-items:center;justify-content:center;gap:10px;pointer-events:none;">
      <div style="font-size:12px;color:#555;font-family:'Ubuntu',sans-serif" data-i18n="loading">Loading chart…</div>
      <div style="width:160px;height:5px;background:#e0e0e0;border-radius:3px;overflow:hidden;">
        <div id="chart-loading-bar" style="height:100%;width:0%;background:#4a90d9;border-radius:3px;transition:none;"></div>
      </div>
    </div>
    <div id="legend-tooltip" style="display:none;position:fixed;background:#333;color:white;padding:3px 8px;border-radius:3px;font-size:10px;white-space:nowrap;z-index:200;pointer-events:none;"></div>
    <div id="anomalous-fixed-tip"></div>
  </div>
</div>

<script>
const ALL_DATA = __DATA__;
const HISTORIC_BY_REGION = __HISTORIC__;
// Copernicus series are drawn for one geographic region, so they belong to the
// dataset on screen rather than to the page. A dataset with no climate region
// has no Long-Term Mode at all - showing another region's projections under it
// would be worse than showing none.
function historicData() {
  const d = (typeof ALL_DATA !== 'undefined' && typeof dataset === 'function') ? dataset() : null;
  const r = d && d.meta && d.meta.climateRegion;
  return (r && HISTORIC_BY_REGION[r]) || null;
}
const FETCH_TIMES = __FETCH_TIMES__;
const DATA_FRESHNESS = __DATA_FRESHNESS__;
// Logger register (one row per logger per position), written by build.py.
const LOGGER_REGISTER_CSV = __LOGGER_REGISTER_CSV__;
const LOGO_B64 = '__LOGO_B64__';
const LOGO_ASPECT = __LOGO_ASPECT__;
const CLIMATE_COLORS = {
  'ERA5': '#333333',
  'SSP1-1.9': '#1a9850',
  'SSP1-2.6': '#91cf60',
  'SSP2-4.5': '#fee08b',
  'SSP3-7.0': '#fc8d59',
  'SSP5-8.5': '#d73027',
};

// ── Compare mode color utilities ──────────────────────────────────────────────
const COMPARE_HUES = {
  2: [0, 220],
  3: [0, 50, 220],
  4: [0, 50, 140, 220],
};
const COMPARE_SET_NAMES = ['Set A', 'Set B', 'Set C', 'Set D'];
function compareShades(setIndex, setCount, loggerCount) {
  const hue = COMPARE_HUES[setCount][setIndex];
  const shades = [];
  for (let i = 0; i < loggerCount; i++) {
    const t = loggerCount === 1 ? 0.4 : i / (loggerCount - 1);
    const lightness = 30 + t * 30;
    const saturation = 85 - t * 15;
    shades.push('hsl(' + hue + ', ' + saturation + '%, ' + lightness + '%)');
  }
  return shades;
}
function compareBaseColor(setIndex, setCount) {
  const hue = COMPARE_HUES[setCount][setIndex];
  return 'hsl(' + hue + ', 75%, 45%)';
}

// ── State ─────────────────────────────────────────────────────────────────────
const state = {
  datasetKey: 'house5',
  chartType: 'line',
  timeMode: 'all',
  selectedLoggers: new Set(),
  selectedMetrics: new Set(['temperature', 'humidity']),
  selectedRoomLoggers: new Set(),
  showThreshold: true,
  showSeasonLines: true,
  showDensity: true,
  historicMode: false,
  selectedHistoricSeries: new Set(),
  comfortModel: 'rh_gt_60',   // replaced per dataset from meta.comfortModel
  comfortPctMode: 'below_upper',
  comfortAirSpeed: '0.3',   // ASHRAE 55-2020 Table 5-13 baseline; no adjustment
  comfortShowBoth: false,   // draw nested 80%/90% pair (ASHRAE models only)
  periodCycle: 'day',
  periodGroupBy: 'hour',
  showSectionAvg: {external: true, room: true, structural: true},
  lockedAvg: {external: null, room: null, structural: null}, // null=unlocked, Set=locked logger IDs
  betweenStart: null,
  betweenEnd: null,
  selectedYear: null,
  selectedMonth: null,
  selectedWeek: null,
  selectedDay: null,
  substratFilters: [],
  substratCombine: 'all',
  histogramBarmode: 'stack',
  statsSortKey: null,
  statsSortDir: 'desc',
  excludeAnomalous: false,
  wetBulbEnabled: false,
  wetBulbLoggers: new Set(),
  compareEnabled: false,
  compareSetCount: 2,
  compareSets: [],
};

// ── Language / i18n ────────────────────────────────────────────────────────────
let currentLang = localStorage.getItem('arcLang') || 'en';
// Comfort-method explanation texts come from comfort_method.json (shared with
// ARC Pattern Lab); everything else in I18N is dashboard-only.
const COMFORT_TEXTS = __COMFORT_TEXTS__;
const I18N = {
  en: {
    ...COMFORT_TEXTS.en,
    title: 'ARC - Temperature & Humidity Graphs',
    periodSettings: 'Period Settings',
    histogramSettings: 'Histogram Settings',
    advancedSettings: 'Advanced Settings',
    loggers: 'Loggers',
    metrics: 'Metrics',
    options: 'Options',
    roomLoggers: 'Room Loggers',
    groupBy: 'Group By',
    cycle: 'Cycle',
    barMode: 'Bar Mode',
    range: 'Range:',
    comfortBand: 'Comfort band',
    pctCalc: 'Percentage calculation',
    numSets: 'Number of sets:',
    from: 'From ',
    to: 'To ',
    temperature: 'Temperature',
    humidity: 'Humidity',
    threshold: '32-35\u00b0C Threshold',
    seasonLines: 'Season Lines',
    longTermMode: 'Long-Term Mode',
    densityHeatmap: 'Density Heatmap',
    compareMode: 'Compare Mode',
    excludeAnomalous: 'Exclude anomalous data',
    downloadPng: 'Download PNG',
    downloadMenu: 'Download\u2026',
    downloadCsv: 'Export CSV',
    downloadXlsx: 'Export XLSX',
    resetDefault: 'Reset to default',
    downloadLoggerList: 'Download logger list (CSV)',
    addFilter: '+ Add Filter',
    matchAll: 'Match ALL',
    matchAny: 'Match ANY',
    loading: 'Loading chart\u2026',
    noDataFilter: 'No data matches the selected filter',
    btnAll: 'All',
    btnNone: 'None',
    lockAvg: 'Lock Avg',
    unlockAvg: 'Unlock Avg',
    hour: 'Hour',
    synopticHours: 'Synoptic Hours',
    day: 'Day',
    week: 'Week',
    month: 'Month',
    year: 'Year',
    season: 'Season',
    allTime: 'All time',
    betweenDates: 'Between dates',
    lineGraph: 'Line Graph',
    histogram: 'Histogram',
    adaptiveComfort: 'Adaptive Comfort',
    averageProfiles: 'Average Profiles',
    betaFeatures: 'Beta Features',
    betaDiff: 'Temperature Differential',
    betaDecrement: 'Decrement Factor',
    betaLag: 'Thermal Lag',
    betaQuality: 'Data Quality',

    betaDiffTitle: 'Indoor-Outdoor Temperature Differential',
    betaDecrementTitle: 'Decrement Factor by Room',
    betaLagTitle: 'Diurnal Thermal Lag by Room',
    betaQualityTitle: 'Data Quality & Anomaly Detection',

    betaDiffAxis: 'Temperature Differential (\u00b0C)',
    betaDecrementAxis: 'Decrement Factor (indoor swing / outdoor swing)',
    betaLagAxis: 'Thermal Lag (hours)',
    infoBetaDiff: 'Shows the difference between indoor and outdoor temperature at each time step. Positive = hotter inside than outside (building trapping heat). Negative = cooler inside (building providing relief). Per-room lines let you compare which spaces perform best.',
    infoBetaDecrement: 'How much the building dampens the outdoor temperature swing each day. Calculated as indoor swing divided by outdoor swing. Example: outdoor high 35\u00b0C, low 23\u00b0C (swing = 12\u00b0C); indoor high 30\u00b0C, low 26\u00b0C (swing = 4\u00b0C). Factor = 4/12 = 0.33. Lower values mean the building smooths out temperature extremes better. A value of 1.0 means no damping at all.',
    infoBetaLag: 'Thermal lag measures how many hours the indoor temperature peak trails the outdoor peak. A 4-hour lag means the building\'s thermal mass absorbs heat slowly and releases it later, ideally when it\'s cooler outside.',
    infoBetaQuality: 'Data health overview showing per-sensor coverage and gap detection (periods >6h with no readings). Green = good data, orange = gap. Admin-flagged anomalous ranges shown in purple where applicable.',
    infoBetaStats: 'Descriptive statistics for every selected logger over the chosen period, with group summaries for External, Room and Structural and an overall row. Coverage shows how much of the period each logger actually reported - treat figures with low coverage cautiously. Group rows average the per-logger statistics so that a fast-sampling logger does not outweigh a slower one. Choose "Difference from external" to see how far each space sits above or below outdoor ambient, split by day and night.',

    betaStats: 'Summary Statistics',
    betaStatsTitle: 'Summary Statistics',
    statsSortHint: 'Click to sort by this column',
    // Column tooltips: formal name, then what it actually tells you.
    statsTip_label:     ['Sensor', 'Which logger this row describes and where it sits. The name in brackets is the system it belongs to, not a second sensor.'],
    statsTip_n:         ['Sample count (n)', 'How many readings this row is based on. Every logger is averaged into one value per hour first, so a sensor that records every 5 minutes does not count twelve times more than an hourly one.'],
    statsTip_coverage:  ['Coverage', 'How much of the chosen period this logger actually recorded. 100% means no gaps. A low figure means everything else in the row describes only part of the period, so read it with care.'],
    statsTip_mean:      ['Arithmetic mean', 'The plain average: every reading added up and divided by how many there are. A few very hot or very cold hours drag it noticeably.'],
    statsTip_median:    ['Median (50th percentile)', 'The middle reading, with half above and half below. It ignores extremes, so when it sits well away from the mean the readings are lopsided rather than evenly spread.'],
    statsTip_min:       ['Minimum', 'The single lowest reading recorded in the period.'],
    statsTip_max:       ['Maximum', 'The single highest reading recorded in the period.'],
    statsTip_sd:        ['Standard deviation', 'How spread out the readings are around the mean. A small figure means steady conditions; a large one means it swings about a lot.'],
    statsTip_p5:        ['5th percentile', 'Only 1 reading in 20 falls below this. A fair figure for "how low it typically gets", without being set by a single freak reading the way the minimum is.'],
    statsTip_p95:       ['95th percentile', 'Only 1 reading in 20 sits above this. A fair figure for "how high it typically gets", without being set by a single freak reading the way the maximum is.'],
    statsTip_swing:     ['Mean diurnal range', 'On an average day, the gap between that day\'s highest and lowest reading. It shows how much conditions move over 24 hours: a small swing means the building holds steady.'],
    statsTip_meanDay:   ['Mean daytime difference', 'Average difference from outdoors between 06:00 and 18:00. Positive means warmer inside than out; negative means the space is giving relief from the daytime heat.'],
    statsTip_meanNight: ['Mean night-time difference', 'Average difference from outdoors between 18:00 and 06:00. Positive means the building is still releasing the day\'s heat after dark.'],
    statsTip_exceed0:   ['Exceedance, 32°C', 'The share of readings at or above 32°C - the lower edge of the shaded heat band used elsewhere on the dashboard.'],
    statsTip_exceed1:   ['Exceedance, 35°C', 'The share of readings at or above 35°C - the upper edge of the shaded heat band, and the point at which conditions are hard to tolerate.'],
    statsNoMetric: 'Select at least one metric to see statistics.',
    statsFootnote: 'Group and overall rows average the per-logger figures, so each logger counts once regardless of how often it samples; min and max are true extremes across the group. Coverage is the share of the selected period the logger actually reported - figures below 50% are highlighted. Sorting reorders loggers within their group.',
    statsVar_temperature: 'Temperature',
    statsVar_humidity: 'Humidity',
    statsVar_delta: 'Difference from external',
    statsLogger: 'Logger',
    statsCoverage: 'Coverage',
    statsMean: 'Mean',
    statsMedian: 'Median',
    statsMin: 'Min',
    statsMax: 'Max',
    statsSD: 'SD',
    statsSwing: 'Swing',
    statsMeanDay: 'Mean day',
    statsMeanNight: 'Mean night',
    statsGroupMean: 'group mean',
    statsAllSelected: 'All selected',
    statsNoExternal: 'No external temperature data available',

    stacked: 'Stacked',
    overlay: 'Overlay',
    belowUpper: 'Below upper boundary',
    withinComfort: 'Within comfort zone',
    aboveLower: 'Above lower boundary',
    // Dataset labels
    house5: 'House 5',
    schoolteacher: "Schoolteacher's House",
    muha: 'Muha House',
    cmpNoDataDates: 'no data for these dates',
    cmpNoData: 'no data',
    cmpMore: 'more',
    grove: 'Grove Cottage',
    holywell: 'Holywell Barn',
    arc_tz: 'ARC Tanzania',
    arc_uk: 'ARC UK',
    regionTz: 'ARC Tanzania',
    regionUk: 'ARC UK',
    // Section sub-headers
    sectionExternal: 'External',
    sectionRoom: 'Room',
    sectionStructural: 'Structural',
    // Chart titles
    tempAndHumid: 'Temperature &amp; Humidity',
    tempOnly: 'Temperature',
    humidOnly: 'Humidity',
    tempAndHumidDist: 'Temperature &amp; Humidity Distribution',
    tempDist: 'Temperature Distribution',
    humidDist: 'Humidity Distribution',
    avgProfiles: 'Average Profiles',
    adaptiveComfortTitle: 'Adaptive Comfort',
    // Axis labels
    dateTime: 'Date / Time',
    hourOfDay: 'Hour of Day',
    timeOfDay: 'Time of Day',
    monthOfYear: 'Month of Year',
    weekOfYear: 'Week of Year',
    dayOfYear: 'Day of Year',
    tanzanianSeason: 'Tanzanian Season',
    seasonGeneric: 'Season',
    tempAxis: 'Temperature (\u00b0C)',
    humidAxis: 'Humidity (%RH)',
    tempHumidAxis: 'Temperature (\u00b0C) / Humidity (%RH)',
    airTempAxis: 'Air temperature (\u00b0C)  [\u2248 operative temp.]',
    runningMeanAxis: 'Running mean external temperature (°C)',
    proportionAxis: 'Proportion of readings per sensor',
    sumAxis: 'Sum of reading distribution across sensors',
    // Dynamic text
    dataRangesFrom: 'Data ranges from',
    dataRangesTo: 'to',
    overall: 'Overall',
    ofTempReadingsBelow: 'of temperature readings below 32\u00b0C',
    dataCompleteness: 'Data completeness',
    seriesHaveGaps: 'series have gaps of 24h+. Hover orange boxes for details.',
    noDataRange: 'No data available in the selected range',
    noDataSelected: 'No data in selected range',
    forecast: 'Forecast',
    forecastNote: 'Forecast shows the next 16 days.',
    hourlyExtTemp: 'Hourly external temperature from',
    // Avg labels
    externalAvg: 'External Avg',
    roomAvg: 'Room Avg',
    structuralAvg: 'Structural Avg',
    // Periodic labels
    phase: 'Phase',
    // Hover text
    source: 'Source',
    runningMean: 'Running mean',
    roomTemp: 'Room temp',
    extSource: 'Ext. source',
    sensor: 'Sensor',
    // Info tooltip texts
    infoLine: 'See how temperature and humidity change over time for each logger. Vertical lines show season boundaries and the red band marks the 32-35\u00b0C heat stress range.',
    infoHistogramStack: 'Shows how often each temperature or humidity level occurs. Useful for spotting where conditions cluster and how rooms compare overall. Normalised so loggers with different sampling rates are comparable. Bars are stacked. Hover to see individual logger values.',
    infoHistogramOverlay: 'Shows how often each temperature or humidity level occurs. Useful for spotting where conditions cluster and how rooms compare overall. Normalised so loggers with different sampling rates are comparable. Bars are overlaid. Hover to see how many loggers share each bin.',
    infoPeriodic: 'Reveals typical patterns by averaging readings across a cycle. Use "Day" to see how rooms heat up and cool down over 24 hours, or "Year" for seasonal trends. Climate oscillations (MJO, IOD, ENSO) show how large-scale weather patterns affect local conditions.',
    infoDensity: 'Darker areas = more readings concentrated there. Scale shows % of all plotted points in each region.',
    infoCompare: 'Compare different time periods on the same chart to see how conditions have changed, e.g. this month vs last month, or dry season vs wet season. Each set can have its own loggers and date range.',
    infoLongTerm: 'Places current sensor readings in a longer climate context. Shows historic temperature data back to 1940 and future projections under different climate scenarios, so you can see how today\'s conditions relate to past and expected trends.',
    wetBulb: 'Wet Bulb',
    wetBulbSuffix: '(Wet bulb)',
    wetBulbHover: 'Wet bulb (Tw)',
    infoWetBulb: 'Wet bulb temperature (Tw) is the lowest temperature achievable by evaporative cooling, a key heat stress indicator. When Tw exceeds 32°C, cooling by sweating becomes difficult; above 35°C it is dangerous for prolonged exposure. Calculated using the Stull (2011) approximation, accurate to ±0.3°C in tropical conditions. Valid range: -20 to 50°C and 5-99% RH. Readings below 5% RH are shown as gaps; readings above 99% RH (sensor saturation) are clamped to 99% before calculating. Shown as a dashed line in the same colour as the parent sensor.',
    // Wet bulb checkbox label
    wetBulbLabel: 'Wet Bulb (Tw)',
    // Comfort model dropdown
    comfortModelAshrae80: 'ASHRAE 55 - 80% acceptability',
    comfortModelAshrae90: 'ASHRAE 55 - 90% acceptability',
    comfortModelNone: 'No comfort band',
    thresholdWord: 'Threshold',
    showBothBands: 'Show both 80% and 90% bands',
    airSpeedLabel: 'Air speed',
    airSpeedGateLabel: 'Air speed allowance applies above 25°C',
    // Applicability limits of the adaptive comfort method (ASHRAE 55 / EN 16798-1).
    // Shown wherever adaptive comfort is presented or explained, because the
    // method is only valid for buildings meeting all three conditions.
    comfortApplicabilityLabel: 'Applicability',
    // External data warning
    extDataWarningPre: 'Open-Meteo external temperature data only covers to',
    extDataWarningPost: '. Update <code>open-meteo</code> CSV to see adaptive comfort for recent dates.',
    // Long-term historic note
    longTermNotePre: 'Long-term historic and projected future data generated from',
    historicProjectedTitle: 'Historic and Projected Temperatures',
    longTermNotePost: 'information 2026.',
    // Substrat filter labels
    filterBy: 'Filter by',
    optNone: 'None',
    dayOfMonth: 'Day of Month',
    rangeToggle: 'range',
    singleToggle: 'single',
    // Synoptic period labels
    lateNight: 'Late Night',
    morning: 'Morning',
    afternoon: 'Afternoon',
    evening: 'Evening',
    // Compare/filter description fragments
    noLoggers: 'No loggers',
    noFilter: 'No filter',
    // Beta data quality legend
    goodData: 'Good data',
    gapLegend: 'Gap (>6h)',
    adminFlagged: 'Admin flagged',
    noDifference: 'no difference',
    // Average profiles group-by labels
    phase18: 'Phase (1-8)',
    phasePNN: 'Phase (+/−/Neutral)',
    phaseENSO: 'Phase (Niño/Niña/Neutral)',
  },
  sw: {
    ...COMFORT_TEXTS.sw,
    title: 'ARC - Grafu za Joto na Unyevunyevu',
    periodSettings: 'Mipangilio ya Kipindi',
    histogramSettings: 'Mipangilio ya Histogramu',
    advancedSettings: 'Mipangilio ya Juu',
    loggers: 'Vihisi',
    metrics: 'Vipimo',
    options: 'Chaguo',
    roomLoggers: 'Vihisi vya Chumba',
    groupBy: 'Panga kwa',
    cycle: 'Mzunguko',
    barMode: 'Mtindo wa Mhimili',
    range: 'Muda:',
    comfortBand: 'Bendi ya Starehe',
    pctCalc: 'Hesabu ya asilimia',
    numSets: 'Idadi ya seti:',
    from: 'Kutoka ',
    to: 'Hadi ',
    temperature: 'Joto',
    humidity: 'Unyevunyevu',
    threshold: 'Kiwango cha 32-35\u00b0C',
    seasonLines: 'Mistari ya Msimu',
    longTermMode: 'Hali ya Muda Mrefu',
    densityHeatmap: 'Ramani ya Msongamano',
    compareMode: 'Hali ya Kulinganisha',
    excludeAnomalous: 'Ondoa data isiyo ya kawaida',
    downloadPng: 'Pakua PNG',
    downloadMenu: 'Pakua\u2026',
    downloadCsv: 'Hamisha CSV',
    downloadXlsx: 'Hamisha XLSX',
    resetDefault: 'Rejesha chaguo-msingi',
    downloadLoggerList: 'Pakua orodha ya vipima (CSV)',
    addFilter: '+ Ongeza Chujio',
    matchAll: 'Lingana ZOTE',
    matchAny: 'Lingana YOYOTE',
    loading: 'Inapakia grafu\u2026',
    noDataFilter: 'Hakuna data inayolingana na chujio',
    btnAll: 'Zote',
    btnNone: 'Hakuna',
    lockAvg: 'Funga Wastani',
    unlockAvg: 'Fungua Wastani',
    hour: 'Saa',
    synopticHours: 'Saa za Sinoptiki',
    day: 'Siku',
    week: 'Wiki',
    month: 'Mwezi',
    year: 'Mwaka',
    season: 'Msimu',
    allTime: 'Wakati wote',
    betweenDates: 'Kati ya tarehe',
    lineGraph: 'Grafu ya Mstari',
    histogram: 'Histogramu',
    adaptiveComfort: 'Faraja ya Kubadilika',
    averageProfiles: 'Wastani wa Profaili',
    betaFeatures: 'Vipengele vya Beta',
    betaDiff: 'Tofauti ya Joto',
    betaDecrement: 'Kipengele cha Kupunguza',
    betaLag: 'Ucheleweshaji wa Joto',
    betaQuality: 'Ubora wa Data',
    betaDiffTitle: 'Tofauti ya Joto Ndani-Nje',
    betaDecrementTitle: 'Kipengele cha Kupunguza kwa Chumba',
    betaLagTitle: 'Ucheleweshaji wa Joto kwa Chumba',
    betaQualityTitle: 'Ubora wa Data na Ugunduzi wa Kasoro',
    betaDiffAxis: 'Tofauti ya Joto (\u00b0C)',
    betaDecrementAxis: 'Kipengele cha Kupunguza',
    betaLagAxis: 'Ucheleweshaji (masaa)',
    infoBetaDiff: 'Inaonyesha tofauti kati ya joto la ndani na nje. Chanya = ndani ni moto zaidi kuliko nje. Hasi = ndani ni baridi zaidi.',
    infoBetaDecrement: 'Uwiano wa mabadiliko ya joto la ndani na nje kwa siku. Nambari ndogo ni bora: inamaanisha jengo linapunguza joto la nje vizuri.',
    infoBetaLag: 'Masaa mangapi kilele cha joto la ndani kinachelewa nyuma ya kilele cha nje. Ucheleweshaji mrefu = thermal mass nzuri.',
    infoBetaQuality: 'Muhtasari wa afya ya data: muda wa sensor na mapungufu. Kijani = data nzuri, machungwa = pengo. Maeneo yaliyotambuliwa na msimamizi yanaonyeshwa kwa zambarau.',
    infoBetaStats: 'Takwimu za kila kihisi kwa kipindi kilichochaguliwa, pamoja na muhtasari wa Nje, Chumba na Muundo na safu ya jumla. "Ufikiaji" unaonyesha kiasi cha kipindi ambacho kihisi kilirekodi - takwimu zenye ufikiaji mdogo zichukuliwe kwa tahadhari. Safu za kikundi zinatumia wastani wa takwimu za kila kihisi ili kihisi kinachorekodi mara nyingi kisizidi kile cha polepole. Chagua "Tofauti na nje" kuona jinsi kila chumba kilivyo juu au chini ya joto la nje, kwa mchana na usiku.',

    betaStats: 'Takwimu za Muhtasari',
    betaStatsTitle: 'Takwimu za Muhtasari',
    statsSortHint: 'Bofya kupanga kwa safu hii',
    statsTip_label:     ['Kihisi', 'Kihisi kinachoelezwa na safu hii na kilipo. Jina lililo kwenye mabano ni mfumo kinachotumia, si kihisi cha pili.'],
    statsTip_n:         ['Idadi ya vipimo (n)', 'Idadi ya usomaji uliotumika. Kila kihisi kinakokotolewa kuwa thamani moja kwa saa kwanza, hivyo kihisi kinachorekodi kila dakika 5 hakihesabiwi mara kumi na mbili zaidi ya cha saa.'],
    statsTip_coverage:  ['Ufikiaji', 'Kiasi cha kipindi kilichochaguliwa ambacho kihisi kilirekodi kweli. 100% inamaanisha hakuna mapengo. Nambari ndogo inamaanisha takwimu nyingine zinaelezea sehemu tu ya kipindi.'],
    statsTip_mean:      ['Wastani wa hesabu', 'Wastani wa kawaida: usomaji wote ukijumlishwa na kugawanywa kwa idadi yake. Saa chache za joto kali au baridi kali zinauvuta.'],
    statsTip_median:    ['Wastani wa kati (asilimia 50)', 'Usomaji wa katikati, nusu juu na nusu chini. Hauathiriwi na viwango vikali, hivyo ukitofautiana sana na wastani wa hesabu, data haijasambaa sawasawa.'],
    statsTip_min:       ['Kiwango cha chini', 'Usomaji mmoja wa chini kabisa katika kipindi.'],
    statsTip_max:       ['Kiwango cha juu', 'Usomaji mmoja wa juu kabisa katika kipindi.'],
    statsTip_sd:        ['Mchepuko wa kawaida', 'Jinsi usomaji ulivyotawanyika kuzunguka wastani. Nambari ndogo = hali tulivu; kubwa = mabadiliko makubwa.'],
    statsTip_p5:        ['Asilimia ya 5', 'Usomaji mmoja tu kati ya 20 uko chini ya hapa. Kipimo bora cha "hushuka kiasi gani kwa kawaida", bila kutegemea usomaji mmoja wa ajabu.'],
    statsTip_p95:       ['Asilimia ya 95', 'Usomaji mmoja tu kati ya 20 uko juu ya hapa. Kipimo bora cha "hupanda kiasi gani kwa kawaida", bila kutegemea usomaji mmoja wa ajabu.'],
    statsTip_swing:     ['Mabadiliko ya kila siku', 'Kwa siku ya kawaida, tofauti kati ya usomaji wa juu na wa chini wa siku hiyo. Inaonyesha hali inabadilika kiasi gani kwa saa 24.'],
    statsTip_meanDay:   ['Tofauti ya wastani mchana', 'Tofauti ya wastani na nje kati ya saa 06:00 na 18:00. Chanya = ndani ni moto zaidi kuliko nje; hasi = chumba kinapunguza joto la mchana.'],
    statsTip_meanNight: ['Tofauti ya wastani usiku', 'Tofauti ya wastani na nje kati ya saa 18:00 na 06:00. Chanya = jengo bado linatoa joto la mchana baada ya giza.'],
    statsTip_exceed0:   ['Kuzidi 32°C', 'Sehemu ya usomaji iliyo 32°C au zaidi - mpaka wa chini wa eneo la joto linaloonyeshwa kwenye chati nyingine.'],
    statsTip_exceed1:   ['Kuzidi 35°C', 'Sehemu ya usomaji iliyo 35°C au zaidi - mpaka wa juu wa eneo la joto, na kiwango ambacho hali ni ngumu kuvumilika.'],
    statsNoMetric: 'Chagua angalau kipimo kimoja kuona takwimu.',
    statsFootnote: 'Safu za kikundi na jumla zinatumia wastani wa takwimu za kila kihisi, hivyo kila kihisi kinahesabiwa mara moja bila kujali kasi yake ya kurekodi; chini na juu ni viwango halisi vya kikundi. "Ufikiaji" ni sehemu ya kipindi ambayo kihisi kilirekodi - chini ya 50% imeangaziwa. Kupanga kunapanga vihisi ndani ya kikundi chake.',
    statsVar_temperature: 'Joto',
    statsVar_humidity: 'Unyevu',
    statsVar_delta: 'Tofauti na nje',
    statsLogger: 'Kihisi',
    statsCoverage: 'Ufikiaji',
    statsMean: 'Wastani',
    statsMedian: 'Wastani wa kati',
    statsMin: 'Chini',
    statsMax: 'Juu',
    statsSD: 'SD',
    statsSwing: 'Mabadiliko',
    statsMeanDay: 'Wastani mchana',
    statsMeanNight: 'Wastani usiku',
    statsGroupMean: 'wastani wa kikundi',
    statsAllSelected: 'Vyote vilivyochaguliwa',
    statsNoExternal: 'Hakuna data ya joto la nje',

    stacked: 'Imerundikwa',
    overlay: 'Imefunikwa',
    belowUpper: 'Chini ya mpaka wa juu',
    withinComfort: 'Ndani ya eneo la starehe',
    aboveLower: 'Juu ya mpaka wa chini',
    house5: 'Nyumba 5',
    schoolteacher: 'Nyumba ya Mwalimu',
    muha: 'Nyumba ya Muha',
    cmpNoDataDates: 'hakuna data kwa tarehe hizi',
    cmpNoData: 'hakuna data',
    cmpMore: 'zaidi',
    grove: 'Grove Cottage',
    holywell: 'Holywell Barn',
    arc_tz: 'ARC Tanzania',
    arc_uk: 'ARC UK',
    regionTz: 'ARC Tanzania',
    regionUk: 'ARC UK',
    sectionExternal: 'Nje',
    sectionRoom: 'Chumba',
    sectionStructural: 'Muundo',
    tempAndHumid: 'Joto na Unyevunyevu',
    tempOnly: 'Joto',
    humidOnly: 'Unyevunyevu',
    tempAndHumidDist: 'Usambazaji wa Joto na Unyevunyevu',
    tempDist: 'Usambazaji wa Joto',
    humidDist: 'Usambazaji wa Unyevunyevu',
    avgProfiles: 'Wastani wa Profaili',
    adaptiveComfortTitle: 'Faraja ya Kubadilika',
    dateTime: 'Tarehe / Saa',
    hourOfDay: 'Saa ya Siku',
    timeOfDay: 'Wakati wa Siku',
    monthOfYear: 'Mwezi wa Mwaka',
    weekOfYear: 'Wiki ya Mwaka',
    dayOfYear: 'Siku ya Mwaka',
    tanzanianSeason: 'Msimu wa Tanzania',
    seasonGeneric: 'Msimu',
    tempAxis: 'Joto (\u00b0C)',
    humidAxis: 'Unyevunyevu (%RH)',
    tempHumidAxis: 'Joto (\u00b0C) / Unyevunyevu (%RH)',
    airTempAxis: 'Joto la hewa (\u00b0C)  [\u2248 joto la uendeshaji]',
    runningMeanAxis: 'Wastani wa joto la nje (°C)',
    proportionAxis: 'Uwiano wa masomo kwa kila kihisi',
    sumAxis: 'Jumla ya usambazaji wa masomo kwa vihisi',
    dataRangesFrom: 'Data kuanzia',
    dataRangesTo: 'hadi',
    overall: 'Jumla',
    ofTempReadingsBelow: 'ya masomo ya joto chini ya 32\u00b0C',
    dataCompleteness: 'Ukamilifu wa data',
    seriesHaveGaps: 'safu zina mapungufu ya saa 24+. Elekeza masanduku ya machungwa kwa maelezo.',
    noDataRange: 'Hakuna data katika kipindi kilichochaguliwa',
    noDataSelected: 'Hakuna data katika kipindi kilichochaguliwa',
    forecast: 'Utabiri',
    forecastNote: 'Utabiri unaonyesha siku 16 zijazo.',
    hourlyExtTemp: 'Joto la nje la kila saa kutoka',
    externalAvg: 'Wastani wa Nje',
    roomAvg: 'Wastani wa Chumba',
    structuralAvg: 'Wastani wa Muundo',
    phase: 'Awamu',
    source: 'Chanzo',
    runningMean: 'Wastani unaoendelea',
    roomTemp: 'Joto la chumba',
    extSource: 'Chanzo cha nje',
    sensor: 'Kihisi',
    // Info tooltip texts
    infoLine: 'Angalia jinsi joto na unyevunyevu unavyobadilika kwa kila sensor. Mistari ya wima inaonyesha mipaka ya misimu na bendi nyekundu inaonyesha kiwango cha joto hatari cha 32-35\u00b0C.',
    infoHistogramStack: 'Inaonyesha ni mara ngapi kiwango fulani cha joto au unyevunyevu kinatokea. Inasaidia kuona hali za kawaida na kulinganisha vyumba. Baa zimepangwa. Elekeza ili kuona thamani za kila sensor.',
    infoHistogramOverlay: 'Inaonyesha ni mara ngapi kiwango fulani cha joto au unyevunyevu kinatokea. Inasaidia kuona hali za kawaida na kulinganisha vyumba. Baa zimeingizwa juu ya nyingine. Elekeza ili kuona ni sensors ngapi zinashiriki kila bin.',
    infoPeriodic: 'Inaonyesha mifumo ya kawaida kwa kupata wastani wa masomo. Tumia "Siku" kuona jinsi vyumba vinavyopata joto na baridi kwa saa 24, au "Mwaka" kwa mwenendo wa misimu.',
    infoDensity: 'Maeneo meusi = masomo mengi yamejilimbikizia hapo. Kipimo kinaonyesha % ya alama zote zilizochorwa katika kila eneo.',
    infoCompare: 'Linganisha vipindi tofauti vya wakati kwenye chati moja ili kuona jinsi hali zilivyobadilika, k.m. mwezi huu dhidi ya mwezi uliopita, au kiangazi dhidi ya masika. Kila seti inaweza kuwa na sensors na tarehe zake.',
    infoLongTerm: 'Inaweka masomo ya sasa ya sensor katika muktadha wa hali ya hewa ya muda mrefu. Inaonyesha data ya joto ya kihistoria tangu 1940 na makadirio ya siku zijazo chini ya hali tofauti za hali ya hewa.',
    wetBulb: 'Joto la Mvua (Tw)',
    wetBulbSuffix: '(Joto la mvua)',
    wetBulbHover: 'Joto la mvua (Tw)',
    infoWetBulb: 'Joto la mvua (Tw) ni joto la chini kabisa linaloweza kufikiwa kwa kupoa kwa uvukizi, kiashiria muhimu cha msongo wa joto. Imehesabiwa kwa kutumia mkaribisho wa Stull (2011). Masafa halali: -20 hadi 50°C na 5-99% RH. Maadili chini ya 5% RH yanaonyeshwa kama mapengo; maadili zaidi ya 99% RH (kipimo kikifikia kikomo chake) yanafupishwa hadi 99% kabla ya kuhesabu. Inaonyeshwa kama mstari wa nukta katika rangi ile ile ya sensor.',
    wetBulbLabel: 'Joto la Mvua (Tw)',
    comfortModelAshrae80: 'ASHRAE 55 - ukubalifu 80%',
    comfortModelAshrae90: 'ASHRAE 55 - ukubalifu 90%',
    comfortModelNone: 'Bila bendi ya starehe',
    thresholdWord: 'Kiwango',
    showBothBands: 'Onyesha bendi zote mbili za 80% na 90%',
    airSpeedLabel: 'Kasi ya hewa',
    airSpeedGateLabel: 'Ruhusa ya kasi ya hewa inatumika zaidi ya 25°C',
    comfortApplicabilityLabel: 'Matumizi',
    extDataWarningPre: 'Data ya joto la nje ya Open-Meteo inafika hadi',
    extDataWarningPost: '. Sasisha CSV ya <code>open-meteo</code> kuona faraja ya kubadilika kwa tarehe za hivi karibuni.',
    longTermNotePre: 'Data ya kihistoria ya muda mrefu na makadirio ya baadaye yamezalishwa kutoka',
    historicProjectedTitle: 'Joto la Kihistoria na Makadirio',
    longTermNotePost: 'taarifa 2026.',
    filterBy: 'Chuja kwa',
    optNone: 'Hakuna',
    dayOfMonth: 'Siku ya Mwezi',
    rangeToggle: 'kipindi',
    singleToggle: 'moja',
    lateNight: 'Usiku wa Manane',
    morning: 'Asubuhi',
    afternoon: 'Mchana',
    evening: 'Jioni',
    noLoggers: 'Hakuna vihisi',
    noFilter: 'Hakuna chujio',
    goodData: 'Data nzuri',
    gapLegend: 'Pengo (>6h)',
    adminFlagged: 'Iliyobainishwa na msimamizi',
    noDifference: 'hakuna tofauti',
    phase18: 'Awamu (1-8)',
    phasePNN: 'Awamu (+/−/Neutral)',
    phaseENSO: 'Awamu (Niño/Niña/Neutral)',
  }
};
function t(key) { return (I18N[currentLang] || I18N.en)[key] || I18N.en[key] || key; }
function ln(id) {
  const m = dataset().meta;
  if (currentLang === 'sw' && m.loggerNamesSw && m.loggerNamesSw[id]) return m.loggerNamesSw[id];
  return m.loggerNames[id] || id;
}
// Logger name with its building appended, for charts that list loggers away
// from the sidebar and its building sub-headings. In a region view two
// buildings can hold the same room name - ARC UK has a "Living Room" in each -
// so the name alone does not identify the sensor. Returns the plain name for a
// single-building dataset, where the suffix would be noise.
function lnb(id, grey) {
  const m = dataset().meta;
  const name = ln(id);
  if (!m.isCombined || !m.loggerBuilding) return name;
  const key = m.loggerBuilding[id];
  if (!key) return name;
  const b = t(key);
  return grey ? name + ' <span style="color:#999">[' + b + ']</span>' : name + ' [' + b + ']';
}

// Logger name from a specific dataset's meta (for cross-building compare)
function lnFrom(meta, id) {
  if (currentLang === 'sw' && meta.loggerNamesSw && meta.loggerNamesSw[id]) return meta.loggerNamesSw[id];
  return (meta.loggerNames && meta.loggerNames[id]) || id;
}

function setLanguage(lang) {
  currentLang = lang;
  localStorage.setItem('arcLang', lang);
  // Update menu active state and close
  const menu = document.getElementById('lang-menu');
  if (menu) {
    menu.classList.remove('open');
    menu.querySelectorAll('button').forEach(b => b.classList.toggle('active', b.textContent === (lang === 'sw' ? 'Kiswahili' : 'English')));
  }
  document.documentElement.lang = lang === 'sw' ? 'sw' : 'en';
  applyLanguage();
}

// Indent marking a building as belonging to the region above it in the selector.
const DS_INDENT = '\u00a0\u00a0\u00a0';

function applyLanguage() {
  // All elements with data-i18n
  document.querySelectorAll('[data-i18n]').forEach(el => {
    el.textContent = (el.dataset.i18nIndent ? DS_INDENT : '') + t(el.dataset.i18n);
  });
  // Translate beta chart type dropdown
  document.querySelectorAll('#beta-chart-type [data-i18n]').forEach(el => {
    el.textContent = t(el.dataset.i18n);
  });

  // Checkbox labels: text node after checkbox input
  const cbMap = {
    'cb-temperature': 'temperature', 'cb-humidity': 'humidity',
    'cb-seasons': 'seasonLines',
    'cb-exclude-anomalous': 'excludeAnomalous',
  };
  for (const [id, key] of Object.entries(cbMap)) {
    const cb = document.getElementById(id);
    if (!cb) continue;
    const lbl = cb.closest('label');
    if (!lbl) continue;
    let found = false;
    for (const node of lbl.childNodes) {
      if (node === cb) { found = true; continue; }
      if (found && node.nodeType === 3 && node.textContent.trim()) {
        node.textContent = ' ' + t(key); break;
      }
    }
  }

  // Checkbox labels with <b> wrapper
  const boldCbMap = { 'cb-historic-mode': 'longTermMode', 'cb-compare': 'compareMode' };
  for (const [id, key] of Object.entries(boldCbMap)) {
    const cb = document.getElementById(id);
    if (!cb) continue;
    const bold = cb.parentElement.querySelector('b');
    if (bold) bold.textContent = t(key);
  }

  // Density heatmap checkbox (text before info icon)
  const densityCb = document.getElementById('cb-density');
  if (densityCb) {
    const lbl = densityCb.closest('label');
    if (lbl) {
      let found = false;
      for (const node of lbl.childNodes) {
        if (node === densityCb) { found = true; continue; }
        if (found && node.nodeType === 3 && node.textContent.trim()) {
          node.textContent = ' ' + t('densityHeatmap') + ' '; break;
        }
      }
    }
  }

  // Labels wrapping a select element
  function setSelectLabel(selId, text) {
    const sel = document.getElementById(selId);
    if (!sel) return;
    const lbl = sel.closest('label');
    if (!lbl) return;
    for (const node of lbl.childNodes) {
      if (node.nodeType === 3 && node.textContent.trim()) {
        node.textContent = '\n          ' + text + '\n          '; break;
      }
    }
  }
  setSelectLabel('period-group-by', t('groupBy'));
  setSelectLabel('natural-cycles', t('cycle'));
  setSelectLabel('histogram-barmode', t('barMode'));
  setSelectLabel('compare-set-count', t('numSets'));

  // From/To input labels
  ['date-start', 'date-end'].forEach((id, i) => {
    const inp = document.getElementById(id);
    if (!inp) return;
    const lbl = inp.closest('label');
    if (!lbl) return;
    for (const node of lbl.childNodes) {
      if (node.nodeType === 3 && node.textContent.trim()) {
        node.textContent = t(i === 0 ? 'from' : 'to'); break;
      }
    }
  });

  // Range: label
  const tmSel = document.getElementById('time-mode');
  if (tmSel) {
    const row = tmSel.closest('.control-row');
    if (row) {
      const lbl = row.querySelector('label');
      if (lbl && !lbl.querySelector('input')) lbl.textContent = t('range');
    }
  }

  // Div labels before select elements
  function setDivLabel(selId, text) {
    const sel = document.getElementById(selId);
    if (!sel) return;
    const prev = sel.previousElementSibling;
    if (prev && prev.tagName === 'DIV') prev.textContent = text;
  }
  // 'comfort-model' is not handled here: its preceding element is the tooltip
  // div, not the label, so setDivLabel would blank the tooltip and leave the
  // label in English. That label carries data-i18n instead, as does 'Air speed'.
  setDivLabel('comfort-pct-mode', t('pctCalc'));

  // Section titles with adjacent buttons
  function setTitleWithBtn(btnId, titleKey, btnKey) {
    const btn = document.getElementById(btnId);
    if (!btn) return;
    btn.textContent = t(btnKey);
    const parent = btn.parentElement;
    for (const node of parent.childNodes) {
      if (node.nodeType === 3 && node.textContent.trim()) {
        node.textContent = t(titleKey); break;
      }
    }
  }
  setTitleWithBtn('reset-line-btn', 'loggers', 'resetDefault');
  setTitleWithBtn('reset-comfort-btn', 'roomLoggers', 'resetDefault');

  // Advanced Settings toggle text
  const advToggle = document.getElementById('advanced-settings-toggle');
  if (advToggle) {
    for (const node of advToggle.childNodes) {
      if (node.nodeType === 3 && node.textContent.trim()) {
        node.textContent = ' ' + t('advancedSettings'); break;
      }
    }
  }

  // Match ALL/ANY radio labels
  document.querySelectorAll('input[name="substrat-combine"]').forEach(radio => {
    const lbl = radio.closest('label');
    if (!lbl) return;
    for (const node of lbl.childNodes) {
      if (node.nodeType === 3 && node.textContent.trim()) {
        node.textContent = ' ' + t(radio.value === 'all' ? 'matchAll' : 'matchAny'); break;
      }
    }
  });

  // Lock buttons
  document.querySelectorAll('.lock-btn').forEach(btn => {
    const locked = btn.classList.contains('locked');
    btn.textContent = t(locked ? 'unlockAvg' : 'lockAvg');
  });

  // Update logger names in sidebar checkboxes
  document.querySelectorAll('.logger-name[data-lid]').forEach(span => {
    span.textContent = ln(span.dataset.lid);
  });
  // Update wet bulb suffix text on sub-labels
  document.querySelectorAll('.wb-suffix').forEach(span => { span.textContent = ' ' + t('wetBulbSuffix'); });

  // ext-data-warning: post part contains HTML (<code>), set via innerHTML on the post span
  const extPost = document.getElementById('ext-data-warning-post');
  if (extPost) extPost.innerHTML = t('extDataWarningPost');
  const extPre = document.getElementById('ext-data-warning-pre');
  if (extPre) extPre.textContent = t('extDataWarningPre');

  // Re-render Average Profiles group-by dropdown so its option labels follow the language
  if (typeof window.updateGroupByDropdown === 'function') {
    try { window.updateGroupByDropdown(); } catch(e) {}
  }

  // Re-render any open substrat filter blocks so their labels follow the language
  document.querySelectorAll('.substrat-filter .substrat-row > label').forEach(lbl => {
    const txt = (lbl.textContent || '').trim();
    if (txt === 'Filter by' || txt === 'Chuja kwa') lbl.textContent = t('filterBy');
    else if (txt === 'Group By' || txt === 'Panga kwa') lbl.textContent = t('groupBy');
    else if (txt === 'From' || txt === 'Kutoka') lbl.textContent = t('from').trim();
    else if (txt === 'To' || txt === 'Hadi') lbl.textContent = t('to').trim();
  });
  document.querySelectorAll('.substrat-range-toggle').forEach(el => {
    const txt = (el.textContent || '').trim();
    if (txt === 'range' || txt === 'kipindi') el.textContent = t('rangeToggle');
    else if (txt === 'single' || txt === 'moja') el.textContent = t('singleToggle');
  });

  if (typeof refreshPickers === 'function') refreshPickers();
  if (typeof syncThresholdControl === 'function') syncThresholdControl();

  // Re-render chart with translated labels
  if (typeof updatePlot === 'function') {
    try { updatePlot(); } catch(e) {}
  }
}

// ── Styled select menus ───────────────────────────────────────────────────────
// Draws a <select> as a bespoke menu (see the CSS note above for why). The
// select itself remains the source of truth; picking a row writes its value and
// fires a real change event, so every existing listener keeps working.
const PICKERS = [];

function pickerOptionText(opt) {
  // The indent belongs to the native select's own rendering; this menu shows
  // hierarchy through styling instead.
  return opt ? opt.text.replace(/^[\u00a0\s]+/, '') : '';
}

function renderPicker(p) {
  const sel = p.sel;
  const current = sel.options[sel.selectedIndex];
  p.label.textContent = pickerOptionText(current);
  p.btn.classList.toggle('ds-picker-btn-accent', !!(current && current.dataset.optAccent));
  p.menu.innerHTML = '';
  for (const opt of sel.options) {
    const isSel = opt.value === sel.value;
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'ds-opt'
      + (opt.dataset.optGroup ? ' ds-opt-region' : '')
      + (opt.dataset.i18nIndent ? ' ds-opt-child' : '')
      + (opt.dataset.optAccent ? ' ds-opt-accent' : '')
      + (isSel ? ' ds-opt-selected' : '');
    b.setAttribute('role', 'option');
    b.setAttribute('aria-selected', isSel ? 'true' : 'false');
    b.textContent = pickerOptionText(opt);
    b.addEventListener('click', () => {
      closePickers(p);
      if (opt.value !== sel.value) {
        sel.value = opt.value;
        sel.dispatchEvent(new Event('change', {bubbles: true}));
      }
      renderPicker(p);
    });
    p.menu.appendChild(b);
  }
}

function refreshPickers() { PICKERS.forEach(renderPicker); }

function closePickers(refocus) {
  for (const p of PICKERS) {
    if (!p.menu.classList.contains('open')) continue;
    p.menu.classList.remove('open');
    p.btn.setAttribute('aria-expanded', 'false');
    if (refocus === p) p.btn.focus();
  }
}

// Show or hide a whole control (the beta sub-menu is hidden until Beta Features
// is picked). The native select is permanently hidden, so visibility belongs to
// the wrapper.
function setPickerVisible(selectId, visible) {
  const wrap = document.getElementById(selectId + '-picker');
  if (wrap) wrap.style.display = visible ? '' : 'none';
}

function initPicker(selectId) {
  const sel = document.getElementById(selectId);
  if (!sel || sel.dataset.pickerReady) return;
  const wrap = document.createElement('div');
  wrap.className = 'ds-picker';
  wrap.id = selectId + '-picker';
  // An inline display:none belongs to the control as a whole, not to the
  // now-permanently-hidden select underneath it.
  if (sel.style.display === 'none') { wrap.style.display = 'none'; sel.style.display = ''; }
  sel.parentNode.insertBefore(wrap, sel);

  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'ds-picker-btn';
  btn.id = selectId + '-picker-btn';
  btn.setAttribute('aria-haspopup', 'listbox');
  btn.setAttribute('aria-expanded', 'false');
  if (sel.title) btn.title = sel.title;
  const label = document.createElement('span');
  label.className = 'ds-picker-label';
  const caret = document.createElement('span');
  caret.className = 'ds-picker-caret';
  caret.innerHTML = '&#9662;';
  btn.append(label, caret);

  const menu = document.createElement('div');
  menu.className = 'ds-picker-menu';
  menu.id = selectId + '-picker-menu';
  menu.setAttribute('role', 'listbox');

  wrap.append(btn, menu);
  sel.classList.add('ds-picker-native');
  sel.setAttribute('tabindex', '-1');
  sel.setAttribute('aria-hidden', 'true');
  sel.dataset.pickerReady = '1';
  wrap.appendChild(sel);

  const p = {sel, wrap, btn, menu, label};
  PICKERS.push(p);

  btn.addEventListener('click', e => {
    e.stopPropagation();
    const wasOpen = menu.classList.contains('open');
    closePickers();
    if (!wasOpen) { menu.classList.add('open'); btn.setAttribute('aria-expanded', 'true'); }
  });
  menu.addEventListener('keydown', e => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    e.preventDefault();
    const rows = [...menu.querySelectorAll('.ds-opt')];
    const i = rows.indexOf(document.activeElement);
    const next = (i + (e.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length;
    if (rows[next]) rows[next].focus();
  });
  // Anything that sets the value programmatically and fires change keeps the
  // menu in step without every caller having to remember to refresh it.
  sel.addEventListener('change', () => renderPicker(p));
  renderPicker(p);
}

function setupPickers() {
  ['dataset-select', 'chart-type', 'beta-chart-type'].forEach(initPicker);
  document.addEventListener('click', e => {
    if (!e.target.closest('.ds-picker')) closePickers();
  });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closePickers(); });
}

function dataset() { return ALL_DATA[state.datasetKey]; }

// ── Substratification (Advanced Filtering) ────────────────────────────────────
let _substratIdCounter = 0;

function toggleAdvancedSettings() {
  const body = document.getElementById('advanced-settings-body');
  const arrow = document.getElementById('advanced-settings-arrow');
  const wasOpen = body.dataset.open === '1';
  const isOpen = !wasOpen;
  body.dataset.open = isOpen ? '1' : '0';
  body.style.display = isOpen ? 'block' : 'none';
  arrow.classList.toggle('open', isOpen);
  if (!isOpen) {
    // Collapse = clear all filters and disable compare, but only replot if something changed
    const hadFilters = state.substratFilters.length > 0;
    const hadCompare = state.compareEnabled;
    state.substratFilters = [];
    document.getElementById('substrat-filters').innerHTML = '';
    state.compareEnabled = false;
    document.getElementById('cb-compare').checked = false;
    document.getElementById('compare-body').style.display = 'none';
    document.getElementById('logger-checkboxes').parentElement.classList.remove('compare-hide-main');
    document.getElementById('room-logger-checkboxes').parentElement.classList.remove('compare-hide-main');
    if (hadFilters || hadCompare) updatePlot();
  }
}

function addSubstratFilter() {
  const f = { id: ++_substratIdCounter, cycle: 'none', groupBy: null, from: null, to: null, phases: new Set() };
  state.substratFilters.push(f);
  renderSubstratFilterBlock(f);
}

function removeSubstratFilter(id) {
  state.substratFilters = state.substratFilters.filter(f => f.id !== id);
  const el = document.getElementById('substrat-f-' + id);
  if (el) el.remove();
  updatePlot();
}

function renderSubstratFilterBlock(f) {
  const container = document.getElementById('substrat-filters');
  const block = document.createElement('div');
  block.className = 'substrat-filter';
  block.id = 'substrat-f-' + f.id;

  const removeBtn = '<button class="substrat-remove" onclick="removeSubstratFilter(' + f.id + ')">&times;</button>';

  // Tier 1: cycle selector
  block.innerHTML = removeBtn +
    '<div class="substrat-row"><label>' + t('filterBy') + '</label>' +
    '<select class="substrat-cycle" onchange="substratCycleChanged(' + f.id + ', this.value)">' +
    '<option value="none">' + t('optNone') + '</option>' +
    '<option value="day">' + t('day') + '</option>' +
    '<option value="year">' + t('year') + '</option>' +
    '<option value="mjo">MJO</option>' +
    '<option value="iod">IOD</option>' +
    '<option value="enso">ENSO</option>' +
    '</select></div>' +
    '<div class="substrat-tier2"></div>' +
    '<div class="substrat-tier3"></div>';

  container.appendChild(block);
}

function substratCycleChanged(id, cycle) {
  const f = state.substratFilters.find(x => x.id === id);
  if (!f) return;
  f.cycle = cycle;
  f.groupBy = null;
  f.from = null;
  f.to = null;
  f.phases = new Set();

  const block = document.getElementById('substrat-f-' + id);
  block.classList.remove('invalid');
  const tier2 = block.querySelector('.substrat-tier2');
  const tier3 = block.querySelector('.substrat-tier3');
  tier2.innerHTML = '';
  tier3.innerHTML = '';

  if (cycle === 'none') { updatePlot(); return; }

  if (cycle === 'day' || cycle === 'year') {
    // Tier 2: group-by dropdown
    let opts = '';
    if (cycle === 'day') {
      opts = '<option value="hour">' + t('hour') + '</option><option value="synoptic">' + t('synopticHours') + '</option>';
    } else {
      opts = '<option value="day">' + t('dayOfMonth') + '</option><option value="week">' + t('week') + '</option><option value="month">' + t('month') + '</option><option value="season">' + t('season') + '</option>';
    }
    tier2.innerHTML = '<div class="substrat-row"><label>' + t('groupBy') + '</label>' +
      '<select class="substrat-group-by" onchange="substratGroupByChanged(' + id + ', this.value)">' + opts + '</select></div>';
    // Auto-select first option
    const firstVal = tier2.querySelector('select').value;
    substratGroupByChanged(id, firstVal);
  } else {
    // Oscillation: show phase checkboxes directly
    let labels, nPhases;
    if (cycle === 'mjo') { labels = MJO_LABELS; nPhases = 8; }
    else if (cycle === 'iod') { labels = IOD_LABELS; nPhases = 3; }
    else { labels = ENSO_LABELS; nPhases = 3; }

    let html = '<div class="substrat-phases">';
    for (let i = 0; i < nPhases; i++) {
      html += '<label><input type="checkbox" data-phase="' + i + '" onchange="substratPhaseChanged(' + id + ')"> ' + labels[i] + '</label>';
    }
    html += '</div>';
    tier3.innerHTML = html;
    f.groupBy = 'phase';
    updatePlot();
  }
}

function substratGroupByChanged(id, gran) {
  const f = state.substratFilters.find(x => x.id === id);
  if (!f) return;
  f.groupBy = gran;
  f.from = null;
  f.to = null;
  f._rangeMode = false;

  const block = document.getElementById('substrat-f-' + id);
  block.classList.remove('invalid');
  const tier3 = block.querySelector('.substrat-tier3');

  const opts = substratBuildOptions(f.cycle, gran);
  f.from = opts.defaultVal;
  f.to = opts.defaultVal; // single selection: from === to

  tier3.innerHTML = '<div class="substrat-row">' +
    '<select class="substrat-single" onchange="substratSingleChanged(' + id + ')">' + opts.html + '</select>' +
    '<span class="substrat-range-toggle" onclick="substratToggleRange(' + id + ')">' + t('rangeToggle') + '</span>' +
    '</div>' +
    '<div class="substrat-range-row substrat-row" style="display:none">' +
    '<label>' + t('from').trim() + '</label><select class="substrat-from" onchange="substratRangeChanged(' + id + ')">' + opts.html + '</select>' +
    '<label>' + t('to').trim() + '</label><select class="substrat-to" onchange="substratRangeChanged(' + id + ')">' + opts.html + '</select>' +
    '</div>';
  tier3.querySelector('.substrat-to').value = String(opts.lastVal);
  updatePlot();
}

function substratBuildOptions(cycle, gran) {
  let html = '', defaultVal = 0, lastVal = 0;
  if (cycle === 'day' && gran === 'hour') {
    for (let h = 0; h < 24; h++) {
      const lbl = String(h).padStart(2, '0') + ':00';
      html += '<option value="' + h + '">' + lbl + '</option>';
    }
    defaultVal = 0; lastVal = 23;
  } else if (cycle === 'day' && gran === 'synoptic') {
    const synLabels = [t('lateNight') + ' (00-06)', t('morning') + ' (06-12)', t('afternoon') + ' (12-18)', t('evening') + ' (18-00)'];
    for (let s = 0; s < 4; s++) html += '<option value="' + s + '">' + synLabels[s] + '</option>';
    defaultVal = 0; lastVal = 3;
  } else if (cycle === 'year' && gran === 'month') {
    const mns = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    for (let m = 0; m < 12; m++) html += '<option value="' + m + '">' + mns[m] + '</option>';
    defaultVal = 0; lastVal = 11;
  } else if (cycle === 'year' && gran === 'week') {
    for (let w = 1; w <= 53; w++) html += '<option value="' + w + '">W' + w + '</option>';
    defaultVal = 1; lastVal = 53;
  } else if (cycle === 'year' && gran === 'day') {
    for (let d = 1; d <= 31; d++) html += '<option value="' + d + '">' + d + '</option>';
    defaultVal = 1; lastVal = 31;
  } else if (cycle === 'year' && gran === 'season') {
    const sLabels = seasonLabels();
    for (let s = 0; s < sLabels.length; s++) html += '<option value="' + s + '">' + sLabels[s] + '</option>';
    defaultVal = 0; lastVal = sLabels.length - 1;
  }
  return { html, defaultVal, lastVal };
}

function substratSingleChanged(id) {
  const f = state.substratFilters.find(x => x.id === id);
  if (!f) return;
  const block = document.getElementById('substrat-f-' + id);
  const val = parseInt(block.querySelector('.substrat-single').value);
  f.from = val;
  f.to = val;
  block.classList.remove('invalid');
  updatePlot();
}

function substratToggleRange(id) {
  const f = state.substratFilters.find(x => x.id === id);
  if (!f) return;
  f._rangeMode = !f._rangeMode;
  const block = document.getElementById('substrat-f-' + id);
  const tier3 = block.querySelector('.substrat-tier3');
  const singleRow = tier3.querySelector('.substrat-row:first-child');
  const rangeRow = tier3.querySelector('.substrat-range-row');
  const toggle = block.querySelector('.substrat-range-toggle');

  if (f._rangeMode) {
    singleRow.style.display = 'none';
    rangeRow.style.display = '';
    toggle.textContent = t('singleToggle');
    // Sync from/to dropdowns from current state
    block.querySelector('.substrat-from').value = String(f.from);
    block.querySelector('.substrat-to').value = String(f.to);
    // Move toggle into range row
    rangeRow.appendChild(toggle);
  } else {
    singleRow.style.display = '';
    rangeRow.style.display = 'none';
    toggle.textContent = t('rangeToggle');
    // Snap to single: use 'from' value
    f.to = f.from;
    block.querySelector('.substrat-single').value = String(f.from);
    block.classList.remove('invalid');
    // Move toggle back into single row
    singleRow.appendChild(toggle);
    updatePlot();
  }
}

function substratRangeChanged(id) {
  const f = state.substratFilters.find(x => x.id === id);
  if (!f) return;
  const block = document.getElementById('substrat-f-' + id);
  f.from = parseInt(block.querySelector('.substrat-from').value);
  f.to = parseInt(block.querySelector('.substrat-to').value);

  // Validate: Day of Month and Week are NOT cyclic - invalid if from > to
  const nonCyclic = (f.cycle === 'year' && (f.groupBy === 'day' || f.groupBy === 'week'));
  if (nonCyclic && f.from > f.to) {
    block.classList.add('invalid');
  } else {
    block.classList.remove('invalid');
  }
  updatePlot();
}

function substratPhaseChanged(id) {
  const f = state.substratFilters.find(x => x.id === id);
  if (!f) return;
  const block = document.getElementById('substrat-f-' + id);
  f.phases = new Set();
  block.querySelectorAll('.substrat-phases input[type=checkbox]:checked').forEach(cb => {
    f.phases.add(parseInt(cb.dataset.phase));
  });
  updatePlot();
}

// ── Substratification: filter test ────────────────────────────────────────────

function isSubstratFilterActive(f) {
  if (f.cycle === 'none') return false;
  if (f.cycle === 'mjo' || f.cycle === 'iod' || f.cycle === 'enso') {
    return f.phases.size > 0;
  }
  if (f.from == null || f.to == null) return false;
  // Non-cyclic ranges invalid when from > to
  const nonCyclic = (f.cycle === 'year' && (f.groupBy === 'day' || f.groupBy === 'week'));
  if (nonCyclic && f.from > f.to) return false;
  return true;
}

function inCyclicRange(val, from, to, max) {
  if (from <= to) return val >= from && val <= to;
  return val >= from || val <= to; // wraps around
}

function passesFilter(ms, f) {
  const d = localDate(ms);
  if (f.cycle === 'day') {
    const h = d.getUTCHours();
    if (f.groupBy === 'hour') return inCyclicRange(h, f.from, f.to, 24);
    if (f.groupBy === 'synoptic') {
      const syn = h < 6 ? 0 : h < 12 ? 1 : h < 18 ? 2 : 3;
      return inCyclicRange(syn, f.from, f.to, 4);
    }
  } else if (f.cycle === 'year') {
    if (f.groupBy === 'month') return inCyclicRange(d.getUTCMonth(), f.from, f.to, 12);
    if (f.groupBy === 'season') { const sc = seasonScheme(); return inCyclicRange(sc.monthIdx[d.getUTCMonth()], f.from, f.to, sc.labels.length); }
    if (f.groupBy === 'week') {
      const jan1 = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
      const wk = Math.min(53, Math.floor((d - jan1) / (7 * 86400000)) + 1);
      return wk >= f.from && wk <= f.to;
    }
    if (f.groupBy === 'day') {
      const dom = d.getUTCDate();
      return dom >= f.from && dom <= f.to;
    }
  } else if (f.cycle === 'mjo') {
    const wk = getISOWeekStr(ms);
    const ph = MJO_PHASES[wk];
    return ph != null && ph >= 0 && f.phases.has(ph);
  } else if (f.cycle === 'iod') {
    const key = d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0');
    const ph = IOD_PHASES[key];
    return ph != null && f.phases.has(ph);
  } else if (f.cycle === 'enso') {
    const key = d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0');
    const ph = ENSO_PHASES[key];
    return ph != null && f.phases.has(ph);
  }
  return true;
}

function getActiveSubstratFilters() {
  return state.substratFilters.filter(isSubstratFilterActive);
}

function passesAllSubstratFilters(ms) {
  const active = getActiveSubstratFilters();
  if (active.length === 0) return true;
  if (state.substratCombine === 'all') {
    for (const f of active) { if (!passesFilter(ms, f)) return false; }
    return true;
  } else {
    for (const f of active) { if (passesFilter(ms, f)) return true; }
    return false;
  }
}

// Apply substratification to a filtered series - returns new filtered object with non-matching points nulled
function applySubstratFilter(filtered) {
  const active = getActiveSubstratFilters();
  if (active.length === 0) return filtered;
  const n = filtered.timestamps.length;
  const ts = [], temp = [], hum = [];
  const extTemp = filtered.extTemp ? [] : null;
  for (let i = 0; i < n; i++) {
    if (passesAllSubstratFilters(filtered.timestamps[i])) {
      ts.push(filtered.timestamps[i]);
      temp.push(filtered.temperature[i]);
      hum.push(filtered.humidity[i]);
      if (extTemp) extTemp.push(filtered.extTemp[i]);
    }
  }
  if (ts.length === 0) return null;
  return { timestamps: ts, temperature: temp, humidity: hum, extTemp };
}

// ── Compare Mode ──────────────────────────────────────────────────────────────
function initCompareSets() {
  const m = dataset().meta;
  state.compareSets = [];
  for (let i = 0; i < 4; i++) {
    state.compareSets.push({
      selectedLoggers: new Set(m.lineLoggers || m.loggers),
      selectedRoomLoggers: new Set(m.roomLoggers || []),
      substratFilters: [],
      substratCombine: 'all',
    });
  }
}
let _compareSubstratIdCounter = 0;

function renderCompareSets() {
  const container = document.getElementById('compare-sets');
  container.innerHTML = '';
  const m = dataset().meta;
  const hues = COMPARE_HUES[state.compareSetCount];
  // Ensure enough sets exist
  while (state.compareSets.length < state.compareSetCount) {
    state.compareSets.push({
      selectedLoggers: new Set(m.lineLoggers || m.loggers),
      selectedRoomLoggers: new Set(m.roomLoggers || []),
      selectedCrossLoggers: {}, // {dsKey: Set<loggerId>} for other datasets
      substratFilters: [],
      substratCombine: 'all',
    });
  }
  // Ensure all sets have selectedCrossLoggers
  for (const cs of state.compareSets) {
    if (!cs.selectedCrossLoggers) cs.selectedCrossLoggers = {};
  }
  const anomRanges = m.anomalousRanges || {};
  const extSet = new Set(m.externalLoggers || []);
  const roomSet = new Set(m.roomLoggers || []);
  const lineSet = new Set(m.lineLoggers || m.loggers);
  const isComfort = state.chartType === 'comfort';
  // Determine which loggers to show based on chart type
  const loggerPool = isComfort ? (m.comfortLoggers || m.roomLoggers || []) : m.loggers;

  for (let si = 0; si < state.compareSetCount; si++) {
    const cs = state.compareSets[si];
    const baseColor = compareBaseColor(si, state.compareSetCount);
    const setDiv = document.createElement('div');
    setDiv.className = 'compare-set';
    setDiv.style.borderLeftColor = baseColor;

    const header = document.createElement('div');
    header.className = 'compare-set-header';
    header.style.color = baseColor;
    header.innerHTML = '<span class="compare-arrow">&#9654;</span> ' + COMPARE_SET_NAMES[si] + ' <span class="cmp-sum" data-set="' + si + '"></span>';

    const body = document.createElement('div');
    body.className = 'compare-set-body';
    body.style.display = 'none';
    header.addEventListener('click', () => {
      const open = body.style.display !== 'none';
      body.style.display = open ? 'none' : 'block';
      header.querySelector('.compare-arrow').classList.toggle('open', !open);
    });

    // Logger checkboxes in a scrollable wrapper
    const loggerWrap = document.createElement('div');
    loggerWrap.className = 'compare-loggers-wrap';
    const stateSet = isComfort ? cs.selectedRoomLoggers : cs.selectedLoggers;

    // Helper to make selection buttons
    function mkCmpBtn(label, onClick, i18nKey) {
      const b = document.createElement('button');
      b.className = 'sel-btn'; b.textContent = label;
      if (i18nKey) b.dataset.i18n = i18nKey;
      b.addEventListener('click', onClick); return b;
    }

    // Add sections (external, room, structural) with per-section buttons
    function addCmpSection(i18nKey, ids) {
      if (ids.length === 0) return;
      const titleEl = document.createElement('div');
      titleEl.className = 'sub-section-title';
      titleEl.textContent = t(i18nKey);
      titleEl.dataset.i18n = i18nKey;
      loggerWrap.appendChild(titleEl);
      // Per-section buttons: All / None / TinyTag / Omnisense
      const secBtnRow = document.createElement('div');
      secBtnRow.style.cssText = 'display:flex;gap:4px;margin-bottom:3px;flex-wrap:wrap;';
      secBtnRow.appendChild(mkCmpBtn(t('btnAll'), () => {
        ids.forEach(id => { stateSet.add(id); loggerWrap.querySelector('input[data-cmp-logger="' + id + '"]').checked = true; });
        updatePlot();
      }, 'btnAll'));
      secBtnRow.appendChild(mkCmpBtn(t('btnNone'), () => {
        ids.forEach(id => { stateSet.delete(id); loggerWrap.querySelector('input[data-cmp-logger="' + id + '"]').checked = false; });
        updatePlot();
      }, 'btnNone'));
      // TinyTag / Omnisense buttons only if both sources present in this section
      const hasTT = ids.some(id => m.loggerSources[id] === 'TinyTag');
      const hasOS = ids.some(id => m.loggerSources[id] === 'Omnisense');
      if (hasTT && hasOS) {
        secBtnRow.appendChild(mkCmpBtn('TinyTag', () => {
          ids.forEach(id => { const is = m.loggerSources[id] === 'TinyTag'; is ? stateSet.add(id) : stateSet.delete(id); loggerWrap.querySelector('input[data-cmp-logger="' + id + '"]').checked = is; });
          updatePlot();
        }));
        secBtnRow.appendChild(mkCmpBtn('Omnisense', () => {
          ids.forEach(id => { const is = m.loggerSources[id] === 'Omnisense'; is ? stateSet.add(id) : stateSet.delete(id); loggerWrap.querySelector('input[data-cmp-logger="' + id + '"]').checked = is; });
          updatePlot();
        }));
      }
      loggerWrap.appendChild(secBtnRow);
      const cmpBuildingOf = m.isCombined ? (m.loggerBuilding || {}) : null;
      let cmpLastBuilding = null;
      for (const id of ids) {
        if (cmpBuildingOf) {
          const b = cmpBuildingOf[id] || null;
          if (b && b !== cmpLastBuilding) {
            const bEl = document.createElement('div');
            bEl.className = 'building-sub-title';
            bEl.dataset.i18n = b;
            bEl.textContent = t(b);
            loggerWrap.appendChild(bEl);
          }
          cmpLastBuilding = b;
        }
        const lbl = document.createElement('label');
        lbl.className = 'cb-label';
        lbl.dataset.tooltip = loggerTooltip(id, m);
        const source = m.loggerSources[id] || '';
        const isExtTT = extSet.has(id) && source === 'TinyTag';
        const ttSuffix = isExtTT ? ' <span style="color:#aaa">(TinyTag)</span>' : '';
        lbl.innerHTML = '<input type="checkbox" data-cmp-logger="' + id + '" ' + (stateSet.has(id) ? 'checked' : '') + '> <span class="cb-swatch cb-swatch-sm" style="background:' + m.colors[id] + '"></span> <span class="cb-text"><span class="logger-name" data-lid="' + id + '">' + ln(id) + '</span>' + meteoSuffix(id) + omniSuffix(source) + ttSuffix + '</span>';
        lbl.querySelector('input').addEventListener('change', e => {
          e.target.checked ? stateSet.add(id) : stateSet.delete(id);
          updatePlot();
        });
        loggerWrap.appendChild(lbl);
      }
    }
    if (isComfort) {
      const comfortRoomIds = (m.comfortLoggers || m.roomLoggers || []).filter(id => (m.roomLoggers || []).includes(id));
      const comfortStructIds = (m.comfortLoggers || []).filter(id => (m.structuralLoggers || []).includes(id));
      addCmpSection('sectionRoom', comfortRoomIds);
      addCmpSection('sectionStructural', comfortStructIds);
    } else {
      if (m.externalLoggers && m.externalLoggers.length > 0) addCmpSection('sectionExternal', m.externalLoggers);
      const roomLoggers = m.loggers.filter(id => !extSet.has(id) && roomSet.has(id) && lineSet.has(id));
      const midLoggers = m.loggers.filter(id => !extSet.has(id) && !roomSet.has(id) && lineSet.has(id));
      addCmpSection('sectionRoom', roomLoggers);
      addCmpSection('sectionStructural', midLoggers);
    }

    // Cross-dataset loggers (other buildings)
    if (!isComfort) {
      for (const otherKey of Object.keys(ALL_DATA)) {
        if (otherKey === state.datasetKey) continue;
        const otherDs = ALL_DATA[otherKey];
        const otherM = otherDs.meta;
        // Offer individual buildings only. A region is the union of buildings
        // already listed here, so including it would repeat every logger under
        // a second heading - and a region's own members are already on screen.
        if (otherM.isCombined) continue;
        if ((m.members || []).includes(otherKey)) continue;
        const otherRoomSet = new Set(otherM.roomLoggers || []);
        const otherExtSet = new Set(otherM.externalLoggers || []);
        const otherRoomLoggers = otherM.loggers.filter(id => !otherExtSet.has(id) && otherRoomSet.has(id));
        if (otherRoomLoggers.length === 0) continue;
        // Initialize cross-logger set for this other dataset
        if (!cs.selectedCrossLoggers[otherKey]) cs.selectedCrossLoggers[otherKey] = new Set();
        const crossSet = cs.selectedCrossLoggers[otherKey];
        // Divider
        const hr = document.createElement('hr'); hr.className = 'divider'; loggerWrap.appendChild(hr);
        const otherName = dsLabelFor(otherKey);
        const titleEl = document.createElement('div');
        titleEl.className = 'sub-section-title';
        titleEl.textContent = otherName;
        loggerWrap.appendChild(titleEl);
        // All/None buttons
        const secBtnRow = document.createElement('div');
        secBtnRow.style.cssText = 'display:flex;gap:4px;margin-bottom:3px;flex-wrap:wrap;';
        secBtnRow.appendChild(mkCmpBtn(t('btnAll'), () => {
          otherRoomLoggers.forEach(id => { crossSet.add(id); loggerWrap.querySelector('input[data-cross-logger="' + otherKey + ':' + id + '"]').checked = true; });
          updatePlot();
        }, 'btnAll'));
        secBtnRow.appendChild(mkCmpBtn(t('btnNone'), () => {
          otherRoomLoggers.forEach(id => { crossSet.delete(id); loggerWrap.querySelector('input[data-cross-logger="' + otherKey + ':' + id + '"]').checked = false; });
          updatePlot();
        }, 'btnNone'));
        loggerWrap.appendChild(secBtnRow);
        for (const id of otherRoomLoggers) {
          const lbl = document.createElement('label');
          lbl.className = 'cb-label';
          const src = otherM.loggerSources[id] || '';
          const color = otherM.colors[id] || '#999';
          const dispName = lnFrom(otherM, id);
          lbl.innerHTML = '<input type="checkbox" data-cross-logger="' + otherKey + ':' + id + '" ' + (crossSet.has(id) ? 'checked' : '') + '> <span class="cb-swatch cb-swatch-sm" style="background:' + color + '"></span> <span class="cb-text"><span class="logger-name">' + dispName + '</span>' + (src ? ' <span style="color:#aaa;font-size:10px">(' + src + ')</span>' : '') + '</span>';
          lbl.querySelector('input').addEventListener('change', e => {
            e.target.checked ? crossSet.add(id) : crossSet.delete(id);
            updatePlot();
          });
          loggerWrap.appendChild(lbl);
        }
      }
    }
    body.appendChild(loggerWrap);

    // Match ALL/ANY + filters
    const showFilters = state.chartType !== 'line';
    if (showFilters) {
      const combineWrap = document.createElement('div');
      combineWrap.className = 'substrat-combine';
      combineWrap.style.marginTop = '4px';
      combineWrap.innerHTML =
        '<label><input type="radio" name="cmp-combine-' + si + '" value="all" ' + (cs.substratCombine === 'all' ? 'checked' : '') + '> Match ALL</label>' +
        '<label><input type="radio" name="cmp-combine-' + si + '" value="any" ' + (cs.substratCombine === 'any' ? 'checked' : '') + '> Match ANY</label>';
      combineWrap.querySelectorAll('input').forEach(r => {
        r.addEventListener('change', () => { cs.substratCombine = r.value; updatePlot(); });
      });
      body.appendChild(combineWrap);

      const filterWrap = document.createElement('div');
      filterWrap.id = 'cmp-substrat-filters-' + si;
      body.appendChild(filterWrap);

      // Render existing filters
      for (const f of cs.substratFilters) {
        renderCompareSubstratBlock(si, f, filterWrap);
      }

      const addBtn = document.createElement('button');
      addBtn.className = 'compare-add-filter-btn';
      addBtn.textContent = t('addFilter'); addBtn.dataset.i18n = 'addFilter';
      addBtn.addEventListener('click', () => addCompareSubstratFilter(si));
      body.appendChild(addBtn);
    }

    setDiv.appendChild(header);
    setDiv.appendChild(body);
    container.appendChild(setDiv);
  }
}

function addCompareSubstratFilter(si) {
  const cs = state.compareSets[si];
  const f = { id: ++_compareSubstratIdCounter, cycle: 'none', groupBy: null, from: null, to: null, phases: new Set() };
  cs.substratFilters.push(f);
  const filterWrap = document.getElementById('cmp-substrat-filters-' + si);
  renderCompareSubstratBlock(si, f, filterWrap);
}

function removeCompareSubstratFilter(si, fid) {
  const cs = state.compareSets[si];
  cs.substratFilters = cs.substratFilters.filter(f => f.id !== fid);
  const el = document.getElementById('cmp-substrat-f-' + fid);
  if (el) el.remove();
  updatePlot();
}

function renderCompareSubstratBlock(si, f, container) {
  const block = document.createElement('div');
  block.className = 'substrat-filter';
  block.id = 'cmp-substrat-f-' + f.id;

  const removeBtn = document.createElement('button');
  removeBtn.className = 'substrat-remove';
  removeBtn.innerHTML = '&times;';
  removeBtn.addEventListener('click', () => removeCompareSubstratFilter(si, f.id));
  block.appendChild(removeBtn);

  const row = document.createElement('div');
  row.className = 'substrat-row';
  row.innerHTML = '<label>' + t('filterBy') + '</label>' +
    '<select class="substrat-cycle">' +
    '<option value="none">' + t('optNone') + '</option>' +
    '<option value="day">' + t('day') + '</option>' +
    '<option value="year">' + t('year') + '</option>' +
    '<option value="mjo">MJO</option>' +
    '<option value="iod">IOD</option>' +
    '<option value="enso">ENSO</option>' +
    '</select>';
  row.querySelector('select').value = f.cycle;
  row.querySelector('select').addEventListener('change', function() {
    cmpSubstratCycleChanged(si, f.id, this.value);
  });
  block.appendChild(row);

  const tier2 = document.createElement('div');
  tier2.className = 'substrat-tier2';
  block.appendChild(tier2);
  const tier3 = document.createElement('div');
  tier3.className = 'substrat-tier3';
  block.appendChild(tier3);

  container.appendChild(block);
}

function cmpSubstratCycleChanged(si, fid, cycle) {
  const cs = state.compareSets[si];
  const f = cs.substratFilters.find(x => x.id === fid);
  if (!f) return;
  f.cycle = cycle;
  f.groupBy = null;
  f.from = null;
  f.to = null;
  f.phases = new Set();

  const block = document.getElementById('cmp-substrat-f-' + fid);
  block.classList.remove('invalid');
  const tier2 = block.querySelector('.substrat-tier2');
  const tier3 = block.querySelector('.substrat-tier3');
  tier2.innerHTML = '';
  tier3.innerHTML = '';

  if (cycle === 'none') { updatePlot(); return; }

  if (cycle === 'day' || cycle === 'year') {
    let opts = '';
    if (cycle === 'day') {
      opts = '<option value="hour">' + t('hour') + '</option><option value="synoptic">' + t('synopticHours') + '</option>';
    } else {
      opts = '<option value="day">' + t('dayOfMonth') + '</option><option value="week">' + t('week') + '</option><option value="month">' + t('month') + '</option><option value="season">' + t('season') + '</option>';
    }
    tier2.innerHTML = '<div class="substrat-row"><label>' + t('groupBy') + '</label>' +
      '<select class="substrat-group-by">' + opts + '</select></div>';
    const sel = tier2.querySelector('select');
    sel.addEventListener('change', function() {
      cmpSubstratGroupByChanged(si, fid, this.value);
    });
    cmpSubstratGroupByChanged(si, fid, sel.value);
  } else {
    let labels, nPhases;
    if (cycle === 'mjo') { labels = MJO_LABELS; nPhases = 8; }
    else if (cycle === 'iod') { labels = IOD_LABELS; nPhases = 3; }
    else { labels = ENSO_LABELS; nPhases = 3; }

    let html = '<div class="substrat-phases">';
    for (let i = 0; i < nPhases; i++) {
      html += '<label><input type="checkbox" data-phase="' + i + '"> ' + labels[i] + '</label>';
    }
    html += '</div>';
    tier3.innerHTML = html;
    tier3.querySelectorAll('input[data-phase]').forEach(cb => {
      cb.addEventListener('change', () => {
        f.phases.clear();
        tier3.querySelectorAll('input[data-phase]:checked').forEach(c => f.phases.add(parseInt(c.dataset.phase)));
        updatePlot();
      });
    });
    f.groupBy = 'phase';
    updatePlot();
  }
}

function cmpSubstratGroupByChanged(si, fid, gran) {
  const cs = state.compareSets[si];
  const f = cs.substratFilters.find(x => x.id === fid);
  if (!f) return;
  f.groupBy = gran;
  f.from = null;
  f.to = null;
  f._rangeMode = false;

  const block = document.getElementById('cmp-substrat-f-' + fid);
  block.classList.remove('invalid');
  const tier3 = block.querySelector('.substrat-tier3');

  const opts = substratBuildOptions(f.cycle, gran);
  f.from = opts.defaultVal;
  f.to = opts.defaultVal;

  tier3.innerHTML = '<div class="substrat-row">' +
    '<select class="substrat-single">' + opts.html + '</select>' +
    '<span class="substrat-range-toggle">' + t('rangeToggle') + '</span>' +
    '</div>' +
    '<div class="substrat-range-row substrat-row" style="display:none">' +
    '<label>' + t('from').trim() + '</label><select class="substrat-from">' + opts.html + '</select>' +
    '<label>' + t('to').trim() + '</label><select class="substrat-to">' + opts.html + '</select>' +
    '</div>';
  tier3.querySelector('.substrat-to').value = String(opts.lastVal);

  // Wire up events
  tier3.querySelector('.substrat-single').addEventListener('change', function() {
    f.from = parseInt(this.value);
    f.to = f.from;
    block.classList.remove('invalid');
    updatePlot();
  });
  tier3.querySelector('.substrat-range-toggle').addEventListener('click', function() {
    f._rangeMode = !f._rangeMode;
    const singleRow = tier3.querySelector('.substrat-row:first-child');
    const rangeRow = tier3.querySelector('.substrat-range-row');
    if (f._rangeMode) {
      singleRow.style.display = 'none';
      rangeRow.style.display = '';
      this.textContent = t('singleToggle');
      tier3.querySelector('.substrat-from').value = String(f.from);
      tier3.querySelector('.substrat-to').value = String(f.to);
      rangeRow.appendChild(this);
    } else {
      singleRow.style.display = '';
      rangeRow.style.display = 'none';
      this.textContent = t('rangeToggle');
      f.to = f.from;
      tier3.querySelector('.substrat-single').value = String(f.from);
      block.classList.remove('invalid');
      singleRow.appendChild(this);
      updatePlot();
    }
  });
  tier3.querySelector('.substrat-from').addEventListener('change', function() {
    f.from = parseInt(this.value);
    const nonCyclic = (f.cycle === 'year' && (f.groupBy === 'day' || f.groupBy === 'week'));
    if (nonCyclic && f.from > f.to) block.classList.add('invalid');
    else block.classList.remove('invalid');
    updatePlot();
  });
  tier3.querySelector('.substrat-to').addEventListener('change', function() {
    f.to = parseInt(this.value);
    const nonCyclic = (f.cycle === 'year' && (f.groupBy === 'day' || f.groupBy === 'week'));
    if (nonCyclic && f.from > f.to) block.classList.add('invalid');
    else block.classList.remove('invalid');
    updatePlot();
  });

  updatePlot();
}

// ── Compare-set summaries ────────────────────────────────────────────────────
// Each set's legend line says what is in it, compressed where a pattern allows:
// grouped by building, numbered rooms folded into ranges ("Bedrooms 1–4"),
// rooms sharing a qualifier kept together ("Bedroom 3–4 (below metal roof)"),
// the sensor type stated once when a building's loggers share it, loggers picked
// from other buildings included, and a note when loggers have no readings in
// the dates on screen.
function cmpRangeText(nums) {
  const u = [...new Set(nums)].sort((a, b) => a - b), out = [];
  for (let i = 0; i < u.length; i++) {
    let j = i;
    while (j + 1 < u.length && u[j + 1] === u[j] + 1) j++;
    out.push(j > i + 1 ? u[i] + '–' + u[j] : j === i + 1 ? u[i] + ', ' + u[j] : String(u[i]));
    i = j;
  }
  return out.join(', ');
}
function cmpPlural(base) { return currentLang === 'en' && !/s$/i.test(base) ? base + 's' : base; }
function cmpSetEntries(cs, isComfort) {
  const m = dataset().meta, out = [];
  for (const id of (isComfort ? cs.selectedRoomLoggers : cs.selectedLoggers)) {
    const b = (m.loggerBuilding && m.loggerBuilding[id]) || (m.isCombined ? '' : state.datasetKey);
    out.push({ds: state.datasetKey, building: b, id, meta: m});
  }
  // Loggers from other buildings are only drawn on the line graph
  if (state.chartType === 'line') {
    for (const k of Object.keys(cs.selectedCrossLoggers || {})) {
      const od = ALL_DATA[k];
      if (!od) continue;
      for (const id of cs.selectedCrossLoggers[k]) out.push({ds: k, building: k, id, meta: od.meta});
    }
  }
  return out;
}
function cmpHasData(e, range) {
  const ds = ALL_DATA[e.ds], s = ds && ds.series && ds.series[e.id];
  return !!(s && s.timestamps && s.timestamps.length && tsRange(s.timestamps, range.start, range.end));
}
// Rooms in one building as compact text: numbered rooms with the same qualifier
// fold into ranges, and the sensor type is always given (once if shared, per
// room group if not), so "Bedrooms 1–4 (Omnisense)" is never mistaken for the
// TinyTags in the same rooms.
function cmpGroupText(list) {
  const src = e => (e.meta.loggerSources && e.meta.loggerSources[e.id]) || '';
  const srcs = [...new Set(list.map(src))].filter(Boolean);
  const shared = srcs.length === 1 ? srcs[0] : '';
  const groups = [], gi = {};
  for (const e of list) {
    const name = lnFrom(e.meta, e.id);
    const mm = name.match(/^(.*?\D)\s*(\d+)(\s.*)?$/);
    let base = name, num = null, qual = '';
    if (mm && mm[1].trim()) { base = mm[1].trim(); num = +mm[2]; qual = mm[3] || ''; }
    const key = base + '|' + qual + '|' + (num === null ? 'n' : 'y');
    if (!gi[key]) { gi[key] = {base, qual, nums: [], srcs: new Set()}; groups.push(gi[key]); }
    if (num !== null) gi[key].nums.push(num);
    gi[key].srcs.add(src(e));
  }
  const txt = groups.map(g => {
    const u = [...new Set(g.nums)];
    let t2 = !u.length ? g.base : u.length === 1 ? g.base + ' ' + u[0] : cmpPlural(g.base) + ' ' + cmpRangeText(u);
    t2 += g.qual;
    if (!shared) { const gs = [...g.srcs].filter(Boolean); if (gs.length) t2 += ' (' + gs.join(' + ') + ')'; }
    return t2;
  });
  let body = txt.length > 4 ? txt.slice(0, 3).join(', ') + ' + ' + (txt.length - 3) + ' ' + t('cmpMore') : txt.join(', ');
  if (shared) body += ' (' + shared + ')';
  return body;
}
function cmpDescribe(entries, range) {
  const order = [], byB = {};
  for (const e of entries) {
    if (!byB[e.building]) { byB[e.building] = []; order.push(e.building); }
    byB[e.building].push(e);
  }
  return order.map(b => {
    const list = byB[b];
    let body = cmpGroupText(list);
    const missing = list.filter(e => !cmpHasData(e, range));
    if (missing.length === list.length) body += ' – ' + t('cmpNoDataDates');
    else if (missing.length) body += ' – ' + t('cmpNoData') + ': ' + cmpGroupText(missing);
    return (b ? t(b) + ' · ' : '') + body;
  }).join(' + ');
}
// Legend lines wrap rather than widen the legend, which squeezes the plot.
// Greedy word wrap that never breaks inside brackets, so "(TinyTag + Omnisense)"
// stays on one line.
function cmpWrap(text, width) {
  width = width || 52;
  if (text.length <= width) return text;
  const words = text.split(' '), out = [];
  let line = '', depth = 0;
  for (const w of words) {
    const canBreak = depth === 0 && line;
    if (canBreak && (line + ' ' + w).length > width) { out.push(line); line = w; }
    else line = line ? line + ' ' + w : w;
    for (const c of w) { if (c === '(') depth++; else if (c === ')') depth = Math.max(0, depth - 1); }
  }
  if (line) out.push(line);
  return out.join('<br>');
}

// Describe what distinguishes each compare set from the others
function describeCompareDiffs() {
  const isComfort = state.chartType === 'comfort';
  const n = state.compareSetCount;
  const sets = state.compareSets.slice(0, n);
  const range = getTimeRange();

  // Gather per-set info
  const infos = sets.map(cs => {
    const entries = cmpSetEntries(cs, isComfort);
    const keys = entries.map(e => e.ds + '|' + e.id).sort();
    const filters = (cs.substratFilters || []).filter(f => f.cycle !== 'none');
    return { entries, keys, filters, combine: cs.substratCombine };
  });

  // Check which aspects differ between sets
  const allSameLoggers = infos.every(info =>
    info.keys.length === infos[0].keys.length && info.keys.every((k, i) => k === infos[0].keys[i]));
  const allSameFilters = infos.every(info => describeFilters(info.filters) === describeFilters(infos[0].filters));

  const descriptions = [];
  for (let si = 0; si < n; si++) {
    const parts = [];
    if (!allSameLoggers) parts.push(infos[si].entries.length ? cmpDescribe(infos[si].entries, range) : t('noLoggers'));
    if (!allSameFilters) parts.push(describeFilters(infos[si].filters) || t('noFilter'));
    descriptions.push(parts.length > 0 ? parts.join(' · ') : '');
  }
  return descriptions;
}

function describeFilters(filters) {
  if (!filters || filters.length === 0) return '';
  const synLabels = [t('lateNight') + ' (00-06)', t('morning') + ' (06-12)', t('afternoon') + ' (12-18)', t('evening') + ' (18-00)'];
  const monthLabels = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const sLabels = seasonLabels();
  const parts = [];
  for (const f of filters) {
    if (f.cycle === 'none') continue;
    if (f.cycle === 'day' && f.groupBy === 'hour') {
      const from = String(f.from).padStart(2, '0') + ':00';
      const to = String(f.to).padStart(2, '0') + ':00';
      parts.push(f.from === f.to ? from : from + '-' + to);
    } else if (f.cycle === 'day' && f.groupBy === 'synoptic') {
      parts.push(f.from === f.to ? synLabels[f.from] : synLabels[f.from] + '-' + synLabels[f.to]);
    } else if (f.cycle === 'year' && f.groupBy === 'month') {
      parts.push(f.from === f.to ? monthLabels[f.from] : monthLabels[f.from] + '-' + monthLabels[f.to]);
    } else if (f.cycle === 'year' && f.groupBy === 'season') {
      parts.push(f.from === f.to ? sLabels[f.from] : sLabels[f.from] + ' to ' + sLabels[f.to]);
    } else if (f.cycle === 'year' && f.groupBy === 'week') {
      parts.push(f.from === f.to ? 'W' + f.from : 'W' + f.from + '-W' + f.to);
    } else if (f.cycle === 'year' && f.groupBy === 'day') {
      parts.push(f.from === f.to ? 'Day ' + f.from : 'Day ' + f.from + '-' + f.to);
    } else if (f.cycle === 'mjo') {
      const phases = [...(f.phases || [])].sort();
      parts.push('MJO ' + (phases.length > 0 ? phases.map(p => MJO_LABELS[p] || ('Ph' + p)).join(', ') : 'none'));
    } else if (f.cycle === 'iod') {
      const phases = [...(f.phases || [])].sort();
      parts.push('IOD ' + (phases.length > 0 ? phases.map(p => IOD_LABELS[p] || ('Ph' + p)).join(', ') : 'none'));
    } else if (f.cycle === 'enso') {
      const phases = [...(f.phases || [])].sort();
      parts.push('ENSO ' + (phases.length > 0 ? phases.map(p => ENSO_LABELS[p] || ('Ph' + p)).join(', ') : 'none'));
    }
  }
  return parts.join(', ');
}

function getCompareIterations() {
  if (!state.compareEnabled) {
    return [{
      selectedLoggers: state.chartType === 'comfort' ? state.selectedRoomLoggers : state.selectedLoggers,
      substratFilters: state.substratFilters,
      substratCombine: state.substratCombine,
      colorMap: dataset().meta.colors,
      setLabel: null,
      setIndex: -1,
    }];
  }
  const m = dataset().meta;
  const isComfort = state.chartType === 'comfort';
  const diffs = describeCompareDiffs();
  // Sidebar: a short summary beside each set heading, so a collapsed set still says what is in it
  const _range = getTimeRange();
  document.querySelectorAll('.cmp-sum').forEach(el => {
    const cs = state.compareSets[+el.dataset.set];
    if (!cs) return;
    const ents = cmpSetEntries(cs, isComfort);
    const txt = ents.length ? cmpDescribe(ents, _range) : t('noLoggers');
    el.textContent = '· ' + txt; el.title = txt;
  });
  const iterations = [];
  for (let si = 0; si < state.compareSetCount; si++) {
    const cs = state.compareSets[si];
    const loggerList = [...(isComfort ? cs.selectedRoomLoggers : cs.selectedLoggers)];
    const shades = compareShades(si, state.compareSetCount, loggerList.length);
    const colorMap = {};
    loggerList.forEach((lid, i) => { colorMap[lid] = shades[i]; });
    const diffDesc = diffs[si] || '';
    const legendName = cmpWrap(COMPARE_SET_NAMES[si] + (diffDesc ? ': ' + diffDesc : ''));
    iterations.push({
      selectedLoggers: isComfort ? cs.selectedRoomLoggers : cs.selectedLoggers,
      selectedCrossLoggers: cs.selectedCrossLoggers || {},
      substratFilters: cs.substratFilters,
      substratCombine: cs.substratCombine,
      colorMap,
      setLabel: COMPARE_SET_NAMES[si],
      setIndex: si,
      legendName,
      baseColor: compareBaseColor(si, state.compareSetCount),
    });
  }
  return iterations;
}

function isOpenMeteo(id) { return id && id.indexOf('(Open-Meteo)') !== -1; }
function isForecast(id) { return id && id.indexOf('Forecast') !== -1 && isOpenMeteo(id); }
const LOGGER_SERIAL = {'tinytag':'759498','32760048_surface':'32760048'};
function displayId(lid) { return LOGGER_SERIAL[lid] || lid; }

// Stull (2011) wet-bulb approximation - accurate to ±0.3°C for tropical conditions
// Valid range: T -20 to 50°C, RH 5 to 99%
function stullWetBulb(T, RH) {
  if (T < -20 || T > 50 || RH < 5) return null;
  if (RH > 99) RH = 99; // sensor saturation artefact - clamp to valid ceiling
  return T * Math.atan(0.151977 * Math.pow(RH + 8.313659, 0.5))
    + Math.atan(T + RH)
    - Math.atan(RH - 1.676331)
    + 0.00391838 * Math.pow(RH, 1.5) * Math.atan(0.023101 * RH)
    - 4.686035;
}

function loggerTooltip(id, m) {
  const src = (m.loggerSources && m.loggerSources[id]) || '';
  let tip = (id === 'govee' || isOpenMeteo(id)) ? src : (src ? `${src} · ${id}` : id);
  const series = dataset().series[id];
  return tip;
}

// ── User config (runtime overrides from data/config.json) ─────────────────────
async function loadUserConfig() {
  try {
    const resp = await fetch('data/config.json', {cache: 'no-cache'});
    if (!resp.ok) return null;
    return await resp.json();
  } catch (e) {
    return null;
  }
}

function applyUserConfig(config) {
  if (!config) return;
  for (const [dsKey, dsCfg] of Object.entries(config)) {
    // config.html edits buildings, never regions, so a building's overrides
    // also have to be applied to every region that contains it - otherwise a
    // logger renamed on House 5 would revert to its default under ARC Tanzania.
    const targets = [dsKey, ...Object.keys(ALL_DATA).filter(
      k => (ALL_DATA[k].meta.members || []).includes(dsKey))];
    for (const target of targets) applyDatasetOverrides(target, dsCfg.loggers || {});
  }
}

function applyDatasetOverrides(dsKey, overrides) {
  const ds = ALL_DATA[dsKey];
  if (!ds) return;
  const meta = ds.meta;
  for (const [lid, ov] of Object.entries(overrides)) {
    if (!meta.loggers.includes(lid)) continue;
    if (ov.name) meta.loggerNames[lid] = ov.name;
    if (ov.section) {
      meta.roomLoggers = (meta.roomLoggers || []).filter(id => id !== lid);
      meta.structuralLoggers = (meta.structuralLoggers || []).filter(id => id !== lid);
      meta.externalLoggers = (meta.externalLoggers || []).filter(id => id !== lid);
      if (ov.section === 'room') meta.roomLoggers.push(lid);
      else if (ov.section === 'structural') meta.structuralLoggers.push(lid);
      else if (ov.section === 'external') meta.externalLoggers.push(lid);
    }
    if (typeof ov.showInComfort === 'boolean') {
      meta.comfortLoggers = (meta.comfortLoggers || []).filter(id => id !== lid);
      if (ov.showInComfort) meta.comfortLoggers.push(lid);
    }
    if (typeof ov.showInLine === 'boolean') {
      meta.lineLoggers = (meta.lineLoggers || [...meta.loggers]).filter(id => id !== lid);
      if (ov.showInLine) meta.lineLoggers.push(lid);
    }
    if (typeof ov.showInHistogram === 'boolean') {
      meta.histogramLoggers = (meta.histogramLoggers || [...meta.loggers]).filter(id => id !== lid);
      if (ov.showInHistogram) meta.histogramLoggers.push(lid);
    }
    if (typeof ov.showInPeriodic === 'boolean') {
      meta.periodicLoggers = (meta.periodicLoggers || [...meta.loggers]).filter(id => id !== lid);
      if (ov.showInPeriodic) meta.periodicLoggers.push(lid);
    }
  }
}

// ── Initialise ────────────────────────────────────────────────────────────────
async function init() {
  // Load runtime user config (logger name/category overrides)
  const userConfig = await loadUserConfig();
  applyUserConfig(userConfig);

  // Populate data freshness notes with stale-data warnings
  const ftDiv = document.getElementById('fetch-time-notes');
  if (ftDiv && (FETCH_TIMES.openmeteo || FETCH_TIMES.omnisense || FETCH_TIMES.omnisense_uk || FETCH_TIMES.cycles)) {
    const DAY_MS = 86400000;
    const df = DATA_FRESHNESS;
    function staleCheck(fetchMs, lastMs, toleranceDays) {
      // Data should extend to at least (fetch_date - toleranceDays days)
      if (!fetchMs || !lastMs) return null;
      const expectedMs = fetchMs - toleranceDays * DAY_MS;
      if (lastMs < expectedMs) {
        const lastDate = toLocalString(lastMs).split(',')[0].trim();
        return `Data only extends to ${lastDate} - expected up to day before last update`;
      }
      return null;
    }
    function cycleStaleCheck(fetchMs) {
      // Check cycle indices have data reasonably close to fetch date
      // MJO is weekly so should be within ~3 weeks of fetch; ENSO/IOD monthly so ~3 months
      if (!fetchMs) return null;
      const issues = [];
      if (df.mjo_last) {
        // Parse "2026-W10" → approximate epoch
        const [y, w] = df.mjo_last.replace('W','').split('-').map(Number);
        const mjoMs = new Date(y, 0, 1 + (w - 1) * 7).getTime();
        if (fetchMs - mjoMs > 21 * DAY_MS) issues.push(`MJO data ends at ${df.mjo_last}`);
      }
      if (df.enso_last) {
        const [y, m] = df.enso_last.split('-').map(Number);
        const ensoMs = new Date(y, m - 1, 15).getTime();
        if (fetchMs - ensoMs > 90 * DAY_MS) issues.push(`ENSO data ends at ${df.enso_last}`);
      }
      if (df.iod_last) {
        const [y, m] = df.iod_last.split('-').map(Number);
        const iodMs = new Date(y, m - 1, 15).getTime();
        if (fetchMs - iodMs > 90 * DAY_MS) issues.push(`IOD data ends at ${df.iod_last}`);
      }
      return issues.length ? issues.join('; ') : null;
    }
    function formatDataDate(ms) {
      if (!ms) return null;
      // Timestamps are UTC ms; display in the active dataset's site-local time
      const d = localDate(ms);
      const day = d.getUTCDate();
      const months = ['January','February','March','April','May','June','July','August','September','October','November','December'];
      const suffix = (day === 1 || day === 21 || day === 31) ? 'st' : (day === 2 || day === 22) ? 'nd' : (day === 3 || day === 23) ? 'rd' : 'th';
      return `${day}${suffix} ${months[d.getUTCMonth()]} ${d.getUTCFullYear()}`;
    }
    function fetchAgeWarn(fetchMs) {
      if (!fetchMs) return null;
      const ageDays = (Date.now() - fetchMs) / DAY_MS;
      if (ageDays <= 2) return null;
      const d = Math.floor(ageDays);
      return `Fetched ${d} day${d !== 1 ? 's' : ''} ago - data may be out of date`;
    }
    const lines = [];
    if (FETCH_TIMES.openmeteo) {
      const warn = staleCheck(df.openmeteo_fetch_ms, df.openmeteo_last_ms, 2) || fetchAgeWarn(df.openmeteo_fetch_ms);
      const warnHtml = warn ? ` <span class="stale-warn" title="${warn}">&#9888;</span>` : '';
      const dataDate = formatDataDate(df.openmeteo_last_ms);
      lines.push(`Open-Meteo last updated: ${dataDate || FETCH_TIMES.openmeteo}${warnHtml}`);
    }
    if (FETCH_TIMES.omnisense) {
      const warn = staleCheck(df.omnisense_fetch_ms, df.omnisense_last_ms, 2) || fetchAgeWarn(df.omnisense_fetch_ms);
      const warnHtml = warn ? ` <span class="stale-warn" title="${warn}">&#9888;</span>` : '';
      const dataDate = formatDataDate(df.omnisense_last_ms);
      lines.push(`Omnisense (Tanzania) last updated: ${dataDate || FETCH_TIMES.omnisense}${warnHtml}`);
    }
    if (FETCH_TIMES.omnisense_uk) {
      // Added by hand, so no staleness warning - it would never stop firing.
      const ukDate = formatDataDate(df.omnisense_uk_last_ms);
      lines.push(`Omnisense (UK) last updated: ${ukDate || FETCH_TIMES.omnisense_uk}`);
    }
    if (FETCH_TIMES.cycles) {
      const warn = cycleStaleCheck(df.openmeteo_fetch_ms || Date.now());
      const warnHtml = warn ? ` <span class="stale-warn" title="${warn}">&#9888;</span>` : '';
      lines.push(`Cycles (ENSO/IOD/MJO) updated: ${FETCH_TIMES.cycles}${warnHtml}`);
    }
    ftDiv.innerHTML = lines.join('<br>');
  }
  setupPickers();
  setupStaticListeners();
  setupStatsSorting();
  loadDataset('house5');
  // Apply saved language preference and mark active button
  const savedLang = localStorage.getItem('arcLang') || 'en';
  if (savedLang !== 'en') setLanguage(savedLang);
  else {
    const menu = document.getElementById('lang-menu');
    if (menu) menu.querySelector('button').classList.add('active');
  }
}

function loadDataset(key) {
  state.datasetKey = key;
  // House 5 is the default, but it is no longer the selector's first option -
  // keep the control in step with the state whichever way the change came.
  const dsSel = document.getElementById('dataset-select');
  if (dsSel && dsSel.value !== key) dsSel.value = key;
  refreshPickers();
  const m = dataset().meta;

  // Reset selections
  // meta.defaultOff lists loggers that are available but start unticked
  const offByDefault = new Set(m.defaultOff || []);
  state.selectedLoggers = new Set((m.lineLoggers || m.loggers).filter(id => !offByDefault.has(id)));
  state.selectedRoomLoggers = new Set(m.roomLoggers);
  // Reinitialize compare sets for new dataset
  initCompareSets();
  if (state.compareEnabled) renderCompareSets();
  state.timeMode = 'all';
  document.getElementById('time-mode').value = 'all';
  ['between-inputs','year-input','month-input','week-input','day-input'].forEach(id =>
    document.getElementById(id).classList.add('hidden'));

  // Rebuild logger checkboxes: External / Structural / Room - each with their own buttons
  const loggerDiv = document.getElementById('logger-checkboxes');
  loggerDiv.innerHTML = '';
  function mkSelBtn(label, onClick, i18nKey) {
    const b = document.createElement('button');
    b.className = 'sel-btn'; b.textContent = label;
    if (i18nKey) b.dataset.i18n = i18nKey;
    b.addEventListener('click', onClick); return b;
  }
  // Generic checkbox + section builder for both line/histogram and comfort sidebars
  const anomRanges = m.anomalousRanges || {};
  const wbEligibleSet = new Set([...(m.externalLoggers || []), ...m.loggers.filter(id => (new Set(m.roomLoggers || [])).has(id))]);
  function addCheckbox(container, stateSet, id, extraLabel, skipWb) {
    const lbl = document.createElement('label');
    lbl.className = 'cb-label';
    lbl.dataset.tooltip = loggerTooltip(id, m);
    const hasAnom = !!anomRanges[id];
    const anomSuffix = hasAnom ? ' <span class="anomalous-warn">&#9888;</span>' : '';
    lbl.innerHTML = `<input type="checkbox" data-logger-id="${id}" ${stateSet.has(id) ? 'checked' : ''}> <span class="cb-swatch" style="background:${m.colors[id]}"></span> <span class="cb-text"><span class="logger-name" data-lid="${id}">${ln(id)}</span>${meteoSuffix(id)}${omniSuffix(m.loggerSources[id] || '')}${extraLabel || ''}${anomSuffix}</span>`;
    lbl.querySelector('input').addEventListener('change', e => {
      e.target.checked ? stateSet.add(id) : stateSet.delete(id);
      if (state.timeMode === 'all') _zoomReset = true; updatePlot();
    });
    if (hasAnom) {
      const warn = lbl.querySelector('.anomalous-warn');
      const tip = document.getElementById('anomalous-fixed-tip');
      const reason = anomRanges[id].reason || 'Anomalous data';
      warn.addEventListener('mouseenter', () => {
        const r = warn.getBoundingClientRect();
        tip.innerHTML = reason + '<div style="margin-top:6px;font-style:italic;color:#d4c8a0;font-size:9px;">Exclude anomalous data in Advanced Settings</div>';
        tip.style.display = 'block';
        let left = r.right + 8;
        if (left + 268 > window.innerWidth - 8) left = r.left - 268;
        tip.style.left = left + 'px';
        tip.style.top = r.top + 'px';
      });
      warn.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
    }
    container.appendChild(lbl);
    // Inject wet bulb sub-checkbox directly below (only in logger-checkboxes, not comfort panel)
    if (!skipWb && wbEligibleSet.has(id)) {
      const color = m.colors[id] || '#999';
      const wbIcon = `<svg width="16" height="10" viewBox="0 0 16 10" style="vertical-align:middle;flex-shrink:0"><line x1="1" y1="5" x2="15" y2="5" stroke="${color}" stroke-width="2" stroke-dasharray="4,2.5"/></svg>`;
      const wbWrap = document.createElement('div');
      wbWrap.className = 'wb-sub-label';
      wbWrap.style.display = state.wetBulbEnabled ? '' : 'none';
      const wbLbl = document.createElement('label');
      wbLbl.className = 'cb-label';
      wbLbl.style.fontSize = '11px';
      wbLbl.innerHTML = `<input type="checkbox" data-wb-logger="${id}" ${state.wetBulbLoggers.has(id) ? 'checked' : ''}> ${wbIcon} <span class="logger-name" data-lid="${id}">${ln(id)}</span> <span class="wb-suffix" style="color:#888">${t('wetBulbSuffix')}</span>`;
      wbLbl.querySelector('input').addEventListener('change', e => {
        e.target.checked ? state.wetBulbLoggers.add(id) : state.wetBulbLoggers.delete(id);
        updatePlot();
      });
      wbWrap.appendChild(wbLbl);
      container.appendChild(wbWrap);
    }
  }
  function addSection(container, stateSet, title, ids, extraBtns, extraLabelFn, sectionKey, skipWb, titleI18nKey) {
    if (ids.length === 0) return;
    const titleEl = document.createElement('div');
    titleEl.className = 'sub-section-title';
    titleEl.textContent = title;
    const _sectionI18nMap = { external: 'sectionExternal', room: 'sectionRoom', structural: 'sectionStructural' };
    const _titleKey = titleI18nKey || _sectionI18nMap[sectionKey];
    if (_titleKey) titleEl.dataset.i18n = _titleKey;
    container.appendChild(titleEl);
    const btnRow = document.createElement('div');
    btnRow.style.cssText = 'display:flex;gap:4px;margin-bottom:4px;flex-wrap:wrap;';
    btnRow.appendChild(mkSelBtn(t('btnAll'), () => {
      ids.forEach(id => {
        stateSet.add(id); container.querySelector(`input[data-logger-id="${id}"]`).checked = true;
        if (state.wetBulbEnabled && wbEligibleSet.has(id)) {
          state.wetBulbLoggers.add(id);
          const wbCb = container.querySelector(`input[data-wb-logger="${id}"]`);
          if (wbCb) wbCb.checked = true;
        }
      });
      if (sectionKey) { state.showSectionAvg[sectionKey] = true; const cb = container.querySelector(`input[data-section-avg="${sectionKey}"]`); if (cb) cb.checked = true; }
      if (state.timeMode === 'all') _zoomReset = true; updatePlot();
    }, 'btnAll'));
    btnRow.appendChild(mkSelBtn(t('btnNone'), () => {
      ids.forEach(id => {
        stateSet.delete(id); container.querySelector(`input[data-logger-id="${id}"]`).checked = false;
        if (state.wetBulbEnabled && wbEligibleSet.has(id)) {
          state.wetBulbLoggers.delete(id);
          const wbCb = container.querySelector(`input[data-wb-logger="${id}"]`);
          if (wbCb) wbCb.checked = false;
        }
      });
      if (sectionKey) { state.showSectionAvg[sectionKey] = false; const cb = container.querySelector(`input[data-section-avg="${sectionKey}"]`); if (cb) cb.checked = false; }
      if (state.timeMode === 'all') _zoomReset = true; updatePlot();
    }, 'btnNone'));
    if (sectionKey) {
      const lockBtn = document.createElement('button');
      lockBtn.className = 'lock-btn';
      lockBtn.dataset.sectionLock = sectionKey;
      lockBtn.style.display = state.chartType === 'periodic' ? 'inline-block' : 'none';
      lockBtn.textContent = t('lockAvg');
      lockBtn.title = 'Lock average: freeze which loggers contribute to this section average';
      lockBtn.addEventListener('click', function() {
        if (state.lockedAvg[sectionKey] !== null) {
          state.lockedAvg[sectionKey] = null;
          this.textContent = t('lockAvg');
          this.classList.remove('locked');
          this.title = 'Lock average: freeze which loggers contribute to this section average';
          const ind = container.querySelector('.lock-indicator[data-lock-ind="' + sectionKey + '"]');
          if (ind) ind.style.display = 'none';
        } else {
          state.lockedAvg[sectionKey] = new Set(ids.filter(id => stateSet.has(id)));
          this.textContent = t('unlockAvg');
          this.classList.add('locked');
          this.title = 'Click to unlock: average will follow checkbox selections again';
          const ind = container.querySelector('.lock-indicator[data-lock-ind="' + sectionKey + '"]');
          if (ind) ind.style.display = 'inline';
        }
        updatePlot();
      });
      btnRow.appendChild(lockBtn);
    }
    if (extraBtns) extraBtns.forEach(b => btnRow.appendChild(b));
    container.appendChild(btnRow);
    // In a region view, loggers of the same name exist in more than one
    // building, so each building's block gets a heading. Loggers shared between
    // buildings (Open-Meteo) carry no building and stay unheaded at the top.
    const buildingOf = m.isCombined ? (m.loggerBuilding || {}) : null;
    let lastBuilding = null;
    ids.forEach(id => {
      if (buildingOf) {
        const b = buildingOf[id] || null;
        if (b && b !== lastBuilding) {
          const bEl = document.createElement('div');
          bEl.className = 'building-sub-title';
          bEl.dataset.i18n = b;
          bEl.textContent = t(b);
          container.appendChild(bEl);
        }
        lastBuilding = b;
      }
      addCheckbox(container, stateSet, id, extraLabelFn ? extraLabelFn(id) : '', skipWb);
    });
  }
  function mkSourceBtns(container, stateSet, ids) {
    const hasTT = ids.some(id => m.loggerSources[id] === 'TinyTag');
    const hasOS = ids.some(id => m.loggerSources[id] === 'Omnisense');
    if (!hasTT || !hasOS) return null;
    function syncWb(id, checked) {
      if (state.wetBulbEnabled && wbEligibleSet.has(id)) {
        checked ? state.wetBulbLoggers.add(id) : state.wetBulbLoggers.delete(id);
        const wbCb = container.querySelector(`input[data-wb-logger="${id}"]`);
        if (wbCb) wbCb.checked = checked;
      }
    }
    return [
      mkSelBtn('TinyTag',  () => { ids.forEach(id => { const is = m.loggerSources[id]==='TinyTag';  is ? stateSet.add(id) : stateSet.delete(id); container.querySelector(`input[data-logger-id="${id}"]`).checked = is; syncWb(id, is); }); if (state.timeMode === 'all') _zoomReset = true; updatePlot(); }),
      mkSelBtn('Omnisense',() => { ids.forEach(id => { const is = m.loggerSources[id]==='Omnisense'; is ? stateSet.add(id) : stateSet.delete(id); container.querySelector(`input[data-logger-id="${id}"]`).checked = is; syncWb(id, is); }); if (state.timeMode === 'all') _zoomReset = true; updatePlot(); }),
    ];
  }
  const extSet   = new Set(m.externalLoggers || []);
  const roomSet  = new Set(m.roomLoggers || []);
  const lineSet  = new Set(m.lineLoggers || m.loggers);
  const midLoggers  = m.loggers.filter(id => !extSet.has(id) && !roomSet.has(id) && lineSet.has(id));
  const roomLoggers = m.loggers.filter(id => !extSet.has(id) &&  roomSet.has(id) && lineSet.has(id));
  const extTTLabel = id => (extSet.has(id) && m.loggerSources[id] === 'TinyTag') ? '<span style="color:#aaa"> (TinyTag)</span>' : '';
  // Section average checkbox helper (only shown in periodic mode)
  const sectionAvgColors = {external: '#1a1a1a', room: '#333399', structural: '#663300'};
  function addSectionAvgCheckbox(container, sectionKey) {
    const lbl = document.createElement('label');
    lbl.className = 'cb-label periodic-avg-cb';
    lbl.style.display = 'none'; // shown only in periodic mode
    const color = sectionAvgColors[sectionKey];
    const isLocked = state.lockedAvg[sectionKey] !== null;
    const avgKey = sectionKey + 'Avg';
    lbl.innerHTML = `<input type="checkbox" data-section-avg="${sectionKey}" ${state.showSectionAvg[sectionKey] ? 'checked' : ''}> <span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:${color};vertical-align:middle"></span> <span data-i18n="${avgKey}">${t(avgKey)}</span><span class="lock-indicator" data-lock-ind="${sectionKey}" style="display:${isLocked ? 'inline' : 'none'}; color:#999; font-size:10px; margin-left:3px;"><svg style="vertical-align:middle" width="8" height="10" viewBox="0 0 8 10"><rect x="0" y="4" width="8" height="6" rx="1" fill="#aaa"/><path d="M2 4V3a2 2 0 0 1 4 0v1" fill="none" stroke="#aaa" stroke-width="1.2"/></svg></span>`;
    lbl.querySelector('input').addEventListener('change', e => {
      state.showSectionAvg[sectionKey] = e.target.checked; updatePlot();
    });
    container.appendChild(lbl);
  }
  // Reset wet bulb logger set; sub-checkboxes are injected by addCheckbox below
  state.wetBulbLoggers = new Set();
  // External section
  if (m.externalLoggers && m.externalLoggers.length > 0) {
    addSection(loggerDiv, state.selectedLoggers, t('sectionExternal'), m.externalLoggers, null, extTTLabel, 'external');
    addSectionAvgCheckbox(loggerDiv, 'external');
    const hr = document.createElement('hr'); hr.className = 'divider'; loggerDiv.appendChild(hr);
  }
  // Room loggers section
  if (roomLoggers.length > 0) {
    addSection(loggerDiv, state.selectedLoggers, t('sectionRoom'), roomLoggers, mkSourceBtns(loggerDiv, state.selectedLoggers, roomLoggers), null, 'room');
    addSectionAvgCheckbox(loggerDiv, 'room');
  }
  // Structural section
  if (midLoggers.length > 0) {
    if (roomLoggers.length > 0) { const hr = document.createElement('hr'); hr.className = 'divider'; loggerDiv.appendChild(hr); }
    addSection(loggerDiv, state.selectedLoggers, t('sectionStructural'), midLoggers, mkSourceBtns(loggerDiv, state.selectedLoggers, midLoggers), null, 'structural');
    addSectionAvgCheckbox(loggerDiv, 'structural');
  }
  if (roomLoggers.length === 0 && midLoggers.length === 0) {
    const allNonExt = m.loggers.filter(id => !extSet.has(id));
    if (allNonExt.length > 0) addSection(loggerDiv, state.selectedLoggers, 'Loggers', allNonExt);
  }

  // Rebuild adaptive comfort logger checkboxes (reuses generic addSection/addCheckbox)
  const roomDiv = document.getElementById('room-logger-checkboxes');
  roomDiv.innerHTML = '';
  const comfortRoomIds = (m.comfortLoggers || m.roomLoggers).filter(id => (m.roomLoggers || []).includes(id));
  const comfortStructIds = (m.comfortLoggers || []).filter(id => (m.structuralLoggers || []).includes(id));
  addSection(roomDiv, state.selectedRoomLoggers, t('sectionRoom'), comfortRoomIds, mkSourceBtns(roomDiv, state.selectedRoomLoggers, comfortRoomIds), null, null, true, 'sectionRoom');
  if (comfortStructIds.length > 0) {
    if (comfortRoomIds.length > 0) { const hr = document.createElement('hr'); hr.className = 'divider'; roomDiv.appendChild(hr); }
    addSection(roomDiv, state.selectedRoomLoggers, t('sectionStructural'), comfortStructIds, mkSourceBtns(roomDiv, state.selectedRoomLoggers, comfortStructIds), null, null, true, 'sectionStructural');
  }

  // Show historic section if data available
  document.getElementById('historic-section').style.display = historicData() ? '' : 'none';

  applyRegionDefaults();

  // Long-Term Mode belongs to datasets that have climate data for their own
  // region. Switching to one that does not must leave the mode, not carry it.
  if (state.historicMode && !historicData()) {
    const hm = document.getElementById('cb-historic-mode');
    if (hm && hm.checked) { hm.checked = false; hm.dispatchEvent(new Event('change', {bubbles: true})); }
    else { state.historicMode = false; }
  }

  // Rebuild time dropdowns
  const ysel = document.getElementById('year-select');
  const ssel = document.getElementById('season-select');
  const mosel = document.getElementById('month-select');
  const wsel = document.getElementById('week-select');
  const dsel = document.getElementById('day-select');
  ysel.innerHTML = ''; ssel.innerHTML = ''; mosel.innerHTML = ''; wsel.innerHTML = ''; dsel.innerHTML = '';

  m.availableYears.forEach(y => ysel.add(new Option(y, y)));
  m.availableSeasons.forEach(({label, year, season}) => ssel.add(new Option(label, `${year}-${season}`)));
  m.availableMonths.forEach(({label, year, month}) => mosel.add(new Option(label, `${year}-${month}`)));
  m.availableWeeks.forEach(({label, year, week}) => wsel.add(new Option(label, `${year}-${week}`)));
  m.availableDays.forEach(({label, ts}) => dsel.add(new Option(label, ts)));

  // Set defaults to last available
  const fmt = ms => new Date(ms).toISOString().slice(0, 10);
  document.getElementById('date-start').value = fmt(m.dateRange.min);
  document.getElementById('date-end').value = fmt(m.dateRange.max);
  state.betweenStart = m.dateRange.min;
  state.betweenEnd = m.dateRange.max;

  // Initialize custom cycle defaults
  const fmtMonth = ms => new Date(ms).toISOString().slice(0, 7);
  document.getElementById('periodic-warnings').innerHTML = '';

  if (m.availableYears.length) {
    state.selectedYear = m.availableYears[m.availableYears.length - 1];
    ysel.value = state.selectedYear;
  }
  if (m.availableSeasons.length) {
    const last = m.availableSeasons[m.availableSeasons.length - 1];
    state.selectedSeason = {year: last.year, season: last.season};
    ssel.value = `${last.year}-${last.season}`;
  }
  if (m.availableMonths.length) {
    const last = m.availableMonths[m.availableMonths.length - 1];
    state.selectedMonth = {year: last.year, month: last.month};
    mosel.value = `${last.year}-${last.month}`;
  }
  if (m.availableWeeks.length) {
    const last = m.availableWeeks[m.availableWeeks.length - 1];
    state.selectedWeek = {year: last.year, week: last.week};
    wsel.value = `${last.year}-${last.week}`;
  }
  if (m.availableDays.length) {
    state.selectedDay = m.availableDays[m.availableDays.length - 1].ts;
    dsel.value = state.selectedDay;
  }

  // Reset comfort stats and gap indicators
  document.getElementById('comfort-overall').textContent = '-';
  document.getElementById('comfort-room-grid').innerHTML = '';
  document.getElementById('comfort-stats').classList.remove('has-gaps');
  document.getElementById('gap-warning').classList.add('hidden');
  document.getElementById('gap-dropdown-wrap').classList.add('hidden');
  document.getElementById('gap-tip').style.display = 'none';
  // Reset histogram stats
  document.getElementById('hist-overall').textContent = '-';
  document.getElementById('hist-room-grid').innerHTML = '';
  document.getElementById('hist-stats-box').classList.remove('has-gaps');
  document.getElementById('hist-gap-warning').classList.add('hidden');
  document.getElementById('hist-gap-dropdown-wrap').classList.add('hidden');
  document.getElementById('hist-gap-tip').style.display = 'none';

  // If already in periodic mode, show periodic-specific UI elements on freshly created checkboxes
  if (state.chartType === 'periodic') {
    document.querySelectorAll('.periodic-avg-cb').forEach(el => { el.style.display = ''; });
    document.querySelectorAll('.lock-btn').forEach(el => { el.style.display = 'inline-block'; });
  }

  // Show/hide anomalous data checkbox and Advanced Settings wrap based on dataset
  const hasAnomalous = dataset().meta.anomalousRanges && Object.keys(dataset().meta.anomalousRanges).length > 0;
  document.getElementById('anomalous-label').style.display = hasAnomalous ? '' : 'none';
  const isLineChart = state.chartType === 'line';
  const showSubstratNow = !isLineChart;
  const isPeriodicChart = state.chartType === 'periodic';
  document.getElementById('advanced-settings-wrap').style.display = (showSubstratNow || hasAnomalous || isLineChart || isPeriodicChart) ? '' : 'none';
  // Show wet bulb toggle in advanced settings only on line/periodic, not in long-term mode
  const _wbOk = (isLineChart || isPeriodicChart) && !state.historicMode;
  document.getElementById('wetbulb-adv-wrap').style.display = _wbOk ? '' : 'none';

  // Update reading count in sidebar footer
  const rcEl = document.getElementById('dataset-reading-count');
  if (rcEl && m.totalReadings) {
    const minDate = new Date(m.dateRange.min).toISOString().slice(0, 10);
    const maxDate = new Date(m.dateRange.max).toISOString().slice(0, 10);
    rcEl.textContent = m.totalReadings + ' readings, ' + minDate + ' to ' + maxDate;
  }

  updatePlot();
}

// ── Default-reset helpers ──────────────────────────────────────────────────────
function resetTimeMode() {
  state.timeMode = 'all';
  document.getElementById('time-mode').value = 'all';
  ['between-inputs','year-input','month-input','week-input','day-input'].forEach(id =>
    document.getElementById(id).classList.add('hidden'));
}

function resetMetrics() {
  state.selectedMetrics = new Set(['temperature', 'humidity']);
  document.getElementById('cb-temperature').checked = true;
  document.getElementById('cb-humidity').checked = true;
}

function resetLineDefaults() {
  const m = dataset().meta;

  // Loggers: Open-Meteo only in historic mode, all line loggers otherwise
  state.selectedLoggers.clear();
  if (state.historicMode) {
    m.loggers.forEach(lid => { if (isOpenMeteo(lid)) state.selectedLoggers.add(lid); });
  } else {
    (m.lineLoggers || m.loggers).forEach(id => state.selectedLoggers.add(id));
  }
  document.getElementById('logger-checkboxes').querySelectorAll('input[data-logger-id]').forEach(cb => {
    cb.checked = state.selectedLoggers.has(cb.dataset.loggerId);
  });

  // Metrics
  if (state.historicMode) {
    state.selectedMetrics = new Set(['temperature']);
    document.getElementById('cb-temperature').checked = true;
    document.getElementById('cb-humidity').checked = false;
    document.getElementById('humidity-label').style.display = 'none';
  } else {
    resetMetrics();
    document.getElementById('humidity-label').style.display = '';
  }

  // Time
  resetTimeMode();

  // Options
  if (state.historicMode) {
    state.showThreshold = false;
    document.getElementById('cb-threshold').checked = false;
    state.showSeasonLines = false;
    document.getElementById('cb-seasons').checked = false;
    if (state.chartType !== 'histogram') {
      document.getElementById('line-options-section').style.display = 'none';
      document.getElementById('line-options-divider').style.display = 'none';
    }
    // Reset historic series to all checked
    state.selectedHistoricSeries = new Set();
    if (historicData()) {
      historicData().series.forEach(s => state.selectedHistoricSeries.add(s.id));
    }
    document.getElementById('historic-series-checkboxes').querySelectorAll('input[type=checkbox]').forEach(cb => {
      cb.checked = true;
    });
  } else {
    state.showThreshold = !!thresholdBand();
    document.getElementById('cb-threshold').checked = state.showThreshold;
    state.showSeasonLines = true;
    document.getElementById('cb-seasons').checked = true;
    document.getElementById('line-options-section').style.display = '';
    document.getElementById('line-options-divider').style.display = '';
    state.selectedHistoricSeries = new Set();
    document.getElementById('cb-historic-mode').checked = false;
    document.getElementById('historic-series-checkboxes').style.display = 'none';
    document.getElementById('historic-series-checkboxes').innerHTML = '';
  }

  // Periodic settings
  state.periodCycle = 'day';
  state.periodGroupBy = 'hour';
  document.getElementById('natural-cycles').value = 'day';
  document.getElementById('period-group-by').value = 'hour';
  const ncTip = document.getElementById('natural-cycles-tip');
  if (ncTip) { ncTip.style.display = 'none'; ncTip.innerHTML = ''; }
  const ncInfo = document.getElementById('natural-cycles-info');
  if (ncInfo) ncInfo.style.display = 'none';

  // Histogram settings
  state.histogramBarmode = 'stack';
  document.getElementById('histogram-barmode').value = 'stack';

  // Summary statistics settings
  state.statsSortKey = null;
  state.statsSortDir = 'desc';
  state.selectedMetrics.delete('delta');
  document.getElementById('cb-delta').checked = false;

  // Section averages: all on, all unlocked
  state.showSectionAvg = {external: true, room: true, structural: true};
  state.lockedAvg = {external: null, room: null, structural: null};
  document.querySelectorAll('input[data-section-avg]').forEach(cb => { cb.checked = true; });
  document.querySelectorAll('[data-section-lock]').forEach(btn => {
    btn.textContent = t('lockAvg');
    btn.classList.remove('locked');
    btn.title = 'Lock average: freeze which loggers contribute to this section average';
  });
  document.querySelectorAll('.lock-indicator').forEach(el => { el.style.display = 'none'; });

  // Substratification: clear all filters and collapse
  state.substratFilters = [];
  state.substratCombine = 'all';
  document.getElementById('substrat-filters').innerHTML = '';
  document.querySelectorAll('input[name="substrat-combine"]').forEach(r => { r.checked = r.value === 'all'; });
  const advBody2 = document.getElementById('advanced-settings-body');
  advBody2.dataset.open = '0';
  advBody2.style.display = 'none';
  document.getElementById('advanced-settings-arrow').classList.remove('open');

  // Wet bulb: reset master toggle and all per-logger selections
  state.wetBulbEnabled = false;
  state.wetBulbLoggers = new Set();
  document.getElementById('cb-wetbulb').checked = false;
  document.querySelectorAll('.wb-sub-label').forEach(el => { el.style.display = 'none'; });
  document.querySelectorAll('input[data-wb-logger]').forEach(cb => { cb.checked = false; });

  updatePlot();
}

// The overheating threshold is regional, so the control shows the region's own
// numbers and disappears entirely where no threshold is defined - a checkbox
// offering "32-35 C" against UK data would be worse than no checkbox at all.
// Settings whose correct default depends on the region: the comfort band and
// the overheating threshold. These must be applied on every dataset change, not
// only when "Reset to default" is pressed - resetComfortDefaults() is wired to
// that button alone and does not run on a dataset switch.
function applyRegionDefaults() {
  // Vellei humidity model for Tanzania, ASHRAE 55 80% for the UK
  const defaultModel = (dataset().meta.comfortModel) || 'rh_gt_60';
  state.comfortModel = defaultModel;
  const sel = document.getElementById('comfort-model');
  if (sel) sel.value = defaultModel;
  syncComfortShowBoth();
  syncThresholdControl();
  syncHeatingCaveat();
}

// ASHRAE 55 criterion (a) requires that no heating is in operation. Nothing
// records heating status at any site, so where it cannot be ruled out the
// requirement is flagged instead of being quietly treated as satisfied.
function syncHeatingCaveat() {
  const el = document.getElementById('comfort-heating-caveat');
  if (!el) return;
  const unverified = !!(dataset().meta && dataset().meta.heatingUnverified);
  el.style.display = unverified ? '' : 'none';
  if (unverified) el.textContent = t('comfortHeatingNote');
}

function syncThresholdControl() {
  const band = thresholdBand();
  const wrap = document.getElementById('cb-threshold-label');
  const text = document.getElementById('cb-threshold-text');
  const cb = document.getElementById('cb-threshold');
  if (!wrap || !text || !cb) return;
  wrap.style.display = band ? '' : 'none';
  if (band) text.textContent = thresholdLabel();
  else { cb.checked = false; state.showThreshold = false; }
}

function resetComfortDefaults() {
  const m = dataset().meta;
  state.selectedRoomLoggers.clear();
  (m.roomLoggers || []).forEach(id => state.selectedRoomLoggers.add(id));
  document.getElementById('room-logger-checkboxes').querySelectorAll('input[data-logger-id]').forEach(cb => {
    cb.checked = state.selectedRoomLoggers.has(cb.dataset.loggerId);
  });
  applyRegionDefaults();
  state.comfortPctMode = 'below_upper';
  document.getElementById('comfort-pct-mode').value = 'below_upper';
  state.comfortAirSpeed = '0.3';
  document.getElementById('comfort-airspeed').value = '0.3';
  state.comfortShowBoth = false;
  document.getElementById('cb-comfort-showboth').checked = false;
  syncComfortShowBoth();
  resetMetrics();
  resetTimeMode();
  updatePlot();
}

// ── Static event listeners (survive dataset changes) ──────────────────────────
// ── PNG watermark (SVG DOM injection) ─────────────────────────────────────────
function injectSVGWatermark(doc, svgW, svgH, opacity) {
  if (!LOGO_B64) return;
  const ns = 'http://www.w3.org/2000/svg';
  const root = doc.querySelector('.infolayer') || doc.documentElement;
  const logoH = 40, logoW = Math.round(logoH * LOGO_ASPECT);
  const textSize = 9, lineH = 14;
  const leftMargin = 12, rightMargin = 12, bottomEdge = 10, topEdge = 12;
  const line1 = 'Graph generated by ARC (Architecture for Resilient Communities).';
  const line2 = 'Find out more about what we do at actionresearchprojects.net.';
  const logoX = leftMargin, logoY = topEdge;
  const txt2Y = svgH - bottomEdge, txt1Y = txt2Y - lineH;

  const imgEl = doc.createElementNS(ns, 'image');
  imgEl.setAttribute('href', LOGO_B64);
  imgEl.setAttribute('x', String(logoX));
  imgEl.setAttribute('y', String(logoY));
  imgEl.setAttribute('width', String(logoW));
  imgEl.setAttribute('height', String(logoH));
  imgEl.setAttribute('opacity', String(opacity));
  root.appendChild(imgEl);

  function mkTxt(y, content) {
    const el = doc.createElementNS(ns, 'text');
    el.setAttribute('x', String(svgW - rightMargin));
    el.setAttribute('y', String(y));
    el.setAttribute('text-anchor', 'end');
    el.setAttribute('dominant-baseline', 'auto');
    el.setAttribute('font-family', 'Ubuntu, sans-serif');
    el.setAttribute('font-size', String(textSize));
    el.setAttribute('fill', '#555');
    el.setAttribute('opacity', String(opacity));
    el.textContent = content;
    return el;
  }
  root.appendChild(mkTxt(txt1Y, line1));
  root.appendChild(mkTxt(txt2Y, line2));
}

// ── SVG → canvas → PNG helper ─────────────────────────────────────────────────
function svgToCanvas(svgStr, W, H, scale) {
  return new Promise((resolve, reject) => {
    const canvas = document.createElement('canvas');
    canvas.width = W * scale; canvas.height = H * scale;
    const ctx = canvas.getContext('2d');
    ctx.scale(scale, scale);
    const img = new Image();
    img.onload = () => { ctx.drawImage(img, 0, 0, W, H); resolve(canvas); };
    img.onerror = reject;
    img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svgStr);
  });
}

// ── Chart data export ────────────────────────────────────────────────────────
// Exports exactly what is plotted right now, for the period currently selected.
// Reads the traces back off the chart element rather than from any particular
// render function, so it stays correct for every chart type.
//
// CSV and XLSX are both produced from the same array of rows, so the two
// formats cannot drift apart.

// Format values for export: Date objects → 'YYYY-MM-DD HH:mm:ss', others pass through.
function fmtExportVal(v) {
  if (v instanceof Date && !isNaN(v)) {
    const p = n => String(n).padStart(2, '0');
    return v.getFullYear() + '-' + p(v.getMonth() + 1) + '-' + p(v.getDate()) + ' ' +
           p(v.getHours()) + ':' + p(v.getMinutes()) + ':' + p(v.getSeconds());
  }
  return v;
}

function csvField(v) {
  const s = String(v == null ? '' : v);
  return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}

function rowsToCsv(rows) {
  return rows.map(r => r.map(csvField).join(',')).join('\n');
}

function axisLabelText(ax) {
  const tt = ax && ax.title;
  const s = typeof tt === 'string' ? tt : (tt && tt.text) || '';
  return s.replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();
}

// Legend entries are drawn as traces holding a single null point, and threshold
// bands carry no data worth exporting.
function visibleDataTraces(traces) {
  return traces.filter(tr => {
    if (tr.visible === false || tr.visible === 'legendonly') return false;
    if (tr.type === 'table') return false;
    const n = Math.max((tr.x && tr.x.length) || 0, (tr.y && tr.y.length) || 0);
    if (n === 0) return false;
    const xNull = !tr.x || tr.x.every(v => v == null);
    const yNull = !tr.y || tr.y.every(v => v == null);
    if (xNull && yNull) return false;
    return true;
  });
}

// The plotted data as an array of rows. Returns null when nothing is plotted.
function chartExportRows() {
  const el = document.getElementById('chart');
  const traces = visibleDataTraces((el && el.data) || []);
  const layout = (el && el.layout) || {};
  if (traces.length === 0) return null;

  const xLabel = axisLabelText(layout.xaxis) || 'X';
  const yLabel = axisLabelText(layout.yaxis) || 'Value';
  const names = traces.map((tr, i) => {
    let n = (tr.name ? String(tr.name).replace(/<[^>]*>/g, '').trim() : '') || ('Series ' + (i + 1));
    const u = tr.meta && tr.meta.unit;
    if (u) n += ' (' + u + ')';
    const lid = tr.meta && tr.meta.loggerId;
    if (lid) n += ' [' + lid + ']';
    return n;
  });

  const rows = [];
  const titleEl = document.getElementById('bar-title');
  if (titleEl && titleEl.textContent) rows.push([titleEl.textContent]);
  rows.push(['Exported', new Date().toISOString().slice(0, 16).replace('T', ' ') + ' UTC']);
  rows.push([]);

  // A shared x-axis (timestamps, categories) pivots into one column per series,
  // which is what a spreadsheet wants. Scatter and histogram data have no shared
  // x, so those fall back to one row per point.
  const canPivot = traces.every(tr =>
    tr.x && tr.y && tr.x.length === tr.y.length && tr.x.every(v => v == null || typeof v === 'string' || v instanceof Date));

  if (canPivot) {
    const pivot = new Map();
    traces.forEach((tr, ti) => {
      for (let i = 0; i < tr.x.length; i++) {
        const k = fmtExportVal(tr.x[i]);
        if (k == null) continue;
        let row = pivot.get(k);
        if (!row) { row = new Array(traces.length).fill(''); pivot.set(k, row); }
        row[ti] = tr.y[i] == null ? '' : fmtExportVal(tr.y[i]);
      }
    });
    let keys = [...pivot.keys()];
    // Timestamps sort chronologically; category axes keep the plotted order.
    if (keys.every(k => !isNaN(Date.parse(k)))) keys.sort((a, b) => Date.parse(a) - Date.parse(b));
    rows.push([xLabel, ...names]);
    for (const k of keys) rows.push([k, ...pivot.get(k)]);
  } else {
    rows.push(['Series', xLabel, yLabel]);
    traces.forEach((tr, ti) => {
      const n = Math.max((tr.x && tr.x.length) || 0, (tr.y && tr.y.length) || 0);
      for (let i = 0; i < n; i++) {
        const xv = tr.x ? fmtExportVal(tr.x[i]) : '';
        const yv = tr.y ? fmtExportVal(tr.y[i]) : '';
        if (xv == null && yv == null) continue;
        rows.push([names[ti], xv == null ? '' : xv, yv == null ? '' : yv]);
      }
    });
  }
  return rows;
}

// ── XLSX writing ─────────────────────────────────────────────────────────────
// An .xlsx file is a ZIP of XML parts. Both are written here by hand, because
// the dashboards are single self-contained pages that cannot pull in a library.

function xmlEsc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                  .replace(/"/g, '&quot;').replace(/'/g, '&apos;')
                  // Control characters are not legal in XML 1.0 and corrupt the file.
                  .replace(/[\x00-\x08\x0B\x0C\x0E-\x1F]/g, '');
}

// 0 -> A, 25 -> Z, 26 -> AA. Needed because a wide export runs past column Z.
function colRef(n) {
  let s = '';
  n += 1;
  while (n > 0) { const r = (n - 1) % 26; s = String.fromCharCode(65 + r) + s; n = (n - r - 1) / 26; }
  return s;
}

// Values that are numbers, or strings that are wholly numeric, become real
// numeric cells so a spreadsheet can sort and chart them.
function isNumericCell(v) {
  if (typeof v === 'number') return isFinite(v);
  if (typeof v !== 'string' || v.trim() === '') return false;
  return /^-?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$/.test(v.trim());
}

function sheetXml(rows) {
  const parts = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'];
  rows.forEach((row, ri) => {
    const r = ri + 1;
    let cells = '';
    row.forEach((v, ci) => {
      if (v == null || v === '') return;          // sparse rows are legal and smaller
      const ref = colRef(ci) + r;
      if (isNumericCell(v)) cells += `<c r="${ref}"><v>${Number(v)}</v></c>`;
      else cells += `<c r="${ref}" t="inlineStr"><is><t xml:space="preserve">${xmlEsc(v)}</t></is></c>`;
    });
    parts.push(`<row r="${r}">${cells}</row>`);
  });
  parts.push('</sheetData></worksheet>');
  return parts.join('');
}

const _XLSX_PARTS = {
  '[Content_Types].xml':
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    + '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    + '<Default Extension="xml" ContentType="application/xml"/>'
    + '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    + '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    + '</Types>',
  '_rels/.rels':
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    + '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
    + '</Relationships>',
  'xl/_rels/workbook.xml.rels':
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    + '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
    + '</Relationships>',
};

function workbookXml(sheetName) {
  return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    + '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    + ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    + `<sheets><sheet name="${xmlEsc(sheetName)}" sheetId="1" r:id="rId1"/></sheets></workbook>`;
}

let _crcTable = null;
function crc32(bytes) {
  if (!_crcTable) {
    _crcTable = new Int32Array(256);
    for (let i = 0; i < 256; i++) {
      let c = i;
      for (let k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
      _crcTable[i] = c;
    }
  }
  let c = -1;
  for (let i = 0; i < bytes.length; i++) c = (c >>> 8) ^ _crcTable[(c ^ bytes[i]) & 0xFF];
  return (c ^ -1) >>> 0;
}

// Raw DEFLATE via the platform, when it offers it. A wide "All time" export runs
// to tens of megabytes as XML, so this matters. Falls back to storing the parts
// uncompressed, which is still a valid ZIP.
async function deflateRaw(bytes) {
  if (typeof CompressionStream === 'undefined') return null;
  try {
    const stream = new Blob([bytes]).stream().pipeThrough(new CompressionStream('deflate-raw'));
    const out = new Uint8Array(await new Response(stream).arrayBuffer());
    return out.length < bytes.length ? out : null;
  } catch (e) { return null; }
}

async function zipBytes(files) {
  const enc = new TextEncoder();
  const chunks = [], central = [];
  let offset = 0;
  const u16 = v => [v & 0xFF, (v >>> 8) & 0xFF];
  const u32 = v => [v & 0xFF, (v >>> 8) & 0xFF, (v >>> 16) & 0xFF, (v >>> 24) & 0xFF];

  for (const f of files) {
    const nameBytes = enc.encode(f.name);
    const raw = enc.encode(f.data);
    const crc = crc32(raw);
    const deflated = await deflateRaw(raw);
    const body = deflated || raw;
    const method = deflated ? 8 : 0;
    const header = [...u32(0x04034b50), ...u16(20), ...u16(0), ...u16(method),
      ...u16(0), ...u16(0),                       // DOS time/date, left at zero
      ...u32(crc), ...u32(body.length), ...u32(raw.length),
      ...u16(nameBytes.length), ...u16(0)];
    chunks.push(Uint8Array.from(header), nameBytes, body);
    central.push({name: nameBytes, crc, csize: body.length, usize: raw.length, offset, method});
    offset += header.length + nameBytes.length + body.length;
  }

  const cdStart = offset;
  for (const e of central) {
    const rec = [...u32(0x02014b50), ...u16(20), ...u16(20), ...u16(0), ...u16(e.method),
      ...u16(0), ...u16(0), ...u32(e.crc), ...u32(e.csize), ...u32(e.usize),
      ...u16(e.name.length), ...u16(0), ...u16(0), ...u16(0), ...u16(0),
      ...u32(0), ...u32(e.offset)];
    chunks.push(Uint8Array.from(rec), e.name);
    offset += rec.length + e.name.length;
  }
  chunks.push(Uint8Array.from([...u32(0x06054b50), ...u16(0), ...u16(0),
    ...u16(central.length), ...u16(central.length),
    ...u32(offset - cdStart), ...u32(cdStart), ...u16(0)]));

  const total = chunks.reduce((a, c) => a + c.length, 0);
  const out = new Uint8Array(total);
  let p = 0;
  for (const c of chunks) { out.set(c, p); p += c.length; }
  return out;
}

async function rowsToXlsx(rows, sheetName) {
  const files = Object.entries(_XLSX_PARTS).map(([name, data]) => ({name, data}));
  files.push({name: 'xl/workbook.xml', data: workbookXml(sheetName || 'Data')});
  files.push({name: 'xl/worksheets/sheet1.xml', data: sheetXml(rows)});
  return zipBytes(files);
}

// ── Download plumbing ────────────────────────────────────────────────────────

function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = filename;
  document.body.appendChild(a); a.click(); document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function triggerCsvDownload(text, filename) {
  // BOM so Excel reads the degree and delta symbols as UTF-8.
  triggerDownload(new Blob(['﻿' + text], {type: 'text/csv;charset=utf-8;'}), filename);
}

async function triggerXlsxDownload(rows, sheetName, filename) {
  const bytes = await rowsToXlsx(rows, sheetName);
  triggerDownload(new Blob([bytes], {
    type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}), filename);
}

// The title bar already names the dataset, chart and period, which makes it the
// natural basis for the filename.
function exportFilename(ext) {
  const titleEl = document.getElementById('bar-title');
  const slug = s => s.replace(/[^a-zA-Z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 90);
  const base = titleEl && titleEl.textContent ? slug(titleEl.textContent) : 'chart';
  const n = new Date(), p = v => String(v).padStart(2, '0');
  const ts = `${n.getFullYear()}${p(n.getMonth() + 1)}${p(n.getDate())}_${p(n.getHours())}${p(n.getMinutes())}`;
  return `ARC_${base}_${ts}.${ext}`;
}

function exportChartCsv() {
  const rows = chartExportRows();
  if (!rows) return;
  triggerCsvDownload(rowsToCsv(rows), exportFilename('csv'));
}

function exportChartXlsx() {
  const rows = chartExportRows();
  if (!rows) return;
  triggerXlsxDownload(rows, 'Chart data', exportFilename('xlsx'));
}

// The statistics view is a table, not a plotted figure, so it exports the table
// it is showing rather than the (empty) chart element.
function exportCurrentCsv() {
  if (state.chartType === 'beta-stats') { downloadStatsCsv(); return; }
  exportChartCsv();
}

function exportCurrentXlsx() {
  if (state.chartType === 'beta-stats') { downloadStatsXlsx(); return; }
  exportChartXlsx();
}

function setupStaticListeners() {
  // Export menu: acts on selection, then returns to its placeholder label.
  document.getElementById('download-menu').addEventListener('change', e => {
    const choice = e.target.value;
    e.target.selectedIndex = 0;
    if (choice === 'png') downloadChartPng();
    else if (choice === 'csv') exportCurrentCsv();
    else if (choice === 'xlsx') exportCurrentXlsx();
  });

  document.getElementById('reset-line-btn').addEventListener('click', resetLineDefaults);
  document.getElementById('logger-register-btn').addEventListener('click', () => {
    const n = new Date(), p = v => String(v).padStart(2, '0');
    triggerCsvDownload(LOGGER_REGISTER_CSV,
      `ARC_logger_register_${n.getFullYear()}${p(n.getMonth() + 1)}${p(n.getDate())}.csv`);
  });
  document.getElementById('reset-comfort-btn').addEventListener('click', resetComfortDefaults);

  // The default band is a Vellei model, which has no 90% variant, so the
  // nested-band toggle starts hidden.
  syncComfortShowBoth();

  // Close language menu on click outside
  document.addEventListener('click', e => {
    const wrap = document.getElementById('lang-wrap');
    const menu = document.getElementById('lang-menu');
    if (menu && wrap && !wrap.contains(e.target)) menu.classList.remove('open');
  });

  // Substratification combine logic
  document.querySelectorAll('input[name="substrat-combine"]').forEach(r => {
    r.addEventListener('change', () => { state.substratCombine = r.value; updatePlot(); });
  });

  document.getElementById('dataset-select').addEventListener('change', e => {
    loadDataset(e.target.value);
  });

  function handleChartTypeChange(newType) {
    const prevType = state.chartType;
    state.chartType = newType;
    // Show/hide beta sub-dropdown and style main dropdown
    const betaSel = document.getElementById('beta-chart-type');
    const mainSel = document.getElementById('chart-type');
    if (newType.startsWith('beta-') || newType === 'beta') {
      setPickerVisible('beta-chart-type', true);
      mainSel.value = 'beta';
      if (newType === 'beta') { state.chartType = betaSel.value; }
    } else {
      setPickerVisible('beta-chart-type', false);
    }
    // mainSel.value may have been set programmatically just now, which fires no
    // change event, so the menus are refreshed explicitly.
    refreshPickers();
    const isLine = state.chartType === 'line';
    const isHistogram = state.chartType === 'histogram';
    const isComfort = state.chartType === 'comfort';
    const isPeriodic = state.chartType === 'periodic';
    const isBeta = state.chartType.startsWith('beta-');
    // Summary statistics is the one beta view driven by logger selection, so it
    // keeps the logger checkboxes that the other beta views hide.
    const isStats = state.chartType === 'beta-stats';
    const m = dataset().meta;
    const syncRoomSet = new Set(m.roomLoggers || []);
    // Sync selections between line/histogram ↔ adaptive comfort (room loggers only; structural defaults off)
    if (prevType === 'comfort' && !isComfort) {
      // Leaving comfort → push room logger comfort selections back into selectedLoggers
      for (const id of syncRoomSet) {
        state.selectedRoomLoggers.has(id) ? state.selectedLoggers.add(id) : state.selectedLoggers.delete(id);
      }
      // Update line-controls checkboxes to match
      document.getElementById('logger-checkboxes').querySelectorAll('input[data-logger-id]').forEach(cb => {
        cb.checked = state.selectedLoggers.has(cb.dataset.loggerId);
      });
    } else if (isComfort && prevType !== 'comfort') {
      // Entering comfort → push line logger selections into selectedRoomLoggers (room loggers only)
      for (const id of syncRoomSet) {
        state.selectedLoggers.has(id) ? state.selectedRoomLoggers.add(id) : state.selectedRoomLoggers.delete(id);
      }
      // Update comfort checkboxes to match
      document.getElementById('room-logger-checkboxes').querySelectorAll('input[data-logger-id]').forEach(cb => {
        cb.checked = state.selectedRoomLoggers.has(cb.dataset.loggerId);
      });
    }
    document.getElementById('line-controls').classList.toggle('hidden', isComfort || (isBeta && !isStats));
    document.getElementById('comfort-controls').classList.toggle('hidden', !isComfort);
    document.getElementById('histogram-stats').classList.toggle('hidden', !isHistogram);
    // Summary statistics takes its variables from the Metrics checkboxes rather
    // than a dropdown of its own, and adds difference-from-external there.
    document.getElementById('delta-label').style.display = isStats ? '' : 'none';
    // The statistics view has no plotted figure to render, so PNG drops out of
    // the export menu and CSV exports the table instead.
    const pngOpt = document.querySelector('#download-menu option[value="png"]');
    if (pngOpt) pngOpt.style.display = isStats ? 'none' : '';
    document.getElementById('chart').style.display = isStats ? 'none' : '';
    document.getElementById('stats-table-container').style.display = isStats ? '' : 'none';
    if (!isStats) { state.statsSortKey = null; }
    if (!isPeriodic) document.getElementById('periodic-completeness').classList.add('hidden');
    document.getElementById('periodic-options').style.display = isPeriodic ? '' : 'none';
    document.getElementById('periodic-divider').style.display = isPeriodic ? '' : 'none';
    document.getElementById('histogram-options').style.display = isHistogram ? '' : 'none';
    document.getElementById('histogram-options-divider').style.display = isHistogram ? '' : 'none';
    // Advanced Settings for all chart types; substrat controls hidden on line graph
    const advWrap = document.getElementById('advanced-settings-wrap');
    const showSubstrat = isPeriodic || isHistogram || isComfort;
    if (isComfort) {
      const comfortCtrl = document.getElementById('comfort-controls');
      comfortCtrl.insertBefore(advWrap, comfortCtrl.children[0]);
    } else {
      const anchor = document.getElementById('histogram-options-divider');
      anchor.parentNode.insertBefore(advWrap, anchor.nextSibling);
    }
    const hasAnomalousData = dataset().meta.anomalousRanges && Object.keys(dataset().meta.anomalousRanges).length > 0;
    advWrap.style.display = isBeta ? 'none' : ''; // hide advanced settings for beta charts
    document.querySelectorAll('.substrat-only').forEach(el => { el.style.display = (showSubstrat && !state.compareEnabled) ? '' : 'none'; });
    const advBody = document.getElementById('advanced-settings-body');
    advBody.style.display = (advBody.dataset.open === '1') ? 'block' : 'none';
    if (!showSubstrat) {
      state.substratFilters = [];
      document.getElementById('substrat-filters').innerHTML = '';
    }
    document.querySelectorAll('.periodic-avg-cb').forEach(el => { el.style.display = isPeriodic ? '' : 'none'; });
    document.querySelectorAll('.lock-btn').forEach(el => { el.style.display = isPeriodic ? 'inline-block' : 'none'; });
    if (isBeta) {
      // Beta charts: show line-controls for logger selection, hide irrelevant sidebar controls
      document.getElementById('line-controls').classList.remove('hidden');
      document.getElementById('line-options-section').style.display = 'none';
      document.getElementById('line-options-divider').style.display = 'none';
      if (historicData()) document.getElementById('historic-section').style.display = 'none';
      document.getElementById('humidity-label').style.display = isStats ? '' : 'none';
      document.getElementById('cb-threshold').parentElement.style.display = 'none';
      document.getElementById('cb-seasons').parentElement.style.display = 'none';
      // Hide external logger checkboxes; show room loggers (+ structural for data quality)
      const _m = dataset().meta;
      const _roomSet = new Set(_m.roomLoggers || []);
      const _structSet = new Set(_m.structuralLoggers || []);
      const _isQuality = state.chartType === 'beta-quality';
      const loggerDiv = document.getElementById('logger-checkboxes');
      // First reset all children to visible, then apply filter
      for (const c of loggerDiv.children) { c.style.display = ''; }
      let inVisibleSection = false;
      for (const child of Array.from(loggerDiv.children)) {
        if (child.classList && child.classList.contains('sub-section-title')) {
          let sib = child.nextElementSibling;
          let sectionVisible = false;
          while (sib && !sib.classList.contains('sub-section-title')) {
            const cb = sib.querySelector && sib.querySelector('input[data-logger-id]');
            if (cb) {
              const lid = cb.dataset.loggerId;
              // Summary statistics reports on every group, so it keeps them all.
              sectionVisible = isStats || _roomSet.has(lid) || (_isQuality && _structSet.has(lid));
              break;
            }
            sib = sib.nextElementSibling;
          }
          inVisibleSection = sectionVisible;
          child.style.display = inVisibleSection ? '' : 'none';
        } else {
          child.style.display = inVisibleSection ? '' : 'none';
        }
      }
    } else {
      // Non-beta: ensure all logger sections are visible
      const loggerDiv = document.getElementById('logger-checkboxes');
      for (const child of loggerDiv.children) { child.style.display = ''; }
    }
    // Re-apply controls whose visibility was clobbered by the display reset above
    const _loggerDiv = document.getElementById('logger-checkboxes');
    _loggerDiv.querySelectorAll('.periodic-avg-cb').forEach(el => { el.style.display = isPeriodic ? '' : 'none'; });
    _loggerDiv.querySelectorAll('.lock-btn').forEach(el => { el.style.display = isPeriodic ? 'inline-block' : 'none'; });
    if (!state.wetBulbEnabled) _loggerDiv.querySelectorAll('.wb-sub-label').forEach(el => { el.style.display = 'none'; });
    if (isBeta) {
      // already handled above
    } else if (isPeriodic) {
      document.getElementById('line-options-section').style.display = state.periodCycle === 'year' ? '' : 'none';
      document.getElementById('line-options-divider').style.display = state.periodCycle === 'year' ? '' : 'none';
      if (historicData()) document.getElementById('historic-section').style.display = 'none';
      document.getElementById('humidity-label').style.display = '';
      document.getElementById('cb-threshold').parentElement.style.display = 'none';
      document.getElementById('cb-seasons').parentElement.style.display = state.periodCycle === 'year' ? '' : 'none';
    } else if (isHistogram) {
      // Show options but hide season lines checkbox (not applicable to histogram)
      document.getElementById('line-options-section').style.display = '';
      document.getElementById('line-options-divider').style.display = '';
      document.getElementById('cb-threshold').parentElement.style.display = thresholdBand() ? '' : 'none';
      document.getElementById('cb-seasons').parentElement.style.display = 'none';
      if (historicData()) document.getElementById('historic-section').style.display = '';
      if (state.historicMode) {
        // Historic mode on: keep current state, ensure series checkboxes visible
        document.getElementById('humidity-label').style.display = 'none';
        if (!document.getElementById('historic-series-checkboxes').children.length) {
          buildHistoricSeriesCheckboxes();
        }
        document.getElementById('historic-series-checkboxes').style.display = '';
      }
    } else if (isLine) {
      document.getElementById('cb-threshold').parentElement.style.display = thresholdBand() ? '' : 'none';
      document.getElementById('cb-seasons').parentElement.style.display = '';
      document.getElementById('line-options-section').style.display = '';
      document.getElementById('line-options-divider').style.display = '';
      if (historicData()) document.getElementById('historic-section').style.display = '';
      // Re-apply historic mode visual effects now that we're back on line graph
      if (state.historicMode) {
        document.getElementById('cb-humidity').checked = false;
        state.selectedMetrics.delete('humidity');
        document.getElementById('humidity-label').style.display = 'none';
        document.getElementById('line-options-section').style.display = 'none';
        document.getElementById('line-options-divider').style.display = 'none';
        // Ensure series checkboxes visible when returning from adaptive comfort
        if (!document.getElementById('historic-series-checkboxes').children.length) {
          buildHistoricSeriesCheckboxes();
        }
        document.getElementById('historic-series-checkboxes').style.display = '';
      }
    }
    document.getElementById('anomalous-label').style.display =
      (dataset().meta.anomalousRanges && Object.keys(dataset().meta.anomalousRanges).length > 0) ? '' : 'none';
    // Show wet bulb toggle in advanced settings only on line/periodic, not in long-term mode
    const _showWb = (isLine || isPeriodic) && !state.historicMode;
    document.getElementById('wetbulb-adv-wrap').style.display = _showWb ? '' : 'none';
    // Re-render compare sets when chart type changes (logger pool differs for comfort)
    if (state.compareEnabled) renderCompareSets();
    updatePlot();
  }
  document.getElementById('chart-type').addEventListener('change', e => {
    handleChartTypeChange(e.target.value);
  });
  document.getElementById('beta-chart-type').addEventListener('change', e => {
    handleChartTypeChange(e.target.value);
  });

  document.getElementById('comfort-model').addEventListener('change', e => {
    state.comfortModel = e.target.value; syncComfortShowBoth(); updatePlot();
  });

  document.getElementById('comfort-airspeed').addEventListener('change', e => {
    state.comfortAirSpeed = e.target.value; updatePlot();
  });

  document.getElementById('cb-comfort-showboth').addEventListener('change', e => {
    state.comfortShowBoth = e.target.checked; updatePlot();
  });

  document.getElementById('comfort-pct-mode').addEventListener('change', e => {
    state.comfortPctMode = e.target.value; updatePlot();
  });

  document.getElementById('time-mode').addEventListener('change', e => {
    state.timeMode = e.target.value;
    ['between-inputs','year-input','season-input','month-input','week-input','day-input'].forEach(id =>
      document.getElementById(id).classList.add('hidden'));
    const map = {between:'between-inputs',year:'year-input',season:'season-input',month:'month-input',week:'week-input',day:'day-input'};
    if (map[state.timeMode]) document.getElementById(map[state.timeMode]).classList.remove('hidden');
    _zoomReset = true; updatePlot();
  });

  // From/To: redraw only once a date is finished, not at every digit typed.
  // A date box fires 'change' each time a part of it becomes valid (day,
  // month, then each digit of the year), and every redraw takes seconds.
  // A new date is applied on Enter, when the box loses focus, or after
  // 1.5 s without typing (which also covers picking from the calendar).
  // A half-typed year (outside 1990-2100) is never applied.
  (function() {
    const DATE_SETTLE_MS = 1500;
    const timers = {};
    function applyDate(inp) {
      clearTimeout(timers[inp.id]); timers[inp.id] = null;
      const v = inp.value;
      if (!v) return;
      const y = parseInt(v.slice(0, 4), 10);
      if (!(y >= 1990 && y <= 2100)) return;
      const isStart = inp.id === 'date-start';
      const ms = new Date(v + (isStart ? 'T00:00:00' : 'T23:59:59')).getTime();
      const key = isStart ? 'betweenStart' : 'betweenEnd';
      if (state[key] === ms) return;
      state[key] = ms; _zoomReset = true; updatePlot();
    }
    function settle(inp) {
      clearTimeout(timers[inp.id]);
      timers[inp.id] = setTimeout(() => applyDate(inp), DATE_SETTLE_MS);
    }
    ['date-start', 'date-end'].forEach(id => {
      const inp = document.getElementById(id);
      inp.addEventListener('change', () => settle(inp));
      inp.addEventListener('keydown', e => {
        if (e.key === 'Enter') { e.preventDefault(); applyDate(inp); }
        else if (timers[id]) settle(inp);   // still typing: push the redraw back
      });
      inp.addEventListener('blur', () => { if (timers[id]) applyDate(inp); });
    });
  })();
  document.getElementById('year-select').addEventListener('change', e => {
    state.selectedYear = parseInt(e.target.value); _zoomReset = true; updatePlot();
  });
  document.getElementById('season-select').addEventListener('change', e => {
    const [y, s] = e.target.value.split('-').map(Number);
    state.selectedSeason = {year: y, season: s}; _zoomReset = true; updatePlot();
  });
  document.getElementById('month-select').addEventListener('change', e => {
    const [y, mo] = e.target.value.split('-').map(Number);
    state.selectedMonth = {year: y, month: mo}; _zoomReset = true; updatePlot();
  });
  document.getElementById('week-select').addEventListener('change', e => {
    const [y, w] = e.target.value.split('-').map(Number);
    state.selectedWeek = {year: y, week: w}; _zoomReset = true; updatePlot();
  });
  document.getElementById('day-select').addEventListener('change', e => {
    state.selectedDay = parseInt(e.target.value); _zoomReset = true; updatePlot();
  });

  document.getElementById('cb-temperature').addEventListener('change', e => {
    e.target.checked ? state.selectedMetrics.add('temperature') : state.selectedMetrics.delete('temperature');
    _zoomReset = true; updatePlot();
  });
  document.getElementById('cb-humidity').addEventListener('change', e => {
    e.target.checked ? state.selectedMetrics.add('humidity') : state.selectedMetrics.delete('humidity');
    _zoomReset = true; updatePlot();
  });
  document.getElementById('cb-wetbulb').addEventListener('change', e => {
    state.wetBulbEnabled = e.target.checked;
    document.querySelectorAll('.wb-sub-label').forEach(el => { el.style.display = e.target.checked ? '' : 'none'; });
    updatePlot();
  });
  document.getElementById('cb-threshold').addEventListener('change', e => {
    state.showThreshold = e.target.checked; updatePlot();
  });
  document.getElementById('cb-seasons').addEventListener('change', e => {
    state.showSeasonLines = e.target.checked; updatePlot();
  });
  document.getElementById('cb-exclude-anomalous').addEventListener('change', e => {
    state.excludeAnomalous = e.target.checked; updatePlot();
  });
  document.getElementById('cb-compare').addEventListener('change', e => {
    state.compareEnabled = e.target.checked;
    document.getElementById('compare-body').style.display = state.compareEnabled ? 'block' : 'none';
    // Hide/show main logger checkboxes and comfort room checkboxes
    document.getElementById('logger-checkboxes').parentElement.classList.toggle('compare-hide-main', state.compareEnabled);
    document.getElementById('room-logger-checkboxes').parentElement.classList.toggle('compare-hide-main', state.compareEnabled);
    // Hide main substrat controls in compare mode
    document.querySelectorAll('.substrat-only').forEach(el => {
      el.style.display = state.compareEnabled ? 'none' : (state.chartType !== 'line' ? '' : 'none');
    });
    if (state.compareEnabled) {
      if (state.compareSets.length === 0) initCompareSets();
      renderCompareSets();
    }
    updatePlot();
  });
  document.getElementById('compare-set-count').addEventListener('change', e => {
    state.compareSetCount = parseInt(e.target.value);
    renderCompareSets();
    updatePlot();
  });
  document.getElementById('cb-density').addEventListener('change', e => {
    state.showDensity = e.target.checked; updatePlot();
  });

  // Average profiles controls - recomputed on each call so it follows the language
  function groupByOptionsFor(cycle) {
    const map = {
      day:  [{value:'hour', label:t('hour')}, {value:'synoptic', label:t('synopticHours')}],
      year: [{value:'day', label:t('day')}, {value:'week', label:t('week')}, {value:'month', label:t('month')}, {value:'season', label:t('season')}],
      mjo:  [{value:'phase', label:t('phase18')}],
      iod:  [{value:'phase', label:t('phasePNN')}],
      enso: [{value:'phase', label:t('phaseENSO')}],
    };
    return map[cycle] || [];
  }
  const oscInfoTexts = {
    mjo: 'Madden-Julian Oscillation: a tropical weather pattern that circles the globe every 30-60 days, modulating rainfall and temperature. 8 phases track its position - Phases 2-3 (Indian Ocean) and 4-5 (Maritime Continent) are most relevant to East Africa. Weekly RMM phase data; weeks with amplitude < 1.0 are excluded.',
    iod: 'Indian Ocean Dipole: a sea-surface temperature gradient between the western and eastern Indian Ocean. Positive IOD brings wetter conditions to East Africa; Negative IOD brings drier conditions. Monthly DMI-based phases: Positive, Negative, or Neutral.',
    enso: 'El Ni\u00f1o-Southern Oscillation: Pacific Ocean temperature cycles affecting global weather. El Ni\u00f1o tends to bring wetter short rains (Vuli) to East Africa; La Ni\u00f1a tends to bring drier conditions. Monthly ONI-based phases: El Ni\u00f1o, La Ni\u00f1a, or Neutral.',
  };
  function updatePeriodCycleInfo() {
    const infoIcon = document.getElementById('natural-cycles-info');
    const infoTip = document.getElementById('natural-cycles-tip');
    const isOsc = state.periodCycle === 'mjo' || state.periodCycle === 'iod' || state.periodCycle === 'enso';
    infoIcon.style.display = isOsc ? '' : 'none';
    infoTip.style.display = 'none';
    infoTip.textContent = oscInfoTexts[state.periodCycle] || '';
    if (isOsc) {
      infoIcon.onmouseenter = () => { infoTip.style.display = ''; };
      infoIcon.onmouseleave = () => { infoTip.style.display = 'none'; };
    }
  }
  window.updateGroupByDropdown = function() {
    const gsel = document.getElementById('period-group-by');
    gsel.innerHTML = '';
    const opts = groupByOptionsFor(state.periodCycle);
    opts.forEach(o => gsel.add(new Option(o.label, o.value)));
    // Default: month for year, hour for day, phase for oscillations
    const defaults = {year:'month', day:'hour', mjo:'phase', iod:'phase', enso:'phase'};
    state.periodGroupBy = defaults[state.periodCycle] || (opts.length ? opts[0].value : 'hour');
    gsel.value = state.periodGroupBy;
    // Hide group-by row when only one option (climate oscillations)
    gsel.parentElement.style.display = opts.length <= 1 ? 'none' : '';
    // Show/hide oscillation info icon + tip
    updatePeriodCycleInfo();
    // Show/hide options based on cycle selected in periodic mode
    if (state.chartType === 'periodic') {
      const isYear = state.periodCycle === 'year';
      document.getElementById('cb-seasons').parentElement.style.display = isYear ? '' : 'none';
      document.getElementById('line-options-section').style.display = isYear ? '' : 'none';
      document.getElementById('line-options-divider').style.display = isYear ? '' : 'none';
    }
  }
  function fitPeriodCycleWidth() {
    const sel = document.getElementById('natural-cycles');
    const isOsc = sel.value === 'mjo' || sel.value === 'iod' || sel.value === 'enso';
    const fs = isOsc ? '10px' : '12px';
    sel.style.fontSize = fs;
    const tmp = document.createElement('select');
    tmp.style.cssText = 'position:absolute;visibility:hidden;font-size:' + fs + ';';
    tmp.add(new Option(sel.options[sel.selectedIndex].text));
    document.body.appendChild(tmp);
    sel.style.width = (tmp.offsetWidth + 8) + 'px';
    document.body.removeChild(tmp);
  }
  document.getElementById('natural-cycles').addEventListener('change', e => {
    state.periodCycle = e.target.value;
    fitPeriodCycleWidth();
    updateGroupByDropdown();
    updatePlot();
  });
  fitPeriodCycleWidth();
  document.getElementById('period-group-by').addEventListener('change', e => {
    state.periodGroupBy = e.target.value;
    updatePlot();
  });

  document.getElementById('histogram-barmode').addEventListener('change', e => {
    state.histogramBarmode = e.target.value;
    updatePlot();
  });

  document.getElementById('cb-delta').addEventListener('change', e => {
    e.target.checked ? state.selectedMetrics.add('delta') : state.selectedMetrics.delete('delta');
    updatePlot();
  });

  function rebuildYearDropdown() {
    const ysel = document.getElementById('year-select');
    const prev = ysel.value;
    ysel.innerHTML = '';
    const m = dataset().meta;
    let years = [...m.availableYears];
    if (historicData() && state.historicMode) {
      const allYears = new Set(years);
      historicData().series.forEach(s => s.timestamps.forEach(t => allYears.add(parseInt(t))));
      years = [...allYears].sort((a,b) => a - b);
    }
    years.forEach(y => ysel.add(new Option(y, y)));
    if (years.includes(parseInt(prev))) ysel.value = prev;
    else if (years.length) { ysel.value = years[years.length-1]; state.selectedYear = years[years.length-1]; }
  }
  // Build historic series checkboxes from historicData() data
  function buildHistoricSeriesCheckboxes() {
    const div = document.getElementById('historic-series-checkboxes');
    div.innerHTML = '';
    if (!historicData()) return;
    historicData().series.forEach(s => {
      state.selectedHistoricSeries.add(s.id);
      const color = CLIMATE_COLORS[s.id] || '#999';
      const lbl = document.createElement('label');
      lbl.className = 'cb-label';
      lbl.innerHTML = `<input type="checkbox" data-series-id="${s.id}" checked> <span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:${color};vertical-align:middle"></span> ${s.label}`;
      lbl.querySelector('input').addEventListener('change', ev => {
        ev.target.checked ? state.selectedHistoricSeries.add(s.id) : state.selectedHistoricSeries.delete(s.id);
        updatePlot();
      });
      div.appendChild(lbl);
    });
  }

  let savedBeforeHistoric = null;
  document.getElementById('cb-historic-mode').addEventListener('change', e => {
    state.historicMode = e.target.checked;
    const cbHumidity  = document.getElementById('cb-humidity');
    const cbThreshold = document.getElementById('cb-threshold');
    const cbSeasons   = document.getElementById('cb-seasons');
    const m = dataset().meta;
    if (state.historicMode) {
      // Save current states so exiting historic mode restores them
      savedBeforeHistoric = {
        humidity:      cbHumidity.checked,
        temperature:   document.getElementById('cb-temperature').checked,
        threshold:     cbThreshold.checked,
        seasons:       cbSeasons.checked,
        loggers:       new Set(state.selectedLoggers),
        timeMode:      state.timeMode,
        selectedYear:  state.selectedYear,
        selectedMonth: state.selectedMonth,
        selectedWeek:  state.selectedWeek,
        selectedDay:   state.selectedDay,
        betweenStart:  state.betweenStart,
        betweenEnd:    state.betweenEnd,
      };
      // Always: hide humidity
      cbHumidity.checked = false; state.selectedMetrics.delete('humidity');
      document.getElementById('humidity-label').style.display = 'none';
      // Force loggers to Open-Meteo only
      state.selectedLoggers.clear();
      m.loggers.forEach(lid => { if (isOpenMeteo(lid)) state.selectedLoggers.add(lid); });
      document.getElementById('logger-checkboxes').querySelectorAll('input[type=checkbox]').forEach(cb => {
        cb.checked = state.selectedLoggers.has(cb.dataset.loggerId);
      });
      // Line-graph only: hide options section, turn off threshold/seasons
      if (state.chartType !== 'histogram') {
        cbThreshold.checked = false; state.showThreshold = false;
        cbSeasons.checked = false;   state.showSeasonLines = false;
        document.getElementById('line-options-section').style.display = 'none';
        document.getElementById('line-options-divider').style.display = 'none';
      }
      // Hide wet bulb toggle in long-term mode
      document.getElementById('wetbulb-adv-wrap').style.display = 'none';
      // Always: show series checkboxes
      buildHistoricSeriesCheckboxes();
      document.getElementById('historic-series-checkboxes').style.display = '';
    } else {
      // Restore saved states from before entering historic mode
      if (savedBeforeHistoric) {
        const s = savedBeforeHistoric;
        // Metrics
        cbHumidity.checked = s.humidity;
        s.humidity ? state.selectedMetrics.add('humidity') : state.selectedMetrics.delete('humidity');
        const cbTemp = document.getElementById('cb-temperature');
        cbTemp.checked = s.temperature;
        s.temperature ? state.selectedMetrics.add('temperature') : state.selectedMetrics.delete('temperature');
        // Options
        cbThreshold.checked = s.threshold; state.showThreshold   = s.threshold;
        cbSeasons.checked   = s.seasons;   state.showSeasonLines = s.seasons;
        // Loggers
        state.selectedLoggers.clear();
        s.loggers.forEach(id => state.selectedLoggers.add(id));
        document.getElementById('logger-checkboxes').querySelectorAll('input[type=checkbox]').forEach(cb => {
          cb.checked = state.selectedLoggers.has(cb.dataset.loggerId);
        });
        // Time mode
        state.timeMode      = s.timeMode;
        state.selectedYear  = s.selectedYear;
        state.selectedMonth = s.selectedMonth;
        state.selectedWeek  = s.selectedWeek;
        state.selectedDay   = s.selectedDay;
        state.betweenStart  = s.betweenStart;
        state.betweenEnd    = s.betweenEnd;
        document.getElementById('time-mode').value = s.timeMode;
        ['between-inputs','year-input','season-input','month-input','week-input','day-input'].forEach(id =>
          document.getElementById(id).classList.add('hidden'));
        const modeInputMap = {between:'between-inputs', year:'year-input', season:'season-input', month:'month-input', week:'week-input', day:'day-input'};
        if (modeInputMap[s.timeMode]) document.getElementById(modeInputMap[s.timeMode]).classList.remove('hidden');
      }
      // Universal: show humidity label
      document.getElementById('humidity-label').style.display = '';
      // Restore wet bulb toggle if on line/periodic chart
      const _wbChartOk = state.chartType === 'line' || state.chartType === 'periodic';
      document.getElementById('wetbulb-adv-wrap').style.display = _wbChartOk ? '' : 'none';
      // Line-graph only: show options section
      if (state.chartType !== 'histogram') {
        document.getElementById('line-options-section').style.display = '';
        document.getElementById('line-options-divider').style.display = '';
      }
      // Always: clear series checkboxes
      document.getElementById('historic-series-checkboxes').style.display = 'none';
      document.getElementById('historic-series-checkboxes').innerHTML = '';
      state.selectedHistoricSeries = new Set();
      savedBeforeHistoric = null;
    }
    rebuildYearDropdown(); _zoomReset = true; updatePlot();
  });

  // Renders the current chart to PNG. Invoked from the export menu.
function downloadChartPng() {
    const btn = document.getElementById('download-btn');
    const spinner = document.getElementById('dl-spinner');
    function dlStart() { btn.disabled = true; spinner.style.display = 'inline-block'; }
    function dlDone()  { btn.disabled = false; spinner.style.display = 'none'; }

    // The statistics view is an HTML table, not a Plotly figure, so it exports
    // as CSV - which is more use for a table of numbers than a picture of one.
    if (state.chartType === 'beta-stats') { downloadStatsCsv(); return; }

    const ds = dsLabel();
    const chart = state.chartType === 'line' ? 'Line' : state.chartType === 'histogram' ? 'Histogram' : state.chartType === 'periodic' ? 'PeriodicAvg' : 'AdaptiveComfort';
    const rangeStr = exportRangeStr();
    const m = dataset().meta;
    let modelStr = '';
    if (state.chartType === 'comfort') {
      const modelSel = document.getElementById('comfort-model');
      modelStr = '_' + modelSel.options[modelSel.selectedIndex].text.replace(/\(Vellei et al\.\)/gi,'').replace(/[^a-zA-Z0-9%<>≤]/g,'').slice(0,20);
      // Air speed changes the boundary, so it belongs in the filename whenever
      // it is not the baseline -- two exports must not look interchangeable.
      if (comfortAirSpeedDt() > 0) modelStr += '_v' + state.comfortAirSpeed.replace('.', '');
    }
    if (state.chartType === 'periodic') {
      modelStr = '_' + state.periodCycle + '_' + state.periodGroupBy;
    }
    let metricStr = '';
    if (state.chartType === 'line' || state.chartType === 'histogram' || state.chartType === 'periodic') {
      const metrics = [];
      if (state.selectedMetrics.has('temperature')) metrics.push('T');
      if (state.selectedMetrics.has('humidity')) metrics.push('RH');
      metricStr = '_' + metrics.join('+');
    }
    const slug = s => s.replace(/[^a-zA-Z0-9]+/g, '_').replace(/_+$/,'');
    // Sensor selection: name 1-2 selected sensors, count if a partial subset, omit if all selected
    let sensorStr = '';
    if (state.chartType === 'line' || state.chartType === 'histogram' || state.chartType === 'periodic') {
      const selIds = [...state.selectedLoggers];
      const total = m.loggers.length;
      if (selIds.length === 0) sensorStr = '_NoSensors';
      else if (selIds.length <= 2) sensorStr = '_' + selIds.map(id => slug(stripTags(lnb(id)))).join('+');
      else if (selIds.length < total) sensorStr = `_${selIds.length}of${total}sensors`;
    } else if (state.chartType === 'comfort') {
      const selIds = [...state.selectedRoomLoggers];
      const total = (m.comfortLoggers || m.roomLoggers).length;
      if (selIds.length === 0) sensorStr = '_NoSensors';
      else if (selIds.length <= 2) sensorStr = '_' + selIds.map(id => slug(stripTags(lnb(id)))).join('+');
      else if (selIds.length < total) sensorStr = `_${selIds.length}of${total}sensors`;
    }
    // Local-time timestamp makes every filename unique - prevents browser appending " (2)", " (3)" etc.
    const _n = new Date(), _p = n => String(n).padStart(2,'0');
    const ts = `${_n.getFullYear()}${_p(_n.getMonth()+1)}${_p(_n.getDate())}_${_p(_n.getHours())}${_p(_n.getMinutes())}`;
    const filename = `ARC_${slug(ds)}_${chart}${metricStr}${modelStr}${sensorStr}_${rangeStr}_${ts}`;
    const chartEl = document.getElementById('chart');
    const sm = window.innerWidth < 680;
    const W = chartEl.offsetWidth;
    const H = chartEl.offsetHeight;
    const scale = 3;
    dlStart();
    // Shared: parse SVG data URL → string
    function parseSVGDataUrl(svgDataUrl) {
      const b64tag = 'data:image/svg+xml;base64,';
      if (svgDataUrl.startsWith(b64tag)) return atob(svgDataUrl.slice(b64tag.length));
      return decodeURIComponent(svgDataUrl.slice(svgDataUrl.indexOf(',') + 1));
    }
    // Shared: inject title text into SVG (for line graph which avoids relayout)
    function injectSVGTitle(doc, svgW) {
      const infolayer = doc.querySelector('.infolayer');
      const ns = 'http://www.w3.org/2000/svg';
      const marginT = _titleMarginOverride
        || (_currentLayout.margin && _currentLayout.margin.t) || 50;
      const fontSize = sm ? 12 : 14;
      function makeTxt(fill, stroke, sw) {
        const t = doc.createElementNS(ns, 'text');
        t.setAttribute('x', String(svgW / 2));
        t.setAttribute('y', String(marginT / 2));
        t.setAttribute('text-anchor', 'middle');
        t.setAttribute('dominant-baseline', 'middle');
        t.setAttribute('font-family', 'Ubuntu, sans-serif');
        t.setAttribute('font-size', String(fontSize));
        t.setAttribute('font-weight', 'bold');
        t.setAttribute('fill', fill);
        if (stroke) { t.setAttribute('stroke', stroke); t.setAttribute('stroke-width', String(sw)); t.setAttribute('stroke-linejoin', 'round'); }
        t.textContent = _currentTitle;
        return t;
      }
      const g = doc.createElementNS(ns, 'g');
      g.appendChild(makeTxt('white', 'white', 5));
      g.appendChild(makeTxt('#222', null, 0));
      (infolayer || doc.documentElement).appendChild(g);
    }
    // Shared: append grey ID codes next to legend items in an exported SVG doc.
    // If the ID is already embedded in the text (from a prior restyle), it splits
    // at that point rather than duplicating it.
    function injectLegendIDCodes(doc) {
      const chartEl = document.getElementById('chart');
      const plotData = (chartEl && chartEl.data) ? chartEl.data : [];
      const legendTraces = plotData.filter(t => t.showlegend !== false);
      const ns = 'http://www.w3.org/2000/svg';
      doc.querySelectorAll('.legendtext').forEach((textEl, idx) => {
        const trace = legendTraces[idx];
        if (!trace || !trace.meta || !trace.meta.loggerId) return;
        const lid = trace.meta.loggerId;
        // Open-Meteo and the climate series are model data, not a building's
        // sensor, so they get neither tag. Govee has no meaningful serial, so it
        // skips the ID but still earns a building tag in a region view.
        if (isOpenMeteo(lid) || lid.startsWith('climate-')) return;
        const showId = lid !== 'govee';
        const suffix = showId ? ' \u00B7 ' + lid : '';
        const rawText = textEl.textContent;
        const splitAt = suffix ? rawText.indexOf(suffix) : -1;
        const baseName = splitAt >= 0 ? rawText.slice(0, splitAt) : rawText;
        // In a region view the sidebar groups loggers under a building heading,
        // but an exported legend has no such grouping and two buildings can hold
        // the same room name - ARC UK has a "Living Room" in each. Name the
        // building on the legend row so the PNG stands on its own.
        const meta = dataset().meta;
        const bKey = meta.isCombined && meta.loggerBuilding ? meta.loggerBuilding[lid] : null;
        const building = bKey ? t(bKey) : null;
        if (!suffix && !building) return;
        while (textEl.firstChild) textEl.removeChild(textEl.firstChild);
        const t1 = doc.createElementNS(ns, 'tspan');
        t1.textContent = baseName;
        textEl.appendChild(t1);
        if (building) {
          const tb = doc.createElementNS(ns, 'tspan');
          tb.setAttribute('fill', '#777777');
          tb.setAttribute('font-size', '0.85em');
          tb.textContent = ' [' + building + ']';
          textEl.appendChild(tb);
        }
        if (suffix) {
          const t2 = doc.createElementNS(ns, 'tspan');
          t2.setAttribute('fill', '#aaaaaa');
          t2.setAttribute('font-size', '0.85em');
          t2.textContent = suffix;
          textEl.appendChild(t2);
        }
      });
    }
    // Inject per-logger ext source labels below each comfort legend item in PNG SVG
    function injectComfortLegendSources(doc, loggerSourceMap) {
      if (!loggerSourceMap || !Object.keys(loggerSourceMap).length) return;
      const chartEl = document.getElementById('chart');
      const plotData = (chartEl && chartEl.data) ? chartEl.data : [];
      const legendTraces = plotData.filter(t => t.showlegend !== false);
      const ns = 'http://www.w3.org/2000/svg';
      doc.querySelectorAll('.legendtext').forEach((textEl, idx) => {
        const trace = legendTraces[idx];
        if (!trace || !trace.meta || !trace.meta.loggerId) return;
        const lid = trace.meta.loggerId;
        const srcText = loggerSourceMap[lid];
        if (!srcText) return;
        // Add a second line below the legend text showing the ext source
        const sub = doc.createElementNS(ns, 'tspan');
        sub.setAttribute('x', textEl.getAttribute('x') || '0');
        sub.setAttribute('dy', '1.15em');
        sub.setAttribute('fill', '#999999');
        sub.setAttribute('font-size', '0.7em');
        sub.textContent = 'ext: ' + srcText;
        textEl.appendChild(sub);
      });
    }
    // Shared: finish canvas → PNG download
    function canvasToPNG(canvas) {
      canvas.toBlob(blob => {
        const blobUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = blobUrl; a.download = filename + '.png';
        document.body.appendChild(a); a.click();
        document.body.removeChild(a); URL.revokeObjectURL(blobUrl);
        dlDone();
      }, 'image/png');
    }

    setTimeout(() => {
    if (state.chartType === 'line' || state.chartType === 'periodic') {
      // The title is injected straight into the SVG, centred in the top margin,
      // so that margin has to be tall enough to hold it. It usually is, because
      // season labels reserve 85px - but Long-Term Mode turns those off, and so
      // does any window containing no season boundary, leaving 10px and a title
      // clipped by the top edge. Widen the margin just for the capture in that
      // case, then put it back.
      const titleFont = sm ? 12 : 14;
      const minTopForTitle = titleFont * 2 + 8;
      const origMarginTLine = (_currentLayout.margin && _currentLayout.margin.t) || 50;
      const needsRoom = origMarginTLine < minTopForTitle;
      if (needsRoom) _titleMarginOverride = minTopForTitle;
      (needsRoom ? Plotly.relayout('chart', {'margin.t': minTopForTitle}) : Promise.resolve())
      .then(() => Plotly.toImage('chart', {format: 'svg', width: W, height: H}))
      .then(svgDataUrl => {
        const doc = new DOMParser().parseFromString(parseSVGDataUrl(svgDataUrl), 'image/svg+xml');
        injectSVGTitle(doc, W);
        injectLegendIDCodes(doc);
        unlockLegendScroll(doc.documentElement);
        // Measure legend bottom; expand SVG height if legend overflows
        const watermarkPad = 40; // space for watermark text below legend
        let finalH = H;
        const legend = doc.querySelector('.legend');
        if (legend) {
          const items = Array.from(legend.querySelectorAll('.traces'));
          if (items.length) {
            const lastItem = items[items.length - 1];
            // Walk up transforms to get absolute Y of last item
            let absY = 0;
            let el = lastItem;
            while (el && el !== doc.documentElement) {
              const m = (el.getAttribute && el.getAttribute('transform') || '').match(/translate\(\s*([-\d.]+)[\s,]+([-\d.]+)/);
              if (m) absY += parseFloat(m[2]);
              el = el.parentNode;
            }
            const legendBottom = absY + 20; // ~20px for item height
            const needed = legendBottom + watermarkPad;
            if (needed > H) {
              finalH = needed;
              const svgRoot = doc.documentElement;
              svgRoot.setAttribute('height', String(finalH));
              const vb = svgRoot.getAttribute('viewBox');
              if (vb) {
                const parts = vb.split(/[\s,]+/);
                if (parts.length === 4) {
                  parts[3] = String(finalH);
                  svgRoot.setAttribute('viewBox', parts.join(' '));
                }
              }
            }
          }
        }
        injectSVGWatermark(doc, W, finalH, 1.0);
        return svgToCanvas(new XMLSerializer().serializeToString(doc), W, finalH, scale);
      }).then(canvas => {
        _titleMarginOverride = 0;
        if (needsRoom) Plotly.relayout('chart', {'margin.t': origMarginTLine});
        canvasToPNG(canvas);
      }).catch(e => {
        _titleMarginOverride = 0;
        if (needsRoom) Plotly.relayout('chart', {'margin.t': origMarginTLine});
        dlDone();
      });
    } else {
      // Histogram / adaptive comfort: add title via relayout, capture as SVG,
      // inject watermark into SVG DOM, render to canvas, restore.
      const isComfort = state.chartType === 'comfort';
      const pngTopMargin = isComfort ? (sm ? 36 : 60) : (sm ? 55 : 85);
      const origAnnotations = _currentLayout.annotations || [];
      const origImages = _currentLayout.images || [];
      const origMarginT = (_currentLayout.margin && _currentLayout.margin.t) || 50;
      // For comfort chart: temporarily embed IDs into trace names so Plotly
      // computes proper horizontal legend spacing before we capture the SVG.
      const liveData = chartEl.data || [];
      const comfortIdxs = [], comfortOrigNames = [], comfortNewNames = [];
      if (isComfort) {
        liveData.forEach((trace, i) => {
          if (trace.showlegend && trace.meta && trace.meta.loggerId) {
            const lid = trace.meta.loggerId;
            if (!isOpenMeteo(lid) && lid !== 'govee' && !lid.startsWith('climate-')) {
              comfortIdxs.push(i);
              comfortOrigNames.push(trace.name);
              comfortNewNames.push(trace.name + ' \u00B7 ' + lid);
            }
          }
        });
      }
      (isComfort && comfortIdxs.length > 0
        ? Plotly.restyle('chart', {name: comfortNewNames}, comfortIdxs)
        : Promise.resolve()
      ).then(() => {
        const relayoutOpts = {
          'title.text': `<b>${_currentTitle}</b>`,
          'title.font.size': sm ? 12 : 14,
          'margin.t': pngTopMargin,
        };
        // Switch comfort legend to vertical for PNG so per-item source labels fit
        if (isComfort) {
          relayoutOpts['legend.orientation'] = 'v';
          relayoutOpts['legend.x'] = 1.12;
          relayoutOpts['legend.y'] = 1;
          relayoutOpts['legend.xanchor'] = 'left';
          relayoutOpts['legend.yanchor'] = 'top';
          relayoutOpts['margin.r'] = 280;
          // Strip running mean sources from annotation for PNG (shown per-legend-item instead)
          const pngAnnotations = (origAnnotations || []).map(a => {
            if (!a.text) return a;
            // Remove everything from the running mean source lines onward
            const cleaned = a.text.replace(/<br>Running mean source.*$/s, '');
            return {...a, text: cleaned};
          });
          relayoutOpts['annotations'] = pngAnnotations;
        }
        return Plotly.relayout('chart', relayoutOpts);
      }).then(() => {
        return Plotly.toImage('chart', {format: 'svg', width: W, height: H});
      }).then(svgDataUrl => {
        // Restore all layout changes in one call
        const restoreOpts = {
          'title.text': '', 'margin.t': origMarginT,
          images: origImages, annotations: origAnnotations,
        };
        if (isComfort) {
          restoreOpts['legend.orientation'] = 'h';
          restoreOpts['legend.x'] = 0.5;
          restoreOpts['legend.y'] = -0.22;
          restoreOpts['legend.xanchor'] = 'center';
          restoreOpts['legend.yanchor'] = 'auto';
          restoreOpts['margin.r'] = sm ? 8 : 20;
        }
        Plotly.relayout('chart', restoreOpts).then(() => unlockLegendScroll(chartEl));
        if (isComfort && comfortIdxs.length > 0) {
          Plotly.restyle('chart', {name: comfortOrigNames}, comfortIdxs);
        }
        const doc = new DOMParser().parseFromString(parseSVGDataUrl(svgDataUrl), 'image/svg+xml');
        injectSVGWatermark(doc, W, H, isComfort ? 0.8 : 1.0);
        injectLegendIDCodes(doc);
        if (isComfort) injectComfortLegendSources(doc, _comfortLoggerSources);
        if (!isComfort) unlockLegendScroll(doc.documentElement);
        return svgToCanvas(new XMLSerializer().serializeToString(doc), W, H, scale);
      }).then(canvasToPNG).catch(dlDone);
    }
    }, 0);
  }

  const toggle = document.getElementById('sidebar-toggle');
  const sidebar = document.getElementById('sidebar');
  const backdrop = document.getElementById('sidebar-backdrop');
  function closeSidebar() { sidebar.classList.remove('open'); backdrop.classList.remove('open'); }
  toggle.addEventListener('click', () => {
    const isOpen = sidebar.classList.toggle('open');
    backdrop.classList.toggle('open', isOpen);
  });
  backdrop.addEventListener('click', closeSidebar);
  window.addEventListener('resize', () => {
    if (window.innerWidth > 680) closeSidebar();
    Plotly.relayout('chart', {autosize: true}).then(positionComfortOverlays);
  });
  // On orientation change: snap viewport back to scale 1, then resize chart.
  // iOS fires orientationchange before the resize event, so we handle it explicitly.
  window.addEventListener('orientationchange', () => {
    const m = document.querySelector('meta[name=viewport]');
    if (m) { const c = m.content; m.content = c + ',maximum-scale=1'; requestAnimationFrame(() => { m.content = c; }); }
    setTimeout(() => {
      if (window.innerWidth > 680) closeSidebar();
      Plotly.relayout('chart', {autosize: true}).then(positionComfortOverlays);
    }, 300);
  });
}

// ── Time range ────────────────────────────────────────────────────────────────
function getTimeRange() {
  let {min, max} = dataset().meta.dateRange;
  // Expand range when historic mode is active
  if (historicData() && state.historicMode) {
    historicData().series.forEach(s => {
      const sMin = new Date(s.timestamps[0]).getTime();
      const sMax = new Date(s.timestamps[s.timestamps.length-1]).getTime();
      if (sMin < min) min = sMin;
      if (sMax > max) max = sMax;
    });
  }
  switch (state.timeMode) {
    case 'all':     return {start: min, end: max};
    case 'between': return {start: state.betweenStart || min, end: state.betweenEnd || max};
    case 'year': {
      const y = state.selectedYear; if (!y) return {start: min, end: max};
      return {start: Date.UTC(y, 0, 1), end: Date.UTC(y, 11, 31, 23, 59, 59, 999)};
    }
    case 'season': {
      if (!state.selectedSeason) return {start: min, end: max};
      const {year: y, season: si} = state.selectedSeason;
      const sm = seasonScheme().months[si];
      if (!sm) return {start: min, end: max};
      return {start: Date.UTC(y, sm[0], 1), end: Date.UTC(y, sm[1]+1, 0, 23, 59, 59, 999)};
    }
    case 'month': {
      if (!state.selectedMonth) return {start: min, end: max};
      const {year: y, month: mo} = state.selectedMonth;
      return {start: Date.UTC(y, mo-1, 1), end: Date.UTC(y, mo, 0, 23, 59, 59, 999)};
    }
    case 'week': {
      if (!state.selectedWeek) return {start: min, end: max};
      const {year: y, week: w} = state.selectedWeek;
      const jan4 = new Date(Date.UTC(y, 0, 4));
      const dow = jan4.getUTCDay() || 7;
      const weekStart = jan4.getTime() - (dow-1)*86400000 + (w-1)*7*86400000;
      return {start: weekStart, end: weekStart + 7*86400000 - 1};
    }
    case 'day': {
      const ts = state.selectedDay; if (!ts) return {start: min, end: max};
      return {start: ts, end: ts + 86400000 - 1};
    }
    default: return {start: min, end: max};
  }
}

// Binary search for indices of timestamps within [startMs, endMs]. Returns null if none.
function tsRange(ts, startMs, endMs) {
  let lo = 0, hi = ts.length - 1;
  while (lo < hi) { const mid = (lo+hi)>>1; ts[mid] < startMs ? lo = mid+1 : hi = mid; }
  const s = lo;
  lo = 0; hi = ts.length - 1;
  while (lo < hi) { const mid = (lo+hi+1)>>1; ts[mid] > endMs ? hi = mid-1 : lo = mid; }
  return (s > lo || ts[s] > endMs || ts[lo] < startMs) ? null : {s, e: lo};
}

function filterSeries(series, startMs, endMs) {
  const ts = series.timestamps;
  if (!ts || ts.length === 0) return null;
  const r = tsRange(ts, startMs, endMs);
  if (!r) return null;
  const {s, e} = r;
  return {
    timestamps:  ts.slice(s, e+1),
    temperature: series.temperature.slice(s, e+1),
    humidity:    series.humidity.slice(s, e+1),
    extTemp:     series.extTemp ? series.extTemp.slice(s, e+1) : null,
  };
}

// ── Anomalous data filter ─────────────────────────────────────────────────────
function applyAnomalousFilter(filtered, loggerId) {
  if (!state.excludeAnomalous) return filtered;
  const m = dataset().meta;
  const ranges = m.anomalousRanges;
  if (!ranges || !ranges[loggerId]) return filtered;
  const rng = ranges[loggerId];
  const ts = [], temp = [], hum = [];
  const extTemp = filtered.extTemp ? [] : null;
  for (let i = 0; i < filtered.timestamps.length; i++) {
    const t = filtered.timestamps[i];
    let anomalous = false;
    if (rng.before && t < rng.before) anomalous = true;
    if (rng.after && t > rng.after) anomalous = true;
    if (!anomalous) {
      ts.push(t);
      temp.push(filtered.temperature[i]);
      hum.push(filtered.humidity[i]);
      if (extTemp) extTemp.push(filtered.extTemp[i]);
    }
  }
  if (ts.length === 0) return null;
  return { timestamps: ts, temperature: temp, humidity: hum, extTemp };
}

// ── Gap detection ─────────────────────────────────────────────────────────────
const GAP_MS = 12 * 3600 * 1000;
function buildGapArrays(timestamps, values) {
  const x = [], y = [];
  for (let i = 0; i < timestamps.length; i++) {
    if (i > 0 && timestamps[i] - timestamps[i-1] > GAP_MS) { x.push(null); y.push(null); }
    x.push(toLocalString(timestamps[i])); y.push(values[i]);
  }
  return {x, y};
}

// ── Season lines ──────────────────────────────────────────────────────────────
function getSeasonBoundaries(startMs, endMs) {
  const results = [];
  const sy = new Date(startMs).getFullYear(), ey = new Date(endMs).getFullYear();
  for (let y = sy-1; y <= ey+1; y++) {
    for (const s of seasonScheme().bounds) {
      // Season boundaries are always the first of their month
      const ts = localToMs(y, s.month - 1, 1);
      if (ts >= startMs && ts <= endMs) results.push({ts, name: s.name});
    }
  }
  return results.sort((a, b) => a.ts - b.ts);
}

// ── Comfort model ─────────────────────────────────────────────────────────────
// Adaptive comfort band definitions.
//
// ASHRAE 55-2020 Section 5.4.2.2 gives the 80% acceptability limits directly:
//   upper = 0.31*Tpma + 21.3, lower = 0.31*Tpma + 14.3
// i.e. a centre line of 0.31*Tpma + 17.8 with a half-width of 3.5. The 90%
// limits share that centre line with a half-width of 2.5, and are informative
// only (Section 5.4.2, Informative Note) -- 80% is the compliance figure.
//
// The Vellei et al. (2017) options are Eqs. 4-6 of the paper. Their half-widths
// are 95% prediction intervals around each regression, NOT acceptability
// percentages; 80% acceptability is applied upstream, by discarding grid bins
// where fewer than 80% of votes were neutral. There is no 90% variant to offer,
// so the nested-band toggle is limited to the ASHRAE models.
const COMFORT_MODELS = __COMFORT_MODELS__;

// ASHRAE 55-2020 Table 5-13: increase in the acceptable upper operative
// temperature limit produced by raising air speed above the 0.3 m/s baseline.
// Discrete by design -- the standard gives no basis for interpolating.
const AIR_SPEED_DT = __AIR_SPEED_DT__;

// Section 5.4.2.4 gates the air speed allowance on operative temperature above
// this threshold, which is what produces the step in the upper boundary.
const AIR_SPEED_GATE_C = __AIR_SPEED_GATE_C__;

// Overheating threshold band for the current region, or null where none is
// defined. 32-35 C is a Mkuranga heat-stress range and means nothing elsewhere.
function thresholdBand() {
  const d = (typeof ALL_DATA !== 'undefined' && typeof dataset === 'function') ? dataset() : null;
  return (d && d.meta && d.meta.threshold) || null;
}
function thresholdLabel() {
  const b = thresholdBand();
  return b ? `${b.low}-${b.high}\u00b0C ${t('thresholdWord')}` : t('thresholdWord');
}

// ASHRAE 55-2020 Section 5.4.1(d) validates the adaptive method only between
// these prevailing-mean-outdoor-temperature limits. Mkuranga sits inside them
// year-round; a UK winter does not. Points outside are drawn greyed rather than
// dropped: the readings are real and worth seeing, they just are not something
// the standard's band can be used to judge.
// Says plainly how much of what is drawn the standard does not actually cover.
// The temperature limit can be checked against the data; the "no heating in
// operation" criterion cannot, since nothing here records whether the heating
// was on, so it is stated rather than tested.
// The caveats on the chart's applicability, in the order they matter.
//
// The temperature limit is testable against the data, so it is reported only
// when it actually bites. The "no heating in operation" criterion is not
// testable at all -- nothing records whether the heating was on -- so where it
// cannot be verified it is shown permanently. An unverifiable criterion that is
// silently passed over reads as one that was met.
function comfortCaveatLines(outCount, inCount) {
  const lines = [];
  if (outCount) {
    const total = outCount + inCount;
    const r = comfortTpmaRange();
    const pct = total ? (outCount / total * 100) : 0;
    lines.push(`\u26a0 ${pct.toFixed(0)}${t('comfortOutsideRangeNote')
      .replace('{min}', r.min).replace('{max}', r.max)}`);
  }
  // The heating caveat is deliberately NOT repeated here. It is permanent for a
  // site rather than a property of the current view, and the sidebar's
  // applicability panel already carries it in full, immediately beside the
  // chart. Only view-dependent caveats belong above the plot.
  return lines;
}

function comfortApplicabilityAnnotation(lines) {
  if (!lines.length) return [];
  const chartEl = document.getElementById('chart');
  const avail = chartEl ? Math.max(220, chartEl.clientWidth - 90) : 700;
  return [{
    xref: 'paper', yref: 'paper', x: 0, y: 1.02, xanchor: 'left', yanchor: 'bottom',
    showarrow: false, align: 'left', font: {size: 10, color: '#b06c00'},
    // A fixed width makes Plotly wrap; without it a long line is clipped at the
    // plot edge rather than flowing onto a second line.
    width: avail,
    text: lines.join('<br>'),
  }];
}

function comfortTpmaRange() {
  const d = (typeof ALL_DATA !== 'undefined' && typeof dataset === 'function') ? dataset() : null;
  return (d && d.meta && d.meta.comfortTpmaRange) || {min: 10, max: 33.5};
}
function tpmaInRange(ext) {
  const r = comfortTpmaRange();
  return ext >= r.min && ext <= r.max;
}
const COMFORT_OUT_OF_RANGE_COLOR = '#bbb';

function getComfortParams() {
  return COMFORT_MODELS[state.comfortModel] || null;
}
function comfortAirSpeedDt() {
  return AIR_SPEED_DT[state.comfortAirSpeed] || 0;
}
// Upper boundary including the elevated-air-speed allowance. The allowance is
// applied where the unelevated boundary itself clears 25 C, matching how the
// CBE Thermal Comfort Tool draws the adaptive chart.
function comfortUpperAt(x, p, dt) {
  const u = p.m*x + p.c + p.delta;
  return (dt > 0 && u > AIR_SPEED_GATE_C) ? u + dt : u;
}
// x at which the unelevated upper boundary crosses the gate, or null if the
// step falls outside the plotted range. Sampling alone would render the
// discontinuity as a diagonal ramp, so the crossing is injected explicitly.
function comfortStepX(p, dt, xMin, xMax) {
  if (dt <= 0 || p.m === 0) return null;
  const x = (AIR_SPEED_GATE_C - p.c - p.delta) / p.m;
  return (x > xMin && x < xMax) ? x : null;
}
// Whether the nested 80/90 pair should be drawn for the current selection.
function comfortShowsBothBands() {
  const p = getComfortParams();
  return !!(p && p.ashrae && state.comfortShowBoth);
}
// Marker for the 25 C threshold above which the elevated-air-speed allowance
// applies (Section 5.4.2.4). Only drawn when an allowance is actually active --
// at baseline air speed the line would mark a rule that is doing nothing. It
// matters most for warm sites like Mkuranga, where the whole band sits above
// the threshold, so the boundary lifts uniformly with no visible step to
// explain itself.
function comfortGateShapes() {
  if (comfortAirSpeedDt() <= 0) return [];
  return [{
    type:'line', layer:'above',
    xref:'paper', x0:0, x1:1,
    yref:'y', y0:AIR_SPEED_GATE_C, y1:AIR_SPEED_GATE_C,
    line:{color:'rgba(200,60,60,0.7)', width:1.2, dash:'dash'},
  }];
}
function comfortGateAnnotations() {
  if (comfortAirSpeedDt() <= 0) return [];
  return [{
    xref:'paper', x:1, xanchor:'right',
    yref:'y', y:AIR_SPEED_GATE_C, yanchor:'bottom',
    text:t('airSpeedGateLabel'), showarrow:false,
    font:{size:10, color:'rgba(190,50,50,0.95)', family:'Ubuntu, sans-serif'},
  }];
}
// The nested pair only exists for the ASHRAE models, so the toggle is hidden
// for the Vellei bands rather than left visible and inert.
function syncComfortShowBoth() {
  const wrap = document.getElementById('comfort-showboth-wrap');
  if (!wrap) return;
  const p = getComfortParams();
  wrap.style.display = (p && p.ashrae) ? '' : 'none';
}
function comfortSourceLabel(extSrcText) {
  const sel = document.getElementById('comfort-model');
  const parts = [];
  if (sel && state.comfortModel !== 'none') {
    let line = `Adaptive comfort: EN16798-1 · ${sel.options[sel.selectedIndex].text}`;
    if (comfortShowsBothBands()) line += ' · 80% + 90% shown';
    parts.push(line);
    // Air speed is an assumption, not a measurement, so it is always stated on
    // the chart and in exports -- including when left at the baseline.
    const dt = comfortAirSpeedDt();
    parts.push(dt > 0
      ? `Assumed air speed: ${state.comfortAirSpeed} m/s (upper limit +${dt.toFixed(1)}°C above 25°C, ASHRAE 55 Table 5-13; dotted line = limit without it)`
      : `Assumed air speed: ${state.comfortAirSpeed} m/s (no adjustment)`);
  }
  if (extSrcText) parts.push(extSrcText);
  return parts.join('<br>') || '';
}

// Returns grey "(OmniSense)" HTML suffix for Omnisense sensors, empty string otherwise.
function omniSuffix(source) {
  return source === 'Omnisense' ? '<span style="color:#aaa"> (OmniSense)</span>' : '';
}
function meteoSuffix(id) {
  return isOpenMeteo(id) ? '<span style="color:#aaa"> (Open-Meteo)</span>' : '';
}
function dsLabel() {
  const s = document.getElementById('dataset-select');
  const opt = s.options[s.selectedIndex];
  return opt ? opt.text.replace(/^[\u00a0\s]+/, '') : '';
}
// Display name for any dataset key, indent-free (used for the other side of a
// cross-dataset comparison).
function dsLabelFor(key) {
  const d = ALL_DATA[key];
  return (d && d.meta && (t(key) !== key ? t(key) : d.meta.label)) || key;
}
// ── Site-local time ───────────────────────────────────────────────────────────
// Loggers record wall-clock time at their site, and that is what the charts must
// show - never the viewer's browser timezone, and never a single global offset,
// since ARC UK observes DST and ARC Tanzania does not.
//
// Zones without DST are answered by a constant. For the rest, the UTC offset is
// resolved with Intl and memoised per UTC hour: DST transitions land exactly on
// an hour boundary, so an hour bucket has one unambiguous offset, and a few
// thousand cached buckets cover years of data.
const TZ_FIXED_OFFSET = {'Africa/Dar_es_Salaam': 3 * 3600 * 1000};
const _tzOffsetCache = new Map();
const _tzFormatters = new Map();
function _tzFormatter(tz) {
  let f = _tzFormatters.get(tz);
  if (!f) {
    f = new Intl.DateTimeFormat('en-GB', {timeZone: tz, hourCycle: 'h23',
      year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit'});
    _tzFormatters.set(tz, f);
  }
  return f;
}
function tzOffsetMs(tz, ms) {
  const fixed = TZ_FIXED_OFFSET[tz];
  if (fixed !== undefined) return fixed;
  // Intl throws on an invalid date. A single bad timestamp should degrade to a
  // wrong offset, not stop the chart rendering.
  if (!isFinite(ms)) return 0;
  const bucket = Math.floor(ms / 3600000);
  const key = tz + '|' + bucket;
  let off = _tzOffsetCache.get(key);
  if (off === undefined) {
    const bucketMs = bucket * 3600000;
    const p = {};
    for (const part of _tzFormatter(tz).formatToParts(new Date(bucketMs))) p[part.type] = part.value;
    off = Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour % 24, +p.minute, +p.second) - bucketMs;
    _tzOffsetCache.set(key, off);
  }
  return off;
}
// IANA zone of the dataset currently on screen.
function dsTimezone() {
  const d = (typeof ALL_DATA !== 'undefined' && typeof dataset === 'function') ? dataset() : null;
  return (d && d.meta && d.meta.timezone) || 'Africa/Dar_es_Salaam';
}
// How that zone is annotated on axes, e.g. 'EAT, UTC+03:00' or 'GMT/BST'.
function dsTzLabel() {
  const d = (typeof ALL_DATA !== 'undefined' && typeof dataset === 'function') ? dataset() : null;
  return (d && d.meta && d.meta.tzLabel) || 'EAT, UTC+03:00';
}
// A Date whose *UTC* fields read as site-local time. Every caller reads it with
// getUTC*, which is what keeps the browser's own timezone out of the result.
function localDate(ms) { return new Date(ms + tzOffsetMs(dsTimezone(), ms)); }
// Inverse of localDate: site-local wall-clock fields → epoch ms. The first pass
// picks an offset from the guessed instant, the second corrects it when that
// guess fell the wrong side of a DST transition.
function localToMs(y, mo, d, h, mi, s) {
  const tz = dsTimezone();
  const wall = Date.UTC(y, mo, d, h || 0, mi || 0, s || 0);
  return wall - tzOffsetMs(tz, wall - tzOffsetMs(tz, wall));
}
// Converts a UTC epoch ms value to a site-local time string (YYYY-MM-DD HH:MM:SS).
// Plotly treats bare date strings as calendar-absolute (no browser-timezone
// conversion), so timestamps display identically for every viewer.
function toLocalString(ms) {
  return localDate(ms).toISOString().slice(0, 19).replace('T', ' ');
}

// ── Seasons ───────────────────────────────────────────────────────────────────
// Seasons are regional. A scheme maps every month to a season index; a season
// may occupy more than one block of the year (Kiangazi and UK winter both do),
// so there may be more or fewer than four and they are not in month order.
const SEASON_SCHEMES = __SEASON_SCHEMES__;
function seasonScheme() {
  const d = (typeof ALL_DATA !== 'undefined' && typeof dataset === 'function') ? dataset() : null;
  return SEASON_SCHEMES[(d && d.meta && d.meta.seasonScheme) || 'tz'];
}
// Season names in the active language.
function seasonLabels() {
  const s = seasonScheme();
  return (currentLang === 'sw' && s.labelsSw) ? s.labelsSw : s.labels;
}

// ── Line graph ────────────────────────────────────────────────────────────────
function renderLineGraph() {
  const {start, end} = getTimeRange();
  const m = dataset().meta;
  const traces = [], shapes = [], annotations = [];
  let dataMinMs = Infinity, dataMaxMs = -Infinity;
  let yMin = Infinity, yMax = -Infinity;
  const lineSet = new Set(m.lineLoggers || m.loggers);
  const extSet = new Set(m.externalLoggers || []);

  const iterations = getCompareIterations();
  for (const iter of iterations) {
    const savedFilters = state.substratFilters;
    const savedCombine = state.substratCombine;
    state.substratFilters = iter.substratFilters;
    state.substratCombine = iter.substratCombine;
    const namePrefix = iter.setLabel ? '[' + iter.setLabel + '] ' : '';

    for (const loggerId of m.loggers) {
      const _mainSelected = iter.selectedLoggers.has(loggerId) && lineSet.has(loggerId);
      const _wbWanted = state.wetBulbEnabled && state.wetBulbLoggers.has(loggerId) && lineSet.has(loggerId) && state.selectedMetrics.has('temperature');
      if (!_mainSelected && !_wbWanted) continue;
      const series = dataset().series[loggerId];
      if (!series) continue;
      let filtered = filterSeries(series, start, end);
      if (!filtered) continue;
      filtered = applyAnomalousFilter(filtered, loggerId);
      if (!filtered) continue;

      const color = iter.colorMap[loggerId] || m.colors[loggerId];
      const isExtTT = extSet.has(loggerId) && m.loggerSources[loggerId] === 'TinyTag';
      const name = namePrefix + lnb(loggerId, true) + (isExtTT ? ' <span style="color:#aaa">(TinyTag)</span>' : '');
      const source = m.loggerSources[loggerId] || '';
      const idLabel = (loggerId === 'govee' || isOpenMeteo(loggerId)) ? '' : ` · ID: ${displayId(loggerId)}`;
      const freqLabel = state.historicMode
        ? (isOpenMeteo(loggerId) ? ' <span style="color:#aaa">(hourly avg.)</span>'
          : source === 'TinyTag' ? ' <span style="color:#aaa">(hourly avg.)</span>'
          : source === 'Omnisense' ? ' <span style="color:#aaa">(5-min avg.)</span>'
          : '') : '';
      const lgGroup = iter.setLabel ? 'compare_s' + iter.setIndex : loggerId;
      const _wbAnnotation = (_wbWanted && _mainSelected) ? ' <span style="color:#aaa">+ ' + t('wetBulbSuffix') + '</span>' : '';

      if (_mainSelected) {
        // Track actual data bounds
        if (filtered.timestamps.length) {
          const first = filtered.timestamps[0], last = filtered.timestamps[filtered.timestamps.length - 1];
          if (first < dataMinMs) dataMinMs = first;
          if (last > dataMaxMs) dataMaxMs = last;
        }
        let firstMetric = true;
        for (const metric of ['temperature','humidity']) {
          if (!state.selectedMetrics.has(metric)) continue;
          // Temperature-only series (surface probes) carry no humidity: draw no empty trace
          if (!filtered[metric].some(v => v != null)) continue;
          const {x, y} = buildGapArrays(filtered.timestamps, filtered[metric]);
          for (const v of y) { if (v != null) { if (v < yMin) yMin = v; if (v > yMax) yMax = v; } }
          const unit = metric === 'temperature' ? '°C' : '%RH';
          traces.push({x, y, type:'scatter', mode:'lines', name: name + meteoSuffix(loggerId) + omniSuffix(source) + freqLabel + (firstMetric ? _wbAnnotation : ''), line:{color, width:1.4},
            opacity:0.35, connectgaps:false, legendgroup:lgGroup, showlegend:(!iter.setLabel && firstMetric), meta:{loggerId:displayId(loggerId), unit},
            hovertemplate:`${name}<br>%{x|%d/%m/%Y %H:%M}<br>${metric==='temperature'?t('tempOnly'):t('humidOnly')}: %{y:.1f}${unit}<br>${t('source')}: ${source}${idLabel}<extra></extra>`});
          firstMetric = false;
        }
      }

      // Wet bulb trace (dashed, same colour) - renders even if main logger is deselected
      if (_wbWanted) {
        const wbY = filtered.timestamps.map((_, i) => {
          const T = filtered.temperature[i], RH = filtered.humidity[i];
          if (T == null || RH == null) return null;
          const _wb = stullWetBulb(T, RH);
          return _wb != null ? +_wb.toFixed(2) : null;
        });
        const {x: wbX, y: wbYArr} = buildGapArrays(filtered.timestamps, wbY);
        for (const v of wbYArr) { if (v != null) { if (v < yMin) yMin = v; if (v > yMax) yMax = v; } }
        // Ensure data bounds are set even when parent logger is deselected
        if (filtered.timestamps.length) {
          const first = filtered.timestamps[0], last = filtered.timestamps[filtered.timestamps.length - 1];
          if (first < dataMinMs) dataMinMs = first;
          if (last > dataMaxMs) dataMaxMs = last;
        }
        const wbName = name + ' ' + t('wetBulbSuffix');
        const _dispName = lnb(loggerId);
        const _srcLabel = (source ? ' · ' + source : '') + idLabel;
        // T and RH always come from the same series; show one source line.
        // If they ever differ, fall back to two separate lines.
        const _tSrc = _dispName + _srcLabel, _rhSrc = _dispName + _srcLabel;
        const _srcHover = _tSrc === _rhSrc
          ? `${t('source')}: ${_tSrc}`
          : `${t('tempOnly')}: ${_tSrc}<br>${t('humidOnly')}: ${_rhSrc}`;
        traces.push({x: wbX, y: wbYArr, type:'scatter', mode:'lines',
          name: wbName, line:{color, width:1.4, dash:'dash'},
          opacity:0.35, connectgaps:false, legendgroup: _mainSelected ? lgGroup : lgGroup + '_wb', showlegend: !_mainSelected && !iter.setLabel, meta:{loggerId:displayId(loggerId)},
          hovertemplate:`${wbName}<br>%{x|%d/%m/%Y %H:%M}<br>${t('wetBulbHover')}: %{y:.1f}°C<br>${_srcHover}<extra></extra>`});
      }
    }

    // Cross-dataset loggers (other buildings in compare mode)
    if (iter.selectedCrossLoggers) {
      for (const otherKey of Object.keys(iter.selectedCrossLoggers)) {
        const crossSet = iter.selectedCrossLoggers[otherKey];
        if (!crossSet || crossSet.size === 0) continue;
        const otherDs = ALL_DATA[otherKey];
        if (!otherDs) continue;
        const otherM = otherDs.meta;
        const otherName = dsLabelFor(otherKey);
        for (const lid of crossSet) {
          const series = otherDs.series[lid];
          if (!series) continue;
          let filtered = filterSeries(series, start, end);
          if (!filtered) continue;
          if (filtered.timestamps.length) {
            const first = filtered.timestamps[0], last = filtered.timestamps[filtered.timestamps.length - 1];
            if (first < dataMinMs) dataMinMs = first;
            if (last > dataMaxMs) dataMaxMs = last;
          }
          const origColor = otherM.colors[lid] || '#999';
          // In compare mode, use set colour; otherwise use logger's own colour
          const color = iter.baseColor || origColor;
          const dispName = lnFrom(otherM, lid);
          const crossPrefix = namePrefix + otherName + ' - ';
          const source = otherM.loggerSources[lid] || '';
          const lgGroup = iter.setLabel ? 'compare_s' + iter.setIndex : 'cross_' + otherKey + '_' + lid;
          for (const metric of ['temperature','humidity']) {
            if (!state.selectedMetrics.has(metric)) continue;
            // Temperature-only series (surface probes) carry no humidity: draw no empty trace
            if (!filtered[metric].some(v => v != null)) continue;
            const {x, y} = buildGapArrays(filtered.timestamps, filtered[metric]);
            for (const v of y) { if (v != null) { if (v < yMin) yMin = v; if (v > yMax) yMax = v; } }
            const unit = metric === 'temperature' ? '\u00b0C' : '%RH';
            traces.push({x, y, type:'scatter', mode:'lines',
              name: crossPrefix + dispName + (source ? ' <span style="color:#aaa">(' + source + ')</span>' : ''),
              line:{color, width:1.4}, opacity:0.35, connectgaps:false,
              legendgroup:lgGroup, showlegend:!iter.setLabel,
              hovertemplate:`${crossPrefix}${dispName}<br>%{x|%d/%m/%Y %H:%M}<br>${metric==='temperature'?t('tempOnly'):t('humidOnly')}: %{y:.1f}${unit}<br>${t('source')}: ${source}<extra></extra>`});
          }
        }
      }
    }

    // In compare mode, add a single legend entry per set
    if (iter.setLabel) {
      traces.push({x:[null], y:[null], type:'scatter', mode:'lines',
        name: iter.legendName, line:{color: iter.baseColor, width:3},
        legendgroup:'compare_s' + iter.setIndex, showlegend:true, hoverinfo:'skip'});
    }

    state.substratFilters = savedFilters;
    state.substratCombine = savedCombine;
  }

  // Fall back to time filter range if no data traces
  const _lineHasData = dataMinMs !== Infinity;
  if (dataMinMs === Infinity) { dataMinMs = start; dataMaxMs = end; }

  // Expand bounds for historic/climate data before drawing threshold/season lines
  const showingHistoric = historicData() && state.historicMode;
  const historicFiltered = [];
  if (showingHistoric) {
    historicData().series.forEach(s => {
      const allDates = s.timestamps.map(t => new Date(t));
      const idx = [];
      for (let i = 0; i < allDates.length; i++) {
        const ms = allDates[i].getTime();
        if (ms >= start && ms <= end) idx.push(i);
      }
      const fx = idx.map(i => allDates[i]);
      const fy = idx.map(i => s.values[i]);
      if (fx.length > 0) {
        const fMin = fx[0].getTime(), fMax = fx[fx.length-1].getTime();
        if (fMin < dataMinMs) dataMinMs = fMin;
        if (fMax > dataMaxMs) dataMaxMs = fMax;
      }
      historicFiltered.push({id: s.id, label: s.label, x: fx, y: fy});
    });
  }

  // Threshold and season lines span the full visible range
  const rangeMinMs = state.timeMode === 'all' ? dataMinMs : start;
  const rangeMaxMs = state.timeMode === 'all' ? dataMaxMs : end;
  const thrBand = thresholdBand();
  if (state.showThreshold && thrBand) {
    shapes.push({type:'rect', xref:'x', yref:'y',
      x0:toLocalString(rangeMinMs), x1:toLocalString(rangeMaxMs), y0:thrBand.low, y1:thrBand.high,
      fillcolor:'rgba(231,76,60,0.12)', line:{width:0}});
    traces.push({x:[null], y:[null], type:'scatter', mode:'lines',
      name:thresholdLabel(), line:{color:'rgba(231,76,60,0.35)', width:8},
      hoverinfo:'skip', showlegend:true});
  }

  // Whether any season label is actually drawn, which is not the same as the
  // checkbox being on: a window shorter than the gap between two boundaries
  // contains none. The top margin is reserved for those rotated labels, so
  // keying it off the checkbox alone left an empty strip above the plot.
  let hasSeasonLabels = false;
  if (state.showSeasonLines) {
    const seasons = getSeasonBoundaries(rangeMinMs, rangeMaxMs);
    hasSeasonLabels = seasons.length > 0;
    seasons.forEach(s => {
      shapes.push({type:'line', xref:'x', yref:'paper', x0:toLocalString(s.ts), x1:toLocalString(s.ts), y0:0, y1:1, line:{color:'#bbb', width:1, dash:'dot'}});
      annotations.push({x:toLocalString(s.ts), xref:'x', yref:'paper', y:1.01, yanchor:'bottom', xanchor:'left', text:s.name, showarrow:false, font:{size:9, color:'#888'}, textangle:-30});
    });
  }

  // Climate data traces (ERA5 historic + SSP projections)
  if (showingHistoric) {
    // Narrow view (year/month/week/day or between ≤1 year): expand each annual point to span
    // Jan 1→Dec 31 so a single-year zoom shows a horizontal line instead of an invisible dot.
    // Wide view (all time, multi-year between): use original single-point-per-year connected line.
    const ONE_YEAR_MS = 365.25 * 24 * 3600 * 1000;
    const narrowView = state.timeMode === 'year' || state.timeMode === 'season' || state.timeMode === 'month' ||
      state.timeMode === 'week' || state.timeMode === 'day' ||
      (state.timeMode === 'between' && (end - start) <= ONE_YEAR_MS);
    historicFiltered.forEach(s => {
      if (s.x.length === 0) return;
      if (!state.selectedHistoricSeries.has(s.id)) return;
      for (const v of s.y) { if (v < yMin) yMin = v; if (v > yMax) yMax = v; }
      const color = CLIMATE_COLORS[s.id] || '#999';
      const climLabel = s.label + ' <span style="color:#aaa">(annual avg.)</span>';
      let px, py, traceMode;
      if (narrowView) {
        px = []; py = [];
        for (let i = 0; i < s.x.length; i++) {
          const yr = s.x[i].getUTCFullYear();
          px.push(new Date(Date.UTC(yr, 0, 1)));
          px.push(new Date(Date.UTC(yr, 11, 31)));
          py.push(s.y[i]); py.push(s.y[i]);
        }
        traceMode = 'lines';
      } else {
        px = s.x; py = s.y; traceMode = 'lines+markers';
      }
      traces.push({x:px, y:py, type:'scatter', mode:traceMode,
        name:climLabel, line:{color, width:2},
        ...(traceMode === 'lines+markers' ? {marker:{size:3}} : {}),
        opacity:0.85, legendgroup:'climate-'+s.id, meta:{loggerId:'climate-'+s.id},
        hovertemplate:`${s.label}<br>%{x|%Y}<br>Temp: %{y:.2f}°C<extra></extra>`});
    });
  }

  // Y-axis: pad to nearest 1.5°C
  const yPad = 1.5;
  const yLo = yMin !== Infinity ? Math.floor((yMin - yPad) / yPad) * yPad : undefined;
  const yHi = yMax !== -Infinity ? Math.ceil((yMax + yPad) / yPad) * yPad : undefined;

  const hasTemp = state.selectedMetrics.has('temperature');
  const hasHum  = state.selectedMetrics.has('humidity');
  const yTitle  = hasTemp && hasHum ? t('tempHumidAxis') : hasTemp ? t('tempAxis') : t('humidAxis');
  const ySuffix = hasTemp && hasHum ? '' : hasTemp ? '\u00b0C' : '%RH';
  const chartTitle = hasTemp && hasHum ? t('tempAndHumid') : hasTemp ? t('tempOnly') : t('humidOnly');
  const dsl = dsLabel();
  const sm = window.innerWidth < 680;

  const _hist = historicData();
  const plotTitle = (state.historicMode && _hist)
    ? `${_hist.label} - ${t('historicProjectedTitle')}`
    : `${dsl} - ${chartTitle}`;
  const barTitle = plotTitle.replace(/&amp;/g, '&');
  return {traces, layout: {
    autosize:true, font:{family:'Ubuntu, sans-serif'}, margin:{l:sm?45:65, r:sm?8:20, t:hasSeasonLabels?(sm?70:85):(sm?6:10), b:sm?40:60},
    xaxis:{title:t('dateTime') + ' <i><span style="color:#aaa">(' + dsTzLabel() + ')</span></i>', type:'date', showgrid:true, gridcolor:'#eee', range: state.timeMode === 'all' ? [toLocalString(dataMinMs), toLocalString(dataMaxMs)] : [toLocalString(start), toLocalString(end)],
      nticks:20, tickangle:-30, automargin:true},
    yaxis:{title:yTitle, ticksuffix:ySuffix, showgrid:true, gridcolor:'#eee', range: yLo !== undefined ? [yLo, yHi] : undefined},
    legend:{orientation:'v', x:1.01, y:1, xanchor:'left', ...legendStyle(state.selectedLoggers.size), itemclick:false, itemdoubleclick:false},
    plot_bgcolor:'white', paper_bgcolor:'white', shapes,
    annotations: [...annotations, ...(isFinite(dataMinMs) ? [dateRangeAnnotation(dataMinMs, dataMaxMs, true)] : [])],
    hovermode:'closest', hoverlabel:{font:{family:'Ubuntu, sans-serif'}},
  }, title: barTitle, _noData: !_lineHasData && !showingHistoric};
}

// ── Date-range annotation (visible in PNG exports) ────────────────────────────
// Returns actual [minMs, maxMs] of timestamps within [startMs, endMs], or null if none.
function actualDataRange(timestamps, startMs, endMs) {
  let lo = -1, hi = -1;
  for (let i = 0; i < timestamps.length; i++) { if (timestamps[i] >= startMs) { lo = i; break; } }
  for (let i = timestamps.length - 1; i >= 0; i--) { if (timestamps[i] <= endMs) { hi = i; break; } }
  if (lo < 0 || hi < lo) return null;
  return [timestamps[lo], timestamps[hi]];
}
function fmtDateLocal(ms, isStart) {
  // Read in site-local time, so the UTC date/hour fields reflect local time
  let d = localDate(ms);
  const hour = d.getUTCHours();
  // If a start reading falls in the last hour of the day, attribute it to the next day
  if (isStart && hour >= 23) d = new Date(d.getTime() + 24 * 3600 * 1000);
  // If an end reading falls in the first hour of the day, attribute it to the previous day
  if (!isStart && hour < 1) d = new Date(d.getTime() - 24 * 3600 * 1000);
  return `${String(d.getUTCDate()).padStart(2,'0')}/${String(d.getUTCMonth()+1).padStart(2,'0')}/${d.getUTCFullYear()}`;
}
function dateRangeAnnotation(actualStartMs, actualEndMs, atTop, extraLine) {
  let text = `${t('dataRangesFrom')} ${fmtDateLocal(actualStartMs, true)} ${t('dataRangesTo')} ${fmtDateLocal(actualEndMs, false)}`;
  if (extraLine) text += `<br>${extraLine}`;
  return {
    xref: 'paper', yref: 'paper',
    x: 1, y: atTop ? 1 : 0,
    xanchor: 'right', yanchor: atTop ? 'top' : 'bottom',
    text,
    showarrow: false,
    font: {size: 10, color: '#888'},
    bgcolor: 'rgba(255,255,255,0.75)',
    borderpad: 3,
  };
}

// ── Position running mean info icon next to x-axis title ─────────────────────
function positionComfortOverlays() {
  const chartEl = document.getElementById('chart');
  const rmIcon = document.getElementById('rm-xaxis-info-icon');
  if (state.chartType !== 'comfort') { rmIcon.style.display = 'none'; return; }
  // Use Plotly's internal layout to find the x-axis title position
  const fl = chartEl._fullLayout;
  if (fl && fl.xaxis && fl.xaxis._offset !== undefined) {
    const cr = chartEl.getBoundingClientRect();
    // _offset is the left edge of the axis, _length is its width
    // Find the actual x-axis title text element in the SVG
    const allText = chartEl.querySelectorAll('text');
    let xTitleText = null;
    const axisTitle = t('runningMeanAxis');
    for (const txt of allText) {
      if (txt.textContent && txt.textContent.includes('°C') && txt.getAttribute('data-unformatted') === axisTitle) {
        xTitleText = txt; break;
      }
    }
    // Fallback: find any text matching the axis title
    if (!xTitleText) {
      for (const txt of allText) {
        if (txt.textContent === axisTitle || (txt.getAttribute('data-unformatted') || '') === axisTitle) {
          xTitleText = txt; break;
        }
      }
    }
    if (xTitleText) {
      const xr = xTitleText.getBoundingClientRect();
      rmIcon.style.display = '';
      rmIcon.style.left = (xr.right + 4) + 'px';
      rmIcon.style.top = (xr.top + (xr.height - 14) / 2) + 'px';
    } else {
      rmIcon.style.display = 'none';
    }
  } else {
    rmIcon.style.display = 'none';
  }

  // Handled by CSS: #chart.comfort-mode .annotation:hover { opacity: 0.08 }
}

// ── Histogram ────────────────────────────────────────────────────────────────
function renderHistogram() {
  const {start, end} = getTimeRange();
  const m = dataset().meta;
  const traces = [];
  let globalMin = Infinity, globalMax = -Infinity;
  let actualStartMs = Infinity, actualEndMs = -Infinity;
  const histSet = new Set(m.histogramLoggers || m.loggers);

  const iterations = getCompareIterations();
  for (const iter of iterations) {
    const savedFilters = state.substratFilters;
    const savedCombine = state.substratCombine;
    state.substratFilters = iter.substratFilters;
    state.substratCombine = iter.substratCombine;
    const namePrefix = iter.setLabel ? '[' + iter.setLabel + '] ' : '';

    for (const loggerId of m.loggers) {
      if (!iter.selectedLoggers.has(loggerId)) continue;
      if (!histSet.has(loggerId)) continue;
      const series = dataset().series[loggerId];
      if (!series) continue;
      let filtered = filterSeries(series, start, end);
      if (!filtered) continue;
      filtered = applyAnomalousFilter(filtered, loggerId);
      if (!filtered) continue;
      filtered = applySubstratFilter(filtered);
      if (!filtered) continue;
      const range = actualDataRange(series.timestamps, start, end);
      if (range) { actualStartMs = Math.min(actualStartMs, range[0]); actualEndMs = Math.max(actualEndMs, range[1]); }

      const color = iter.colorMap[loggerId] || m.colors[loggerId];
      const source = m.loggerSources[loggerId] || '';
      const isExtTT = (m.externalLoggers || []).includes(loggerId) && source === 'TinyTag';
      const name = namePrefix + lnb(loggerId, true) + (isExtTT ? ' <span style="color:#aaa">(TinyTag)</span>' : '');
      const lgGroup = iter.setLabel ? 'compare_s' + iter.setIndex : loggerId;
      let firstMetric = true;

      for (const metric of ['temperature', 'humidity']) {
        if (!state.selectedMetrics.has(metric)) continue;
        const values = filtered[metric].filter(v => v != null);
        if (values.length === 0) continue;
        for (const v of values) { if (v < globalMin) globalMin = v; if (v > globalMax) globalMax = v; }
        const unit = metric === 'temperature' ? '\u00b0C' : '%RH';
        traces.push({
          x: values,
          type: 'histogram',
          histnorm: 'probability',
          name: name + meteoSuffix(loggerId) + omniSuffix(source),
          xbins: {size: 1},
          marker: {color, opacity: state.histogramBarmode === 'overlay' ? 0.55 : 0.85},
          legendgroup: lgGroup,
          showlegend: (!iter.setLabel && firstMetric),
          meta: {loggerId: displayId(loggerId), unit},
          hovertemplate: `${name}<br>%{x:.1f}${unit}: %{y:.1%} of readings<extra></extra>`,
        });
        firstMetric = false;
      }
    }

    // In compare mode, add a single legend entry per set
    if (iter.setLabel) {
      traces.push({x:[null], type:'histogram',
        name: iter.legendName, marker:{color: iter.baseColor},
        legendgroup:'compare_s' + iter.setIndex, showlegend:true, hoverinfo:'skip'});
    }

    state.substratFilters = savedFilters;
    state.substratCombine = savedCombine;
  }

  // Climate series traces (only when historic mode is active and temperature metric selected)
  if (historicData() && state.historicMode && state.selectedMetrics.has('temperature')) {
    historicData().series.forEach(s => {
      if (!state.selectedHistoricSeries.has(s.id)) return;
      const values = s.values.filter(v => v != null);
      if (values.length === 0) return;
      for (const v of values) { if (v < globalMin) globalMin = v; if (v > globalMax) globalMax = v; }
      const color = CLIMATE_COLORS[s.id] || '#999';
      traces.push({
        x: values,
        type: 'histogram',
        histnorm: 'probability',
        name: s.label + ' (annual avg.)',
        xbins: {size: 1},
        marker: {color, opacity: state.histogramBarmode === 'overlay' ? 0.45 : 0.75, line: {width: 1.5, color}},
        legendgroup: 'climate-' + s.id,
        meta: {loggerId: 'climate-' + s.id},
        hovertemplate: `${s.label}<br>%{x:.1f}\u00b0C: %{y:.1%} of years<extra></extra>`,
      });
    });
  }

  const hasTemp = state.selectedMetrics.has('temperature');
  const hasHum  = state.selectedMetrics.has('humidity');
  const xTitle  = hasTemp && hasHum ? t('tempHumidAxis') : hasTemp ? t('tempAxis') : t('humidAxis');
  const chartTitle = hasTemp && hasHum ? t('tempAndHumidDist')
    : hasTemp ? t('tempDist') : t('humidDist');
  const dsl = dsLabel();
  const sm = window.innerWidth < 680;

  // Tick labels: stagger only when the x range exceeds 60 units (otherwise labels fit without stagger)
  const xRange = isFinite(globalMin) && isFinite(globalMax) ? globalMax - globalMin : 0;
  const useStagger = xRange > 60;
  const TICK_FONT = {size: 11, color: '#444'};

  const tickvals = [], ticktext = [], tickAnnotations = [];
  if (isFinite(globalMin) && isFinite(globalMax)) {
    for (let v = Math.floor(globalMin); v <= Math.ceil(globalMax); v++) {
      tickvals.push(v);
      if (useStagger && v % 2 !== 0) {
        // Odd values: blank built-in label + annotation slightly below even labels
        ticktext.push('');
        tickAnnotations.push({
          x: v, xref: 'x',
          y: -0.025, yref: 'paper',
          text: String(v),
          showarrow: false,
          font: TICK_FONT,
          xanchor: 'center', yanchor: 'top',
          textangle: 0,
          captureevents: false,
        });
      } else {
        ticktext.push(String(v));
      }
    }
  }

  // Overheating threshold range (per region; absent where none is defined)
  const shapes = [];
  const histThr = thresholdBand();
  if (state.showThreshold && hasTemp && histThr) {
    shapes.push({type:'rect', xref:'x', yref:'paper', x0:histThr.low, x1:histThr.high, y0:0, y1:1,
      fillcolor:'rgba(231,76,60,0.12)', line:{width:0}});
  }

  updateHistogramStats(start, end);

  const histAnnotations = [...tickAnnotations,
    ...(isFinite(actualStartMs) ? [dateRangeAnnotation(actualStartMs, actualEndMs, true)] : [])];
  return {traces, layout: {
    autosize:true, font:{family:'Ubuntu, sans-serif'}, margin:{l:sm?45:65, r:sm?8:20, t:sm?20:36, b:useStagger?(sm?80:85):(sm?60:70)},
    xaxis:{title:xTitle, showgrid:true, gridcolor:'#eee', tickangle:0,
      tickfont: TICK_FONT,
      tickmode: tickvals.length ? 'array' : undefined,
      tickvals: tickvals.length ? tickvals : undefined,
      ticktext: tickvals.length ? ticktext : undefined},
    yaxis:{title: state.histogramBarmode === 'overlay' ? t('proportionAxis') : t('sumAxis'), tickformat:'.0%', showgrid:true, gridcolor:'#eee'},
    barmode: state.histogramBarmode, shapes, annotations: histAnnotations,
    legend:{orientation:'v', x:1.01, y:1, xanchor:'left', ...legendStyle(state.selectedLoggers.size), itemclick:false, itemdoubleclick:false},
    plot_bgcolor:'white', paper_bgcolor:'white',
    hovermode:'closest',
    hoverlabel:{font:{family:'Ubuntu, sans-serif'}},
  }, title: (`${dsl} - ${chartTitle}`).replace(/&amp;/g, '&'), _noData: !isFinite(globalMin)};
}

// ── Shared stats helpers (used by both histogram and comfort stats) ───────────
function buildGapDropdown(ddId, wrapId, seriesInfo, allAvailableInfo, start, end, context) {
  const periods = findCompletePeriods(seriesInfo, start, end, allAvailableInfo);
  const hasAny = periods.primary.length > 0 || periods.secondary.length > 0 || periods.sourceGroups.length > 0;
  if (!hasAny) return;
  const dd = document.getElementById(ddId);
  dd.innerHTML = '';
  const ph = document.createElement('option');
  ph.value = ''; ph.textContent = 'Jump to a complete period\u2026'; ph.disabled = true; ph.selected = true;
  dd.appendChild(ph);
  if (periods.primary.length > 0) {
    const g1 = document.createElement('optgroup');
    g1.label = 'Complete for all selected loggers';
    periods.primary.forEach(p => { const o = document.createElement('option'); o.value = JSON.stringify(p); o.textContent = p.label; g1.appendChild(o); });
    dd.appendChild(g1);
  }
  if (periods.secondary.length > 0) {
    const g2 = document.createElement('optgroup');
    const gl = {year:'years',season:'seasons',month:'months',week:'weeks'}[state.timeMode] || 'periods';
    g2.label = `Other complete ${gl} (all loggers)`;
    periods.secondary.forEach(p => { const o = document.createElement('option'); o.value = JSON.stringify(p); o.textContent = p.label; g2.appendChild(o); });
    dd.appendChild(g2);
  }
  for (const sg of periods.sourceGroups) {
    if (sg.primary.length > 0) {
      const g = document.createElement('optgroup');
      g.label = `Complete for ${sg.source} loggers (${sg.count})`;
      sg.primary.forEach(p => { const o = document.createElement('option'); o.value = JSON.stringify(Object.assign({}, p, {sourceType: sg.source})); o.textContent = p.label; g.appendChild(o); });
      dd.appendChild(g);
    }
    if (sg.secondary.length > 0) {
      const g = document.createElement('optgroup');
      const gl = {year:'years',season:'seasons',month:'months',week:'weeks'}[state.timeMode] || 'periods';
      g.label = `Other ${gl} - ${sg.source} only`;
      sg.secondary.forEach(p => { const o = document.createElement('option'); o.value = JSON.stringify(Object.assign({}, p, {sourceType: sg.source})); o.textContent = p.label; g.appendChild(o); });
      dd.appendChild(g);
    }
  }
  dd.onchange = function() { if (!this.value) return; navigateToPeriod(JSON.parse(this.value), context); };
  document.getElementById(wrapId).classList.remove('hidden');
}

function renderStatsBoxes(grid, roomStats, gapInfoMap, gapTip, start, end) {
  const m = dataset().meta;
  roomStats.forEach(({id, name, pct, hasGap}) => {
    const div = document.createElement('div');
    div.className = 'room-item' + (hasGap ? ' has-gap' : '');
    const src = (m.loggerSources && m.loggerSources[id]) || '';
    const idStr = (id === 'govee' || isOpenMeteo(id)) ? '' : id;
    const pctStr = pct !== null ? pct.toFixed(1) + '%' : '';
    const normalHTML = pctStr ? `<div class="room-name">${name}</div><div class="room-pct">${pctStr}</div>` : `<div class="room-name">${name}</div>`;
    const hoverHTML = `<div class="room-name">${name}</div><div class="room-src">${src}${idStr ? ' \u00b7 ' + idStr : ''}</div>`;
    div.innerHTML = normalHTML;
    if (hasGap) {
      div.addEventListener('mouseenter', () => {
        gapTip.innerHTML = gapTooltipHTML(gapInfoMap[id], start, end);
        gapTip.style.display = 'block';
        const rect = div.getBoundingClientRect();
        let left = rect.right + 8;
        if (left + 280 > window.innerWidth) left = rect.left - 288;
        gapTip.style.left = Math.max(4, left) + 'px';
        gapTip.style.top = Math.max(4, rect.top) + 'px';
      });
      div.addEventListener('mouseleave', () => { gapTip.style.display = 'none'; });
    } else {
      div.addEventListener('mouseenter', () => { div.innerHTML = hoverHTML; });
      div.addEventListener('mouseleave', () => { div.innerHTML = normalHTML; });
    }
    grid.appendChild(div);
  });
}

// ── Histogram stats ──────────────────────────────────────────────────────────
function updateHistogramStats(start, end) {
  const histStatsPanel = document.getElementById('histogram-stats');
  if (!document.getElementById('cb-temperature').checked) {
    histStatsPanel.classList.add('hidden');
    return;
  }
  histStatsPanel.classList.remove('hidden');
  const overall = document.getElementById('hist-overall');
  const grid = document.getElementById('hist-room-grid');
  const statsBox = document.getElementById('hist-stats-box');
  const warnDiv = document.getElementById('hist-gap-warning');
  const dropWrap = document.getElementById('hist-gap-dropdown-wrap');
  const gapTip = document.getElementById('hist-gap-tip');
  grid.innerHTML = '';
  gapTip.style.display = 'none';
  warnDiv.classList.add('hidden');
  dropWrap.classList.add('hidden');
  statsBox.classList.remove('has-gaps');
  const m = dataset().meta;
  const extSet = new Set(m.externalLoggers || []);
  const histSet = new Set(m.histogramLoggers || m.loggers);
  let totalBelow = 0, totalAll = 0;
  const roomStats = [];
  const gapInfoMap = {};
  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    if (!histSet.has(loggerId)) continue;
    if (extSet.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series) continue;
    // Gap detection
    const gaps = detectSeriesGaps(series.timestamps, start, end);
    gapInfoMap[loggerId] = gaps;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue; // no data in range - skip
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) continue;
    filtered = applySubstratFilter(filtered);
    if (!filtered) continue;
    let below = 0, count = 0;
    for (let i = 0; i < filtered.temperature.length; i++) {
      const t = filtered.temperature[i];
      if (t == null) continue;
      if (t < 32) below++;
      count++;
    }
    if (count === 0) continue; // no temperature readings in range
    const pct = below/count*100;
    totalBelow += below; totalAll += count;
    roomStats.push({id: loggerId, name: lnb(loggerId, true) + meteoSuffix(loggerId) + omniSuffix(m.loggerSources[loggerId] || ''), pct, hasGap: gaps.length > 0});
  }
  if (roomStats.length === 0) { histStatsPanel.classList.add('hidden'); return; }
  const overallPct = totalAll > 0 ? (totalBelow/totalAll*100).toFixed(1) : '-';
  overall.textContent = `${t('overall')}: ${overallPct}% ${t('ofTempReadingsBelow')}`;
  // Gap warning and dropdown
  const gapCount = roomStats.filter(r => r.hasGap).length;
  if (gapCount > 0) {
    statsBox.classList.add('has-gaps');
    warnDiv.classList.remove('hidden');
    warnDiv.textContent = `${t('dataCompleteness')}: ${gapCount} / ${roomStats.length} ${t('seriesHaveGaps')}`;
    const seriesInfo = roomStats.map(r => ({ts: dataset().series[r.id].timestamps, source: m.loggerSources[r.id] || 'Unknown'}));
    // Include selected external loggers in completeness check (e.g. Weather Station T&RH)
    const seriesIds = new Set(roomStats.map(r => r.id));
    for (const id of (m.externalLoggers || [])) {
      if (!seriesIds.has(id) && state.selectedLoggers.has(id) && histSet.has(id) && dataset().series[id]) {
        seriesInfo.push({ts: dataset().series[id].timestamps, source: m.loggerSources[id] || 'Unknown'});
      }
    }
    const allAvailableInfo = m.loggers.filter(id => (!extSet.has(id) || state.selectedLoggers.has(id)) && histSet.has(id) && dataset().series[id]).map(id => ({ts: dataset().series[id].timestamps, source: m.loggerSources[id] || 'Unknown'}));
    buildGapDropdown('hist-gap-dropdown', 'hist-gap-dropdown-wrap', seriesInfo, allAvailableInfo, start, end, 'histogram');
  }
  renderStatsBoxes(grid, roomStats, gapInfoMap, gapTip, start, end);
}

// ── Adaptive comfort ──────────────────────────────────────────────────────────
let _comfortExtSrcText = ''; // stored for PNG export
let _comfortLoggerSources = {}; // per-logger ext source summary for PNG legend

// Pre-parse span dates to ms for fast numeric comparison
const _spanMsCache = new WeakMap();
function _getSpanMs(spans) {
  let cached = _spanMsCache.get(spans);
  if (cached) return cached;
  cached = spans.map(sp => ({
    source: sp.source,
    fromMs: new Date(sp.from + 'T00:00:00Z').getTime(),
    toMs: new Date(sp.to + 'T23:59:59Z').getTime(),
  }));
  _spanMsCache.set(spans, cached);
  return cached;
}

function extSourcesForPoint(spans, tsMs, m) {
  if (!spans || !spans.length) return '';
  const DAY_MS = 86400000;
  const windowStart = tsMs - 7 * DAY_MS;
  const spanMs = _getSpanMs(spans);
  const sources = [];
  const seen = new Set();
  for (const sp of spanMs) {
    if (sp.toMs >= windowStart && sp.fromMs <= tsMs && !seen.has(sp.source)) {
      seen.add(sp.source);
      const name = ln(sp.source);
      const type = m.loggerSources[sp.source];
      sources.push(type ? name + ' [' + type + ']' : name);
    }
  }
  return sources.join(' + ') || '';
}

function renderAdaptiveComfort() {
  const {start, end} = getTimeRange();
  const m = dataset().meta;
  const traces = [], params = getComfortParams();
  const allExtTemps = [], allTemps = [];
  let outOfRangeCount = 0, inRangeCount = 0;
  let actualStartMs = Infinity, actualEndMs = -Infinity;
  const seenSpans = new Map();
  const perLoggerSources = {}; // loggerId → Set of source labels
  const srcLabel = (id) => {
    const name = lnb(id);
    const type = m.loggerSources[id];
    return type ? `${name} [${type}]` : name;
  };
  const iterations = getCompareIterations();
  const isCompare = state.compareEnabled && iterations.length > 1;
  for (const iter of iterations) {
    const savedFilters = state.substratFilters;
    const savedCombine = state.substratCombine;
    state.substratFilters = iter.substratFilters;
    state.substratCombine = iter.substratCombine;
    const namePrefix = iter.setLabel ? '[' + iter.setLabel + '] ' : '';

    // In compare mode, merge all loggers into one trace per set for performance
    const cmpX = [], cmpY = [], cmpHover = [], cmpColors = [];

    for (const loggerId of (m.comfortLoggers || m.roomLoggers)) {
      if (!iter.selectedLoggers.has(loggerId)) continue;
      const series = dataset().series[loggerId];
      if (!series || !series.extTemp) continue;
      let filtered = filterSeries(series, start, end);
      if (!filtered || !filtered.extTemp) continue;
      filtered = applyAnomalousFilter(filtered, loggerId);
      if (!filtered || !filtered.extTemp) continue;
      filtered = applySubstratFilter(filtered);
      if (!filtered || !filtered.extTemp) continue;
      const range = actualDataRange(series.timestamps, start, end);
      if (range) { actualStartMs = Math.min(actualStartMs, range[0]); actualEndMs = Math.max(actualEndMs, range[1]); }
      const loggerSrcSet = new Set();
      if (series.extSourceSpans) {
        for (const sp of series.extSourceSpans) {
          loggerSrcSet.add(srcLabel(sp.source));
          const prev = seenSpans.get(sp.source);
          if (!prev) seenSpans.set(sp.source, {from: sp.from, to: sp.to});
          else { if (sp.from < prev.from) prev.from = sp.from; if (sp.to > prev.to) prev.to = sp.to; }
        }
      } else if (series.extSource) {
        loggerSrcSet.add(srcLabel(series.extSource));
        if (!seenSpans.has(series.extSource)) seenSpans.set(series.extSource, null);
      }
      perLoggerSources[loggerId] = loggerSrcSet;
      for (let i = 0; i < filtered.extTemp.length; i++) {
        if (filtered.extTemp[i] != null && filtered.temperature[i] != null) {
          allExtTemps.push(filtered.extTemp[i]);
          allTemps.push(filtered.temperature[i]);
        }
      }
      const color = iter.colorMap[loggerId] || m.colors[loggerId];
      const cSource = m.loggerSources[loggerId] || '';
      const cIdLabel = loggerId === 'govee' ? '' : ` · ID: ${displayId(loggerId)}`;
      const cName = namePrefix + lnb(loggerId, true) + meteoSuffix(loggerId) + omniSuffix(cSource);

      if (isCompare) {
        // Merge into per-set arrays - skip expensive per-point customdata
        for (let i = 0; i < filtered.extTemp.length; i++) {
          cmpX.push(filtered.extTemp[i]);
          cmpY.push(filtered.temperature[i]);
          cmpHover.push([lnb(loggerId), toLocalString(filtered.timestamps[i]).slice(0, 16)]);
          cmpColors.push(color);
        }
      } else {
        const lgGroup = loggerId;
        // The x-axis here is running mean temperature, not time, so a point's
        // date is not recoverable from its position: it has to be in the hover.
        const customdata = filtered.timestamps.map(ts =>
          [toLocalString(ts).slice(0, 16), extSourcesForPoint(series.extSourceSpans, ts, m)]);
        // Readings the standard does not cover are greyed in place, so the gap
        // in applicability is visible without the data going missing.
        const ptColors = filtered.extTemp.map(ext =>
          (ext != null && !tpmaInRange(ext)) ? COMFORT_OUT_OF_RANGE_COLOR : color);
        for (const ext of filtered.extTemp) {
          if (ext == null) continue;
          tpmaInRange(ext) ? inRangeCount++ : outOfRangeCount++;
        }
        traces.push({x:filtered.extTemp, y:filtered.temperature, type:'scatter', mode:'markers',
          name:cName, marker:{color: ptColors, size:4, opacity:0.2},
          legendgroup:lgGroup, showlegend:false, meta:{loggerId:displayId(loggerId)}, customdata,
          hovertemplate:`${lnb(loggerId)}<br>${t('dateTime')}: %{customdata[0]}<br>${t('runningMean')}: %{x:.1f}°C<br>${t('roomTemp')}: %{y:.1f}°C<br>${t('extSource')}: %{customdata[1]}<br>${t('sensor')}: ${cSource}${cIdLabel}<extra></extra>`});
        traces.push({x:[null], y:[null], type:'scatter', mode:'markers',
          name:cName, marker:{color, size:10, opacity:0.8, symbol:'square', line:{width:0}},
          legendgroup:lgGroup, showlegend:true, hoverinfo:'skip', meta:{loggerId:displayId(loggerId)}});
      }
    }

    if (isCompare && cmpX.length > 0) {
      // Single merged trace per compare set - much faster than one per logger
      const lgGroup = 'compare_s' + iter.setIndex;
      traces.push({x:cmpX, y:cmpY, type:'scatter', mode:'markers',
        name: iter.legendName, marker:{color: cmpColors, size:4, opacity:0.2},
        legendgroup:lgGroup, showlegend:false, customdata:cmpHover,
        hovertemplate:`[${iter.setLabel}] %{customdata[0]}<br>${t('dateTime')}: %{customdata[1]}<br>${t('runningMean')}: %{x:.1f}°C<br>${t('roomTemp')}: %{y:.1f}°C<extra></extra>`});
      // Legend-only trace
      traces.push({x:[null], y:[null], type:'scatter', mode:'markers',
        name: iter.legendName, marker:{color: iter.baseColor, size:12, opacity:0.9, symbol:'square', line:{width:0}},
        legendgroup:lgGroup, showlegend:true, hoverinfo:'skip'});
    }

    state.substratFilters = savedFilters;
    state.substratCombine = savedCombine;
  }

  if (params && allExtTemps.length > 0) {
    let xMin = Infinity, xMax = -Infinity;
    for (const v of allExtTemps) { if (v < xMin) xMin = v; if (v > xMax) xMax = v; }
    const dt = comfortAirSpeedDt();
    // One filled band per selected model. Both bands share a translucent fill,
    // so where the nested pair overlaps the colour doubles up and the inner 90%
    // region reads darker, as it does on the CBE chart.
    const bands = comfortShowsBothBands()
      ? [COMFORT_MODELS.ashrae_80, COMFORT_MODELS.ashrae_90]
      : [params];
    // Built as one block so the z-order is explicit: fills at the back, the
    // baseline markers over them, and the scatter points over everything.
    const fills = [], baselines = [];
    for (const p of bands) {
      const base = Array.from({length:80}, (_, i) => xMin + (xMax-xMin)*i/79);
      // Duplicate the crossing so the air-speed step renders vertically rather
      // than as a ramp between two sample points.
      const stepX = comfortStepX(p, dt, xMin, xMax);
      const xs = stepX === null ? base : base.concat([stepX, stepX]).sort((a, b) => a - b);
      const yUp = xs.map((x, i) => {
        const u = p.m*x + p.c + p.delta;
        // At the duplicated crossing, the first copy keeps the unelevated value
        // and the second takes the raised one, giving a clean vertical edge.
        if (stepX !== null && x === stepX) return xs[i-1] === stepX ? u + dt : u;
        return comfortUpperAt(x, p, dt);
      });
      const yLo = xs.map(x => p.m*x + p.c - p.delta);
      fills.push({x:[...xs,...xs.slice().reverse()], y:[...yLo,...yUp.slice().reverse()],
        fill:'toself', mode:'lines', line:{width:0}, fillcolor:'rgba(0,150,0,0.25)',
        hoverinfo:'skip', showlegend:false});
      // Where an air-speed allowance is active, trace the upper boundary as it
      // would sit without it. At Mkuranga the band lifts uniformly with no step
      // to show the size of the allowance, so without this marker there is
      // nothing on the chart indicating how much was added.
      if (dt > 0) {
        baselines.push({x:base, y:base.map(x => p.m*x + p.c + p.delta),
          mode:'lines', line:{color:'rgba(0,110,0,0.65)', width:1.3, dash:'dot'},
          hoverinfo:'skip', showlegend:false});
      }
    }
    traces.unshift(...fills, ...baselines);
  }

  if (state.showDensity && allExtTemps.length > 30) {
    // Subsample for density heatmap if too many points (performance)
    let heatX = allExtTemps, heatY = allTemps;
    const heatLimit = isCompare ? 10000 : 20000;
    if (allExtTemps.length > heatLimit) {
      const step = Math.ceil(allExtTemps.length / heatLimit);
      heatX = []; heatY = [];
      for (let i = 0; i < allExtTemps.length; i += step) { heatX.push(allExtTemps[i]); heatY.push(allTemps[i]); }
    }
    traces.unshift({x:heatX, y:heatY, type:'histogram2dcontour',
      histnorm:'percent',
      colorscale:[[0,'rgba(220,220,220,0)'],[0.05,'rgba(190,190,190,0.2)'],[0.15,'rgba(150,150,150,0.36)'],[0.35,'rgba(110,110,110,0.5)'],[0.6,'rgba(70,70,70,0.66)'],[1,'rgba(30,30,30,0.8)']],
      showscale:true, ncontours: isCompare ? 12 : 20,
      colorbar:{
        title:{text:'% of points', side:'right', font:{size:11}},
        thickness:12, len:0.5, x:1.01,
        ticksuffix:'%', tickfont:{size:10}
      },
      line:{color:'rgba(80,80,80,0.3)', width:0.5},
      contours:{coloring:'fill', showlines:true},
      hoverinfo:'skip', showlegend:false});
  }

  updateComfortStats(start, end, params);
  const sm = window.innerWidth < 680;
  const dsl = dsLabel();

  // Build external source summary for annotation
  let extSrcText = '';
  if (seenSpans.size > 0) {
    if (seenSpans.size === 1) {
      const [sid, span] = [...seenSpans.entries()][0];
      extSrcText = `Running mean source: ${srcLabel(sid)}`;
    } else {
      const parts = [...seenSpans.entries()]
        .sort((a,b) => (a[1]&&b[1]) ? (a[1].from < b[1].from ? -1 : 1) : 0)
        .map(([sid, span]) => span ? `${srcLabel(sid)} (${span.from} → ${span.to})` : srcLabel(sid));
      extSrcText = `Running mean sources:<br>` + parts.join('<br>');
    }
  }
  _comfortExtSrcText = extSrcText;
  // Build per-logger source map: loggerId → short type label for PNG legend
  _comfortLoggerSources = {};
  for (const [lid, srcSet] of Object.entries(perLoggerSources)) {
    // Extract just the source types (e.g. "TinyTag", "Open-Meteo") for brevity
    const types = new Set();
    for (const label of srcSet) {
      const match = label.match(/\[([^\]]+)\]$/);
      types.add(match ? match[1] : label);
    }
    _comfortLoggerSources[lid] = [...types].join(' + ');
  }

  // Caveat lines sit above the plot, so the top margin has to make room for them
  const caveatLines = comfortCaveatLines(outOfRangeCount, inRangeCount);
  const caveatSpace = caveatLines.length * (sm ? 13 : 15);
  return {traces, layout: {
    autosize:true, font:{family:'Ubuntu, sans-serif'}, margin:{l:sm?45:65, r:sm?8:20, t:(sm?15:30) + caveatSpace, b:sm?60:100},
    xaxis:{title:t('runningMeanAxis'), showgrid:true, gridcolor:'#eee'},
    yaxis:{title:t('airTempAxis'), showgrid:true, gridcolor:'#eee'},
    legend:{orientation:'h', x:0.5, y:-0.22, xanchor:'center', font:{size:11}, itemclick:false, itemdoubleclick:false},
    shapes: comfortGateShapes(),
    annotations: (isFinite(actualStartMs) ? [dateRangeAnnotation(actualStartMs, actualEndMs, false, comfortSourceLabel(extSrcText))] : [])
      .concat(comfortGateAnnotations())
      .concat(comfortApplicabilityAnnotation(caveatLines)),
    plot_bgcolor:'white', paper_bgcolor:'white', hovermode:'closest', hoverlabel:{font:{family:'Ubuntu, sans-serif'}},
  }, title: `${dsl} - ${t('adaptiveComfortTitle')}`, _noData: allExtTemps.length === 0};
}

// ── Data completeness detection ───────────────────────────────────────────────
const GAP_DETECT_MS = 24 * 3600 * 1000;

function detectSeriesGaps(ts, startMs, endMs) {
  const gaps = [];
  const wholeRange = {startMs, endMs, days: Math.max(1, Math.round((endMs - startMs) / 86400000))};
  if (!ts || ts.length === 0) { gaps.push(wholeRange); return gaps; }
  const r = tsRange(ts, startMs, endMs);
  if (!r) { gaps.push(wholeRange); return gaps; }
  const {s, e} = r;
  if (ts[s] - startMs >= GAP_DETECT_MS)
    gaps.push({startMs, endMs: ts[s], days: Math.max(1, Math.round((ts[s] - startMs) / 86400000))});
  for (let i = s + 1; i <= e; i++) {
    const diff = ts[i] - ts[i-1];
    if (diff >= GAP_DETECT_MS)
      gaps.push({startMs: ts[i-1], endMs: ts[i], days: Math.max(1, Math.round(diff / 86400000))});
  }
  if (endMs - ts[e] >= GAP_DETECT_MS)
    gaps.push({startMs: ts[e], endMs, days: Math.max(1, Math.round((endMs - ts[e]) / 86400000))});
  return gaps;
}

function hasGapsInRange(ts, startMs, endMs) {
  if (!ts || ts.length === 0) return true;
  const r = tsRange(ts, startMs, endMs);
  if (!r) return true;
  const {s, e} = r;
  if (ts[s] - startMs >= GAP_DETECT_MS) return true;
  for (let i = s + 1; i <= e; i++) { if (ts[i] - ts[i-1] >= GAP_DETECT_MS) return true; }
  return endMs - ts[e] >= GAP_DETECT_MS;
}

function formatGapRange(startMs, endMs) {
  let s = localDate(startMs), e = localDate(endMs);
  // Mirror fmtDateLocal rounding: last reading before gap at ≥23:00 → gap starts next day;
  // first reading after gap at <01:00 → gap ends previous day.
  if (s.getUTCHours() >= 23) s = new Date(s.getTime() + 24*3600000);
  if (e.getUTCHours() < 1)   e = new Date(e.getTime() - 24*3600000);
  const mn = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  if (s.getUTCFullYear() === e.getUTCFullYear() && s.getUTCMonth() === e.getUTCMonth())
    return `${mn[s.getUTCMonth()]} ${s.getUTCDate()}-${e.getUTCDate()}, ${s.getUTCFullYear()}`;
  if (s.getUTCFullYear() === e.getUTCFullYear())
    return `${mn[s.getUTCMonth()]} ${s.getUTCDate()} - ${mn[e.getUTCMonth()]} ${e.getUTCDate()}, ${s.getUTCFullYear()}`;
  return `${mn[s.getUTCMonth()]} ${s.getUTCDate()}, ${s.getUTCFullYear()} - ${mn[e.getUTCMonth()]} ${e.getUTCDate()}, ${e.getUTCFullYear()}`;
}

function gapTooltipHTML(gaps, rangeStartMs, rangeEndMs) {
  const sorted = gaps.slice().sort((a, b) => b.days - a.days);
  const top = sorted.slice(0, 5);
  const totalDays = sorted.reduce((s, g) => s + g.days, 0);
  const rangeDays = Math.max(1, (rangeEndMs - rangeStartMs) / 86400000);
  const pct = (totalDays / rangeDays * 100).toFixed(0);
  let html = '';
  for (const g of top)
    html += `<div class="gap-entry">${formatGapRange(g.startMs, g.endMs)} (${g.days} day${g.days !== 1 ? 's' : ''})</div>`;
  if (sorted.length > 5)
    html += `<div class="gap-more">and ${sorted.length - 5} more gap${sorted.length - 5 !== 1 ? 's' : ''}\u2026</div>`;
  html += `<div class="gap-total">${totalDays} day${totalDays !== 1 ? 's' : ''} missing total (${pct}%)</div>`;
  return html;
}

function periodRangeMs(gran, info) {
  if (gran === 'year') return {s: Date.UTC(info.y, 0, 1), e: Date.UTC(info.y, 11, 31, 23, 59, 59, 999)};
  if (gran === 'season') {
    const sm = seasonScheme().months[info.si];
    if (!sm) return {s: 0, e: -1};
    return {s: Date.UTC(info.y, sm[0], 1), e: Date.UTC(info.y, sm[1]+1, 0, 23, 59, 59, 999)};
  }
  if (gran === 'month') return {s: Date.UTC(info.y, info.m-1, 1), e: Date.UTC(info.y, info.m, 0, 23, 59, 59, 999)};
  if (gran === 'week') {
    const jan4 = new Date(Date.UTC(info.y, 0, 4));
    const dow = jan4.getUTCDay() || 7;
    const ws = jan4.getTime() - (dow-1)*86400000 + (info.w-1)*7*86400000;
    return {s: ws, e: ws + 7*86400000 - 1};
  }
  if (gran === 'day') return {s: info.ts, e: info.ts + 86400000 - 1};
  return null;
}

function _searchCompletePeriods(tsArrays, rangeStart, rangeEnd) {
  // Returns array of complete period objects at the coarsest grouping found
  const m = dataset().meta;
  const MN = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  function allOK(s, e) {
    for (const ts of tsArrays) { if (hasGapsInRange(ts, s, e)) return false; }
    return true;
  }
  const results = [];
  let found = false;
  const sY = new Date(rangeStart).getUTCFullYear(), eY = new Date(rangeEnd).getUTCFullYear();
  for (let y = sY; y <= eY; y++) {
    const r = periodRangeMs('year', {y});
    const ol = Math.min(r.e, rangeEnd) - Math.max(r.s, rangeStart);
    if (ol <= 0 || ol / (r.e - r.s) < 0.75) continue;
    if (allOK(r.s, r.e)) { results.push({label: String(y), gran: 'year', y, fi: ol/(r.e-r.s) >= 0.99}); found = true; }
  }
  if (!found) {
    const SN = seasonLabels();
    for (const as of (m.availableSeasons || [])) {
      const r = periodRangeMs('season', {y: as.year, si: as.season});
      if (r.s > rangeEnd || r.e < rangeStart) continue;
      const ol = Math.min(r.e, rangeEnd) - Math.max(r.s, rangeStart);
      if (ol <= 0 || ol / (r.e - r.s) < 0.75) continue;
      if (allOK(r.s, r.e)) { results.push({label: `${SN[as.season]} ${as.year}`, gran: 'season', y: as.year, si: as.season, fi: ol/(r.e-r.s) >= 0.99}); found = true; }
    }
  }
  if (!found) {
    for (let y = sY; y <= eY; y++) {
      const ms = y === sY ? new Date(rangeStart).getUTCMonth() : 0;
      const me = y === eY ? new Date(rangeEnd).getUTCMonth() : 11;
      for (let mo = ms; mo <= me; mo++) {
        const r = periodRangeMs('month', {y, m: mo+1});
        const ol = Math.min(r.e, rangeEnd) - Math.max(r.s, rangeStart);
        if (ol <= 0 || ol / (r.e - r.s) < 0.75) continue;
        if (allOK(r.s, r.e)) { results.push({label: `${MN[mo]} ${y}`, gran: 'month', y, m: mo+1, fi: ol/(r.e-r.s) >= 0.99}); found = true; }
      }
    }
  }
  if (!found) {
    for (const aw of (m.availableWeeks || [])) {
      const r = periodRangeMs('week', {y: aw.year, w: aw.week});
      if (r.s > rangeEnd || r.e < rangeStart) continue;
      const ol = Math.min(r.e, rangeEnd) - Math.max(r.s, rangeStart);
      if (ol / (r.e - r.s) < 0.75) continue;
      if (allOK(r.s, r.e)) { const wd = new Date(r.s); results.push({label: `W/s ${String(wd.getUTCDate()).padStart(2,'0')}/${String(wd.getUTCMonth()+1).padStart(2,'0')}/${String(wd.getUTCFullYear()).slice(-2)}`, gran: 'week', y: aw.year, w: aw.week, fi: ol/(r.e-r.s) >= 0.99}); found = true; }
    }
  }
  if (!found && (rangeEnd - rangeStart) / 86400000 <= 366) {
    for (const ad of (m.availableDays || [])) {
      if (ad.ts < rangeStart || ad.ts + 86400000 - 1 > rangeEnd) continue;
      const r = periodRangeMs('day', {ts: ad.ts});
      if (allOK(r.s, r.e)) { results.push({label: ad.label, gran: 'day', ts: ad.ts, fi: true}); found = true; }
    }
  }
  results.sort((a, b) => (b.fi ? 1 : 0) - (a.fi ? 1 : 0));
  return results;
}

function _searchSecondary(tsArrays) {
  // Find complete periods of the same grouping as the user's selection, across the full data range
  const m = dataset().meta;
  function allOK(s, e) {
    for (const ts of tsArrays) { if (hasGapsInRange(ts, s, e)) return false; }
    return true;
  }
  const results = [];
  if (state.timeMode === 'year') {
    for (const y of (m.availableYears || [])) {
      if (y === state.selectedYear) continue;
      const r = periodRangeMs('year', {y});
      if (allOK(r.s, r.e)) results.push({label: String(y), gran: 'year', y});
    }
  } else if (state.timeMode === 'season' && state.selectedSeason) {
    for (const as of (m.availableSeasons || [])) {
      if (as.year === state.selectedSeason.year && as.season === state.selectedSeason.season) continue;
      const r = periodRangeMs('season', {y: as.year, si: as.season});
      if (allOK(r.s, r.e)) results.push({label: as.label, gran: 'season', y: as.year, si: as.season});
    }
  } else if (state.timeMode === 'month' && state.selectedMonth) {
    for (const am of (m.availableMonths || [])) {
      if (am.year === state.selectedMonth.year && am.month === state.selectedMonth.month) continue;
      const r = periodRangeMs('month', {y: am.year, m: am.month});
      if (allOK(r.s, r.e)) results.push({label: am.label, gran: 'month', y: am.year, m: am.month});
    }
  } else if (state.timeMode === 'week' && state.selectedWeek) {
    for (const aw of (m.availableWeeks || [])) {
      if (aw.year === state.selectedWeek.year && aw.week === state.selectedWeek.week) continue;
      const r = periodRangeMs('week', {y: aw.year, w: aw.week});
      if (allOK(r.s, r.e)) results.push({label: aw.label, gran: 'week', y: aw.year, w: aw.week});
    }
  }
  return results;
}

function findCompletePeriods(seriesInfo, rangeStart, rangeEnd, allAvailableInfo) {
  // seriesInfo: [{ts, source}, ...] for each enabled series
  // allAvailableInfo: [{ts, source}, ...] for ALL available loggers (used for source-group fallback)
  const allTs = seriesInfo.map(si => si.ts);
  const primary = _searchCompletePeriods(allTs, rangeStart, rangeEnd);
  const secondary = primary.length > 0 ? _searchSecondary(allTs) : [];
  // Source-group fallback: when no all-complete periods exist, search per source type across ALL available loggers
  const sourceGroups = [];
  if (primary.length === 0) {
    const fallbackInfo = allAvailableInfo || seriesInfo;
    const bySource = {};
    for (const si of fallbackInfo) {
      const src = si.source || 'Unknown';
      if (!bySource[src]) bySource[src] = [];
      bySource[src].push(si.ts);
    }
    const srcKeys = Object.keys(bySource);
    for (const src of srcKeys) {
      const grpPrimary = _searchCompletePeriods(bySource[src], rangeStart, rangeEnd);
      const grpSecondary = _searchSecondary(bySource[src]);
      if (grpPrimary.length > 0 || grpSecondary.length > 0) {
        sourceGroups.push({source: src, count: bySource[src].length, primary: grpPrimary, secondary: grpSecondary});
      }
    }
  }
  return {primary, secondary, sourceGroups};
}

function navigateToPeriod(p, context) {
  document.getElementById('gap-tip').style.display = 'none';
  document.getElementById('hist-gap-tip').style.display = 'none';
  document.getElementById('periodic-comp-tip').style.display = 'none';
  ['between-inputs','year-input','season-input','month-input','week-input','day-input'].forEach(id =>
    document.getElementById(id).classList.add('hidden'));
  if (p.gran === 'year') {
    state.timeMode = 'year'; state.selectedYear = p.y;
    document.getElementById('time-mode').value = 'year';
    document.getElementById('year-select').value = String(p.y);
    document.getElementById('year-input').classList.remove('hidden');
  } else if (p.gran === 'season') {
    state.timeMode = 'season'; state.selectedSeason = {year: p.y, season: p.si};
    document.getElementById('time-mode').value = 'season';
    document.getElementById('season-select').value = `${p.y}-${p.si}`;
    document.getElementById('season-input').classList.remove('hidden');
  } else if (p.gran === 'month') {
    state.timeMode = 'month'; state.selectedMonth = {year: p.y, month: p.m};
    document.getElementById('time-mode').value = 'month';
    document.getElementById('month-select').value = `${p.y}-${p.m}`;
    document.getElementById('month-input').classList.remove('hidden');
  } else if (p.gran === 'week') {
    state.timeMode = 'week'; state.selectedWeek = {year: p.y, week: p.w};
    document.getElementById('time-mode').value = 'week';
    document.getElementById('week-select').value = `${p.y}-${p.w}`;
    document.getElementById('week-input').classList.remove('hidden');
  } else if (p.gran === 'day') {
    state.timeMode = 'day'; state.selectedDay = p.ts;
    document.getElementById('time-mode').value = 'day';
    document.getElementById('day-select').value = String(p.ts);
    document.getElementById('day-input').classList.remove('hidden');
  }
  // If navigating to a source-specific period, update checkboxes to match
  if (p.sourceType) {
    const m = dataset().meta;
    const extSet = new Set(m.externalLoggers || []);
    if (context === 'histogram') {
      const loggerDiv = document.getElementById('logger-checkboxes');
      const allIds = m.loggers;
      allIds.forEach(id => {
        if (extSet.has(id)) return; // leave external loggers unchanged
        const match = m.loggerSources[id] === p.sourceType;
        if (match) state.selectedLoggers.add(id); else state.selectedLoggers.delete(id);
        const cb = loggerDiv.querySelector(`input[data-logger-id="${id}"]`);
        if (cb) cb.checked = match;
      });
    } else if (context === 'comfort') {
      const roomDiv = document.getElementById('room-logger-checkboxes');
      const comfortIds = m.comfortLoggers || m.roomLoggers || [];
      comfortIds.forEach(id => {
        const match = m.loggerSources[id] === p.sourceType;
        if (match) state.selectedRoomLoggers.add(id); else state.selectedRoomLoggers.delete(id);
        const cb = roomDiv.querySelector(`input[data-logger-id="${id}"]`);
        if (cb) cb.checked = match;
      });
    } else if (context === 'periodic') {
      const loggerDiv = document.getElementById('logger-checkboxes');
      m.loggers.forEach(id => {
        const match = m.loggerSources[id] === p.sourceType;
        if (match) state.selectedLoggers.add(id); else state.selectedLoggers.delete(id);
        const cb = loggerDiv.querySelector(`input[data-logger-id="${id}"]`);
        if (cb) cb.checked = match;
      });
    }
  }
  updatePlot();
}

// ── Comfort stats ─────────────────────────────────────────────────────────────
function updateComfortStats(start, end, params) {
  const overall = document.getElementById('comfort-overall');
  const grid = document.getElementById('comfort-room-grid');
  const statsBox = document.getElementById('comfort-stats');
  const warnDiv = document.getElementById('gap-warning');
  const dropWrap = document.getElementById('gap-dropdown-wrap');
  const gapTip = document.getElementById('gap-tip');
  grid.innerHTML = '';
  gapTip.style.display = 'none';
  warnDiv.classList.add('hidden');
  dropWrap.classList.add('hidden');
  statsBox.classList.remove('has-gaps');
  if (!params) { overall.textContent = 'No comfort band selected'; statsBox.style.display = ''; return; }
  const m = dataset().meta;
  let totalIn = 0, totalAll = 0, gatedOut = 0;
  const roomStats = [];
  const gapInfoMap = {};
  for (const loggerId of (m.comfortLoggers || m.roomLoggers)) {
    if (!state.selectedRoomLoggers.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series || !series.extTemp) continue;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue; // no data in range - excluded from the graph, so no box
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) continue;
    filtered = applySubstratFilter(filtered);
    if (!filtered || !filtered.extTemp) continue;
    let inZone = 0, count = 0;
    const mode = state.comfortPctMode || 'below_upper';
    const dt = comfortAirSpeedDt();
    for (let i = 0; i < filtered.temperature.length; i++) {
      const ext = filtered.extTemp[i], temp = filtered.temperature[i];
      if (ext == null || temp == null) continue;
      // A percentage quoted against ASHRAE 55 must only count readings the
      // standard actually covers, or it is a compliance figure for conditions
      // the method was never validated on.
      if (!tpmaInRange(ext)) { gatedOut++; continue; }
      const mid = params.m*ext + params.c;
      // Air speed raises the upper limit only; the lower limit is unaffected.
      const upper = comfortUpperAt(ext, params, dt);
      const lower = mid - params.delta;
      if (mode === 'below_upper' && temp <= upper) inZone++;
      else if (mode === 'within' && temp >= lower && temp <= upper) inZone++;
      else if (mode === 'above_lower' && temp >= lower) inZone++;
      count++;
    }
    if (count === 0) continue; // no paired comfort points in range - no box
    const pct = inZone/count*100;
    totalIn += inZone; totalAll += count;
    // Detect gaps only for a logger that is actually shown
    const gaps = detectSeriesGaps(series.timestamps, start, end);
    gapInfoMap[loggerId] = gaps;
    roomStats.push({id: loggerId, name: lnb(loggerId, true) + meteoSuffix(loggerId) + omniSuffix(m.loggerSources[loggerId] || ''), pct, hasGap: gaps.length > 0});
  }
  if (roomStats.length === 0) {
    // Readings exist but every one sits outside the standard's validated range -
    // a UK winter, for instance. Say so, rather than letting the panel vanish
    // as though there were simply no data.
    if (gatedOut > 0) {
      const r = comfortTpmaRange();
      overall.textContent = `${t('comfortNoneInRange')} (${r.min}-${r.max}\u00b0C ${t('runningMean').toLowerCase()})`;
      statsBox.style.display = '';
      return;
    }
    statsBox.style.display = 'none';
    return;
  }
  statsBox.style.display = '';
  const overallPct = totalAll > 0 ? (totalIn/totalAll*100).toFixed(1) : '-';
  const modeLabel = {below_upper: t('belowUpper').toLowerCase(), within: t('withinComfort').toLowerCase(), above_lower: t('aboveLower').toLowerCase()}[state.comfortPctMode || 'below_upper'];
  overall.textContent = `${t('overall')}: ${overallPct}% ${modeLabel}`;
  // Gap warning and dropdown
  const gapCount = roomStats.filter(r => r.hasGap).length;
  if (gapCount > 0) {
    statsBox.classList.add('has-gaps');
    warnDiv.classList.remove('hidden');
    warnDiv.textContent = `${t('dataCompleteness')}: ${gapCount} / ${roomStats.length} ${t('seriesHaveGaps')}`;
    const seriesInfo = roomStats.map(r => ({ts: dataset().series[r.id].timestamps, source: m.loggerSources[r.id] || 'Unknown'}));
    // Include selected external loggers in completeness check (e.g. Weather Station T&RH)
    const comfortSeriesIds = new Set(roomStats.map(r => r.id));
    for (const id of (m.externalLoggers || [])) {
      if (!comfortSeriesIds.has(id) && state.selectedLoggers.has(id) && dataset().series[id]) {
        seriesInfo.push({ts: dataset().series[id].timestamps, source: m.loggerSources[id] || 'Unknown'});
      }
    }
    const allComfortLoggers = m.comfortLoggers || m.roomLoggers || [];
    const allAvailableInfo = allComfortLoggers.filter(id => dataset().series[id]).map(id => ({ts: dataset().series[id].timestamps, source: m.loggerSources[id] || 'Unknown'}));
    buildGapDropdown('gap-dropdown', 'gap-dropdown-wrap', seriesInfo, allAvailableInfo, start, end, 'comfort');
  }
  renderStatsBoxes(grid, roomStats, gapInfoMap, gapTip, start, end);
}

// ── Legend style helper - scales font/gap based on number of visible items ─────
function legendStyle(n) {
  const t = Math.max(0, Math.min(1, (n - 10) / 14)); // 0 at n≤10, 1 at n≥24
  return {font:{size: Math.round(11 - 3*t)}, tracegroupgap: Math.round(10*(1-t))};
}

// ── After Plotly renders, re-apply legend font based on actual DOM item count ───
// Re-runs unlockLegendScroll after the relayout resolves, since Plotly re-renders
// the legend SVG (restoring scroll clips) whenever legend properties change.
function applyLegendStyleFromDOM(root) {
  if (!root) return;
  const legend = root.querySelector ? root.querySelector('.legend') : null;
  if (!legend) return;
  const n = legend.querySelectorAll('.traces').length;
  if (!n) return;
  const {font, tracegroupgap} = legendStyle(n);
  Plotly.relayout(root.id, {'legend.font.size': font.size, 'legend.tracegroupgap': tracegroupgap})
    .then(() => unlockLegendScroll(root));
}

// ── Remove Plotly legend scroll clip and compact vertical spacing ───────────────
// Plotly renders every legend item in the SVG DOM but hides overflow ones with a
// clip-path. We remove it and repack items tighter so they all fit.
function unlockLegendScroll(root) {
  if (!root) return;
  const legend = root.querySelector ? root.querySelector('.legend') : null;
  if (!legend) return;
  legend.querySelectorAll('[clip-path]').forEach(el => el.removeAttribute('clip-path'));
  legend.querySelectorAll('[class*="scroll"]:not(.scrollbox)').forEach(el => el.remove());
  // Block Plotly's wheel-scroll handler on the legend (live DOM only, not SVG export docs)
  if (legend.ownerDocument === document) {
    legend.addEventListener('wheel', e => { e.stopImmediatePropagation(); e.preventDefault(); }, {capture: true, passive: false});
  }
  const items = Array.from(legend.querySelectorAll('.traces'));
  if (items.length < 2) return;
  const getXY = el => {
    const m = (el.getAttribute('transform') || '').match(/translate\(\s*([-\d.]+)[\s,]+([-\d.]+)/);
    return m ? [parseFloat(m[1]), parseFloat(m[2])] : [0, 0];
  };
  const [x0, y0] = getXY(items[0]);
  const dy = getXY(items[1])[1] - y0;
  if (dy <= 8) return; // already tight enough
  const newDy = Math.max(8, dy - 2); // reduce by 2px per item
  items.forEach((item, i) => item.setAttribute('transform', `translate(${x0}, ${y0 + i * newDy})`));
}

// Increase horizontal spacing between legend items for horizontal legends (PNG export)
function expandHorizontalLegendSpacing(root, extraGap) {
  if (!root) return;
  const legend = root.querySelector ? root.querySelector('.legend') : null;
  if (!legend) return;
  legend.querySelectorAll('[clip-path]').forEach(el => el.removeAttribute('clip-path'));
  const items = Array.from(legend.querySelectorAll('g.traces'));
  if (items.length < 2) return;
  const getTransform = el => {
    const t = el.getAttribute('transform') || '';
    const m = t.match(/translate\(([^,]+)[,\s]+([^)]+)/);
    return m ? {x: parseFloat(m[1]), y: parseFloat(m[2])} : {x: 0, y: 0};
  };
  const positions = items.map(getTransform);
  if (positions[1].x - positions[0].x <= 0) return; // vertical legend, don't adjust
  // Group items by row (same y-coordinate), then shift each row's items independently
  const rowMap = new Map();
  items.forEach((item, i) => {
    const rowKey = Math.round(positions[i].y);
    if (!rowMap.has(rowKey)) rowMap.set(rowKey, []);
    rowMap.get(rowKey).push(i);
  });
  rowMap.forEach(indices => {
    indices.sort((a, b) => positions[a].x - positions[b].x);
    let cumulative = 0;
    indices.forEach((idx, j) => {
      if (j > 0) cumulative += extraGap;
      items[idx].setAttribute('transform', `translate(${positions[idx].x + cumulative}, ${positions[idx].y})`);
    });
  });
}

// ── Average Profiles ──────────────────────────────────────────────────────────

__CYCLE_PHASES__
// Helper: get ISO week string from ms timestamp (site-local)
function getISOWeekStr(ms) {
  const d = localDate(ms);
  const jan4 = new Date(Date.UTC(d.getUTCFullYear(), 0, 4));
  const dayOfYear = Math.floor((d - new Date(Date.UTC(d.getUTCFullYear(), 0, 1))) / 86400000);
  const dow = d.getUTCDay() || 7;
  let wk = Math.floor((dayOfYear + jan4.getUTCDay() - dow) / 7) + 1;
  let yr = d.getUTCFullYear();
  if (wk < 1) { yr--; wk = 52; }
  else if (wk > 52) { yr++; wk = 1; }
  return yr + '-W' + String(wk).padStart(2, '0');
}

function updatePeriodicWarnings(warningInfos) {
  const container = document.getElementById('periodic-warnings');
  container.innerHTML = '';
  if (warningInfos.length === 0) return;
  warningInfos.forEach(w => {
    const div = document.createElement('div');
    div.className = 'periodic-warning';
    if (w.pct >= 100) div.classList.add('red');
    else if (w.pct > 80) div.classList.add('orange');
    div.innerHTML = '<b>' + w.name + '</b> (' + w.metric + '): ' + w.pct.toFixed(0) + '% of categories based on single readings';
    container.appendChild(div);
  });
}

function updatePeriodicCompleteness(start, end) {
  const panel = document.getElementById('periodic-completeness');
  const box = document.getElementById('periodic-comp-box');
  const warnDiv = document.getElementById('periodic-comp-warning');
  const dropWrap = document.getElementById('periodic-comp-dropdown-wrap');
  const grid = document.getElementById('periodic-comp-grid');
  const gapTip = document.getElementById('periodic-comp-tip');
  grid.innerHTML = '';
  gapTip.style.display = 'none';
  box.classList.remove('has-gaps');
  warnDiv.textContent = '';
  dropWrap.classList.add('hidden');

  const m = dataset().meta;
  const extSet = new Set(m.externalLoggers || []);
  const lineSet = new Set(m.lineLoggers || m.loggers);
  const roomStats = [];
  const gapInfoMap = {};

  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    if (!lineSet.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series) continue;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue; // no data in range - skip
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) continue;
    const gaps = detectSeriesGaps(series.timestamps, start, end);
    gapInfoMap[loggerId] = gaps;
    roomStats.push({id: loggerId, name: lnb(loggerId, true) + meteoSuffix(loggerId) + omniSuffix(m.loggerSources[loggerId] || ''), pct: null, hasGap: gaps.length > 0});
  }

  const gapCount = roomStats.filter(r => r.hasGap).length;
  if (gapCount === 0) { panel.classList.add('hidden'); return; }

  panel.classList.remove('hidden');
  box.classList.add('has-gaps');
  warnDiv.textContent = t('dataCompleteness') + ': ' + gapCount + ' / ' + roomStats.length + ' ' + t('seriesHaveGaps');

  // Build "jump to complete period" dropdown (same as histogram/comfort)
  const seriesInfo = roomStats.map(r => ({ts: dataset().series[r.id].timestamps, source: m.loggerSources[r.id] || 'Unknown'}));
  const allAvailableInfo = m.loggers.filter(id => (!extSet.has(id) || state.selectedLoggers.has(id)) && lineSet.has(id) && dataset().series[id]).map(id => ({ts: dataset().series[id].timestamps, source: m.loggerSources[id] || 'Unknown'}));
  buildGapDropdown('periodic-comp-dropdown', 'periodic-comp-dropdown-wrap', seriesInfo, allAvailableInfo, start, end, 'periodic');

  renderStatsBoxes(grid, roomStats, gapInfoMap, gapTip, start, end);
}

function emptyPeriodicResult(msg) {
  const sm = window.innerWidth < 680;
  return {
    traces: [],
    layout: {
      autosize: true, font: {family: 'Ubuntu, sans-serif'},
      margin: {l: sm ? 45 : 65, r: sm ? 8 : 20, t: sm ? 20 : 36, b: sm ? 60 : 80},
      xaxis: {showgrid: false, zeroline: false, showticklabels: false},
      yaxis: {showgrid: false, zeroline: false, showticklabels: false},
      annotations: [{text: msg || t('noDataSelected'), xref: 'paper', yref: 'paper', x: 0.5, y: 0.5, showarrow: false, font: {size: 16, color: '#999'}}],
      plot_bgcolor: 'white', paper_bgcolor: 'white',
    },
    title: dsLabel() + ' - ' + t('avgProfiles'),
    _noData: true,
  };
}

// ── Beta Feature: Interpolation helper ───────────────────────────────────────
// Given sorted external timestamps + temperatures, return interpolated temp at target ms
function interpolateExtTemp(extTs, extTemp, targetMs) {
  if (!extTs || extTs.length === 0) return null;
  if (targetMs <= extTs[0]) return extTemp[0];
  if (targetMs >= extTs[extTs.length - 1]) return extTemp[extTs.length - 1];
  // Binary search for bracket
  let lo = 0, hi = extTs.length - 1;
  while (lo < hi - 1) {
    const mid = (lo + hi) >> 1;
    if (extTs[mid] <= targetMs) lo = mid; else hi = mid;
  }
  const t0 = extTs[lo], t1 = extTs[hi];
  if (t1 === t0) return extTemp[lo];
  const frac = (targetMs - t0) / (t1 - t0);
  return extTemp[lo] + frac * (extTemp[hi] - extTemp[lo]);
}

// Get the primary external logger series for the current dataset
function getExternalSeries() {
  const m = dataset().meta;
  const extIds = m.externalLoggers || [];
  // Prefer the non-forecast historical logger
  for (const id of extIds) {
    if (isOpenMeteo(id) && !isForecast(id) && dataset().series[id]) return {id, series: dataset().series[id]};
  }
  // Fallback to any external logger
  for (const id of extIds) {
    if (dataset().series[id]) return {id, series: dataset().series[id]};
  }
  return null;
}

// ── Summary statistics helpers ───────────────────────────────────────────────
// Each logger series is resampled to a fixed grid in build_dataset_json (default
// 1h, per-logger via GRANULARITY_MAP), so a plain arithmetic mean over one
// logger's samples is unbiased. Granularity can differ BETWEEN loggers, though,
// so group figures aggregate the per-logger statistics rather than pooling raw
// samples - otherwise a 15-minute logger would outvote an hourly one 4:1.

function _quantile(sorted, q) {
  if (sorted.length === 0) return null;
  if (sorted.length === 1) return sorted[0];
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos), hi = Math.ceil(pos);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (pos - lo) * (sorted[hi] - sorted[lo]);
}

// Mean daily (max − min) swing, over site-local calendar days.
// Days are only counted if they are reasonably complete: a part-day cannot show
// its full swing, and the first and last day of any selected window are almost
// always partial, which would otherwise bias the mean downwards.
function _meanDiurnalSwing(timestamps, values, stepMs) {
  const byDay = new Map();
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (v == null) continue;
    const d = localDate(timestamps[i]);
    const key = d.getUTCFullYear() * 10000 + d.getUTCMonth() * 100 + d.getUTCDate();
    let e = byDay.get(key);
    if (!e) { e = {min: v, max: v, n: 1}; byDay.set(key, e); }
    else { if (v < e.min) e.min = v; if (v > e.max) e.max = v; e.n++; }
  }
  const perDay = (stepMs && stepMs > 0) ? 86400000 / stepMs : null;
  const minSamples = perDay ? Math.max(3, Math.ceil(perDay * 0.8)) : 3;
  const swings = [];
  for (const e of byDay.values()) if (e.n >= minSamples) swings.push(e.max - e.min);
  if (swings.length === 0) return null;
  return swings.reduce((a, b) => a + b, 0) / swings.length;
}

// Descriptive statistics for one array of values on a regular time grid.
// `expectedStepMs` drives the coverage figure: how much of the selected window
// this logger actually reported, so a mean over a gappy series can be read with
// the appropriate suspicion.
function computeStats(timestamps, values, startMs, endMs, thresholds) {
  const clean = [], cleanTs = [];
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (v == null || !isFinite(v)) continue;
    clean.push(v); cleanTs.push(timestamps[i]);
  }
  if (clean.length === 0) return null;

  const n = clean.length;
  const mean = clean.reduce((a, b) => a + b, 0) / n;
  const sorted = clean.slice().sort((a, b) => a - b);
  const median = _quantile(sorted, 0.5);
  const min = sorted[0], max = sorted[n - 1];
  // Sample SD (n−1); undefined for a single reading.
  const sd = n > 1
    ? Math.sqrt(clean.reduce((a, v) => a + (v - mean) * (v - mean), 0) / (n - 1))
    : null;

  // Modal spacing of the samples = this logger's grid step.
  let stepMs = null;
  if (cleanTs.length > 1) {
    const diffs = [];
    for (let i = 1; i < cleanTs.length; i++) diffs.push(cleanTs[i] - cleanTs[i - 1]);
    diffs.sort((a, b) => a - b);
    stepMs = diffs[Math.floor(diffs.length / 2)];
  }
  let coverage = null;
  if (stepMs && stepMs > 0 && endMs > startMs) {
    const expected = (endMs - startMs) / stepMs;
    if (expected > 0) coverage = Math.min(100, (n / expected) * 100);
  }

  const stats = {
    n, mean, median, min, max, sd, coverage,
    p5:  _quantile(sorted, 0.05),
    p25: _quantile(sorted, 0.25),
    p75: _quantile(sorted, 0.75),
    p95: _quantile(sorted, 0.95),
    minAt: cleanTs[clean.indexOf(min)],
    maxAt: cleanTs[clean.indexOf(max)],
    swing: _meanDiurnalSwing(cleanTs, clean, stepMs),
  };

  // Share of readings at or above each threshold (temperature only).
  if (thresholds && thresholds.length) {
    stats.exceed = thresholds.map(th => (clean.filter(v => v >= th).length / n) * 100);
  }
  return stats;
}

// Aggregate a set of per-logger stats objects into one group row.
// Means of means, medians of medians: every logger counts once regardless of
// how fast it samples.
function aggregateStats(statList) {
  const valid = statList.filter(s => s);
  if (valid.length === 0) return null;
  const avg = key => _avgField(valid, key);
  const agg = {
    nLoggers: valid.length,
    n:      valid.reduce((a, s) => a + s.n, 0),
    mean:   avg('mean'),
    median: avg('median'),
    // Group min/max are true extremes across the group, not averages.
    min:    Math.min(...valid.map(s => s.min)),
    max:    Math.max(...valid.map(s => s.max)),
    sd:     avg('sd'),
    coverage: avg('coverage'),
    p5:     avg('p5'),
    p25:    avg('p25'),
    p75:    avg('p75'),
    p95:    avg('p95'),
    swing:  avg('swing'),
  };
  const withExceed = valid.filter(s => s.exceed);
  if (withExceed.length) {
    agg.exceed = withExceed[0].exceed.map((_, i) => {
      const vals = withExceed.map(s => s.exceed[i]);
      return vals.reduce((a, b) => a + b, 0) / vals.length;
    });
  }
  return agg;
}

// Average a field across per-logger stats, ignoring loggers that lack it.
function _avgField(statList, key) {
  const vals = statList.map(s => s[key]).filter(v => v != null && isFinite(v));
  return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
}

function addDayNightMeans(agg, statList) {
  agg.meanDay   = _avgField(statList, 'meanDay');
  agg.meanNight = _avgField(statList, 'meanNight');
}

// ── Beta Feature 5: Summary Statistics ───────────────────────────────────────
// Rendered as a real HTML table rather than a Plotly table trace: column headers
// have to be clickable to sort, and Plotly table cells render their contents as
// plain text, which turned the markup in logger labels into visible tags.

function escHtml(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

// Logger labels carry <span> colouring for the source suffix. That is meant for
// the sidebar; here we want the words on their own.
function stripTags(s) {
  return String(s).replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();
}

// Assemble one table's worth of rows for a single metric.
// Returns null when the metric yields nothing for the current selection.
function buildStatsTable(metric, start, end) {
  const m = dataset().meta;
  const isDelta = metric === 'delta';
  const isTemp  = metric === 'temperature';

  let extFiltered = null;
  if (isDelta) {
    const ext = getExternalSeries();
    if (!ext) return {error: t('statsNoExternal')};
    extFiltered = filterSeries(ext.series, start, end);
    if (!extFiltered) return {error: t('noDataRange')};
  }

  const roomSet = new Set(m.roomLoggers || []);
  const structSet = new Set(m.structuralLoggers || []);
  const extSet = new Set(m.externalLoggers || []);
  const thresholds = isTemp ? [32, 35] : null;

  const all = [];
  const byGroup = {external: [], room: [], structural: []};
  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    // A logger's difference from itself is always zero.
    if (isDelta && extSet.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series) continue;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue;
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) continue;

    let values, timestamps = filtered.timestamps;
    if (isDelta) {
      values = []; timestamps = [];
      for (let i = 0; i < filtered.timestamps.length; i++) {
        const tIn = filtered.temperature[i];
        if (tIn == null) continue;
        const tOut = interpolateExtTemp(extFiltered.timestamps, extFiltered.temperature, filtered.timestamps[i]);
        if (tOut == null) continue;
        timestamps.push(filtered.timestamps[i]);
        values.push(tIn - tOut);
      }
    } else {
      values = metric === 'humidity' ? filtered.humidity : filtered.temperature;
    }

    const st = computeStats(timestamps, values, start, end, thresholds);
    if (!st) continue;

    // Day/night split: a space can sit below ambient by day and above it by
    // night, and one mean near zero would hide exactly that.
    if (isDelta) {
      const dayV = [], nightV = [];
      for (let i = 0; i < values.length; i++) {
        if (values[i] == null) continue;
        const h = localDate(timestamps[i]).getUTCHours();
        (h >= 6 && h < 18 ? dayV : nightV).push(values[i]);
      }
      st.meanDay   = dayV.length   ? dayV.reduce((a, b) => a + b, 0) / dayV.length : null;
      st.meanNight = nightV.length ? nightV.reduce((a, b) => a + b, 0) / nightV.length : null;
    }

    st.label = stripTags(lnb(loggerId) + meteoSuffix(loggerId) + omniSuffix(m.loggerSources[loggerId] || ''));
    const group = extSet.has(loggerId) ? 'external' : structSet.has(loggerId) ? 'structural' : 'room';
    byGroup[group].push(st);
    all.push(st);
  }
  if (all.length === 0) return null;

  // Columns
  const unit = metric === 'humidity' ? '%' : '°C';
  const f1 = v => (v == null || !isFinite(v)) ? '-' : v.toFixed(1);
  const fSigned = v => (v == null || !isFinite(v)) ? '-' : (v > 0 ? '+' : '') + v.toFixed(1);
  const fNum = isDelta ? fSigned : f1;
  const pct = v => (v == null || !isFinite(v)) ? '-' : v.toFixed(0) + '%';
  const cols = [
    {key: 'label',    label: t('statsLogger'),   fmt: s => s.label, unit: ''},
    {key: 'n',        label: 'n',                fmt: s => s.n.toLocaleString(), unit: ''},
    {key: 'coverage', label: t('statsCoverage'), fmt: s => pct(s.coverage), unit: ''},
    {key: 'mean',     label: t('statsMean'),     fmt: s => fNum(s.mean),   unit},
    {key: 'median',   label: t('statsMedian'),   fmt: s => fNum(s.median), unit},
    {key: 'min',      label: t('statsMin'),      fmt: s => fNum(s.min),    unit},
    {key: 'max',      label: t('statsMax'),      fmt: s => fNum(s.max),    unit},
    {key: 'sd',       label: t('statsSD'),       fmt: s => f1(s.sd),       unit},
    {key: 'p5',       label: 'P5',               fmt: s => fNum(s.p5),     unit},
    {key: 'p95',      label: 'P95',              fmt: s => fNum(s.p95),    unit},
    {key: 'swing',    label: t('statsSwing'),    fmt: s => f1(s.swing),    unit},
  ];
  if (isDelta) {
    cols.push({key: 'meanDay',   label: t('statsMeanDay'),   fmt: s => fSigned(s.meanDay),   unit});
    cols.push({key: 'meanNight', label: t('statsMeanNight'), fmt: s => fSigned(s.meanNight), unit});
  }
  if (isTemp) {
    cols.push({key: 'exceed0', label: '≥32°C', fmt: s => s.exceed ? s.exceed[0].toFixed(1) + '%' : '-', unit: '', sortVal: s => s.exceed ? s.exceed[0] : null});
    cols.push({key: 'exceed1', label: '≥35°C', fmt: s => s.exceed ? s.exceed[1].toFixed(1) + '%' : '-', unit: '', sortVal: s => s.exceed ? s.exceed[1] : null});
  }

  // Sorting reorders loggers WITHIN their group, so that each group mean stays
  // adjacent to the loggers it is the mean of.
  const sortKey = state.statsSortKey;
  if (sortKey) {
    const col = cols.find(c => c.key === sortKey);
    if (col) {
      const dir = state.statsSortDir === 'asc' ? 1 : -1;
      const val = s => col.sortVal ? col.sortVal(s) : s[sortKey];
      const cmp = (a, b) => {
        const va = val(a), vb = val(b);
        if (sortKey === 'label') return dir * String(va).localeCompare(String(vb));
        const na = (va == null || !isFinite(va)), nb = (vb == null || !isFinite(vb));
        if (na && nb) return 0;
        if (na) return 1;   // blanks sink to the bottom either way round
        if (nb) return -1;
        return dir * (va - vb);
      };
      for (const g of ['external', 'room', 'structural']) byGroup[g].sort(cmp);
    }
  }

  // Interleave: each group's loggers, that group's mean, then an overall row.
  const groupLabels = {external: t('sectionExternal'), room: t('sectionRoom'), structural: t('sectionStructural')};
  const rows = [];
  for (const g of ['external', 'room', 'structural']) {
    if (byGroup[g].length === 0) continue;
    for (const st of byGroup[g]) rows.push({st, kind: 'logger'});
    if (byGroup[g].length > 1) {
      const agg = aggregateStats(byGroup[g]);
      if (isDelta) addDayNightMeans(agg, byGroup[g]);
      agg.label = `${groupLabels[g]} - ${t('statsGroupMean')} (${byGroup[g].length})`;
      rows.push({st: agg, kind: 'group'});
    }
  }
  if (all.length > 1) {
    const overall = aggregateStats(all);
    if (isDelta) addDayNightMeans(overall, all);
    overall.label = `${t('statsAllSelected')} (${all.length})`;
    rows.push({st: overall, kind: 'overall'});
  }

  const captions = {
    temperature: `${t('statsVar_temperature')} (°C)`,
    humidity:    `${t('statsVar_humidity')} (%)`,
    delta:       `${t('statsVar_delta')} (Δ°C)`,
  };
  return {metric, caption: captions[metric], cols, rows};
}

// Which metrics the table shows, taken from the Metrics checkboxes.
function statsMetrics() {
  return ['temperature', 'humidity', 'delta'].filter(k => state.selectedMetrics.has(k));
}

function renderSummaryStats() {
  const {start, end} = getTimeRange();
  const title = `${dsLabel()} - ${t('betaStatsTitle')}`;
  const metrics = statsMetrics();
  if (metrics.length === 0) return {_html: `<div class="stats-note">${escHtml(t('statsNoMetric'))}</div>`, title, _noData: true, _tables: []};

  const tables = [], notes = [];
  for (const metric of metrics) {
    const tbl = buildStatsTable(metric, start, end);
    if (!tbl) continue;
    if (tbl.error) { notes.push(tbl.error); continue; }
    tables.push(tbl);
  }
  if (tables.length === 0) {
    const msg = notes.length ? notes.join(' · ') : t('noDataRange');
    return {_html: `<div class="stats-note">${escHtml(msg)}</div>`, title, _noData: true, _tables: []};
  }

  const sortKey = state.statsSortKey, sortDir = state.statsSortDir;
  let html = '';
  for (const tbl of tables) {
    html += `<div class="stats-caption">${escHtml(tbl.caption)}</div>`;
    html += '<table class="stats-table"><thead><tr>';
    for (const c of tbl.cols) {
      const isSorted = sortKey === c.key;
      const arrow = isSorted ? (sortDir === 'asc' ? '▲' : '▼') : '⇅';
      const unit = c.unit ? ` <span class="unit">(${escHtml(c.unit)})</span>` : '';
      // No title attribute: the native browser tooltip would race the hover box.
      html += `<th class="${isSorted ? 'sorted' : ''}" data-sort-key="${escHtml(c.key)}">`
            + `${escHtml(c.label)}${unit}<span class="arrow">${arrow}</span></th>`;
    }
    html += '</tr></thead><tbody>';
    let stripe = 0;
    for (const r of tbl.rows) {
      const cls = r.kind === 'logger' ? (stripe++ % 2 ? 'odd' : '') : r.kind;
      html += `<tr class="${cls}">`;
      for (const c of tbl.cols) {
        // Flag thin coverage: a mean over a mostly-absent series is not wrong so
        // much as unanswerable, and the reader needs to see that at a glance.
        const low = c.key === 'coverage' && r.st.coverage != null && r.st.coverage < 50 ? ' class="low-cov"' : '';
        html += `<td${low}>${escHtml(c.fmt(r.st))}</td>`;
      }
      html += '</tr>';
    }
    html += '</tbody></table>';
  }
  for (const n of notes) html += `<div class="stats-note">${escHtml(n)}</div>`;
  html += `<div class="stats-note">${escHtml(t('statsFootnote'))}</div>`;

  return {_html: html, title, _noData: false, _tables: tables};
}

// Filename fragment describing the selected period. Shared by the PNG and CSV
// exports so both name their files the same way.
function exportRangeStr() {
  const m = dataset().meta;
  const fmtDate = ms => new Date(ms).toISOString().slice(0, 10);
  switch (state.timeMode) {
    case 'between': return `${fmtDate(state.betweenStart || m.dateRange.min)}_to_${fmtDate(state.betweenEnd || m.dateRange.max)}`;
    case 'year': return `${state.selectedYear}`;
    case 'season': if (state.selectedSeason) { const sn = seasonScheme().short[state.selectedSeason.season] || 'Season'; return `${state.selectedSeason.year}-${sn}`; } return 'AllTime';
    case 'month': if (state.selectedMonth) return `${state.selectedMonth.year}-${String(state.selectedMonth.month).padStart(2, '0')}`; return 'AllTime';
    case 'week': if (state.selectedWeek) return `${state.selectedWeek.year}-W${String(state.selectedWeek.week).padStart(2, '0')}`; return 'AllTime';
    case 'day': if (state.selectedDay) return fmtDate(state.selectedDay); return 'AllTime';
  }
  return 'AllTime';
}

// The tables currently on screen as rows. One block per metric, separated by a
// blank row, with the period and sort order recorded up top so the file still
// makes sense once it is away from the dashboard. CSV and XLSX both build from
// this, so the two formats stay identical.
function statsExportRows() {
  const {start, end} = getTimeRange();
  const fmt = ms => isFinite(ms) ? toLocalString(ms).replace('T', ' ').slice(0, 16) : '';
  const rows = [];
  rows.push([t('betaStatsTitle'), dsLabel()]);
  rows.push(['Period', fmt(start) + ' to ' + fmt(end) + ' (' + dsTzLabel() + ')']);
  if (state.statsSortKey) rows.push(['Sorted by', state.statsSortKey + ' ' + state.statsSortDir]);
  rows.push(['Exported', new Date().toISOString().slice(0, 16).replace('T', ' ') + ' UTC']);

  for (const tbl of _statsTables) {
    rows.push([]);
    rows.push([tbl.caption]);
    rows.push(tbl.cols.map(c => c.unit ? `${c.label} (${c.unit})` : c.label));
    for (const r of tbl.rows) {
      // Strip the formatting flourishes that only make sense on screen: percent
      // signs, leading +, the en-dash placeholder, and the thousands separators
      // in n - all of which would make a spreadsheet read the cell as text.
      rows.push(tbl.cols.map(c => {
        const v = c.fmt(r.st);
        if (c.key === 'label') return v;
        return String(v).replace(/[%+,]/g, '').replace(/^-$/, '');
      }));
    }
  }
  return rows;
}

function statsCsvText() { return rowsToCsv(statsExportRows()); }

// Filename describing the dataset, metrics, sensor selection and period, shared
// by both statistics export formats.
function statsExportFilename(ext) {
  const slug = s => s.replace(/[^a-zA-Z0-9]+/g, '_').replace(/_+$/, '');
  const m = dataset().meta;
  const metricStr = '_' + statsMetrics().map(k => ({temperature: 'T', humidity: 'RH', delta: 'dT'})[k]).join('+');
  const selIds = [...state.selectedLoggers];
  const total = m.loggers.length;
  let sensorStr = '';
  if (selIds.length === 0) sensorStr = '_NoSensors';
  else if (selIds.length <= 2) sensorStr = '_' + selIds.map(id => slug(stripTags(lnb(id)))).join('+');
  else if (selIds.length < total) sensorStr = `_${selIds.length}of${total}sensors`;
  const _n = new Date(), _p = n => String(n).padStart(2, '0');
  const ts = `${_n.getFullYear()}${_p(_n.getMonth() + 1)}${_p(_n.getDate())}_${_p(_n.getHours())}${_p(_n.getMinutes())}`;
  return `ARC_${slug(dsLabel())}_SummaryStats${metricStr}${sensorStr}_${exportRangeStr()}_${ts}.${ext}`;
}

function downloadStatsCsv() {
  if (!_statsTables.length) return;
  triggerCsvDownload(statsCsvText(), statsExportFilename('csv'));
}

function downloadStatsXlsx() {
  if (!_statsTables.length) return;
  triggerXlsxDownload(statsExportRows(), t('betaStatsTitle'), statsExportFilename('xlsx'));
}

// Delegated once at setup; the table markup is replaced on every render, so
// listeners live on the container rather than on individual cells.
function setupStatsSorting() {
  const container = document.getElementById('stats-table-container');
  const tip = document.getElementById('stats-col-tip');

  container.addEventListener('click', e => {
    const th = e.target.closest('th[data-sort-key]');
    if (!th) return;
    const key = th.dataset.sortKey;
    if (state.statsSortKey === key) {
      state.statsSortDir = state.statsSortDir === 'asc' ? 'desc' : 'asc';
    } else {
      state.statsSortKey = key;
      // Names read naturally A→Z; numbers are most useful largest-first.
      state.statsSortDir = key === 'label' ? 'asc' : 'desc';
    }
    updatePlot();
  });

  // Column explanations on hover: the formal name of the statistic and what it
  // actually tells you, since neither is obvious from a three-letter heading.
  function positionTip(th) {
    const r = th.getBoundingClientRect();
    tip.style.display = 'block';
    const tw = tip.offsetWidth, thh = tip.offsetHeight;
    // Prefer below the header; flip above if that would run off the bottom.
    let top = r.bottom + 8;
    if (top + thh > window.innerHeight - 8) top = Math.max(8, r.top - thh - 8);
    // Keep the box on screen horizontally, centred on the column where it fits.
    let left = r.left + r.width / 2 - tw / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
    tip.style.top = top + 'px';
    tip.style.left = left + 'px';
  }

  container.addEventListener('mouseover', e => {
    const th = e.target.closest('th[data-sort-key]');
    if (!th || !container.contains(th)) { return; }
    const entry = t('statsTip_' + th.dataset.sortKey);
    if (!Array.isArray(entry)) { tip.style.display = 'none'; return; }
    tip.innerHTML = `<b>${entry[0]}</b><br>${entry[1]}<span class="tip-hint">${t('statsSortHint')}</span>`;
    positionTip(th);
  });

  container.addEventListener('mouseout', e => {
    const th = e.target.closest('th[data-sort-key]');
    if (th && !th.contains(e.relatedTarget)) tip.style.display = 'none';
  });
  // Scrolling the table moves the header out from under the box.
  container.addEventListener('scroll', () => { tip.style.display = 'none'; });
}

// ── Beta Feature 1: Temperature Differential ─────────────────────────────────
function renderBetaDifferential() {
  const {start, end} = getTimeRange();
  const m = dataset().meta;
  const ext = getExternalSeries();
  if (!ext) return {traces: [], layout: {autosize:true, font:{family:'Ubuntu, sans-serif'}, annotations:[{text:'No external temperature data available',xref:'paper',yref:'paper',x:0.5,y:0.5,showarrow:false,font:{size:16,color:'#999'}}], plot_bgcolor:'white',paper_bgcolor:'white'}, title: t('betaDiffTitle'), _noData: true};

  const extFiltered = filterSeries(ext.series, start, end);
  if (!extFiltered) return {traces:[], layout:{autosize:true, font:{family:'Ubuntu, sans-serif'}, annotations:[{text:t('noDataRange'),xref:'paper',yref:'paper',x:0.5,y:0.5,showarrow:false,font:{size:16,color:'#999'}}], plot_bgcolor:'white',paper_bgcolor:'white'}, title: t('betaDiffTitle'), _noData: true};

  const traces = [];
  const roomSet = new Set(m.roomLoggers || []);
  const structSet = new Set(m.structuralLoggers || []);
  const extSet = new Set(m.externalLoggers || []);
  // Hourly buckets per group, so the group mean lines share a common time base
  // even though loggers sit on different sampling grids.
  const groupBuckets = {room: new Map(), structural: new Map()};
  const HOUR = 3600000;
  let hasData = false;

  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    // Every non-external logger has a meaningful difference from ambient;
    // an external logger's difference from itself is always zero.
    if (extSet.has(loggerId)) continue;
    const group = structSet.has(loggerId) ? 'structural' : roomSet.has(loggerId) ? 'room' : null;
    if (!group) continue;
    const series = dataset().series[loggerId];
    if (!series) continue;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue;
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) continue;

    // Compute differential: T_indoor - T_outdoor (interpolated)
    const diffX = [], diffY = [];
    for (let i = 0; i < filtered.timestamps.length; i++) {
      const tMs = filtered.timestamps[i];
      const tIndoor = filtered.temperature[i];
      if (tIndoor == null) continue;
      const tOutdoor = interpolateExtTemp(extFiltered.timestamps, extFiltered.temperature, tMs);
      if (tOutdoor == null) continue;
      const d = tIndoor - tOutdoor;
      diffX.push(toLocalString(tMs));
      diffY.push(+d.toFixed(2));
      const bucket = Math.floor(tMs / HOUR) * HOUR;
      const b = groupBuckets[group];
      const e = b.get(bucket);
      if (e) { e.sum += d; e.n++; } else { b.set(bucket, {sum: d, n: 1}); }
    }
    if (diffX.length === 0) continue;
    hasData = true;

    const color = m.colors[loggerId];
    // Source matters as much as building here: House 5 has a TinyTag and an
    // Omnisense in several of the same rooms, so the room name alone names two
    // different traces. Every other chart already carries the source suffix.
    const src = m.loggerSources[loggerId] || '';
    const name = lnb(loggerId) + (src ? ' (' + src + ')' : '');
    traces.push({
      x: diffX, y: diffY, type: 'scatter', mode: 'lines',
      name: name, line: {color, width: 1.4}, opacity: 0.6,
      hovertemplate: `${name}<br>%{x|%d/%m/%Y %H:%M}<br>\u0394T: %{y:+.1f}\u00b0C<extra></extra>`
    });
  }

  // Group mean lines, drawn over the per-logger traces so the overall behaviour
  // of each group is readable against the individual spread.
  const groupStyle = {
    room:       {color: '#1a5c8a', label: t('sectionRoom')},
    structural: {color: '#8a4a1a', label: t('sectionStructural')},
  };
  for (const g of ['room', 'structural']) {
    const buckets = groupBuckets[g];
    if (buckets.size === 0) continue;
    const keys = Array.from(buckets.keys()).sort((a, b) => a - b);
    const gx = [], gy = [];
    for (const k of keys) {
      const e = buckets.get(k);
      gx.push(toLocalString(k));
      gy.push(+(e.sum / e.n).toFixed(2));
    }
    const {color, label} = groupStyle[g];
    const name = `${label} ${t('statsGroupMean')}`;
    traces.push({
      x: gx, y: gy, type: 'scatter', mode: 'lines',
      name, line: {color, width: 2.6},
      hovertemplate: `${name}<br>%{x|%d/%m/%Y %H:%M}<br>\u0394T: %{y:+.1f}\u00b0C<extra></extra>`,
    });
  }

  // Zero reference line
  traces.push({x:[null],y:[null], type:'scatter', mode:'lines', name:'\u0394T = 0 (' + t('noDifference') + ')', line:{color:'#999',width:1,dash:'dash'}, hoverinfo:'skip', showlegend:true});

  const sm = window.innerWidth < 680;
  const dsl = dsLabel();
  const title = `${dsl} - ${t('betaDiffTitle')}`;
  return {
    traces, title,
    layout: {
      autosize: true, font: {family: 'Ubuntu, sans-serif'},
      margin: {l: sm?45:65, r: sm?8:20, t: sm?6:10, b: sm?40:60},
      xaxis: {title: t('dateTime') + ' <i><span style="color:#aaa">(' + dsTzLabel() + ')</span></i>', type: 'date', showgrid: true, gridcolor: '#eee'},
      yaxis: {title: t('betaDiffAxis'), showgrid: true, gridcolor: '#eee', zeroline: true, zerolinecolor: '#999', zerolinewidth: 1},
      legend: {orientation: 'v', x: 1.01, y: 1, xanchor: 'left', itemclick: false, itemdoubleclick: false},
      plot_bgcolor: 'white', paper_bgcolor: 'white',
      shapes: [{type:'line', xref:'paper', yref:'y', x0:0, x1:1, y0:0, y1:0, line:{color:'#999',width:1,dash:'dash'}}],
      hovermode: 'closest', hoverlabel: {font: {family: 'Ubuntu, sans-serif'}},
    },
    _noData: !hasData,
  };
}

// ── Beta Feature 2: Decrement Factor ─────────────────────────────────────────
function renderBetaDecrement() {
  const {start, end} = getTimeRange();
  const m = dataset().meta;
  const ext = getExternalSeries();
  if (!ext) return {traces:[], layout:{autosize:true, font:{family:'Ubuntu, sans-serif'}, annotations:[{text:'No external temperature data available',xref:'paper',yref:'paper',x:0.5,y:0.5,showarrow:false,font:{size:16,color:'#999'}}], plot_bgcolor:'white',paper_bgcolor:'white'}, title: t('betaDecrementTitle'), _noData: true};

  const extFiltered = filterSeries(ext.series, start, end);
  if (!extFiltered) return {traces:[], layout:{autosize:true, font:{family:'Ubuntu, sans-serif'}, annotations:[{text:t('noDataRange'),xref:'paper',yref:'paper',x:0.5,y:0.5,showarrow:false,font:{size:16,color:'#999'}}], plot_bgcolor:'white',paper_bgcolor:'white'}, title: t('betaDecrementTitle'), _noData: true};

  // Group external data by day (site-local)
  const extByDay = {};
  for (let i = 0; i < extFiltered.timestamps.length; i++) {
    const d = toLocalString(extFiltered.timestamps[i]).slice(0, 10);
    if (!extByDay[d]) extByDay[d] = [];
    extByDay[d].push(extFiltered.temperature[i]);
  }

  const roomSet = new Set(m.roomLoggers || []);
  const loggerNames = [], loggerDecrement = [], loggerColors = [], loggerIds = [], loggerSources = [];
  let hasData = false;

  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    if (!roomSet.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series) continue;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue;
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) continue;

    // Group indoor data by day
    const indoorByDay = {};
    for (let i = 0; i < filtered.timestamps.length; i++) {
      const d = toLocalString(filtered.timestamps[i]).slice(0, 10);
      if (!indoorByDay[d]) indoorByDay[d] = [];
      indoorByDay[d].push(filtered.temperature[i]);
    }

    // Compute daily decrement factors
    const factors = [];
    for (const day of Object.keys(indoorByDay)) {
      if (!extByDay[day]) continue;
      const extArr = extByDay[day];
      const indArr = indoorByDay[day];
      if (extArr.length < 4 || indArr.length < 4) continue; // need enough data points
      const extSwing = Math.max(...extArr) - Math.min(...extArr);
      const indSwing = Math.max(...indArr) - Math.min(...indArr);
      if (extSwing < 0.5) continue; // skip days with negligible outdoor swing
      factors.push(indSwing / extSwing);
    }

    if (factors.length === 0) continue;
    hasData = true;
    const avgFactor = factors.reduce((a, b) => a + b, 0) / factors.length;
    const source = m.loggerSources[loggerId] || '';
    loggerNames.push(lnb(loggerId) + (source ? ' (' + source + ')' : ''));
    loggerDecrement.push(+avgFactor.toFixed(3));
    loggerColors.push(m.colors[loggerId] || '#1f77b4');
    loggerIds.push(loggerId);
    loggerSources.push(source);
  }

  const traces = [{
    x: loggerNames, y: loggerDecrement, type: 'bar',
    marker: {color: loggerColors, opacity: 0.8},
    text: loggerDecrement.map(v => v.toFixed(2)),
    textposition: 'outside',
    hovertemplate: loggerNames.map((n, i) => ln(loggerIds[i]) + ' (' + loggerSources[i] + ')<br>Decrement factor: %{y:.3f}<extra></extra>'),
  }];

  // Reference line at 1.0
  const sm = window.innerWidth < 680;
  const dsl = dsLabel();
  const title = `${dsl} - ${t('betaDecrementTitle')}`;
  return {
    traces, title,
    layout: {
      autosize: true, font: {family: 'Ubuntu, sans-serif'},
      margin: {l: sm?45:65, r: sm?8:20, t: sm?30:40, b: sm?80:100},
      xaxis: {title: 'Room Logger <span style="color:#aaa">(source type)</span>', tickangle: -30, automargin: true},
      yaxis: {title: t('betaDecrementAxis'), showgrid: true, gridcolor: '#eee', range: [0, 1.05], fixedrange: true, zeroline: true},
      shapes: [{type:'line', xref:'paper', yref:'y', x0:0, x1:1, y0:1, y1:1, line:{color:'#e74c3c',width:1.5,dash:'dash'}}],
      annotations: [{x:1, y:1, xref:'paper', yref:'y', text:'1.0 = no damping', showarrow:false, font:{size:10,color:'#e74c3c'}, xanchor:'right', yanchor:'bottom'}],
      plot_bgcolor: 'white', paper_bgcolor: 'white',
      hovermode: 'closest',
    },
    _noData: !hasData,
  };
}

// ── Beta Feature 3: Thermal Lag ──────────────────────────────────────────────
function renderBetaLag() {
  const {start, end} = getTimeRange();
  const m = dataset().meta;
  const ext = getExternalSeries();
  if (!ext) return {traces:[], layout:{autosize:true, font:{family:'Ubuntu, sans-serif'}, annotations:[{text:'No external temperature data available',xref:'paper',yref:'paper',x:0.5,y:0.5,showarrow:false,font:{size:16,color:'#999'}}], plot_bgcolor:'white',paper_bgcolor:'white'}, title: t('betaLagTitle'), _noData: true};

  const extFiltered = filterSeries(ext.series, start, end);
  if (!extFiltered) return {traces:[], layout:{autosize:true, font:{family:'Ubuntu, sans-serif'}, annotations:[{text:t('noDataRange'),xref:'paper',yref:'paper',x:0.5,y:0.5,showarrow:false,font:{size:16,color:'#999'}}], plot_bgcolor:'white',paper_bgcolor:'white'}, title: t('betaLagTitle'), _noData: true};

  // Group external data by day, find peak hour
  const extPeakByDay = {};
  const extByDay = {};
  for (let i = 0; i < extFiltered.timestamps.length; i++) {
    const ds = toLocalString(extFiltered.timestamps[i]);
    const day = ds.slice(0, 10);
    const hour = parseInt(ds.slice(11, 13), 10) + parseInt(ds.slice(14, 16), 10) / 60;
    if (!extByDay[day]) extByDay[day] = [];
    extByDay[day].push({temp: extFiltered.temperature[i], hour});
  }
  for (const day of Object.keys(extByDay)) {
    const pts = extByDay[day];
    if (pts.length < 6) continue; // need reasonable coverage
    let maxT = -Infinity, peakH = 0;
    for (const p of pts) { if (p.temp > maxT) { maxT = p.temp; peakH = p.hour; } }
    extPeakByDay[day] = peakH;
  }

  const roomSet = new Set(m.roomLoggers || []);
  const loggerNames = [], loggerLag = [], loggerColors = [], loggerIds = [], loggerSrcArr = [];
  let hasData = false;

  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    if (!roomSet.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series) continue;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue;
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) continue;

    // Group indoor data by day, find peak hour
    const indoorByDay = {};
    for (let i = 0; i < filtered.timestamps.length; i++) {
      const ds = toLocalString(filtered.timestamps[i]);
      const day = ds.slice(0, 10);
      const hour = parseInt(ds.slice(11, 13), 10) + parseInt(ds.slice(14, 16), 10) / 60;
      if (!indoorByDay[day]) indoorByDay[day] = [];
      indoorByDay[day].push({temp: filtered.temperature[i], hour});
    }

    const lags = [];
    for (const day of Object.keys(indoorByDay)) {
      if (extPeakByDay[day] === undefined) continue;
      const pts = indoorByDay[day];
      if (pts.length < 6) continue;
      let maxT = -Infinity, peakH = 0;
      for (const p of pts) { if (p.temp > maxT) { maxT = p.temp; peakH = p.hour; } }
      let lag = peakH - extPeakByDay[day];
      if (lag < -12) lag += 24; // handle day-wrap
      if (lag > 12) lag -= 24;
      if (lag >= 0) lags.push(lag); // only positive lags (indoor trails outdoor)
    }

    if (lags.length === 0) continue;
    hasData = true;
    const avgLag = lags.reduce((a, b) => a + b, 0) / lags.length;
    const source = m.loggerSources[loggerId] || '';
    loggerNames.push(lnb(loggerId) + (source ? ' (' + source + ')' : ''));
    loggerLag.push(+avgLag.toFixed(1));
    loggerColors.push(m.colors[loggerId] || '#1f77b4');
    loggerIds.push(loggerId);
    loggerSrcArr.push(source);
  }

  const traces = [{
    x: loggerNames, y: loggerLag, type: 'bar',
    marker: {color: loggerColors, opacity: 0.8},
    text: loggerLag.map(v => v.toFixed(1) + 'h'),
    textposition: 'outside',
    hovertemplate: loggerNames.map((n, i) => ln(loggerIds[i]) + ' (' + loggerSrcArr[i] + ')<br>Avg thermal lag: %{y:.1f} hours<extra></extra>'),
  }];

  const sm = window.innerWidth < 680;
  const dsl = dsLabel();
  const title = `${dsl} - ${t('betaLagTitle')}`;
  const maxLag = loggerLag.length > 0 ? Math.max(...loggerLag) : 1;
  const yTop = Math.ceil((maxLag * 1.15 + 0.2) * 2) / 2; // round up to nearest 0.5, with padding for text labels
  return {
    traces, title,
    layout: {
      autosize: true, font: {family: 'Ubuntu, sans-serif'},
      margin: {l: sm?45:65, r: sm?8:20, t: sm?30:40, b: sm?80:100},
      xaxis: {title: 'Room Logger <span style="color:#aaa">(source type)</span>', tickangle: -30, automargin: true},
      yaxis: {title: t('betaLagAxis'), showgrid: true, gridcolor: '#eee', range: [0, Math.max(yTop, 1)]},
      plot_bgcolor: 'white', paper_bgcolor: 'white',
      hovermode: 'closest',
    },
    _noData: !hasData,
  };
}

// ── Beta Feature 4: Data Quality ─────────────────────────────────────────────
function renderBetaQuality() {
  const m = dataset().meta;
  const {start, end} = getTimeRange();
  const traces = [];
  let hasData = false;
  let yIdx = 0;

  const GAP_THRESH = 6 * 3600 * 1000; // 6 hours

  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series || !series.timestamps || series.timestamps.length === 0) continue;
    let filtered = filterSeries(series, start, end);
    if (!filtered) continue;

    hasData = true;
    const source = m.loggerSources[loggerId] || '';
    const name = lnb(loggerId);
    const nameWithSrc = name + (source ? ' (' + source + ')' : '');
    const ts = filtered.timestamps;
    const temp = filtered.temperature;
    const y = yIdx;

    // Good data segments (green blocks)
    let segStart = 0;
    for (let i = 0; i <= ts.length; i++) {
      const isGap = i === ts.length || (i > 0 && ts[i] - ts[i-1] > GAP_THRESH);
      if (isGap) {
        if (i > segStart) {
          traces.push({
            x: [toLocalString(ts[segStart]), toLocalString(ts[i-1])],
            y: [y, y], type: 'scatter', mode: 'lines',
            line: {color: '#27ae60', width: 8}, showlegend: false,
            hovertemplate: `${nameWithSrc}<br>Good data<br>%{x}<extra></extra>`,
          });
        }
        if (i < ts.length && i > 0) {
          // Gap segment (orange)
          const gapHours = ((ts[i] - ts[i-1]) / 3600000).toFixed(1);
          traces.push({
            x: [toLocalString(ts[i-1]), toLocalString(ts[i])],
            y: [y, y], type: 'scatter', mode: 'lines',
            line: {color: '#e67e22', width: 8}, showlegend: false,
            hovertemplate: `${nameWithSrc}<br>Gap: ${gapHours}h<br>%{x}<extra></extra>`,
          });
        }
        segStart = i;
      }
    }

    // Admin-flagged anomalous ranges (from CLAUDE.md / config)
    const anomRanges = m.anomalousRanges || {};
    if (anomRanges[loggerId]) {
      const rng = anomRanges[loggerId];
      const rawReason = rng.reason || 'Flagged as anomalous by admin';
      // Word-wrap reason text for hover tooltip (max ~45 chars per line)
      const reason = rawReason.replace(/(.{1,45})(\s|$)/g, '$1<br>').replace(/<br>$/, '').trim();
      // Show anomalous region as a distinct purple band
      if (rng.before) {
        const rangeStart = ts[0];
        const rangeEnd = Math.min(rng.before, ts[ts.length - 1]);
        if (rangeStart < rangeEnd) {
          traces.push({
            x: [toLocalString(rangeStart), toLocalString(rangeEnd)],
            y: [y, y], type: 'scatter', mode: 'lines',
            line: {color: '#8e44ad', width: 12}, opacity: 0.35, showlegend: false,
            hoverlabel: {align: 'left'},
            hovertemplate: `${nameWithSrc}<br>${t('adminFlagged')}<br>${reason}<br>%{x}<extra></extra>`,
          });
        }
      }
      if (rng.after) {
        const rangeStart = Math.max(rng.after, ts[0]);
        const rangeEnd = ts[ts.length - 1];
        if (rangeStart < rangeEnd) {
          traces.push({
            x: [toLocalString(rangeStart), toLocalString(rangeEnd)],
            y: [y, y], type: 'scatter', mode: 'lines',
            line: {color: '#8e44ad', width: 12}, opacity: 0.35, showlegend: false,
            hoverlabel: {align: 'left'},
            hovertemplate: `${nameWithSrc}<br>${t('adminFlagged')}<br>${reason}<br>%{x}<extra></extra>`,
          });
        }
      }
    }

    yIdx++;
  }

  // Legend entries
  traces.push({x:[null],y:[null],type:'scatter',mode:'lines',name:t('goodData'),line:{color:'#27ae60',width:8},showlegend:true,hoverinfo:'skip'});
  traces.push({x:[null],y:[null],type:'scatter',mode:'lines',name:t('gapLegend'),line:{color:'#e67e22',width:8},showlegend:true,hoverinfo:'skip'});
  // Only show admin-flagged legend if any anomalous ranges exist
  const _anomRanges = m.anomalousRanges || {};
  if (Object.keys(_anomRanges).length > 0) {
    traces.push({x:[null],y:[null],type:'scatter',mode:'lines',name:t('adminFlagged'),line:{color:'#8e44ad',width:12},opacity:0.35,showlegend:true,hoverinfo:'skip'});
  }

  // Build y-axis tick labels
  const tickVals = [], tickText = [];
  let idx = 0;
  for (const loggerId of m.loggers) {
    if (!state.selectedLoggers.has(loggerId)) continue;
    const series = dataset().series[loggerId];
    if (!series || !series.timestamps || series.timestamps.length === 0) continue;
    let filtered2 = filterSeries(series, start, end);
    if (!filtered2) continue;
    const src = m.loggerSources[loggerId] || '';
    tickVals.push(idx);
    tickText.push(lnb(loggerId, true) + (src ? ' <span style="color:#aaa">(' + src + ')</span>' : ''));
    idx++;
  }

  const sm = window.innerWidth < 680;
  const dsl = dsLabel();
  const title = `${dsl} - ${t('betaQualityTitle')}`;
  return {
    traces, title,
    layout: {
      autosize: true, font: {family: 'Ubuntu, sans-serif'},
      margin: {l: sm?120:180, r: sm?8:20, t: sm?6:10, b: sm?40:60},
      xaxis: {title: t('dateTime') + ' <i><span style="color:#aaa">(' + dsTzLabel() + ')</span></i>', type: 'date', showgrid: true, gridcolor: '#eee'},
      yaxis: {tickvals: tickVals, ticktext: tickText, showgrid: false, zeroline: false, automargin: true},
      legend: {orientation: 'h', x: 0.5, y: -0.15, xanchor: 'center', itemclick: false, itemdoubleclick: false},
      plot_bgcolor: 'white', paper_bgcolor: 'white',
      hovermode: 'closest', hoverlabel: {font: {family: 'Ubuntu, sans-serif'}},
    },
    _noData: !hasData,
  };
}

function renderPeriodicAverages() {
  const {start, end} = getTimeRange();
  const m = dataset().meta;
  const traces = [];
  const periodicSet = new Set(m.periodicLoggers || m.lineLoggers || m.loggers);
  const MN = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const pr = state.periodCycle, pg = state.periodGroupBy;

  // Seasons follow the dataset's regional scheme (see SEASON_SCHEMES)
  const SEASON_IDX = seasonScheme().monthIdx;   // indexed by month 0-11
  const SEASON_LABELS = seasonLabels();

  let nCats, categoryLabels, getCategoryIdx;
  // xPositions: numeric positions for each category on x-axis (null = use categoryLabels as-is on category axis)
  let xPositions = null;
  // isClimateOsc: use markers-only for climate oscillation phases
  let isClimateOsc = (pr === 'mjo' || pr === 'iod' || pr === 'enso');

  if (pr === 'day' && pg === 'hour') {
    nCats = 24;
    categoryLabels = Array.from({length: 24}, (_, i) => String(i).padStart(2, '0') + ':00');
    getCategoryIdx = ms => localDate(ms).getUTCHours();
  } else if (pr === 'day' && pg === 'synoptic') {
    nCats = 4;
    categoryLabels = [t('lateNight') + ' (00-06)', t('morning') + ' (06-12)', t('afternoon') + ' (12-18)', t('evening') + ' (18-00)'];
    getCategoryIdx = ms => {
      const h = localDate(ms).getUTCHours();
      if (h < 6) return 0; if (h < 12) return 1; if (h < 18) return 2; return 3;
    };
  } else if (pr === 'year' && pg === 'month') {
    nCats = 12;
    categoryLabels = MN;
    getCategoryIdx = ms => localDate(ms).getUTCMonth();
  } else if (pr === 'year' && pg === 'week') {
    nCats = 53;
    categoryLabels = Array.from({length: 53}, (_, i) => 'W' + (i + 1));
    getCategoryIdx = ms => {
      const d = localDate(ms);
      const jan1 = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
      return Math.min(52, Math.floor((d - jan1) / (7 * 86400000)));
    };
  } else if (pr === 'year' && pg === 'day') {
    nCats = 366;
    categoryLabels = [];
    const daysPerMonth = [31,29,31,30,31,30,31,31,30,31,30,31];
    for (let mo = 0; mo < 12; mo++)
      for (let d = 1; d <= daysPerMonth[mo]; d++)
        categoryLabels.push(MN[mo] + ' ' + d);
    getCategoryIdx = ms => {
      const d = localDate(ms);
      const jan1 = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
      return Math.min(365, Math.floor((d - jan1) / 86400000));
    };
  } else if (pr === 'year' && pg === 'season') {
    // Seasons positioned at temporal midpoints on a month-scale linear axis
    nCats = SEASON_LABELS.length;
    categoryLabels = SEASON_LABELS;
    xPositions = seasonScheme().midpoints;
    getCategoryIdx = ms => SEASON_IDX[localDate(ms).getUTCMonth()];
  } else if (pr === 'mjo') {
    nCats = 8;
    categoryLabels = MJO_LABELS;
    getCategoryIdx = ms => {
      const wk = getISOWeekStr(ms);
      const ph = MJO_PHASES[wk];
      return ph != null ? ph : -1;
    };
  } else if (pr === 'iod') {
    nCats = 3;
    categoryLabels = IOD_LABELS;
    getCategoryIdx = ms => {
      const d = localDate(ms);
      const key = d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0');
      const ph = IOD_PHASES[key];
      return ph != null ? ph : -1;
    };
  } else if (pr === 'enso') {
    nCats = 3;
    categoryLabels = ENSO_LABELS;
    getCategoryIdx = ms => {
      const d = localDate(ms);
      const key = d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0');
      const ph = ENSO_PHASES[key];
      return ph != null ? ph : -1;
    };
  } else {
    nCats = 24;
    categoryLabels = Array.from({length: 24}, (_, i) => String(i).padStart(2, '0') + ':00');
    getCategoryIdx = ms => localDate(ms).getUTCHours();
  }
  // xVal: maps category index to x-axis value (linear position or category label)
  const xVal = ci => xPositions ? xPositions[ci] : categoryLabels[ci];

  if (nCats === 0) { updatePeriodicWarnings([]); return emptyPeriodicResult(); }

  // Section accumulators (typed arrays for performance)
  const sections = {
    external: {tempSum: new Float64Array(nCats), tempN: new Int32Array(nCats), humSum: new Float64Array(nCats), humN: new Int32Array(nCats)},
    room:     {tempSum: new Float64Array(nCats), tempN: new Int32Array(nCats), humSum: new Float64Array(nCats), humN: new Int32Array(nCats)},
    structural:{tempSum: new Float64Array(nCats), tempN: new Int32Array(nCats), humSum: new Float64Array(nCats), humN: new Int32Array(nCats)},
  };
  const warningInfos = [];
  let hasAnyData = false;
  let actualStartMs = Infinity, actualEndMs = -Infinity;
  const extSet = new Set(m.externalLoggers || []);
  const roomSet = new Set(m.roomLoggers || []);
  const structSet = new Set(m.structuralLoggers || []);

  // Helper: accumulate a logger's data into section avg accumulators
  function accumulateForSection(loggerId) {
    const secKey = extSet.has(loggerId) ? 'external' : roomSet.has(loggerId) ? 'room' : 'structural';
    const sec = sections[secKey];
    const series = dataset().series[loggerId];
    if (!series) return;
    let filtered = filterSeries(series, start, end);
    if (!filtered) return;
    filtered = applyAnomalousFilter(filtered, loggerId);
    if (!filtered) return;
    filtered = applySubstratFilter(filtered);
    if (!filtered) return;
    for (let i = 0; i < filtered.timestamps.length; i++) {
      const ci = getCategoryIdx(filtered.timestamps[i]);
      if (ci < 0 || ci >= nCats) continue;
      const t = filtered.temperature[i], h = filtered.humidity[i];
      if (t != null) { sec.tempSum[ci] += t; sec.tempN[ci]++; }
      if (h != null) { sec.humSum[ci] += h; sec.humN[ci]++; }
    }
  }

  // Pre-fill locked section averages from their frozen logger sets (only in non-compare mode)
  if (!state.compareEnabled) {
    for (const sk of ['external','room','structural']) {
      if (state.lockedAvg[sk]) {
        for (const lid of state.lockedAvg[sk]) {
          if (periodicSet.has(lid)) accumulateForSection(lid);
        }
      }
    }
  }

  const iterations = getCompareIterations();
  for (const iter of iterations) {
    const savedFilters = state.substratFilters;
    const savedCombine = state.substratCombine;
    state.substratFilters = iter.substratFilters;
    state.substratCombine = iter.substratCombine;
    const namePrefix = iter.setLabel ? '[' + iter.setLabel + '] ' : '';

    for (const loggerId of m.loggers) {
      if (!iter.selectedLoggers.has(loggerId)) continue;
      if (!periodicSet.has(loggerId)) continue;
      const series = dataset().series[loggerId];
      if (!series) continue;
      let filtered = filterSeries(series, start, end);
      if (!filtered) continue;
      filtered = applyAnomalousFilter(filtered, loggerId);
      if (!filtered) continue;
      filtered = applySubstratFilter(filtered);
      if (!filtered) continue;

      // Track actual data range for annotation
      const range = actualDataRange(series.timestamps, start, end);
      if (range) { actualStartMs = Math.min(actualStartMs, range[0]); actualEndMs = Math.max(actualEndMs, range[1]); }

      const tempSum = new Float64Array(nCats), tempN = new Int32Array(nCats);
      const humSum = new Float64Array(nCats), humN = new Int32Array(nCats);
      const wbSum  = new Float64Array(nCats), wbN  = new Int32Array(nCats);
      const secKey = extSet.has(loggerId) ? 'external' : roomSet.has(loggerId) ? 'room' : 'structural';
      const sec = sections[secKey];
      const contributeToAvg = !state.compareEnabled && state.lockedAvg[secKey] === null;
      const doWb = state.wetBulbEnabled && state.wetBulbLoggers.has(loggerId);

      for (let i = 0; i < filtered.timestamps.length; i++) {
        const ci = getCategoryIdx(filtered.timestamps[i]);
        if (ci < 0 || ci >= nCats) continue;
        const t = filtered.temperature[i], h = filtered.humidity[i];
        if (t != null) { tempSum[ci] += t; tempN[ci]++; if (contributeToAvg) { sec.tempSum[ci] += t; sec.tempN[ci]++; } }
        if (h != null) { humSum[ci] += h; humN[ci]++; if (contributeToAvg) { sec.humSum[ci] += h; sec.humN[ci]++; } }
        if (doWb && t != null && h != null) { const _wb = stullWetBulb(t, h); if (_wb != null) { wbSum[ci] += _wb; wbN[ci]++; } }
      }

      const color = iter.colorMap[loggerId] || m.colors[loggerId];
      const source = m.loggerSources[loggerId] || '';
      const isExtTT = extSet.has(loggerId) && source === 'TinyTag';
      const logName = namePrefix + lnb(loggerId, true) + (isExtTT ? ' <span style="color:#aaa">(TinyTag)</span>' : '');
      const idLabel = (loggerId === 'govee' || isOpenMeteo(loggerId)) ? '' : ' \u00b7 ID: ' + loggerId;
      const lgGroup = iter.setLabel ? 'compare_s' + iter.setIndex : loggerId;
      let firstMetric = true;
      const _wbAnnotation = doWb ? ' <span style="color:#aaa">+ ' + t('wetBulbSuffix') + '</span>' : '';

      for (const metric of ['temperature', 'humidity']) {
        if (!state.selectedMetrics.has(metric)) continue;
        const sums = metric === 'temperature' ? tempSum : humSum;
        const counts = metric === 'temperature' ? tempN : humN;
        const x = [], y = [], txt = [];
        let singlePointCats = 0, catsWithData = 0;

        for (let ci = 0; ci < nCats; ci++) {
          x.push(xVal(ci));
          txt.push(categoryLabels[ci]);
          if (counts[ci] > 0) {
            y.push(+(sums[ci] / counts[ci]).toFixed(2));
            catsWithData++; hasAnyData = true;
            if (counts[ci] === 1) singlePointCats++;
          } else {
            y.push(null);
          }
        }
        if (catsWithData === 0) { firstMetric = false; continue; }

        const unit = metric === 'temperature' ? '\u00b0C' : '%RH';
        const metricName = metric === 'temperature' ? 'Avg temp' : 'Avg humidity';
        const hoverTpl = namePrefix + lnb(loggerId) + '<br>%{text}<br>' + metricName + ': %{y:.1f}' + unit + '<br>' + t('source') + ': ' + source + idLabel + '<extra></extra>';
        const trace = {
          x, y, text: txt, type: 'scatter',
          name: logName + meteoSuffix(loggerId) + omniSuffix(source) + (firstMetric ? _wbAnnotation : ''),
          legendgroup: lgGroup, showlegend: (!iter.setLabel && firstMetric),
          meta: {loggerId: displayId(loggerId), unit},
          hovertemplate: hoverTpl,
        };
        if (isClimateOsc) {
          trace.mode = 'markers';
          trace.marker = {color, size: 10, line: {color: 'white', width: 1}};
        } else {
          trace.mode = 'lines+markers';
          trace.line = {color, width: 2};
          trace.marker = {size: 5};
          trace.connectgaps = false;
        }
        traces.push(trace);
        firstMetric = false;

      // Data quality warning: >50% of categories with single-point averages
      const singlePct = nCats > 0 ? singlePointCats / nCats * 100 : 0;
      if (singlePct > 50) {
        warningInfos.push({loggerId, name: lnb(loggerId), metric, pct: singlePct});
      }
    }
      // Wet bulb periodic average trace
      if (doWb && state.selectedMetrics.has('temperature') && !isClimateOsc) {
        const wbX = [], wbYArr = [], wbTxt = [];
        let wbAny = false;
        for (let ci = 0; ci < nCats; ci++) {
          wbX.push(xVal(ci)); wbTxt.push(categoryLabels[ci]);
          if (wbN[ci] > 0) { wbYArr.push(+(wbSum[ci] / wbN[ci]).toFixed(2)); wbAny = true; hasAnyData = true; }
          else wbYArr.push(null);
        }
        if (wbAny) {
          const wbName = namePrefix + lnb(loggerId, true) + ' ' + t('wetBulbSuffix');
          traces.push({
            x: wbX, y: wbYArr, text: wbTxt, type: 'scatter', mode: 'lines+markers',
            name: wbName, legendgroup: lgGroup, showlegend: false,
            meta: {loggerId: displayId(loggerId)},
            line: {color, width: 2, dash: 'dash'}, marker: {size: 5}, connectgaps: false,
            hovertemplate: wbName + '<br>%{text}<br>' + t('wetBulbHover') + ': %{y:.1f}°C<extra></extra>',
          });
        }
      }
  }

    // In compare mode, add a single legend entry per set
    if (iter.setLabel) {
      if (isClimateOsc) {
        traces.push({x:[null], y:[null], type:'scatter', mode:'markers',
          name: iter.legendName, marker:{color: iter.baseColor, size:12, line:{color:'white', width:1}},
          legendgroup:'compare_s' + iter.setIndex, showlegend:true, hoverinfo:'skip'});
      } else {
        traces.push({x:[null], y:[null], type:'scatter', mode:'lines+markers',
          name: iter.legendName, line:{color: iter.baseColor, width:3}, marker:{size:6},
          legendgroup:'compare_s' + iter.setIndex, showlegend:true, hoverinfo:'skip'});
      }
    }

    state.substratFilters = savedFilters;
    state.substratCombine = savedCombine;
  }

  // Section average lines (External, Room, Structural) - hidden in compare mode
  if (!state.compareEnabled) {
  const sectionDefs = [
    {key: 'external', name: t('externalAvg'), color: '#1a1a1a'},
    {key: 'room', name: t('roomAvg'), color: '#333399'},
    {key: 'structural', name: t('structuralAvg'), color: '#663300'},
  ];
  for (const sd of sectionDefs) {
    if (!state.showSectionAvg[sd.key]) continue;
    const s = sections[sd.key];
    for (const metric of ['temperature', 'humidity']) {
      if (!state.selectedMetrics.has(metric)) continue;
      const sums = metric === 'temperature' ? s.tempSum : s.humSum;
      const counts = metric === 'temperature' ? s.tempN : s.humN;
      const x = [], y = [], txt = [];
      let anyVal = false;
      for (let ci = 0; ci < nCats; ci++) {
        x.push(xVal(ci));
        txt.push(categoryLabels[ci]);
        if (counts[ci] > 0) { y.push(+(sums[ci] / counts[ci]).toFixed(2)); anyVal = true; }
        else y.push(null);
      }
      if (!anyVal) continue;
      hasAnyData = true;
      const unit = metric === 'temperature' ? '\u00b0C' : '%RH';
      const label = state.selectedMetrics.size > 1
        ? sd.name + ' (' + (metric === 'temperature' ? 'temp' : 'humidity') + ')'
        : sd.name;
      if (isClimateOsc) {
        traces.push({
          x, y, text: txt, type: 'scatter', mode: 'markers',
          name: label, marker: {color: sd.color, size: 14, symbol: 'diamond', line: {color: 'white', width: 1.5}},
          showlegend: true,
          hovertemplate: label + '<br>%{text}<br>%{y:.1f}' + unit + '<extra></extra>',
        });
      } else {
        traces.push({
          x, y, text: txt, type: 'scatter', mode: 'lines',
          name: label, line: {color: sd.color, width: 3.5, dash: '12px 4px'},
          connectgaps: false, showlegend: true,
          hovertemplate: label + '<br>%{text}<br>%{y:.1f}' + unit + '<extra></extra>',
        });
      }
    }
  }
  } // end if (!state.compareEnabled) for section averages

  // Season boundary lines for year cycle (all sub-groupings)
  const shapes = [], annotations = [];
  if (pr === 'year' && state.showSeasonLines) {
    const seasonBounds = seasonScheme().boundsShort.map(b => ({ci: b.month - 1, name: b.name}));
    seasonBounds.forEach(s => {
      // Convert month index to x position based on grouping
      let xPos;
      if (pg === 'day') xPos = s.ci * 30.5;
      else if (pg === 'week') xPos = s.ci * (53/12);
      else xPos = s.ci; // month and season both use month-scale
      shapes.push({type:'line', xref:'x', yref:'paper', x0:xPos-0.5, x1:xPos-0.5, y0:0, y1:1,
        line:{color:'#bbb', width:1, dash:'dot'}});
      annotations.push({x:xPos, xref:'x', yref:'paper', y:1.01, yanchor:'bottom', xanchor:'left',
        text:s.name, showarrow:false, font:{size:9, color:'#888'}, textangle:-30});
    });
  }

  // 32-35°C threshold range for periodic averages
  // Only show threshold band when data approaches it, to avoid inflating y-axis
  const perThr = thresholdBand();
  const showThresholdBand = state.showThreshold && state.selectedMetrics.has('temperature') && !!perThr;
  if (showThresholdBand) {
    shapes.push({type:'rect', xref:'paper', yref:'y', x0:0, x1:1, y0:perThr.low, y1:perThr.high,
      fillcolor:'rgba(231,76,60,0.12)', line:{width:0}});
  }

  updatePeriodicWarnings(warningInfos);
  updatePeriodicCompleteness(start, end);
  if (!hasAnyData) return emptyPeriodicResult();

  const hasTemp = state.selectedMetrics.has('temperature');
  const hasHum = state.selectedMetrics.has('humidity');
  const yTitle = hasTemp && hasHum ? t('tempHumidAxis') : hasTemp ? t('tempAxis') : t('humidAxis');
  const ySuffix = hasTemp && hasHum ? '' : hasTemp ? '\u00b0C' : '%RH';
  const chartTitle = hasTemp && hasHum ? t('tempAndHumid') : hasTemp ? t('tempOnly') : t('humidOnly');

  const cycleLabels = {day:t('day'), year:t('year'), mjo:'MJO', iod:'IOD', enso:'ENSO'};
  const rangeFullLabels = {day:t('day'), year:t('year'), mjo:'Madden-Julian Oscillation (MJO)', iod:'Indian Ocean Dipole (IOD)', enso:'El Ni\u00f1o-Southern Oscillation (ENSO)'};
  const groupByLabels = {hour:t('hour'), synoptic:'Synoptic', month:t('month'), week:t('week'), day:t('day'), season:t('season'), phase:t('phase')};
  const isOsc = pr === 'mjo' || pr === 'iod' || pr === 'enso';
  const periodLabel = isOsc ? (cycleLabels[pr] || pr) + ' ' + t('phase') : (cycleLabels[pr] || pr) + ' / ' + (groupByLabels[pg] || pg);
  const periodFullLabel = isOsc ? (rangeFullLabels[pr] || pr) : periodLabel;
  const dsl = dsLabel();
  const sm = window.innerWidth < 680;
  let xTitle;
  if (pr === 'day' && pg === 'hour') xTitle = t('hourOfDay') + ' <i><span style="color:#aaa">(' + dsTzLabel() + ')</span></i>';
  else if (pr === 'day' && pg === 'synoptic') xTitle = t('timeOfDay') + ' <i><span style="color:#aaa">(' + dsTzLabel() + ')</span></i>';
  else if (pr === 'year' && pg === 'month') xTitle = t('monthOfYear');
  else if (pr === 'year' && pg === 'week') xTitle = t('weekOfYear');
  else if (pr === 'year' && pg === 'day') xTitle = t('dayOfYear');
  else if (pr === 'year' && pg === 'season') xTitle = t(dataset().meta.seasonScheme === 'tz' ? 'tanzanianSeason' : 'seasonGeneric');
  else if (pr === 'mjo') xTitle = 'Madden-Julian Oscillation (MJO) Phase';
  else if (pr === 'iod') xTitle = 'Indian Ocean Dipole (IOD) Phase';
  else if (pr === 'enso') xTitle = 'El Ni\u00f1o-Southern Oscillation (ENSO) Phase';
  else xTitle = periodLabel;

  // Build x-axis config
  let xaxisCfg;
  if (xPositions) {
    // Linear axis with month ticks (for season view)
    xaxisCfg = {title: xTitle, type: 'linear', showgrid: true, gridcolor: '#eee',
      range: [-0.5, 11.5], zeroline: false,
      tickvals: [0,1,2,3,4,5,6,7,8,9,10,11], ticktext: MN,
      automargin: true};
  } else {
    const longLabels = isOsc || nCats > 15;
    xaxisCfg = {title: xTitle, type: 'category', showgrid: true, gridcolor: '#eee',
      tickangle: longLabels ? -30 : 0, automargin: true};
  }

  return {
    traces,
    layout: {
      autosize: true, font: {family: 'Ubuntu, sans-serif'},
      margin: {l: sm ? 45 : 65, r: sm ? 8 : 20, t: sm ? 20 : 36, b: sm ? 60 : 80},
      xaxis: xaxisCfg,
      yaxis: (() => {
        const cfg = {title: yTitle, ticksuffix: ySuffix, showgrid: true, gridcolor: '#eee'};
        // Prevent threshold shape from inflating y-axis when data is well below 32°C
        if (showThresholdBand && traces.length) {
          let dMax = -Infinity;
          let dMin = Infinity;
          traces.forEach(tr => { if (tr.y) tr.y.forEach(v => { if (v != null && isFinite(v)) { if (v > dMax) dMax = v; if (v < dMin) dMin = v; }});});
          if (isFinite(dMax) && dMax < perThr.low - 2) {
            // Data well below threshold - set range from data only with 5% padding
            const pad = (dMax - dMin) * 0.05 || 1;
            cfg.range = [dMin - pad, dMax + pad];
          }
        }
        return cfg;
      })(),
      legend: {orientation: 'v', x: 1.01, y: 1, xanchor: 'left', ...legendStyle(state.selectedLoggers.size), itemclick: false, itemdoubleclick: false},
      plot_bgcolor: 'white', paper_bgcolor: 'white',
      hovermode: 'closest', hoverlabel: {font: {family: 'Ubuntu, sans-serif'}},
      shapes, annotations: [...annotations, ...(isFinite(actualStartMs) ? [dateRangeAnnotation(actualStartMs, actualEndMs, true)] : [])],
    },
    title: (dsl + ' - ' + chartTitle + ': ' + periodFullLabel + ' Averages').replace(/&amp;/g, '&'),
  };
}

// ── Main update ───────────────────────────────────────────────────────────────
const PLOTLY_CONFIG = {
  displayModeBar:true,
  displaylogo:false,
  modeBarButtonsToRemove:['zoom2d','pan2d','select2d','lasso2d','zoomIn2d','zoomOut2d',
    'resetScale2d','sendDataToCloud','hoverClosestCartesian','hoverCompareCartesian','toggleSpikelines','toImage'],
  responsive:true,
};
let _loadingTimer = null;
function showLoadingBar(durationMs) {
  const overlay = document.getElementById('chart-loading');
  const bar = document.getElementById('chart-loading-bar');
  if (_loadingTimer) clearTimeout(_loadingTimer);
  bar.style.transition = 'none';
  bar.style.width = '0%';
  overlay.style.display = 'flex';
  // Kick off the fill animation on next frame
  requestAnimationFrame(() => {
    bar.style.transition = `width ${durationMs}ms linear`;
    bar.style.width = '85%';
  });
}
function hideLoadingBar() {
  const overlay = document.getElementById('chart-loading');
  const bar = document.getElementById('chart-loading-bar');
  bar.style.transition = 'width 120ms ease-out';
  bar.style.width = '100%';
  _loadingTimer = setTimeout(() => { overlay.style.display = 'none'; }, 150);
}

function _doRender() {
  let result = state.chartType === 'line' ? renderLineGraph()
    : state.chartType === 'histogram' ? renderHistogram()
    : state.chartType === 'periodic' ? renderPeriodicAverages()
    : state.chartType === 'beta-diff' ? renderBetaDifferential()
    : state.chartType === 'beta-decrement' ? renderBetaDecrement()
    : state.chartType === 'beta-lag' ? renderBetaLag()
    : state.chartType === 'beta-quality' ? renderBetaQuality()
    : state.chartType === 'beta-stats' ? renderSummaryStats()
    : renderAdaptiveComfort();
  // Summary Statistics renders HTML into its own container rather than going
  // through Plotly, so it short-circuits the whole trace/layout path below.
  if (result._html != null) {
    _currentTitle = result.title || '';
    _currentLayout = null;
    _statsTables = result._tables || [];
    document.getElementById('bar-title').textContent = _currentTitle;
    document.getElementById('substrat-no-data').style.display = 'none';
    document.getElementById('stats-table-container').innerHTML = result._html;
    hideLoadingBar();   // the Plotly path below would normally do this
    return;
  }
  _statsTables = [];
  // Replace with empty message if no actual data
  if (result._noData) {
    _zoomReset = true; // prevent stale axis range from persisting into next render with data
    const sm = window.innerWidth < 680;
    result = {
      traces: [],
      layout: {
        autosize: true, font: {family: 'Ubuntu, sans-serif'},
        margin: {l: sm ? 45 : 65, r: sm ? 8 : 20, t: sm ? 20 : 36, b: sm ? 60 : 80},
        xaxis: {showgrid: false, zeroline: false, showticklabels: false},
        yaxis: {showgrid: false, zeroline: false, showticklabels: false},
        annotations: [{text: t('noDataRange'), xref: 'paper', yref: 'paper', x: 0.5, y: 0.5, showarrow: false, font: {size: 16, color: '#999'}}],
        plot_bgcolor: 'white', paper_bgcolor: 'white',
      },
      title: result.title,
    };
  }
  const {traces, layout, title} = result;
  _currentTitle = title || '';
  _currentLayout = layout;
  document.getElementById('bar-title').textContent = _currentTitle;
  // Show "no data" overlay when substrat filters produce empty results
  const noDataEl = document.getElementById('substrat-no-data');
  const hasActiveFilters = getActiveSubstratFilters().length > 0;
  noDataEl.style.display = (hasActiveFilters && result._noData) ? 'block' : 'none';
  // Preserve user zoom: read current axis state before re-rendering
  const chartEl_ = document.getElementById('chart');
  if (!_zoomReset && chartEl_._fullLayout && traces.length > 0) {
    const fl = chartEl_._fullLayout;
    // autorange===false means the user (or we) set an explicit range via drag-zoom
    // Skip preserving zoom if the current range looks like a garbage default (e.g. 1970 epoch)
    const xRangeValid = fl.xaxis && fl.xaxis.range && !(typeof fl.xaxis.range[0] === 'string' && fl.xaxis.range[0].startsWith('1970'));
    if (fl.xaxis && fl.xaxis.autorange === false && fl.xaxis.range && xRangeValid) {
      layout.xaxis = Object.assign(layout.xaxis || {}, {range: fl.xaxis.range.slice(), autorange: false});
    }
    if (fl.yaxis && fl.yaxis.autorange === false && fl.yaxis.range) {
      layout.yaxis = Object.assign(layout.yaxis || {}, {range: fl.yaxis.range.slice(), autorange: false});
    }
  }
  _zoomReset = false;
  chartEl_.classList.toggle('comfort-mode', state.chartType === 'comfort');
  Plotly.react('chart', traces, layout, PLOTLY_CONFIG);
  chartEl_.once('plotly_afterplot', () => setTimeout(positionComfortOverlays, 100));
  chartEl_.on('plotly_doubleclick', () => { _zoomReset = true; setTimeout(updatePlot, 0); });
  const histTip = document.getElementById('hist-hover-tip');
  histTip.style.display = 'none';

  // In overlay mode, show series count only when cursor is over multiple overlapping bars
  if (state.chartType === 'histogram' && state.histogramBarmode === 'overlay') {
    // Pre-compute per-trace bin probabilities: binProbs[traceIdx][bin] = probability
    const binProbs = [];
    for (const tr of traces) {
      const probs = {};
      if (tr.type === 'histogram' && tr.x) {
        const total = tr.x.length;
        const counts = {};
        for (const v of tr.x) { const b = Math.floor(v); counts[b] = (counts[b] || 0) + 1; }
        for (const b in counts) probs[b] = counts[b] / total;
      }
      binProbs.push(probs);
    }
    chartEl_.on('plotly_hover', function(evData) {
      if (!evData.points || !evData.points.length) return;
      const pt = evData.points[0];
      const bin = Math.floor(pt.x);
      // Get cursor y in data coordinates from plot layout
      const fl = chartEl_._fullLayout;
      const yax = fl.yaxis;
      const bbox = chartEl_.getBoundingClientRect();
      const mouseY = evData.event.clientY - bbox.top;
      const plotTop = fl.margin.t;
      const plotH = fl.height - fl.margin.t - fl.margin.b;
      const yFrac = 1 - (mouseY - plotTop) / plotH;
      const cursorY = yax.range[0] + yFrac * (yax.range[1] - yax.range[0]);
      // Count traces whose bar at this bin reaches the cursor height
      let count = 0;
      for (const probs of binProbs) {
        if ((probs[bin] || 0) >= cursorY) count++;
      }
      if (count > 1) {
        histTip.textContent = count + ' series at this point';
        histTip.style.left = (evData.event.clientX - bbox.left + 12) + 'px';
        histTip.style.top = (evData.event.clientY - bbox.top + 18) + 'px';
        histTip.style.display = 'block';
        chartEl_.querySelectorAll('.hoverlayer .hovertext').forEach(el => el.style.display = 'none');
      } else {
        histTip.style.display = 'none';
      }
    });
    chartEl_.on('plotly_unhover', function() { histTip.style.display = 'none'; });
  }

  requestAnimationFrame(setupLegendTooltips);
  requestAnimationFrame(() => {
    const chartEl = document.getElementById('chart');
    unlockLegendScroll(chartEl);
    applyLegendStyleFromDOM(chartEl);
  });
  hideLoadingBar();

  const warn = document.getElementById('ext-data-warning');
  const ext = dataset().meta.extDateRange;
  if (state.chartType === 'comfort' && ext && ext.max < dataset().meta.dateRange.max && isOpenMeteo(dataset().meta.externalLogger)) {
    document.getElementById('ext-data-end').textContent = new Date(ext.max).toLocaleDateString('en-GB', {day:'numeric',month:'short',year:'numeric'});
    warn.classList.remove('hidden');
  } else {
    warn.classList.add('hidden');
  }
}

// Tracks last rendered chart type + dataset to detect slow transitions
let _lastRenderKey = null;
let _zoomReset = false; // set true by double-click or chart switch to allow autorange
let _currentTitle = '';
let _currentLayout = {};
// Set only while a PNG capture has temporarily widened the top margin, so the
// injected title is centred in the margin actually used for the capture rather
// than the one the live chart is showing.
let _titleMarginOverride = 0;
// Table data from the most recent Summary Statistics render, kept for CSV export.
let _statsTables = [];

// ── Period dropdown sync ───────────────────────────────────────────────────────
// Rebuilds the year/season/month/week/day dropdowns to only show periods that
// have actual data for the currently selected loggers, across all chart types.
let _lastDropdownKey = '';
function syncPeriodDropdowns() {
  const isComfort = state.chartType === 'comfort';
  const activeSet = isComfort ? state.selectedRoomLoggers : state.selectedLoggers;
  const key = [...activeSet].sort().join(',') + '|' + state.datasetKey;
  if (key === _lastDropdownKey) return;
  _lastDropdownKey = key;

  const SCHEME = seasonScheme();
  const SI = SCHEME.monthIdx;
  const SN = seasonLabels();
  const MN_LONG = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  const MN_SHORT = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

  const data = dataset();
  const yearsSet = new Set();
  const seasonsMap = new Map();
  const monthsMap = new Map();
  const weeksMap = new Map();
  const daysSet = new Set();

  for (const id of activeSet) {
    const s = data.series[id];
    if (!s || !s.timestamps) continue;
    for (const ts of s.timestamps) {
      const off = tzOffsetMs(dsTimezone(), ts);
      const d = new Date(ts + off);
      const y = d.getUTCFullYear(), mo = d.getUTCMonth();
      const wkStr = getISOWeekStr(ts);
      const dashIdx = wkStr.indexOf('-W');
      const wy = parseInt(wkStr.slice(0, dashIdx)), wk = parseInt(wkStr.slice(dashIdx + 2));
      const dayMs = Math.floor((ts + off) / 86400000) * 86400000 - off;
      yearsSet.add(y);
      seasonsMap.set(`${y}-${SI[mo]}`, {y, season: SI[mo]});
      monthsMap.set(`${y}-${mo+1}`, {y, month: mo+1});
      weeksMap.set(`${wy}-${wk}`, {wy, wk});
      daysSet.add(dayMs);
    }
  }

  if (yearsSet.size === 0) return;

  const years = [...yearsSet].sort((a,b) => a-b);
  const seasons = [...seasonsMap.values()].sort((a,b) => a.y !== b.y ? a.y-b.y : a.season-b.season);
  const months = [...monthsMap.values()].sort((a,b) => a.y !== b.y ? a.y-b.y : a.month-b.month);
  const weeks = [...weeksMap.values()].sort((a,b) => a.wy !== b.wy ? a.wy-b.wy : a.wk-b.wk).map(({wy, wk}) => {
    const jan4 = new Date(Date.UTC(wy, 0, 4));
    const dow = jan4.getUTCDay() || 7;
    const ws = new Date(jan4.getTime() - (dow-1)*86400000 + (wk-1)*7*86400000);
    const dd = String(ws.getUTCDate()).padStart(2,'0');
    const mm = String(ws.getUTCMonth()+1).padStart(2,'0');
    const yy = String(ws.getUTCFullYear()).slice(-2);
    return {label: `W/s ${dd}/${mm}/${yy}`, year: wy, week: wk};
  });
  const days = [...daysSet].sort((a,b) => a-b).map(ts => {
    const d = localDate(ts);
    return {label: `${String(d.getUTCDate()).padStart(2,'0')} ${MN_SHORT[d.getUTCMonth()]} ${d.getUTCFullYear()}`, ts};
  });

  const ysel = document.getElementById('year-select');
  const ssel = document.getElementById('season-select');
  const mosel = document.getElementById('month-select');
  const wsel = document.getElementById('week-select');
  const dsel = document.getElementById('day-select');

  ysel.innerHTML = '';
  years.forEach(y => ysel.add(new Option(y, y)));
  if (state.selectedYear !== null && years.includes(state.selectedYear)) {
    ysel.value = state.selectedYear;
  } else if (years.length) {
    state.selectedYear = years[years.length-1];
    ysel.value = state.selectedYear;
  }

  ssel.innerHTML = '';
  seasons.forEach(({y, season}) => ssel.add(new Option(`${SN[season]} ${y}`, `${y}-${season}`)));
  const curSK = state.selectedSeason ? `${state.selectedSeason.year}-${state.selectedSeason.season}` : '';
  if (state.selectedSeason && seasons.some(s => `${s.y}-${s.season}` === curSK)) {
    ssel.value = curSK;
  } else if (seasons.length) {
    const last = seasons[seasons.length-1];
    state.selectedSeason = {year: last.y, season: last.season};
    ssel.value = `${last.y}-${last.season}`;
  }

  mosel.innerHTML = '';
  months.forEach(({y, month}) => mosel.add(new Option(`${MN_LONG[month-1]} ${y}`, `${y}-${month}`)));
  const curMK = state.selectedMonth ? `${state.selectedMonth.year}-${state.selectedMonth.month}` : '';
  if (state.selectedMonth && months.some(m => `${m.y}-${m.month}` === curMK)) {
    mosel.value = curMK;
  } else if (months.length) {
    const last = months[months.length-1];
    state.selectedMonth = {year: last.y, month: last.month};
    mosel.value = `${last.y}-${last.month}`;
  }

  wsel.innerHTML = '';
  weeks.forEach(({label, year, week}) => wsel.add(new Option(label, `${year}-${week}`)));
  const curWK = state.selectedWeek ? `${state.selectedWeek.year}-${state.selectedWeek.week}` : '';
  if (state.selectedWeek && weeks.some(w => `${w.year}-${w.week}` === curWK)) {
    wsel.value = curWK;
  } else if (weeks.length) {
    const last = weeks[weeks.length-1];
    state.selectedWeek = {year: last.year, week: last.week};
    wsel.value = `${last.year}-${last.week}`;
  }

  dsel.innerHTML = '';
  days.forEach(({label, ts}) => dsel.add(new Option(label, ts)));
  if (state.selectedDay !== null && days.some(d => d.ts === state.selectedDay)) {
    dsel.value = state.selectedDay;
  } else if (days.length) {
    state.selectedDay = days[days.length-1].ts;
    dsel.value = state.selectedDay;
  }
}

function updatePlot(forceLoader) {
  syncPeriodDropdowns();
  const renderKey = state.chartType + '|' + state.datasetKey;
  const isSlowOp = forceLoader || renderKey !== _lastRenderKey;
  if (renderKey !== _lastRenderKey) _zoomReset = true; // reset zoom on chart/dataset switch
  _lastRenderKey = renderKey;
  // Always show loading bar - slower estimate for chart/dataset switches, short for other updates
  const ms = isSlowOp ? (state.chartType === 'comfort' ? 1500 : state.chartType.startsWith('beta-') ? 1000 : 800) : 350;
  showLoadingBar(ms);
  setTimeout(_doRender, 30);
}

init();
// Re-render after layout settles to fix annotation positions on first load
requestAnimationFrame(() => requestAnimationFrame(() => Plotly.relayout('chart', {autosize: true})));

// Density heatmap info icon - fixed-position tooltip to escape overflow:hidden on #main
(function() {
  const icon = document.getElementById('density-info-icon');
  const tip  = document.getElementById('info-fixed-tip');
  icon.addEventListener('mouseenter', () => {
    tip.textContent = t('infoDensity');
    const r = icon.getBoundingClientRect();
    tip.style.display = 'block';
    let left = r.right + 8;
    if (left + 228 > window.innerWidth - 8) left = window.innerWidth - 236;
    tip.style.left = left + 'px';
    tip.style.top  = r.top + 'px';
  });
  icon.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
})();

// Chart type info icon - context-aware tooltip
(function() {
  const icon = document.getElementById('chart-info-icon');
  const tip  = document.getElementById('chart-info-tip');
  const textKeys = {
    line: () => t('infoLine'),
    histogram: () => state.histogramBarmode === 'stack' ? t('infoHistogramStack') : t('infoHistogramOverlay'),
    comfort: () => t('infoComfort') + applicabilityNoteHtml(),
    periodic: () => t('infoPeriodic'),
    'beta-diff': () => t('infoBetaDiff'),
    'beta-decrement': () => t('infoBetaDecrement'),
    'beta-lag': () => t('infoBetaLag'),
    'beta-quality': () => t('infoBetaQuality'),
    'beta-stats': () => t('infoBetaStats'),
  };
  icon.addEventListener('mouseenter', () => {
    const fn = textKeys[state.chartType];
    // innerHTML, not textContent: the comfort entry appends the formatted
    // applicability note. None of these strings contain stray angle brackets.
    tip.innerHTML = fn ? fn() : '';
    const r = icon.getBoundingClientRect();
    tip.style.display = 'block';
    let left = r.left;
    const tipW = 328;
    if (left + tipW > window.innerWidth - 8) left = window.innerWidth - tipW - 8;
    tip.style.left = Math.max(4, left) + 'px';
    tip.style.top  = (r.bottom + 6) + 'px';
  });
  icon.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
})();

// The adaptive comfort method's applicability limits, formatted for the dark
// tooltip boxes. Appended to every explanation of the method so the conditions
// travel with it rather than living in one place a reader may not visit.
function applicabilityNoteHtml() {
  const d = (typeof ALL_DATA !== 'undefined' && typeof dataset === 'function') ? dataset() : null;
  const heating = (d && d.meta && d.meta.heatingUnverified)
    ? '<span style="display:block;margin-top:5px;font-weight:600">' + t('comfortHeatingNote') + '</span>'
    : '';
  return '<span style="display:block;margin-top:7px;padding-top:6px;border-top:1px solid #555;color:#f0c674">'
       + t('comfortApplicability') + heating + '</span>';
}

// Sidebar info tooltips - Compare Mode, Long-Term Mode, comfort band, running mean
(function() {
  const items = [
    { iconId: 'compare-info-icon', tipId: 'compare-info-tip', key: 'infoCompare' },
    { iconId: 'longterm-info-icon', tipId: 'longterm-info-tip', key: 'infoLongTerm' },
    { iconId: 'wetbulb-info-icon', tipId: 'wetbulb-info-tip', key: 'infoWetBulb' },
    // The comfort band and running mean both describe the adaptive comfort
    // method, so both carry its applicability limits.
    { iconId: 'en16798-info-icon', tipId: 'en16798-info-tip', key: 'infoComfortBand', hasLink: true, applicability: true },
    { iconId: 'airspeed-info-icon', tipId: 'airspeed-info-tip', key: 'infoAirSpeed', hasLink: true },
    { iconId: 'rm-xaxis-info-icon', tipId: 'rm-xaxis-info-tip', key: 'infoRunningMean', hasLink: true, applicability: true },
  ];
  items.forEach(({iconId, tipId, key, hasLink, applicability}) => {
    const icon = document.getElementById(iconId);
    const tip  = document.getElementById(tipId);
    if (!icon || !tip) return;
    if (hasLink) tip.style.pointerEvents = 'auto';
    function showTip() {
      let txt = t(key);
      if (applicability) txt += applicabilityNoteHtml();
      if (hasLink) tip.innerHTML = txt; else tip.textContent = txt;
      const r = icon.getBoundingClientRect();
      tip.style.display = 'block';
      let left = r.right + 8;
      if (left + 328 > window.innerWidth - 8) left = window.innerWidth - 336;
      tip.style.left = Math.max(4, left) + 'px';
      tip.style.top  = r.top + 'px';
    }
    icon.addEventListener('mouseenter', showTip);
    if (hasLink) {
      let hideTimer;
      const hide = () => { hideTimer = setTimeout(() => { tip.style.display = 'none'; }, 200); };
      const cancelHide = () => clearTimeout(hideTimer);
      icon.addEventListener('mouseleave', hide);
      tip.addEventListener('mouseenter', cancelHide);
      tip.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
    } else {
      icon.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
    }
  });
})();

// Legend hover tooltip - attach to SVG legend elements after each render
const legendTip = document.getElementById('legend-tooltip');
document.addEventListener('mousemove', e => {
  if (legendTip.style.display === 'block') {
    legendTip.style.left = (e.clientX + 12) + 'px';
    legendTip.style.top = (e.clientY - 8) + 'px';
  }
});
function setupLegendTooltips() {
  const m = dataset().meta;
  const chartEl = document.getElementById('chart');
  const plotData = (chartEl && chartEl.data) ? chartEl.data : [];
  // Match by index: nth legend entry corresponds to nth trace where showlegend !== false
  const legendTraces = plotData.filter(t => t.showlegend !== false);
  document.querySelectorAll('#chart .legendtext').forEach((el, idx) => {
    const trace = legendTraces[idx];
    if (!trace || !trace.meta || !trace.meta.loggerId) return;
    const tip = loggerTooltip(trace.meta.loggerId, m);
    if (!tip) return;
    const group = el.closest('.traces');
    if (!group) return;
    group.addEventListener('mouseenter', () => {
      legendTip.textContent = tip;
      legendTip.style.display = 'block';
    });
    group.addEventListener('mouseleave', () => {
      legendTip.style.display = 'none';
    });
  });
}
</script>
</body>
</html>"""


# ── Sensor snapshot ─────────────────────────────────────────────────────────────
OPENMETEO_IDS = {OPENMETEO_LEGACY_ID} | {
    f[k] for f in OPENMETEO_FEEDS.values() for k in ("historical", "forecast")
}


def save_sensor_snapshot(datasets_dfs):
    """Save non-Open-Meteo data from all datasets to sensor_snapshot.json.
    datasets_dfs: dict of {key: DataFrame} after timezone localisation.
    Excludes Open-Meteo data (fetched automatically). Omnisense data IS included
    in the snapshot as a fallback for when the automated Omnisense fetch fails."""
    snapshot = {}
    for key, df in datasets_dfs.items():
        # Regions are rebuilt from their members, so storing them would just
        # duplicate every reading.
        if DATASETS[key].get("combine") or df.empty:
            continue
        # Exclude Open-Meteo loggers (always fetched fresh). Keep Omnisense as fallback.
        sensor_df = df[~df["logger_id"].isin(OPENMETEO_IDS)]
        loggers = {}
        for logger_id, ldf in sensor_df.groupby("logger_id"):
            loggers[logger_id] = {
                "timestamps": [t.isoformat() for t in ldf.index],
                "temperature": json_values(ldf["temperature"]),
                "humidity": json_values(ldf["humidity"]),
            }
        snapshot[key] = {"loggers": loggers}
    SNAPSHOT_PATH.write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")
    size_mb = SNAPSHOT_PATH.stat().st_size / (1024 * 1024)
    print(f"  Saved sensor snapshot → {SNAPSHOT_PATH} ({size_mb:.1f} MB)")


def update_snapshot_omnisense(key, omnisense_df):
    """Merge fresh Omnisense data for one dataset into sensor_snapshot.json.
    Existing snapshot entries for each logger are preserved; fresh data is
    merged in and duplicate timestamps deduplicated, so historical data older
    than the 90-day CSV window is never discarded."""
    if not SNAPSHOT_PATH.exists():
        return
    try:
        snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return
    if key not in snapshot:
        return
    tz = dataset_tz(key)
    loggers = snapshot[key].setdefault("loggers", {})
    for logger_id, fresh_ldf in omnisense_df.groupby("logger_id"):
        existing = loggers.get(logger_id, {})
        if existing.get("timestamps"):
            existing_idx = pd.DatetimeIndex(pd.to_datetime(existing["timestamps"], utc=True, format="ISO8601"), name="datetime")
            existing_idx = existing_idx.tz_convert(tz)
            existing_ldf = pd.DataFrame({
                "temperature": existing["temperature"],
                "humidity": existing["humidity"],
            }, index=existing_idx)
            merged = pd.concat([existing_ldf, fresh_ldf[["temperature", "humidity"]]])
            merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        else:
            merged = fresh_ldf[["temperature", "humidity"]].sort_index()
        loggers[logger_id] = {
            "timestamps": [t.isoformat() for t in merged.index],
            "temperature": json_values(merged["temperature"]),
            "humidity": json_values(merged["humidity"]),
        }
    SNAPSHOT_PATH.write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")
    size_mb = SNAPSHOT_PATH.stat().st_size / (1024 * 1024)
    print(f"  Updated snapshot Omnisense entries → {SNAPSHOT_PATH} ({size_mb:.1f} MB)")


def load_sensor_snapshot():
    """Load sensor snapshot and reconstruct DataFrames (without Open-Meteo data)."""
    print(f"Loading sensor snapshot from {SNAPSHOT_PATH}...")
    raw = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    datasets_dfs = {}
    for key, ds_data in raw.items():
        if key not in DATASETS:
            print(f"  Skipping unknown dataset '{key}' in snapshot")
            continue
        tz = dataset_tz(key)
        dfs = []
        for logger_id, ldata in ds_data["loggers"].items():
            idx = pd.DatetimeIndex(pd.to_datetime(ldata["timestamps"], utc=True, format="ISO8601"), name="datetime")
            idx = idx.tz_convert(tz)
            ldf = pd.DataFrame({
                "temperature": ldata["temperature"],
                "humidity": ldata["humidity"],
                "logger_id": logger_id,
            }, index=idx)
            dfs.append(ldf)
        if dfs:
            df = pd.concat(dfs).sort_index()
            df["iso_year"] = df.index.isocalendar().year.astype(int)
            df["iso_week"] = df.index.isocalendar().week.astype(int)
            datasets_dfs[key] = df
            print(f"  {DATASETS[key]['label']}: {len(df):,} sensor records · {df['logger_id'].nunique()} loggers")
        else:
            datasets_dfs[key] = pd.DataFrame()

    # Import loggers across datasets (e.g. 861011 from house5 into schoolteacher)
    for key, cfg in DATASETS.items():
        for logger_id, source_key in cfg.get("import_loggers", {}).items():
            if source_key not in raw or logger_id not in raw[source_key].get("loggers", {}):
                continue
            df = datasets_dfs.get(key, pd.DataFrame())
            # Skip if already present
            if not df.empty and logger_id in df["logger_id"].values:
                continue
            ldata = raw[source_key]["loggers"][logger_id]
            idx = pd.DatetimeIndex(pd.to_datetime(ldata["timestamps"], utc=True, format="ISO8601"), name="datetime")
            idx = idx.tz_convert(dataset_tz(key))
            imported = pd.DataFrame({
                "temperature": ldata["temperature"],
                "humidity": ldata["humidity"],
                "logger_id": logger_id,
            }, index=idx)
            imported["iso_year"] = imported.index.isocalendar().year.astype(int)
            imported["iso_week"] = imported.index.isocalendar().week.astype(int)
            datasets_dfs[key] = pd.concat([df, imported]).sort_index() if not df.empty else imported
            print(f"  Imported logger {logger_id} from {source_key} into {cfg['label']}")

    return datasets_dfs


# ── Loggers manifest ───────────────────────────────────────────────────────────
def generate_loggers_manifest(all_data):
    """Generate data/loggers.json: default logger names/sections/visibility for config.html."""
    manifest = {}
    for key, ds in all_data.items():
        # config.html edits buildings only; a region inherits its members' edits
        if DATASETS[key].get("combine"):
            continue
        meta = ds["meta"]
        series = ds["series"]
        ext_set     = set(meta.get("externalLoggers", []))
        room_set    = set(meta.get("roomLoggers", []))
        comfort_set = set(meta.get("comfortLoggers", []))
        has_categories = bool(room_set or meta.get("structuralLoggers"))
        
        # Valid candidates: any external logger EXCEPT forecast
        candidates = []
        for lid in meta.get("externalLoggers", []):
            if lid == OPENMETEO_FORECAST_ID:
                continue
            lname = meta["loggerNames"].get(lid, lid)
            lsrc = meta["loggerSources"].get(lid, "Unknown")
            candidates.append({
                "id": lid,
                "label": f"{lname} ({lsrc})"
            })
        
        loggers = []
        for lid in meta["loggers"]:
            if lid in ext_set:
                section = "external"
            elif lid in room_set:
                section = "room"
            else:
                section = "structural"  # above-ceiling AND below-roof both land here
            
            logger_entry = {
                "id":             lid,
                "name":           meta["loggerNames"].get(lid, lid),
                "source":         meta["loggerSources"].get(lid, "Unknown"),
                "section":        section,
                "showInLine":     True,
                "showInHistogram": True,
                "showInPeriodic": True,
                "showInComfort":  lid in comfort_set,
            }
            
            # Add currently selected external source for this logger (if applicable)
            if lid in series and "extSource" in series[lid]:
                logger_entry["external_source"] = series[lid]["extSource"]
            elif lid in comfort_set:
                logger_entry["external_source"] = meta.get("externalLogger")

            loggers.append(logger_entry)

        manifest[key] = {
            "label":           DATASETS[key]["label"],
            "hasCategories":   has_categories,
            "externalLoggers": candidates,
            "loggers":         loggers,
        }
    return manifest


def region_overrides(key, user_config):
    """Logger overrides for a region: its members' config.json entries, with any
    entry set on the region itself taking precedence. config.html only ever
    writes building entries, so without this a logger renamed on House 5 would
    keep its default name under ARC Tanzania."""
    merged = {}
    for m in DATASETS[key].get("combine", []):
        merged.update(user_config.get(m, {}).get("loggers", {}))
    merged.update(user_config.get(key, {}).get("loggers", {}))
    return merged


# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Build ARC temperature & humidity dashboard")
    parser.add_argument("--auto", "--openmeteo-only", action="store_true",
                        dest="auto",
                        help="Rebuild using sensor snapshot + fresh Open-Meteo/Omnisense data (no .xlsx sensor files needed)")
    args = parser.parse_args()

    # Load runtime user overrides from config.json (if it exists)
    user_config = {}
    config_path = DATA_FOLDER / "config.json"
    if config_path.exists():
        try:
            user_config = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  Warning: could not load config.json: {e}")

    all_data = {}

    if args.auto:
        # Load pre-processed sensor data from snapshot
        if not SNAPSHOT_PATH.exists():
            print(f"ERROR: {SNAPSHOT_PATH} not found. Run a full build first.", file=sys.stderr)
            raise SystemExit(1)
        datasets_dfs = load_sensor_snapshot()

        # Load fresh Open-Meteo data, one frame per feed, and merge into each
        # dataset's DataFrame according to the feeds that dataset draws on.
        print("Loading fresh Open-Meteo data...")
        ext_by_feed = {}
        for feed in OPENMETEO_FEEDS:
            raw = load_external_temperature(feed)
            if raw.empty:
                continue
            raw["datetime"] = localize(
                pd.to_datetime(raw["datetime"], errors="coerce"),
                pytz.timezone(OPENMETEO_FEED_TZ.get(feed, "Africa/Dar_es_Salaam")))
            raw = raw.dropna(subset=["datetime"]).set_index("datetime").sort_index()
            ext_by_feed[feed] = add_iso_week(raw)
            print(f"  Open-Meteo [{feed}]: {len(raw):,} records")

        # Load fresh Omnisense data per dataset (replaces snapshot Omnisense
        # where available). Each Omnisense source is read once and shared by the
        # datasets that draw from it.
        print("Loading fresh Omnisense data...")
        omnisense_dfs = {}
        for key in BUILDING_KEYS:
            if not DATASETS[key].get("omnisense"):
                continue
            os_df = load_dataset_omnisense(key)
            if os_df.empty:
                print(f"  {DATASETS[key]['label']}: no fresh CSV, using snapshot Omnisense as fallback.")
                continue
            os_df["datetime"] = localize(
                pd.to_datetime(os_df["datetime"], errors="coerce"), dataset_tz(key))
            os_df = os_df.dropna(subset=["datetime"]).set_index("datetime").sort_index()
            omnisense_dfs[key] = add_iso_week(os_df)
            print(f"  {DATASETS[key]['label']}: {len(os_df):,} fresh records (replacing snapshot Omnisense)")
            update_snapshot_omnisense(key, omnisense_dfs[key])

        # Buildings first - a region is the union of its members' final data.
        for key in BUILDING_KEYS:
            cfg = DATASETS[key]
            df = datasets_dfs.get(key, pd.DataFrame())
            # Merge in whichever Open-Meteo feeds this dataset draws on
            ext_sensors = set(cfg.get("external_sensors", []))
            if ext_sensors & OPENMETEO_IDS:
                for feed in dataset_feeds(key):
                    feed_df = ext_by_feed.get(feed)
                    if feed_df is None or feed_df.empty:
                        continue
                    df = pd.concat([df, feed_df[feed_df["logger_id"].isin(ext_sensors)]]).sort_index()
            # If fresh Omnisense is available, merge it over the snapshot copy.
            # Snapshot data older than the fresh CSV's window is preserved, so
            # history beyond the 90-day lookback is never discarded.
            fresh = omnisense_dfs.get(key)
            if fresh is not None and not fresh.empty:
                sensors = omnisense_series_ids(cfg["omnisense"]["sensors"])
                fresh_start = fresh.index.min()
                pre_window = df[df["logger_id"].isin(sensors) & (df.index < fresh_start)]
                df = df[~df["logger_id"].isin(sensors)]
                df = pd.concat([df, pre_window, fresh]).sort_index()
            # Exclude loggers not belonging to this dataset
            exclude = cfg.get("exclude_loggers", set())
            if exclude:
                df = df[~df["logger_id"].isin(exclude)]
            df = apply_date_filters(key, df)
            datasets_dfs[key] = df
            print(f"Processing {cfg['label']}...")
            print(f"  {len(df):,} records · {df['logger_id'].nunique()} loggers")
            logger_overrides = user_config.get(key, {}).get("loggers", {})
            all_data[key] = build_dataset_json(key, df, logger_overrides=logger_overrides)

        for key in COMBINED_KEYS:
            cfg = DATASETS[key]
            df = combine_datasets(key, [datasets_dfs.get(m, pd.DataFrame()) for m in cfg["combine"]])
            datasets_dfs[key] = df
            print(f"Processing {cfg['label']} (combined)...")
            print(f"  {len(df):,} records · {df['logger_id'].nunique()} loggers")
            logger_overrides = region_overrides(key, user_config)
            members = {m: all_data[m] for m in cfg["combine"] if m in all_data}
            all_data[key] = build_dataset_json(key, df, logger_overrides=logger_overrides,
                                               member_data=members)
    else:
        # Full build: load everything from source files. Buildings first, then
        # the regions that are unions of them.
        datasets_dfs = {}
        for key in BUILDING_KEYS + COMBINED_KEYS:
            cfg = DATASETS[key]
            print(f"Loading {cfg['label']}...")
            if cfg.get("combine"):
                df = combine_datasets(key, [datasets_dfs[m] for m in cfg["combine"]])
            else:
                df = load_dataset(key)
            datasets_dfs[key] = df
            print(f"  {len(df):,} records · {df['logger_id'].nunique()} loggers")
            print(f"  {df.index.min().date()} → {df.index.max().date()}")
            print("  Processing...")
            logger_overrides = (region_overrides(key, user_config) if cfg.get("combine")
                                else user_config.get(key, {}).get("loggers", {}))
            members = {m: all_data[m] for m in cfg.get("combine", []) if m in all_data}
            all_data[key] = build_dataset_json(key, df, logger_overrides=logger_overrides,
                                               member_data=members)

        # Save sensor snapshot for future --auto builds
        print("Saving sensor snapshot...")
        save_sensor_snapshot(datasets_dfs)

    # Emit datasets in declaration order so the selector matches DATASETS
    all_data = {k: all_data[k] for k in DATASETS if k in all_data}



    print("Loading climate data...")
    historic = {}
    for region in CLIMATE_REGIONS:
        data = load_copernicus_climate_data(region)
        if data:
            historic[region] = data
    historic_str = json.dumps(historic, separators=(',', ':'))

    # Determine fetch timestamps from filenames
    fetch_times = {}
    data_freshness = {}
    om_hist_files = sorted(OPENMETEO_DIR.glob("historical_*.csv"))
    om_fc_files = sorted(OPENMETEO_DIR.glob("forecast_*.csv"))
    om_file = om_hist_files[-1] if om_hist_files else (om_fc_files[-1] if om_fc_files else None)
    if om_file:
        om_dt = parse_fetch_time(om_file)
        fetch_times["openmeteo"] = format_fetch_time(om_dt)
        if om_dt:
            data_freshness["openmeteo_fetch_ms"] = int(om_dt.timestamp() * 1000)
    os_files = sorted(OMNISENSE_DIR.glob("omnisense_*.csv"))
    if not os_files:
        os_files = sorted(DATA_FOLDER.glob("omnisense_*.csv"))
    if os_files:
        os_dt = parse_fetch_time(os_files[-1])
        fetch_times["omnisense"] = format_fetch_time(os_dt)
        if os_dt:
            data_freshness["omnisense_fetch_ms"] = int(os_dt.timestamp() * 1000)
    # UK Omnisense export is still added by hand, so it gets its own fetch time
    # rather than being folded into the Tanzanian one's staleness check - a
    # manual file would trip the "fetched N days ago" warning permanently.
    os_uk_files = sorted(OMNISENSE_UK_DIR.glob("omnisense_uk_*.csv"))
    if os_uk_files:
        os_uk_dt = parse_fetch_time(os_uk_files[-1])
        fetch_times["omnisense_uk"] = format_fetch_time(os_uk_dt)
        # Omnisense only. Taking the max over every series swept in the
        # Open-Meteo forecast, which runs 16 days ahead, and reported the
        # sensors as last updated a fortnight into the future.
        uk_last = [e["timestamps"][-1]
                   for k in ("grove", "holywell") if k in all_data
                   for lid, e in all_data[k]["series"].items()
                   if e["timestamps"] and LOGGER_SOURCES.get(lid) == "Omnisense"]
        if uk_last:
            data_freshness["omnisense_uk_last_ms"] = max(uk_last)
    # Cycle data fetch timestamp
    cycle_ts_files = sorted(CYCLES_DIR.glob("cycles_fetched_*.txt"))
    if cycle_ts_files:
        m = re.search(r'_(\d{8})_(\d{4})\.txt$', cycle_ts_files[-1].name)
        if m:
            cycle_dt = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M")
            fetch_times["cycles"] = format_fetch_time(cycle_dt)

    # Compute last datapoint timestamps per source category from house5 data
    if "house5" in all_data:
        h5_series = all_data["house5"]["series"]
        omnisense_ids = [lid for lid in h5_series if LOGGER_SOURCES.get(lid) == "Omnisense"]
        om_hist_id = OPENMETEO_HISTORICAL_ID
        if omnisense_ids:
            data_freshness["omnisense_last_ms"] = max(
                h5_series[lid]["timestamps"][-1] for lid in omnisense_ids if h5_series[lid]["timestamps"]
            )
        if om_hist_id in h5_series and h5_series[om_hist_id]["timestamps"]:
            data_freshness["openmeteo_last_ms"] = h5_series[om_hist_id]["timestamps"][-1]

    # Compute last cycle data dates from cycle phase lookup tables
    cycle_data_files_exist = (CYCLES_DIR / "enso" / "oni.csv").exists()
    if cycle_data_files_exist:
        try:
            enso_keys = sorted(parse_enso_oni(CYCLES_DIR / "enso" / "oni.csv").keys())
            iod_keys = sorted(parse_iod_dmi(CYCLES_DIR / "iod" / "iod_1.txt").keys())
            mjo_keys = sorted(parse_mjo_romi(CYCLES_DIR / "mjo" / "romi.cpcolr.1x.txt").keys())
            # Store as ISO strings for JS to parse
            if enso_keys:
                data_freshness["enso_last"] = enso_keys[-1]  # e.g. "2026-01"
            if iod_keys:
                data_freshness["iod_last"] = iod_keys[-1]    # e.g. "2026-03"
            if mjo_keys:
                data_freshness["mjo_last"] = mjo_keys[-1]    # e.g. "2026-W10"
        except Exception:
            pass  # Cycle freshness is best-effort

    # Generate cycle phase lookup tables from data files
    cycle_phases_js = generate_cycle_phases_js()

    print("Writing output...")
    # Embed logo as base64 for PNG watermarks
    logo_path = Path("logo/logo.png")
    if logo_path.exists():
        logo_bytes = logo_path.read_bytes()
        logo_b64 = "data:image/png;base64," + base64.b64encode(logo_bytes).decode()
        logo_w = struct.unpack('>I', logo_bytes[16:20])[0]
        logo_h = struct.unpack('>I', logo_bytes[20:24])[0]
        logo_aspect = round(logo_w / logo_h, 4)
    else:
        logo_b64 = ""
        logo_aspect = 3.0

    # Logger manifest (for config.html) and logger register (CSV, also offered as a
    # download on the page), built before the HTML so the page can carry the register.
    manifest = generate_loggers_manifest(all_data)
    register_csv = write_logger_register(manifest, datasets_dfs)

    json_str = json.dumps(all_data, separators=(',', ':'))
    fetch_times_str = json.dumps(fetch_times)
    data_freshness_str = json.dumps(data_freshness)
    html = (HTML_TEMPLATE
            .replace('__SEASON_SCHEMES__', js_literal(SEASON_SCHEMES))
            .replace('__COMFORT_MODELS__', js_literal(COMFORT['method']['models']))
            .replace('__AIR_SPEED_DT__', js_literal(COMFORT['method']['airSpeedDt']))
            .replace('__AIR_SPEED_GATE_C__', str(COMFORT['method']['airSpeedGateC']))
            .replace('__COMFORT_TEXTS__', js_literal(COMFORT['infoTexts']))
            .replace('__DATA__', json_str)
            .replace('__HISTORIC__', historic_str)
            .replace('__FETCH_TIMES__', fetch_times_str)
            .replace('__DATA_FRESHNESS__', data_freshness_str)
            .replace('__LOGGER_REGISTER_CSV__', js_literal(register_csv))
            .replace('__CYCLE_PHASES__', cycle_phases_js)
            .replace('__LOGO_B64__', logo_b64)
            .replace('__LOGO_ASPECT__', str(logo_aspect)))
    OUTPUT_FILE.write_text(html, encoding='utf-8')

    size_kb = len(html.encode('utf-8')) / 1024
    print(f"Done → {OUTPUT_FILE.resolve()}")
    print(f"File size: {size_kb:.0f} KB ({size_kb/1024:.1f} MB)")

    # Write loggers manifest for config.html
    loggers_path = DATA_FOLDER / "loggers.json"
    loggers_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  Saved loggers manifest → {loggers_path}")


if __name__ == '__main__':
    main()
