"""Opening a database that something else holds."""

import subprocess
import sys
import time

import pytest

from imgw import db


def test_locked_open_gives_up_at_the_deadline(tmp_path):
    path = tmp_path / "t.duckdb"
    db.connect(path).close()
    holder = subprocess.Popen(
        [sys.executable, "-c", f"import duckdb, sys; c = duckdb.connect({str(path)!r}); print(1, flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        holder.stdout.readline()
        t0 = time.monotonic()
        with pytest.raises(db.DatabaseLocked):
            db.connect(path, read_only=True, wait=1.0)
        assert time.monotonic() - t0 < 3
    finally:
        holder.communicate()


@pytest.mark.parametrize("read_only", [True, False])
def test_other_mode_in_the_same_process_counts_as_locked(tmp_path, read_only):
    # two dashboard tabs: one refreshing (read-write) while the other queries (read-only)
    path = tmp_path / "t.duckdb"
    db.connect(path).close()
    with db.connect(path, read_only=read_only), pytest.raises(db.DatabaseLocked):
        db.connect(path, read_only=not read_only)
