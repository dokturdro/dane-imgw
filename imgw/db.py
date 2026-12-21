"""DuckDB connection, schema bootstrap and replace-on-reload upserts."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd

from .config import ROOT

SCHEMA_SQL = ROOT / "sql" / "schema.sql"

log = logging.getLogger(__name__)

# "another process has the file" as DuckDB words it on Linux/macOS and on Windows
_LOCK_MARKERS = ("could not set lock", "used by another process", "already open",
                 "different configuration")   # this process has it open in the other mode (ro / rw)
_POLL = 0.5   # seconds between attempts while the file is held

# Natural key columns besides imgw_id; rows sharing a key are replaced on reload.
KEYS = {
    "daily_obs": ("date", "source"),
    "daily_agg": ("date", "source", "origin"),
    "hourly_obs": ("ts", "source"),
}


class DatabaseLocked(Exception):
    """Something else (a sync, a live poll, another dashboard tab) has the database open."""


def connect(path: Path, read_only: bool = False, wait: float = 0.0) -> duckdb.DuckDBPyConnection:
    """Open ``path``; while something else holds it, retry for up to ``wait`` seconds."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    logged = False
    while True:
        try:
            con = duckdb.connect(str(path), read_only=read_only)
            break
        except (duckdb.IOException, duckdb.ConnectionException) as e:
            if not any(m in str(e).lower() for m in _LOCK_MARKERS):
                raise
            left = deadline - time.monotonic()
            if left <= 0:
                raise DatabaseLocked(f"{path} is open elsewhere") from e
            if not logged:
                log.info("%s is busy, waiting", path.name)
                logged = True
            time.sleep(min(_POLL, left))
    if not read_only:
        con.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
    return con


@contextmanager
def transaction(con: duckdb.DuckDBPyConnection) -> Iterator[None]:
    """Commit on success, roll back on any error."""
    con.begin()
    try:
        yield
    except BaseException:
        con.rollback()
        raise
    con.commit()


@contextmanager
def registered(con: duckdb.DuckDBPyConnection, name: str, df: pd.DataFrame) -> Iterator[None]:
    """Expose ``df`` to SQL as ``name`` for the duration of the block."""
    con.register(name, df)
    try:
        yield
    finally:
        con.unregister(name)


def table_columns(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    return [r[0] for r in con.execute(f"DESCRIBE {table}").fetchall()]


def replace_rows(con: duckdb.DuckDBPyConnection, table: str, df: pd.DataFrame) -> int:
    """Delete rows with the same (imgw_id, key...) as ``df`` and insert ``df``.

    The caller owns the transaction.
    """
    if df.empty:
        return 0
    cols = [c for c in table_columns(con, table) if c in df.columns]
    time_col, *rest = KEYS[table]
    key_cols = ["imgw_id", time_col, *rest]
    with registered(con, "_new", df[cols]):
        lo, hi = con.execute(f"SELECT min({time_col}), max({time_col}) FROM _new").fetchone()
        join = " AND ".join(f"t.{k} = n.{k}" for k in key_cols)
        con.execute(
            f"""DELETE FROM {table} t USING (SELECT DISTINCT {', '.join(key_cols)} FROM _new) n
                WHERE t.{time_col} BETWEEN ? AND ? AND {join}""",
            [lo, hi],
        )
        con.execute(f"INSERT INTO {table} BY NAME SELECT {', '.join(cols)} FROM _new")
    return len(df)


def insert_df(con: duckdb.DuckDBPyConnection, table: str, df: pd.DataFrame) -> None:
    if df.empty:
        return
    cols = [c for c in table_columns(con, table) if c in df.columns]
    with registered(con, "_ins", df[cols]):
        con.execute(f"INSERT INTO {table} BY NAME SELECT {', '.join(cols)} FROM _ins")


def synced_fingerprints(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    return dict(con.execute(
        "SELECT url, fingerprint FROM sync_log WHERE status = 'ok'"
    ).fetchall())


def log_sync(con: duckdb.DuckDBPyConnection, url: str, fingerprint: str, sha: str, rows: int, status: str) -> None:
    con.execute(
        "INSERT OR REPLACE INTO sync_log VALUES (?, ?, ?, ?, ?, ?)",
        [url, fingerprint, sha, rows, datetime.now(), status],
    )
