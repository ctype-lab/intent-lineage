import json
import shutil
from dataclasses import FrozenInstanceError

import pytest

from intent_lineage import Lineage, StaleResult, export_history, restore, save


def test_guard_after_begin_is_too_late_for_a_previously_read_answer():
    graph = Lineage("plan")
    graph.set_goal("time", "시작")
    graph.record(graph.begin("time"), 10, evidence=["first"])
    graph.set_goal("trip", "출발", needs=["time"])
    view = graph.focus(["trip"])
    assert '"value":10' in view.render(limit=4096)
    graph.record(graph.begin("time"), 11, evidence=["second"])
    before = export_history(graph)
    with pytest.raises(StaleResult):
        graph.record(graph.begin("trip"), "10시", evidence=["draft"], focus=view)
    assert export_history(graph) == before
    assert graph.state("trip").current is None
    current = graph.focus(["trip"])
    graph.set_goal("lunch", "식사")
    fresh = graph.record(
        graph.begin("trip"), "11시", evidence=["draft2"], focus=current
    )
    assert graph.state("trip").current == fresh


def test_transitive_current_only_and_retrieval_across_revisions():
    graph = Lineage("work")
    graph.set_goal("base", "stay")
    graph.record(graph.begin("base"), "OLD", evidence=["OLD-SOURCE"])
    for key in ("a", "b"):
        graph.set_goal(key, key, needs=["base"])
        graph.record(graph.begin(key), "OLD-DRAFT", evidence=["OLD-REF"])
    graph.set_goal("final", "decide", needs=["a", "b"])
    graph.set_goal("question", "await confirmation")
    graph.set_goal("other", "private unrelated")
    old = graph.focus(["final", "question"])
    old_text = old.render(limit=10000)
    new = graph.record(graph.begin("base"), None, evidence=["fresh"])
    focus = graph.focus(["question", "final"])
    text = focus.render(limit=10000)
    rows = json.loads(text)["rows"]
    assert [r["key"] for r in rows] == ["final", "question", "a", "b", "base"]
    assert [r["status"] for r in rows] == [
        "blocked",
        "ready",
        "stale",
        "stale",
        "current",
    ]
    assert rows[0]["waiting"] == ["a", "b"]
    assert rows[-1]["result"] == "inline" and rows[-1]["value"] is None
    assert rows[2]["result"] == "none" and "value" not in rows[2]
    assert "OLD" not in text and "private" not in text
    assert focus.resolve("base", snapshot=focus.snapshot) == (new.goal_id, new)
    assert old.render(limit=10000) == old_text and "OLD" in old_text
    with pytest.raises(ValueError):
        focus.resolve("base", snapshot=old.snapshot)
    with pytest.raises(KeyError):
        focus.resolve("other", snapshot=focus.snapshot)
    with pytest.raises(FrozenInstanceError):
        focus.snapshot = "x"
    assert graph.focus(["base", "final"]).roots == ("base", "final")
    graph.withdraw("base")
    removed = graph.focus(["final"])
    raw = removed.render(limit=10000)
    assert "stay" not in raw and "fresh" not in raw
    assert json.loads(raw)["rows"][-1]["status"] == "withdrawn"
    assert removed.resolve("base", snapshot=removed.snapshot)[1] is None
    graph.set_goal("base", "again")
    assert "again" in graph.focus(["final"]).render(limit=10000)


def test_budget_and_escaping_and_large_result_skip():
    from intent_lineage import FocusTooSmall

    graph = Lineage("한글 🌱")
    graph.set_goal("z", '설명 "\n"')
    payload = {"이름": [False, None, 1e-5, '🌱"\\u1234', -0.0, {"\n": "라"}]}
    graph.record(graph.begin("z"), payload, evidence=["첫째"])
    graph.set_goal("a", "large", needs=["z"])
    huge = graph.record(graph.begin("a"), "x" * 10000, evidence=["private"])
    view = graph.focus(["a"])
    with pytest.raises(FocusTooSmall) as exc:
        view.render(limit=1)
    required = exc.value.required
    minimal = view.render(limit=required)
    assert len(minimal.encode()) == required
    assert [r["result"] for r in json.loads(minimal)["rows"]] == ["omitted"] * 2
    with pytest.raises(FocusTooSmall):
        view.render(limit=required - 1)
    text = view.render(limit=2048)
    a, z = json.loads(text)["rows"]
    assert a["result"] == "omitted" and "private" not in text
    assert view.resolve("a", snapshot=view.snapshot)[1] == huge
    assert z["value"] == payload and z["evidence"] == ["첫째"] and "이름" in text
    size = len(text.encode())
    assert view.render(limit=size) == text
    assert view.render(limit=size - 1) == minimal
    assert view.render(limit=size + 7, measure=lambda s: 7 + len(s.encode())) == text
    assert view.render(limit=size + 6, measure=lambda s: 7 + len(s.encode())) == minimal
    for bad in (False, 0, 1.2, -3):
        with pytest.raises(ValueError):
            view.render(limit=bad)
    for bad in (-1, True, None, 1.2):
        with pytest.raises(ValueError):
            view.render(limit=2048, measure=lambda s, value=bad: value)


def test_retries_and_explicit_separate_decisions():
    graph = Lineage("work")
    graph.set_goal("a", "first")
    graph.set_goal("b", "second")
    graph.set_goal("c", "third")
    ticket = graph.begin("a")
    obsolete = graph.focus(["a", "b"])
    graph.set_goal("b", "new")
    other = Lineage("other")
    other.set_goal("a", "first")
    before = graph.history()
    for bad in (obsolete, other.focus(["a"]), graph.focus(["b"])):
        with pytest.raises(StaleResult):
            graph.record(ticket, 5, evidence=["test"], focus=bad)
        assert graph.history() == before
    view = graph.focus(["a", "b"])
    first = graph.record(ticket, 5, evidence=["test"], focus=view)
    after = graph.history()
    assert graph.record(ticket, 5, evidence=["test"], focus=view) is first
    with pytest.raises(StaleResult):
        graph.record(graph.begin("a"), 5, evidence=["test"], focus=view)
    assert graph.history() == after
    assert graph.record(graph.begin("a"), 5, evidence=["test"]) is first


def test_check_failure_has_no_partial_effects(monkeypatch):
    graph = Lineage("scope")
    graph.set_goal("a", "initial")
    graph.record(graph.begin("a"), 1, evidence=["test"])
    graph.set_goal("b", "derived", needs=["a"])
    graph.record(graph.begin("b"), 2, evidence=["test"])
    view = graph.focus(["a"])
    ticket = graph.begin("a")
    prior = graph.history(), graph.state("a"), graph.state("b")

    def fail(key):
        raise RuntimeError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(graph, "state", fail)
        with pytest.raises(RuntimeError, match="injected"):
            graph.record(ticket, 3, evidence=["new"], focus=view)
    assert (graph.history(), graph.state("a"), graph.state("b")) == prior


def test_deep_shared_inputs_and_invalid_keys():
    graph = Lineage("deep")
    for i in range(1200):
        graph.set_goal(str(i), "step", needs=[str(i - 1)] if i else [])
    view = graph.focus(["1199", "5"])
    assert len(json.loads(view.render(limit=500000))["rows"]) == 1200
    with pytest.raises(KeyError):
        graph.focus(["missing"])
    for bad in ([], ["1", "1"], [" 1"]):
        with pytest.raises(ValueError):
            graph.focus(bad)
    with pytest.raises(TypeError):
        graph.focus("1")


def test_detached_reopened_snapshot_and_current_refs(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    db = folder / "run.sqlite3"
    graph = Lineage("events")
    graph.set_goal("date", "선택")
    graph.set_goal("plan", "일정", needs=["date"])
    versions = []
    for n in (10, 11):
        event = graph.record(graph.begin("date"), n, evidence=[f"date-{n}"])
        view = graph.focus(["plan"])
        versions.append(
            (save(graph, db), export_history(graph), event, view.render(limit=2000))
        )
    copy = tmp_path / "backup.sqlite3"
    shutil.copyfile(db, copy)
    folder.rename(tmp_path / "aside")
    for receipt, expected_bytes, event, rendered in versions:
        opened = restore(copy, receipt)
        assert export_history(opened) == expected_bytes
        actual = opened.focus(["plan"])
        assert actual.render(limit=2000) == rendered
        assert actual.resolve("date", snapshot=json.loads(rendered)["snapshot"]) == (
            event.goal_id,
            event,
        )
        assert event.evidence == (f"date-{event.value}",)


def test_retry_cannot_assert_a_stale_secondary_confirmation():
    graph = Lineage("team")
    graph.set_goal("plan", "draft")
    graph.set_goal("confirmation", "ask one")
    ticket = graph.begin("plan")
    other = graph.begin("plan")
    view = graph.focus(["plan", "confirmation"])
    graph.record(other, 1, evidence=["input"])
    graph.set_goal("confirmation", "ask two")
    before = export_history(graph)
    with pytest.raises(StaleResult):
        graph.record(ticket, 1, evidence=["input"], focus=view)
    assert export_history(graph) == before


def test_record_with_independently_restored_focus_and_linked_roots(tmp_path):
    graph = Lineage("team")
    graph.set_goal("a", "input")
    graph.set_goal("b", "decision", needs=["a"])
    db = tmp_path / "run.sqlite3"
    receipt = save(graph, db)
    backup = tmp_path / "elsewhere" / "copy.sqlite3"
    backup.parent.mkdir()
    shutil.copyfile(db, backup)
    db.rename(tmp_path / "aside.sqlite3")
    before = export_history(graph)
    recovered = restore(backup, receipt)
    assert export_history(recovered) == before
    view = recovered.focus(["b", "a"])
    graph.record(graph.begin("a"), 1, evidence=["note"], focus=view)
    after = export_history(graph)
    with pytest.raises(StaleResult):
        graph.record(graph.begin("b"), 2, evidence=["draft"], focus=view)
    assert export_history(graph) == after
    new_view = graph.focus(["a", "b"])
    graph.record(graph.begin("b"), 2, evidence=["draft"], focus=new_view)
    assert graph.state("b").current.value == 2


@pytest.mark.parametrize("linked", [False, True])
def test_retry_checks_other_root_even_after_same_write(linked):
    graph = Lineage("team")
    graph.set_goal("a", "first")
    graph.set_goal("b", "second", needs=["a"] if linked else [])
    view = graph.focus(["a", "b"])
    ticket, other = graph.begin("a"), graph.begin("a")
    first = graph.record(other, 1, evidence=["ref"], focus=view)
    before = export_history(graph)
    if linked:
        with pytest.raises(StaleResult):
            graph.record(ticket, 1, evidence=["ref"], focus=view)
    else:
        assert graph.record(ticket, 1, evidence=["ref"], focus=view) is first
    assert export_history(graph) == before
