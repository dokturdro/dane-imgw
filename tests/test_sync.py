"""Archive sync: derived tables catch up after an interrupted run."""

import pandas as pd
import pytest

from imgw import crawl, db, sync
from imgw.config import Config


def test_interrupted_rebuild_is_finished_by_the_next_sync(tmp_path, monkeypatch):
    rf = crawl.RemoteFile("http://x/a.zip", "daily", "synop", 2026, 2026, "v1")
    frame = pd.DataFrame({"imgw_id": ["1"], "date": [pd.Timestamp("2026-07-01").date()], "source": "synop", "tm": [20.0]})
    monkeypatch.setattr(sync, "load_stations", lambda con, client: 0)
    monkeypatch.setattr(sync.crawl, "walk", lambda client, res, net, y0: [rf] if (res, net) == ("daily", "synop") else [])
    monkeypatch.setattr(sync, "fetch_cached", lambda *a, **k: (b"", "sha"))
    monkeypatch.setattr(sync, "read_zip", lambda data: {"s_d": None})
    monkeypatch.setattr(sync.clean, "frames_for", lambda kind, raw: ("daily_obs", frame))
    cfg = Config(raw_dir=tmp_path)
    months = "SELECT count(*) FROM monthly_summary"

    with db.connect(tmp_path / "t.duckdb") as con:
        with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
            m.setattr(sync.climate, "rebuild_all", lambda con, cfg: (_ for _ in ()).throw(KeyboardInterrupt))
            sync.sync(con, None, cfg)
        assert con.execute(months).fetchone() == (0,)

        assert sync.sync(con, None, cfg).files_loaded == 0      # nothing new upstream
        assert con.execute(months).fetchone()[0] > 0

        def unexpected(con, cfg):
            raise AssertionError("rebuilt without new data")
        monkeypatch.setattr(sync, "rebuild_derived", unexpected)
        sync.sync(con, None, cfg)
