import hashlib
import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from intent_lineage import Lineage, Result, export_history, read_overview, restore, save
from intent_lineage.history import _id


def test_interleaved_result_changes_and_parent_edits(tmp_path):
    g = Lineage("calendar")
    path = tmp_path / "calendar.db"
    g.set_goal("hours", "team")
    g.set_goal("time", "meeting", needs=["hours"])
    g.set_goal("other", "unrelated")
    g.record(g.begin("hours"), [9, 10], evidence=["one"])
    g.record(g.begin("time"), 9, evidence=["proposal"])
    expected = []
    for i in range(8):
        g.record(g.begin("other"), i, evidence=["tick"])
        g.record(g.begin("hours"), [9, 10], evidence=[f"ref-{i}"])
        assert g.state("time").status == "stale"
        if i == 1:
            g.withdraw("hours")
        expected.append((g.overview(), export_history(g), g.history(), save(g, path)))
        if i == 1:
            g.set_goal("hours", "team")
            g.record(g.begin("hours"), [9, 10], evidence=[f"ref-{i}"])
        g.record(g.begin("time"), 9, evidence=["proposal"])
    copy = tmp_path / "backup.sqlite3"
    shutil.copyfile(path, copy)
    path.rename(tmp_path / "moved")
    for view, raw, history, receipt in reversed(expected):
        assert read_overview(copy, receipt).page(max_bytes=2048) == view.page(
            max_bytes=2048
        )
        reopened = restore(copy, receipt)
        assert reopened.history() == history and export_history(reopened) == raw


def test_repeated_result_with_valid_next_link_rejected(tmp_path):
    path = tmp_path / "calendar.sqlite3"
    g = Lineage("calendar")
    g.set_goal("hours", "team")
    g.set_goal("other", "different task")
    result = g.record(g.begin("hours"), [9], evidence=["one"])
    g.record(g.begin("other"), None, evidence=["two"])
    receipt = save(g, path)
    raw = export_history(g)
    item = json.loads(raw.splitlines()[-2])
    item["previous"] = result.id
    item["id"] = _id(
        "result-v1", result.goal_id, (), result.id, result.evidence, result.data
    )
    row = (json.dumps(item, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO events VALUES(?,?)", (receipt.count + 1, row))
        db.execute(
            "INSERT INTO editions VALUES(2,?,?)",
            (receipt.count + 1, hashlib.sha256(raw + row).hexdigest()),
        )
    before = path.read_bytes()
    for reader in (restore, read_overview):
        with pytest.raises(ValueError, match="history event"):
            reader(path)
    assert read_overview(path, receipt) == g.overview()
    assert path.read_bytes() == before


def test_only_last_event_may_retain_a_body(tmp_path, monkeypatch):
    path = tmp_path / "schedule.db"
    g = Lineage("calendar")
    for i in range(40):
        g.set_goal(str(i), "meeting time")
        g.record(g.begin(str(i)), "x" * 4096, evidence=["received"])
    save(g, path)
    original = Lineage.overview
    observed = []

    def capture(self):
        observed.append(sum(isinstance(item, Result) for item in self._last.values()))
        return original(self)

    monkeypatch.setattr(Lineage, "overview", capture)
    assert read_overview(path) == original(g)
    assert observed[0] <= 1


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_reread_failure_cannot_fabricate_a_result(tmp_path, monkeypatch, damage):
    from intent_lineage import archive

    path = tmp_path / "test.db"
    g = Lineage("events")
    g.set_goal("team", "opening")
    g.set_goal("calendar", "next hour")
    first = g.record(g.begin("team"), 8, evidence=["v1"])
    g.record(g.begin("calendar"), 9, evidence=["v1"])
    g.record(g.begin("team"), 8, evidence=["v2"])
    save(g, path)
    before = path.read_bytes()
    original = archive._ResultPosition.load
    attempts = []

    def simulate(position, db):
        attempts.append((position.id, position.seq))
        key = 999 if damage == "missing" else 4
        return original(replace(position, seq=key), db)

    from dataclasses import replace

    # Force a collision so this case always exercises the exact reread.
    monkeypatch.setattr(archive, "_output_hash", lambda data, refs: 0)
    monkeypatch.setattr(archive._ResultPosition, "load", simulate)
    with pytest.raises(ValueError, match="history event 5") as exc:
        read_overview(path)
    assert "previous result changed" in str(exc.value.__cause__)
    assert attempts == [(first.id, 3)]
    assert path.read_bytes() == before
    assert restore(path).history() == g.history()


def test_one_recent_body_avoids_extra_reads(tmp_path, monkeypatch):
    from intent_lineage import archive

    path = tmp_path / "team.db"
    g = Lineage("events")
    g.set_goal("hours", "calendar")
    for i in range(4096):
        g.record(g.begin("hours"), i, evidence=["today"])
    save(g, path)

    def unexpected(*args):
        raise AssertionError("extra query for consecutive changes")

    monkeypatch.setattr(archive._ResultPosition, "load", unexpected)
    assert read_overview(path) == g.overview()


@pytest.mark.parametrize("collision", [False, True])
def test_interleaved_equal_values_and_changed_evidence(
    tmp_path, monkeypatch, collision
):
    from intent_lineage import archive

    path = tmp_path / "schedule.db"
    g = Lineage("calendar")
    for key in ["a", "b"]:
        g.set_goal(key, "hours")
    for value, evidence in [(9, "early"), (9, "late"), (10, "late"), (9, "early")]:
        for key in ["a", "b"]:
            g.record(g.begin(key), value, evidence=[evidence])
    receipt = save(g, path)
    before = path.read_bytes()
    calls = []
    original = archive._ResultPosition.load

    def observe(self, db):
        calls.append(self.seq)
        return original(self, db)

    monkeypatch.setattr(archive._ResultPosition, "load", observe)
    if collision:
        monkeypatch.setattr(archive, "_output_hash", lambda data, refs: 0)
    assert read_overview(path, receipt) == g.overview()
    assert calls == (list(range(3, 9)) if collision else [])
    assert path.read_bytes() == before
    assert restore(path, receipt).history() == g.history()
