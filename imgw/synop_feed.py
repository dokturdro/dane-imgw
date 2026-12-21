"""Provisional hourly data from WMO SYNOP messages (via OGIMET).

IMGW's hourly archive is built from the same synoptic observations, but is
published monthly. OGIMET archives the messages exchanged on the WMO GTS, so for
the ~60 Polish synop stations we can fill the gap between the end of the IMGW
archive and the current hour. Rows live in ``synop_msg_obs`` and are dropped once
the archive covers them (:func:`prune`).

Values were checked against the archive (Opole, Sep 2026): identical except wind
direction, which messages round to 10°.
"""

from __future__ import annotations

import logging
import math
import re
import time
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import httpx
import pandas as pd
from pymetdecoder import synop as pmd

from . import climate, db, spool
from .config import Config

# consistency notes about cloud groups, not errors
warnings.filterwarnings("ignore", module="pymetdecoder")

log = logging.getLogger(__name__)

OGIMET_URL = "https://www.ogimet.com/cgi-bin/getsynop"
BLOCK = "12"                       # WMO block for Poland
CHUNK = timedelta(days=7)          # per request
PAUSE = 12.0                       # seconds between OGIMET requests (courtesy)
REFETCH = timedelta(hours=6)       # re-read the last hours: late and corrected messages

_SEC3 = re.compile(r"\s333\s+(.*?)(?:\s555\s|=|$)")
_GUST = re.compile(r"(?:^|\s)911(\d\d)(?=\s|$)")
_SUN24 = re.compile(r"(?:^|\s)55(\d{3})(?=\s|$)")


# ----------------------------------------------------------------- fetching ---

def fetch(client: httpx.Client, begin: datetime, end: datetime, pause: float = PAUSE) -> list[str]:
    """CSV lines ``wmo,Y,M,D,H,m,message`` for block 12 between begin and end (UTC)."""
    lines: list[str] = []
    t = begin
    first = True
    while t < end:
        t2 = min(t + CHUNK, end)
        if not first:
            time.sleep(pause)
        first = False
        params = {"block": BLOCK, "begin": t.strftime("%Y%m%d%H%M"), "end": t2.strftime("%Y%m%d%H%M")}
        for attempt in range(4):
            r = client.get(OGIMET_URL, params=params, timeout=120)
            text = r.text
            if r.status_code == 200 and "too many" not in text.lower()[:300]:
                break
            wait = 30 * (attempt + 1)
            log.warning("OGIMET busy (%s), retry in %ss", r.status_code, wait)
            time.sleep(wait)
        else:
            raise RuntimeError(f"OGIMET refused {params}")
        chunk = [ln for ln in text.splitlines() if ln[:2].isdigit() and "AAXX" in ln]
        log.info("OGIMET %s..%s: %d messages", params["begin"], params["end"], len(chunk))
        lines += chunk
        t = t2
    return lines


# ----------------------------------------------------------------- decoding ---

def _get(d: dict | None, *path: str | int):
    for p in path:
        if d is None:
            return None
        d = d.get(p) if isinstance(d, dict) else None
    return d


def _vapour_pressure(td: float | None) -> float | None:
    """hPa over water (Magnus, WMO-No. 8 coefficients)."""
    if td is None:
        return None
    return 6.112 * math.exp(17.62 * td / (243.12 + td))


def decode(line: str) -> dict | None:
    """One OGIMET CSV line -> row for synop_msg_obs, or None if unusable."""
    parts = line.split(",", 6)
    if len(parts) < 7:
        return None
    wmo, y, mo, d, h, mi, msg = parts
    try:
        ts = datetime(int(y), int(mo), int(d), int(h), int(mi))
    except ValueError:
        return None
    msg = msg.strip().rstrip("=").rstrip() + "="
    try:
        report = pmd.SYNOP().decode(msg)
    except Exception as e:  # malformed message
        log.debug("undecodable %s %s: %s", wmo, ts, e)
        return None

    tm = _get(report, "air_temperature", "value")
    td = _get(report, "dewpoint_temperature", "value")
    e = _vapour_pressure(td)
    es = _vapour_pressure(tm)
    rh = min(100.0, 100 * e / es) if e is not None and es else None

    wind = report.get("surface_wind") or {}
    wdir = None if _get(wind, "direction", "calm") else _get(wind, "direction", "value")
    if _get(wind, "direction", "calm"):
        wdir = 0
    unit = _get(report, "wind_indicator", "unit")
    wspd = _get(wind, "speed", "value")
    speed_factor = 0.514444 if unit == "KT" else 1.0
    wspd = None if wspd is None else round(wspd * speed_factor, 1)

    # precipitation: section 1 group 6RRRt; indicator 3 = omitted because none fell
    p = report.get("precipitation_s1")
    p_amt = _get(p, "amount", "value")
    p_per = _get(p, "time_before_obs", "value")
    if p is None and _get(report, "precipitation_indicator", "value") == 3:
        p_amt, p_per = 0.0, (12 if ts.hour in (6, 18) else 6)
    if p is not None and _get(p, "amount", "trace"):
        p_amt = 0.0
    p24 = _get(report, "precipitation_24h", "amount", "value")
    if _get(report, "precipitation_24h", "amount", "trace"):
        p24 = 0.0

    sec3 = (_SEC3.search(msg) or [None, ""])[1]
    gust = _GUST.search(sec3)
    sun = None
    for item in report.get("sunshine") or []:
        if _get(item, "duration", "value") == 24:
            sun = _get(item, "amount", "value")
    if sun is None and (m := _SUN24.search(sec3)) and ts.hour == 6:
        sun = int(m[1]) / 10

    ct = report.get("cloud_types") or {}
    vis = _get(report, "visibility", "value")
    # snow depth (4E'sss, 06 UTC): codes as in the archive; group omitted = no snow
    snow = _get(report, "ground_state_snow", "depth", "depth")
    if _get(report, "ground_state_snow", "depth", "impossible") or snow in (998, 999):
        snow = None
    elif snow == 997:
        snow = 0.25
    elif snow is None and "ground_state_snow" not in report and ts.hour == 6:
        snow = 0.0

    return dict(
        wmo_id=wmo, ts=ts, raw=msg,
        tm=tm, td=td, rh=None if rh is None else round(rh, 1), vapp=None if e is None else round(e, 1),
        ppp=_get(report, "station_pressure", "value"), mslp=_get(report, "sea_level_pressure", "value"),
        p_tendency=_get(report, "pressure_tendency", "change", "value"),
        wind_dir=wdir, wind_speed=wspd,
        wind_gust=None if not gust else round(int(gust[1]) * speed_factor, 1),
        cloud_cover=_get(report, "cloud_cover", "value"), low_cloud_cover=_get(ct, "low_cloud_amount", "value"),
        cl=_get(ct, "low_cloud_type", "value"), cm=_get(ct, "middle_cloud_type", "value"),
        ch=_get(ct, "high_cloud_type", "value"),
        visib_obs_m=vis, ww=_get(report, "present_weather", "value"),
        w1=_get((report.get("past_weather") or [None])[0], "value"),
        prcp=p_amt, prcp_period_h=p_per, prcp_24h=p24,
        tx_12h=_get(report, "maximum_temperature", "value"), tn_12h=_get(report, "minimum_temperature", "value"),
        # 3EsTgTg carries the ground minimum in whole degrees only, too coarse next to the archive
        tng_12h=None,
        snow_depth=snow if ts.hour == 6 else None, sunshine_24h=sun,
    )


def decode_all(lines: list[str]) -> pd.DataFrame:
    rows = [r for ln in lines if (r := decode(ln))]
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    # corrected re-sends (CCA) come later in the feed: keep the last one per station/time
    return df.drop_duplicates(["wmo_id", "ts"], keep="last").reset_index(drop=True)


# ------------------------------------------------------------------ storage ---

# A station's provisional coverage starts after its *daily* archive ends (synop
# stations: end of the synop month; ex-synop stations now archived as klimat:
# end of the klimat month). Stations silent in the archive for longer than this
# are treated as closed and do not hold the window back.
ACTIVE_DAYS = 120

_ARCHIVE_END = f"""
    SELECT d.imgw_id, max(d.date) AS last_date
    FROM daily_obs d JOIN stations s USING (imgw_id)
    WHERE s.wmo_id IS NOT NULL
    GROUP BY d.imgw_id
    HAVING max(d.date) >= (SELECT max(date) FROM daily_obs) - {ACTIVE_DAYS}
"""


def pending_window(con: duckdb.DuckDBPyConnection, now: datetime | None = None) -> tuple[datetime, datetime]:
    """From the earliest active station's daily-archive end (or the last stored
    message minus REFETCH) to now."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    arch = con.execute(f"SELECT min(last_date) FROM ({_ARCHIVE_END})").fetchone()[0]
    try:
        last_msg = con.execute("SELECT max(ts) FROM synop_msg_obs").fetchone()[0]
    except duckdb.CatalogException:     # read-only view of a database the schema hasn't reached yet
        last_msg = None
    begin = datetime.combine(arch + timedelta(days=1), datetime.min.time()) if arch else now - timedelta(days=31)
    if last_msg and last_msg - REFETCH > begin:
        begin = last_msg - REFETCH
    begin = max(begin, now - timedelta(days=62))       # never ask OGIMET for more than 2 months
    return begin.replace(minute=0, second=0, microsecond=0), now


def ingest(con: duckdb.DuckDBPyConnection, df: pd.DataFrame) -> int:
    """Store messages of stations with an active IMGW archive; others (auxiliary
    stations, or WMO ids whose IMGW series ended long ago) are dropped."""
    if df.empty:
        return 0
    wmo_map = dict(con.execute(f"""
        SELECT s.wmo_id, s.imgw_id FROM stations s JOIN ({_ARCHIVE_END}) a USING (imgw_id)
    """).fetchall())
    df = df.assign(imgw_id=df["wmo_id"].map(wmo_map))
    df = df[df["imgw_id"].notna()].copy()
    if df.empty:
        return 0
    df["received_at"] = datetime.now(timezone.utc).replace(tzinfo=None)
    cols = [c for c in db.table_columns(con, "synop_msg_obs") if c in df.columns]
    with db.registered(con, "_syn", df[cols]), db.transaction(con):
        con.execute("""DELETE FROM synop_msg_obs t USING _syn n
                       WHERE t.wmo_id = n.wmo_id AND t.ts = n.ts""")
        con.execute(f"INSERT INTO synop_msg_obs BY NAME SELECT {', '.join(cols)} FROM _syn")
    return len(df)


def prune(con: duckdb.DuckDBPyConnection) -> int:
    """Drop messages the IMGW archive has superseded.

    A message is no longer needed once the station's daily archive covers its day
    (day D uses messages up to 06 UTC of D+1) and its hourly archive, if the
    station has a current one, covers its hour. Unmapped rows are dropped too.
    """
    return con.execute(f"""
        WITH active AS ({_ARCHIVE_END}),
        d AS (SELECT imgw_id, max(date) AS last_date FROM daily_obs GROUP BY imgw_id),
        h AS (SELECT imgw_id, max(ts) AS last_ts FROM hourly_obs WHERE source = 'synop' GROUP BY imgw_id),
        covered AS (
            SELECT imgw_id, CASE WHEN last_ts >= last_date THEN least(last_ts, last_date + INTERVAL 30 HOUR)
                                 ELSE last_date + INTERVAL 30 HOUR END AS until
            FROM d LEFT JOIN h USING (imgw_id)
        )
        DELETE FROM synop_msg_obs m
        WHERE EXISTS (SELECT 1 FROM d)        -- an empty archive supersedes nothing
          AND (m.imgw_id IS NULL
               OR m.imgw_id NOT IN (SELECT imgw_id FROM active)
               OR m.ts <= (SELECT until FROM covered c WHERE c.imgw_id = m.imgw_id))
    """).fetchone()[0]


# --------------------------------------------- spooling while the DB is busy ---

def drain_spool(con: duckdb.DuckDBPyConnection, spool_dir: Path) -> int:
    return sum(ingest(con, decode_all(lines)) for lines in spool.drain(spool_dir))


# ------------------------------------------------------------------- update ---

def update(cfg: Config, client: httpx.Client, days: int | None = None) -> dict:
    """Fetch messages for the pending window (or the last ``days``), store them and
    rebuild the monthly summaries so provisional months stay current.

    The window is read without blocking writers; while a sync holds the database
    the last 12 hours are fetched and spooled for the next run.
    """
    spool_dir = cfg.live_spool_dir / "synop"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        with db.connect(cfg.db_path, read_only=True, wait=30) as con:
            begin, end = pending_window(con, now)
    except db.DatabaseLocked:
        begin, end = now - timedelta(hours=12), now
    if days:
        begin = now - timedelta(days=days)
    lines = fetch(client, begin, end)
    out = {"begin": begin, "end": end, "messages": len(lines)}
    try:
        con = db.connect(cfg.db_path)
    except db.DatabaseLocked:
        return {**out, "spooled_to": str(spool.save(lines, spool_dir, now))}
    with con:
        spooled = drain_spool(con, spool_dir)
        stored = ingest(con, decode_all(lines))
        pruned = prune(con)
        latest = con.execute("SELECT max(ts) FROM synop_msg_obs").fetchone()[0]
        climate.refresh_provisional(con)
    return {**out, "stored": stored, "from_spool": spooled, "pruned": pruned, "latest": latest}
