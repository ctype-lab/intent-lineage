import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from intent_lineage import (
    Lineage,
    archive,
    export_history,
    read_overview,
    restore,
    save,
)


def test_receipts_from_detached_backup(tmp_path):
    original = tmp_path / "original"
    original.mkdir()
    path = original / "run.sqlite3"
    copy = tmp_path / "copy.sqlite3"
    g = Lineage("일정")
    expected = []

    def capture():
        view = g.overview()
        raw = export_history(g)
        expected.append((view, raw, g.history(), save(g, path)))

    capture()
    g.set_goal("team", "available")
    g.set_goal("time", "first", needs=["team"])
    capture()
    g.record(g.begin("team"), [11], evidence=["v1"])
    g.record(g.begin("time"), 11, evidence=["first"])
    capture()
    for n in range(35):
        g.record(g.begin("team"), [9, 11], evidence=[f"v{n + 2}"])
        capture()
    g.withdraw("team")
    capture()
    g.set_goal("team", "new schedule")
    capture()
    with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(copy)) as dst:
        src.backup(dst)
    original.rename(tmp_path / "moved")
    before = copy.read_bytes()
    assert read_overview(copy) == expected[-1][0]
    for view, raw, events, receipt in reversed(expected):
        actual = read_overview(copy, receipt)
        assert actual == view
        assert actual.page(max_bytes=512) == view.page(max_bytes=512)
        full = restore(copy, receipt)
        assert export_history(full) == raw and full.history() == events
    assert copy.read_bytes() == before


def test_does_not_keep_old_rows_or_retain_an_event_log(tmp_path, monkeypatch):
    path = tmp_path / "file.sqlite3"
    g = Lineage("day")
    g.set_goal("hours", "opening")
    for n in range(100):
        g.record(g.begin("hours"), n, evidence=["v"])
    save(g, path)
    expected = g.overview()
    record = Lineage.record
    sizes = []

    def observe(self, *args, **kwargs):
        result = record(self, *args, **kwargs)
        sizes.append(len(self.history()))
        return result

    monkeypatch.setattr(Lineage, "record", observe)
    assert read_overview(path) == expected
    assert sizes == [1] * 100


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM events WHERE seq=2",
        "DELETE FROM editions WHERE serial=2",
        "UPDATE editions SET checksum='bad' WHERE serial=2",
        "INSERT INTO events VALUES (3, X'30')",
        "DELETE FROM editions",
        "UPDATE events SET body=1 WHERE seq=1",
    ],
)
def test_no_partial_success(tmp_path, damage):
    path = tmp_path / "file.sqlite3"
    g = Lineage("day")
    g.set_goal("time", "first")
    first = save(g, path)
    g.record(g.begin("time"), 11, evidence=["one"])
    save(g, path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(damage)
    raw = path.read_bytes()
    with pytest.raises(ValueError):
        read_overview(path, first)
    assert raw == path.read_bytes()


def test_reject_unregistered_and_semantically_invalid_rows(tmp_path):
    path = tmp_path / "file.sqlite3"
    g = Lineage("day")
    g.set_goal("time", "first")
    receipt = save(g, path)
    for bad in [
        replace(receipt, count=True),
        replace(receipt, scope="other"),
        object(),
    ]:
        with pytest.raises(ValueError, match="receipt"):
            read_overview(path, bad)
    header, first = export_history(g).splitlines(keepends=True)
    for event in (first, json.dumps({"kind": "unknown", "key": "time"}).encode()):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT OR REPLACE INTO events VALUES (2,?)", (event,))
            db.execute(
                "UPDATE editions SET event_count=2,checksum=?",
                (hashlib.sha256(header + first + event).hexdigest(),),
            )
        raw = path.read_bytes()
        with pytest.raises(ValueError):
            read_overview(path)
        assert path.read_bytes() == raw


def test_same_snapshot_during_wal_append(tmp_path, monkeypatch):
    path = tmp_path / "wal.sqlite3"
    g = Lineage("work")
    g.set_goal("time", "first")
    old = g.overview()
    save(g, path)
    g.record(g.begin("time"), 11, evidence=["one"])
    connect = sqlite3.connect
    commits = []

    def signal(file, **kwargs):
        db = connect(file, **kwargs)
        if "mode=ro" in str(file) and not commits:

            def on_sql(sql):
                if "WHERE seq > 0" in sql and not commits:
                    commits.append(save(g, path))

            db.set_trace_callback(on_sql)
        return db

    with closing(connect(path)) as anchor:
        assert anchor.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        monkeypatch.setattr(archive.sqlite3, "connect", signal)
        assert read_overview(path) == old
        assert len(commits) == 1
        assert read_overview(path, commits[0]) == g.overview()
