import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace

import pytest

from intent_lineage import (
    Lineage,
    archive,
    export_history,
    open_entries,
    read_entries,
    save,
)


def test_edition_repeated_reads_after_move_and_later_writes(tmp_path, monkeypatch):
    live = tmp_path / "calendar.sqlite3"
    g = Lineage("calendar")
    goal = g.set_goal("time", "가능 시간")
    original = g.record(g.begin("time"), [8], evidence=["weekday"])
    plan = g.set_goal("plan", "수업", needs=["time"])
    result = g.record(g.begin("plan"), {"start": 8}, evidence=["schedule"])
    before = export_history(g)
    receipt = save(g, live)
    replacement = g.record(g.begin("time"), [8], evidence=["weekend"])
    middle = save(g, live)
    withdrawn = g.withdraw("time")
    reopened = g.set_goal("time", "가능 시간")
    final = save(g, live)
    path = tmp_path / "copy.db"
    shutil.copyfile(live, path)
    live.rename(tmp_path / "offline")
    original_bytes = path.read_bytes()
    queries = []
    real = archive._editions

    def track(db, rows=None):
        queries.append(db)
        yield from real(db, rows)

    monkeypatch.setattr(archive, "_editions", track)
    with open_entries(path, receipt) as lookup:
        assert len(queries) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            queries[0].execute("SELECT 1")
        goals = lookup(iter([plan.id, goal.id]))
        entries = lookup([result.id, original.id])
        assert len(queries) == 1
        assert [e.position for e in goals + entries] == [3, 1, 4, 2]
        assert [e.event for e in goals + entries] == [plan, goal, result, original]
        lines = before.splitlines()
        for entry in goals + entries:
            assert entry.receipt == receipt and entry.is_current
            data = json.loads(lines[entry.position])
            data.pop("kind")
            assert data == json.loads(json.dumps(asdict(entry.event)))
        assert entries[0].event.inputs == (("time", original.id),)
        assert entries[0].event.evidence == ("schedule",)
        entries[0].event.value.clear()
        assert lookup([result.id])[0].event.value == {"start": 8}
        assert path.read_bytes() == original_bytes
        g.set_goal("time", "다른 시간")
        later = save(g, path)
        moved = path.rename(tmp_path / "moved.db")
        assert lookup([result.id, original.id]) == entries
        with pytest.raises(KeyError):
            lookup([original.id, replacement.id])
    with pytest.raises(ValueError, match="closed"):
        lookup([result.id])
    keys = [result.id, plan.id, goal.id, original.id, replacement.id]
    with open_entries(moved, middle) as lookup:
        assert [e.is_current for e in lookup(keys)] == [False, True, True, False, True]
    with open_entries(moved, final) as lookup:
        batch = lookup([*keys, withdrawn.id, reopened.id])
        assert [e.is_current for e in batch] == [
            False,
            True,
            False,
            False,
            False,
            False,
            True,
        ]
    with open_entries(moved, later) as lookup:
        assert not lookup([reopened.id])[0].is_current


def test_lookup_validation_and_cleanup_on_error(tmp_path, monkeypatch):
    path = tmp_path / "trip.db"
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    trip = Lineage("travel")
    empty = save(trip, path)
    goal = trip.set_goal("city", "지역")
    receipt = save(trip, path)
    with open_entries(path, empty) as lookup, pytest.raises(KeyError):
        lookup([goal.id])
    for wrong in (None, replace(receipt, count=True), replace(receipt, scope="new")):
        with pytest.raises(ValueError), open_entries(path, wrong):
            pytest.fail("invalid edition opened")
    with (
        pytest.raises(RuntimeError, match="interruption"),
        open_entries(path, receipt) as lookup,
    ):
        for invalid in ([], [goal.id, goal.id], [goal.id[:9]], ["X" * 64], [0]):
            with pytest.raises(ValueError):
                lookup(invalid)
        with pytest.raises(TypeError):
            lookup(goal.id)
        with pytest.raises(KeyError):
            lookup([goal.id, "f" * 64])
        assert lookup([goal.id]) == read_entries(path, receipt, [goal.id])
        raise RuntimeError("interruption")
    with pytest.raises(ValueError, match="closed"):
        lookup([goal.id])
    assert list(tmp_path.iterdir()) == [path]


def test_full_checksum_and_replay_required_before_yield(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    path = tmp_path / "history.db"
    g = Lineage("team")
    first = g.set_goal("hours", "hours")
    old = save(g, path)
    prefix = export_history(g)
    g.record(g.begin("hours"), 10, evidence=["meeting"])
    new = save(g, path)
    with open_entries(path, old) as lookup:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE events SET body=? WHERE seq=2", (b"{}\n",))
        assert lookup([first.id])[0].event == first
    with pytest.raises(ValueError, match="checksum"), open_entries(path, old):
        pytest.fail("bad tail")
    altered = hashlib.sha256(prefix + b"{}\n").hexdigest()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE editions SET checksum=? WHERE serial=2", (altered,))
    raw = path.read_bytes()
    with (
        pytest.raises(ValueError, match="history event 2"),
        open_entries(path, replace(new, sha256=altered)),
    ):
        pytest.fail("bad replay")
    assert path.read_bytes() == raw and list(tmp_path.iterdir()) == [path]


def test_internal_fingerprint_failure_is_not_reported_as_source_damage(
    tmp_path, monkeypatch
):
    g = Lineage("calendar")
    goal = g.set_goal("time", "hours")
    path = tmp_path / "calendar.db"
    receipt = save(g, path)
    raw = path.read_bytes()

    def fail(*args):
        raise TypeError("fingerprint failure")

    with monkeypatch.context() as ctx:
        ctx.setattr(archive, "_fingerprint", fail)
        with (
            pytest.raises(TypeError, match="fingerprint failure"),
            open_entries(path, receipt),
        ):
            pytest.fail("unexpected lookup")
    assert raw == path.read_bytes()
    assert read_entries(path, receipt, [goal.id])[0].event == goal


def test_open_entries_keeps_one_snapshot_between_validation_and_replay(
    tmp_path, monkeypatch
):
    path = tmp_path / "calendar.db"
    g = Lineage("calendar")
    first = g.set_goal("time", "hours")
    receipt = save(g, path)
    other = Lineage("calendar")
    second = other.set_goal("time", "days")
    lines = export_history(other).splitlines(keepends=True)
    check = archive._editions
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        committed = []

        def replace_after_validation(reader, rows=None):
            yield from check(reader, rows)
            assert reader.in_transaction
            with writer:
                writer.execute("UPDATE events SET body=? WHERE seq=1", (lines[1],))
            committed.append(True)

        with monkeypatch.context() as ctx:
            ctx.setattr(archive, "_editions", replace_after_validation)
            with open_entries(path, receipt) as lookup:
                assert committed == [True]
                assert lookup([first.id])[0].event == first
                with pytest.raises(KeyError):
                    lookup([second.id])
        with pytest.raises(ValueError, match="checksum"), open_entries(path, receipt):
            pytest.fail("new reader did not see changed data")


@pytest.mark.parametrize("column", ["body", "position", "token"])
def test_corruption_of_temporary_row(tmp_path, monkeypatch, column):
    path = tmp_path / "history.db"
    g = Lineage("menu")
    a = g.set_goal("a", "one")
    b = g.set_goal("b", "two")
    receipt = save(g, path)
    raw = path.read_bytes()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    with open_entries(path, receipt) as lookup:
        index = next(tmp_path.glob("*/entries.sqlite3"))
        with closing(sqlite3.connect(index)) as db, db:
            if column == "token":
                db.execute("UPDATE originals SET token=? WHERE position=2", ("e" * 64,))
                db.execute("UPDATE originals SET token=? WHERE position=1", (b.id,))
            elif column == "body":
                db.execute("UPDATE originals SET body=? WHERE position=2", (b"{}\n",))
            else:
                db.execute("UPDATE originals SET position=3 WHERE position=2")
        with pytest.raises(ValueError, match="temporary entry"):
            lookup([b.id])
        if column != "token":
            assert lookup([a.id])[0].event == a
    assert path.read_bytes() == raw


def test_requested_duplicate_id_consistently_rejected(tmp_path, monkeypatch):
    from intent_lineage import history

    monkeypatch.setattr(history, "_id", lambda *parts: "a" * 64)
    g = Lineage("trip")
    first = g.set_goal("train", "a")
    g.set_goal("bus", "b")
    path = tmp_path / "trip.db"
    receipt = save(g, path)
    with pytest.raises(ValueError, match="history event 2"):
        read_entries(path, receipt, [first.id])
    with (
        pytest.raises(ValueError, match="history event 2"),
        open_entries(path, receipt),
    ):
        pytest.fail("ambiguous edition opened")


def test_unrequested_duplicate_is_checked_when_indexing_every_id(tmp_path, monkeypatch):
    from intent_lineage import history

    monkeypatch.setattr(
        history, "_id", lambda *parts: ("a" if parts[2] == "first" else "b") * 64
    )
    g = Lineage("trip")
    first = g.set_goal("first", "a")
    g.set_goal("train", "b")
    g.set_goal("bus", "c")
    path = tmp_path / "trip.db"
    receipt = save(g, path)
    assert read_entries(path, receipt, [first.id])[0].event == first
    with (
        pytest.raises(ValueError, match="history event 3"),
        open_entries(path, receipt),
    ):
        pytest.fail("ambiguous edition opened")


def test_cannot_swap_rows_between_two_verified_temporary_copies(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    g = Lineage("trip")
    goal = g.set_goal("train", "first")
    path = tmp_path / "trip.db"
    receipt = save(g, path)
    with open_entries(path, receipt) as a:
        source = next(tmp_path.glob("*/entries.sqlite3"))
        with open_entries(path, receipt) as b:
            (target,) = set(tmp_path.glob("*/entries.sqlite3")) - {source}
            with closing(sqlite3.connect(source)) as db:
                row = db.execute("SELECT * FROM originals").fetchone()
            with closing(sqlite3.connect(target)) as db, db:
                db.execute("REPLACE INTO originals VALUES(?,?,?,?)", row)
            assert a([goal.id])[0].event == goal
            with pytest.raises(ValueError, match="temporary entry"):
                b([goal.id])


def test_lookup_rejects_inconsistent_reconstruction(tmp_path, monkeypatch):
    g = Lineage("trip")
    g.set_goal("train", "a")
    event = g.record(g.begin("train"), 7, evidence=["route"])
    path = tmp_path / "trip.db"
    receipt = save(g, path)
    with open_entries(path, receipt) as lookup:
        monkeypatch.setattr(
            archive, "Result", lambda **fields: replace(event, evidence=())
        )
        with pytest.raises(ValueError, match="reproduce"):
            lookup([event.id])


def test_index_open_failure_cleans_private_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    path = tmp_path / "trip.db"
    receipt = save(Lineage("trip"), path)
    raw = path.read_bytes()
    real = sqlite3.connect

    def fail_index(name, **kwargs):
        if str(name).endswith("entries.sqlite3"):
            name.touch()
            raise sqlite3.OperationalError("cannot open index")
        return real(name, **kwargs)

    monkeypatch.setattr(archive.sqlite3, "connect", fail_index)
    with (
        pytest.raises(sqlite3.OperationalError, match="cannot open index"),
        open_entries(path, receipt),
    ):
        pytest.fail("failed index opened")
    assert path.read_bytes() == raw and list(tmp_path.iterdir()) == [path]
