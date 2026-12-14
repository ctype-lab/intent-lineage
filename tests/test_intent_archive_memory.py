import hashlib
import shutil
import sqlite3
import tracemalloc
from contextlib import closing
from dataclasses import replace

import pytest

from intent_lineage import Lineage, archive, export_history, restore, save


def test_small_receipt_does_not_hold_unrelated_history(tmp_path):
    graph = Lineage("appointments")
    graph.set_goal("calendar", "day")
    first = graph.record(graph.begin("calendar"), ["금요일"], evidence=["one"])
    initial = export_history(graph)
    path = tmp_path / "original.db"
    receipt = save(graph, path)
    for i in range(256):
        graph.record(graph.begin("calendar"), f"{i:08192d}", evidence=["later"])
    save(graph, path)
    detached = tmp_path / "copied.db"
    shutil.copyfile(path, detached)
    path.rename(tmp_path / "moved.db")
    before = hashlib.sha256(detached.read_bytes()).digest()
    for token in (receipt, replace(receipt, sha256="0" * 64)):
        already = tracemalloc.is_tracing()
        if not already:
            tracemalloc.start()
        try:
            if token == receipt:
                recovered = restore(detached, token)
            else:
                with pytest.raises(ValueError, match="unknown receipt"):
                    restore(detached, token)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            if not already:
                tracemalloc.stop()
        if not already:
            assert peak < 512 * 1024
    assert export_history(recovered) == initial
    assert recovered.state("calendar").current == first
    assert hashlib.sha256(detached.read_bytes()).digest() == before


def test_corrupt_tail_precedes_branch_and_receipt_errors(tmp_path):
    path = tmp_path / "shared.db"
    graph = Lineage("calendar")
    graph.set_goal("a", "one")
    early = save(graph, path)
    graph.record(graph.begin("a"), 2, evidence=["two"])
    save(graph, path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE editions SET checksum='bad' WHERE serial=2")
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="checksum"):
        restore(path, replace(early, count=False))
    with pytest.raises(ValueError, match="checksum"):
        save(Lineage("other"), path)
    assert path.read_bytes() == raw


def test_post_write_damage_rolls_back_and_old_receipt_survives(tmp_path):
    path = tmp_path / "calendar.db"
    g = Lineage("calendar")
    g.set_goal("a", "plan")
    expected = export_history(g)
    early = save(g, path)
    g.record(g.begin("a"), True, evidence=["work"])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TRIGGER change_tail AFTER INSERT ON editions BEGIN UPDATE events SET body=X'00' WHERE seq=1; END"
        )
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="checksum"):
        save(g, path)
    assert path.read_bytes() == raw
    assert export_history(restore(path, early)) == expected
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER change_tail")
    assert save(g, path).count == 2


def test_replay_is_detached_and_can_continue(tmp_path, monkeypatch):
    path = tmp_path / "closed.db"
    g = Lineage("trip")
    g.set_goal("a", "route")
    early = save(g, path)
    first = export_history(g)
    g.record(g.begin("a"), "해안", evidence=["first"])
    real = archive._replay
    published = []

    def observed(*args, **kwargs):
        published.append(save(g, path))
        return real(*args, **kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(archive, "_replay", observed)
        old = restore(path, early)
    assert export_history(old) == first
    assert restore(path, published[0]).history() == g.history()
    old.record(old.begin("a"), "강변", evidence=["another"])
    with pytest.raises(ValueError, match="extend"):
        save(old, path)
