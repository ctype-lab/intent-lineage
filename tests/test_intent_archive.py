import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier, Event

import pytest

from intent_lineage import (
    Lineage,
    Receipt,
    StaleResult,
    archive,
    export_history,
    restore,
    save,
)


def put(g, key, value, ref):
    return g.record(g.begin(key), value, evidence=[ref])


def test_backup_stands_alone_at_each_edition(tmp_path):
    directory = tmp_path / "active"
    directory.mkdir()
    path = directory / "run.sqlite3"
    g = Lineage("실험-1")
    snapshots = []

    def publish():
        raw = export_history(g)
        history = g.history()
        receipt = save(g, path)
        assert receipt == Receipt(
            "intent-lineage/1", "실험-1", len(history), hashlib.sha256(raw).hexdigest()
        )
        before = path.read_bytes()
        assert save(g, path) == receipt and before == path.read_bytes()
        snapshots.append((receipt, raw, history))

    publish()
    g.set_goal("hours", "Available hours")
    h1 = put(g, "hours", [9, 11, 13], "calendar-1")
    g.set_goal("meeting", "Earliest after 10", needs=["hours"])
    meeting = put(g, "meeting", 11, "first-overlap")
    g.set_goal("source", "Format seconds")
    code = put(g, "source", "d", "revision-1")
    g.set_goal("test", "Display for 60s", needs=["source"])
    output = put(g, "test", "1:0", "python-output-1")
    g.set_goal("stat", "mean")
    average = put(g, "stat", 20, "sample-1")
    publish()
    pending = g.begin("meeting")
    h2 = put(g, "hours", [9, 13], "calendar-2")
    code2 = put(g, "source", "02d", "revision-2")
    g.set_goal("stat", "median")
    publish()
    put(g, "meeting", 13, "second-overlap")
    put(g, "test", "1:00", "python-output-2")
    put(g, "stat", 7, "sample-1")
    publish()
    g.withdraw("hours")
    publish()
    target = tmp_path / "archive" / "copy.sqlite3"
    target.parent.mkdir()
    with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    directory.rename(tmp_path / "separated")
    before = target.read_bytes()
    for receipt, raw, history in snapshots:
        loaded = restore(target, receipt)
        assert loaded.history() == history and export_history(loaded) == raw
    old = restore(target, snapshots[1][0])
    assert old.state("test").current.inputs == (("source", code.id),)
    assert old.state("meeting").current.inputs == (("hours", h1.id),)
    assert old.state("stat").current == average
    mid = restore(target, snapshots[2][0])
    assert mid.state("meeting").last == meeting and mid.state("meeting").current is None
    assert mid.state("test").last == output and mid.state("test").status == "stale"
    with pytest.raises(StaleResult):
        mid.record(pending, 11, evidence=["first-overlap"])
    changed = restore(target, snapshots[3][0])
    assert changed.state("meeting").current.inputs == (("hours", h2.id),)
    assert changed.state("test").current.inputs == (("source", code2.id),)
    assert changed.state("test").current.evidence == ("python-output-2",)
    assert changed.state("stat").current.previous == average.id
    latest = restore(target)
    assert latest.state("meeting").waiting_for == ("hours",)
    assert target.read_bytes() == before
    for bad in (old, Lineage("another")):
        with pytest.raises(ValueError, match="extend"):
            save(bad, target)
        assert target.read_bytes() == before
    latest.set_goal("hours", "Available hours")
    put(latest, "hours", [13], "calendar-3")
    assert latest.state("meeting").status == "stale"
    new = save(latest, target)
    assert restore(target, new).history() == latest.history()
    assert export_history(restore(target, snapshots[3][0])) == snapshots[3][1]


def test_receipt_cannot_select_an_unpublished_prefix(tmp_path):
    path = tmp_path / "run.sqlite3"
    g = Lineage("trial")
    g.set_goal("a", "first")
    raw = export_history(g)
    put(g, "a", 1, "case-1")
    receipt = save(g, path)
    before = path.read_bytes()
    for bad in (
        replace(receipt, count=1, sha256=hashlib.sha256(raw).hexdigest()),
        replace(receipt, scope="other"),
        replace(receipt, format="v2"),
        replace(receipt, sha256="0" * 64),
        replace(receipt, count=2.0),
    ):
        with pytest.raises(ValueError, match="unknown receipt"):
            restore(path, bad)
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM events WHERE seq=1",
        "UPDATE events SET body=X'30' WHERE seq=2",
        "UPDATE editions SET checksum='bad' WHERE serial=2",
        "DELETE FROM editions WHERE serial=1",
        "DELETE FROM editions WHERE serial=2",
    ],
)
def test_damage_does_not_pass_as_a_partial_read_or_allow_an_append(tmp_path, statement):
    path = tmp_path / "run.sqlite3"
    g = Lineage("case")
    g.set_goal("a", "first")
    first = save(g, path)
    put(g, "a", 1, "case-1")
    save(g, path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        restore(path, first)
    put(g, "a", 2, "case-2")
    with pytest.raises(ValueError):
        save(g, path)
    assert before == path.read_bytes()


def test_semantic_replay_checks_previous_even_if_checksum_was_recomputed(tmp_path):
    path = tmp_path / "run.sqlite3"
    g = Lineage("project")
    g.set_goal("a", "generate")
    put(g, "a", 1, "first")
    put(g, "a", 2, "second")
    original = save(g, path)
    rows = export_history(g).splitlines(keepends=True)
    changed = json.loads(rows[-1])
    changed["previous"] = None
    rows[-1] = (
        json.dumps(changed, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE events SET body=? WHERE seq=3", (rows[-1],))
        db.execute(
            "UPDATE editions SET checksum=?",
            (hashlib.sha256(b"".join(rows)).hexdigest(),),
        )
    with pytest.raises(ValueError, match="receipt"):
        restore(path, original)
    with pytest.raises(ValueError, match="history event 3"):
        restore(path)


def test_read_missing_and_save_over_unrelated_database(tmp_path):
    path = tmp_path / "other.sqlite3"
    with pytest.raises(sqlite3.Error):
        restore(path)
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE other (id INTEGER)")
    before = path.read_bytes()
    with pytest.raises(sqlite3.Error):
        save(Lineage("test"), path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("existing", [True, False])
def test_two_distinct_saves_cannot_overwrite_one_another(tmp_path, existing):
    path = tmp_path / "shared.sqlite3"
    sync = Barrier(2)
    if existing:
        save(Lineage("shared"), path)

    def writer(v):
        g = Lineage("shared")
        g.set_goal("a", "score")
        put(g, "a", v, "attempt")
        sync.wait(timeout=5)
        try:
            save(g, path)
        except ValueError:
            return None
        return v

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(writer, [1, 2]))
    assert results.count(None) == 1
    assert restore(path).state("a").current.value in results


def test_snapshot_is_taken_before_the_sqlite_write_lock(tmp_path, monkeypatch):
    path = tmp_path / "run.sqlite3"
    g = Lineage("project")
    g.set_goal("a", "count")
    save(g, path)
    put(g, "a", 1, "first")
    original = export_history(g)
    connecting = Event()
    connect = sqlite3.connect

    def signal(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(
            lambda sql: connecting.set() if sql == "BEGIN IMMEDIATE" else None
        )
        return db

    with closing(connect(path)) as lock, ThreadPoolExecutor(1) as pool:
        lock.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(archive.sqlite3, "connect", signal)
        future = pool.submit(save, g, path)
        try:
            assert connecting.wait(3)
            put(g, "a", 2, "second")
        finally:
            lock.rollback()
        receipt = future.result(timeout=5)
    assert export_history(restore(path, receipt)) == original
    assert restore(path).state("a").current.value == 1
    assert save(g, path).count == receipt.count + 1


def test_zero_byte_file_is_not_an_empty_history(tmp_path):
    path = tmp_path / "empty"
    path.touch()
    with pytest.raises(sqlite3.OperationalError):
        save(Lineage("new"), path)
    assert path.read_bytes() == b""


def test_locked_writer_error_keeps_existing_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "locked.sqlite3"
    g = Lineage("lock")
    receipt = save(g, path)
    g.set_goal("score", "calculate")
    connect = sqlite3.connect
    with closing(connect(path)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(
            archive.sqlite3,
            "connect",
            lambda *args, **kwargs: connect(*args, timeout=0, **kwargs),
        )
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            save(g, path)
        lock.rollback()
    assert restore(path, receipt).history() == restore(path).history() == ()


def test_wal_restore_does_not_mix_rows_and_editions(tmp_path, monkeypatch):
    path = tmp_path / "wal.sqlite3"
    g = Lineage("read")
    g.set_goal("a", "count")
    old = export_history(g)
    save(g, path)
    put(g, "a", 2, "revision")
    new = export_history(g)
    connect = sqlite3.connect
    committed = []

    def signal(file, **kwargs):
        db = connect(file, **kwargs)
        if "mode=ro" in str(file) and not committed:

            def on_sql(sql):
                if sql.startswith("SELECT serial,"):
                    committed.append(save(g, path))

            db.set_trace_callback(on_sql)
        return db

    with closing(connect(path)) as anchor:
        assert anchor.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        monkeypatch.setattr(archive.sqlite3, "connect", signal)
        assert export_history(restore(path)) == old
        assert len(committed) == 1
        assert export_history(restore(path, committed[0])) == new
