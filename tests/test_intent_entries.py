import hashlib
import shutil
import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError, replace

import pytest

from intent_lineage import Lineage, archive, export_history, read_entries, restore, save


def test_original_entries_in_receipt_scope(tmp_path):
    g = Lineage("일정")
    live = tmp_path / "live.sqlite3"
    original = g.set_goal("input", "가능 시간")
    first = g.record(g.begin("input"), [9], evidence=["v1"])
    plan = g.set_goal("plan", "pick one", needs=["input"])
    match = g.record(g.begin("plan"), 9, evidence=["derived"])
    raw = export_history(g)
    before = save(g, live)
    second = g.record(g.begin("input"), [9], evidence=["v2"])
    middle = save(g, live)
    g.set_goal("plan", "last", needs=["input"])
    withdrawn = g.withdraw("input")
    end = save(g, live)
    copy = tmp_path / "copy.sqlite3"
    shutil.copyfile(live, copy)
    live.rename(tmp_path / "offline")
    saved = copy.read_bytes()
    request = [match.id, original.id, first.id, plan.id]
    entries = read_entries(copy, before, iter(request))
    assert [e.position for e in entries] == [4, 1, 2, 3]
    assert [e.event for e in entries] == [match, original, first, plan]
    assert all(e.receipt == before and e.is_current for e in entries)
    assert entries[0].event.inputs == (("input", first.id),)
    assert entries[2].event.evidence == ("v1",)
    assert export_history(restore(copy, before)) == raw
    interim = read_entries(copy, middle, [*request, second.id])
    assert [e.is_current for e in interim] == [False, True, False, True, True]
    assert interim[2].event.value == interim[-1].event.value == [9]
    assert interim[-1].event.previous == first.id
    final = read_entries(copy, end, [*request, second.id, withdrawn.id])
    assert not any(e.is_current for e in final)
    with pytest.raises(FrozenInstanceError):
        entries[0].position = 99
    entries[2].event.value.clear()
    assert entries[2].event.value == [9]
    assert copy.read_bytes() == saved


def test_no_partial_read_and_no_implicit_latest(tmp_path):
    path = tmp_path / "day.sqlite3"
    g = Lineage("day")
    initial = save(g, path)
    one = g.set_goal("one", "first")
    saved = save(g, path)
    later = g.set_goal("two", "second")
    save(g, path)
    foreign = Lineage("night").set_goal("one", "first")
    raw = path.read_bytes()
    for missing in (later.id, foreign.id, "f" * 64):
        with pytest.raises(KeyError):
            read_entries(path, saved, [one.id, missing])
    with pytest.raises(KeyError):
        read_entries(path, initial, [one.id])
    for wrong in (
        None,
        replace(saved, count=True),
        replace(saved, sha256="0" * 64),
        replace(saved, scope="night"),
    ):
        with pytest.raises(ValueError):
            read_entries(path, wrong, [one.id])
    for bad in (
        [],
        [one.id] * 2,
        [one.id[:8]],
        ["x" * 64],
        [False],
        [one.id.upper()],
        one.id,
    ):
        with pytest.raises((TypeError, ValueError)):
            read_entries(path, saved, bad)
    assert read_entries(path, saved, [one.id])[0].event == one
    assert path.read_bytes() == raw


def test_never_stop_at_first_match(tmp_path):
    g = Lineage("day")
    path = tmp_path / "archive.sqlite3"
    early = g.set_goal("time", "select")
    ticket = save(g, path)
    g.record(g.begin("time"), 10, evidence=["result"])
    save(g, path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE events SET body=? WHERE seq=2", (b"{}\n",))
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="checksum"):
        read_entries(path, ticket, [early.id])
    assert path.read_bytes() == raw
    altered = export_history(g).splitlines(keepends=True)[:2] + [b"{}\n"]
    digest = hashlib.sha256(b"".join(altered)).hexdigest()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE editions SET checksum=? WHERE serial=2", (digest,))
    changed = path.read_bytes()
    with pytest.raises(ValueError, match="history event 2"):
        read_entries(path, replace(ticket, count=2, sha256=digest), [early.id])
    assert path.read_bytes() == changed


def test_later_commit_does_not_change_an_existing_receipt(tmp_path, monkeypatch):
    g = Lineage("sample")
    path = tmp_path / "wal.sqlite3"
    g.set_goal("time", "select")
    early = g.record(g.begin("time"), 9, evidence=["v1"])
    receipt = save(g, path)
    g.record(g.begin("time"), 11, evidence=["v2"])
    connect = sqlite3.connect
    commits = []

    def intercept(file, **kwargs):
        db = connect(file, **kwargs)
        if "mode=ro" in str(file):

            def trace(sql):
                if "WHERE seq > 0" in sql and not commits:
                    commits.append(save(g, path))

            db.set_trace_callback(trace)
        return db

    with closing(connect(path)) as anchor:
        assert anchor.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        monkeypatch.setattr(archive.sqlite3, "connect", intercept)
        assert read_entries(path, receipt, [early.id])[0].is_current
        assert len(commits) == 1
        assert not read_entries(path, commits[0], [early.id])[0].is_current


def test_reopening_with_same_name_does_not_restore_old_goal_id(tmp_path):
    path = tmp_path / "project.db"
    project = Lineage("trip")
    first = project.set_goal("city", "선택")
    withdrawn = project.withdraw("city")
    receipt = save(project, path)
    latest = project.set_goal("city", "선택")
    updated = save(project, path)
    assert not any(
        e.is_current for e in read_entries(path, receipt, [withdrawn.id, first.id])
    )
    entries = read_entries(path, updated, [latest.id, withdrawn.id, first.id])
    assert [e.is_current for e in entries] == [True, False, False]
    assert [e.event for e in entries] == [latest, withdrawn, first]
