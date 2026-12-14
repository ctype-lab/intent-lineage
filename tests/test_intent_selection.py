import json
import shutil
from dataclasses import FrozenInstanceError
from hashlib import sha256

import pytest

import intent_lineage as api


def example():
    graph = api.Lineage("기준 🧭")
    graph.set_goal("입력", '회신 "대기"')
    graph.set_goal("예약", "인원 확인", needs=["입력"])
    graph.record(
        graph.begin("입력"), {"식사": [True, None, "파스타"]}, evidence=["회신-1"]
    )
    return graph


def test_original_bytes_and_nested_data_do_not_leak():
    graph = example()
    focus = graph.focus(["예약"])
    before = focus.render(limit=10000)
    expected = "274e93805a4ae3362b7fb0b9d511f4cee5bc44cab545a8d5bef749565a254ba0"
    assert sha256(before.encode()).hexdigest() == expected
    selection = focus.select(["예약"], snapshot=focus.snapshot)
    assert selection.items[0].needs == ("입력",)
    text = selection.render(limit=1000)
    assert not any(secret in text for secret in ["입력", "회신-1", "파스타"])
    assert json.loads(text)["snapshot"] == focus.snapshot
    assert focus.render(limit=10000) == before


def test_split_counts_and_explicit_missing_keys():
    graph = example()
    graph.set_goal("추가", "의견 요청")
    graph.set_goal("예산", "비용 확인")
    graph.set_goal("여비", "외부 교통비")
    graph.set_goal("계획", "정리", needs=["입력", "예약", "예산", "여비"])
    graph.withdraw("여비")
    graph.set_goal("외부", "고립된 질문")
    focus = graph.focus(["추가", "계획"])
    picked = focus.select(["예산", "계획"], snapshot=focus.snapshot)
    task, budget = picked.items
    assert task.root and not budget.root
    assert task.status == "blocked" and set(task.waiting) == {"예약", "예산", "여비"}
    assert task.waiting_outside == 2
    assert dict(picked.omitted_roots) == {"ready": 1}
    assert dict(picked.omitted_inputs) == {"withdrawn": 1, "ready": 1, "current": 1}
    text = picked.render(limit=9999)
    raw = json.loads(text)
    assert raw["kind"] == "selection"
    assert raw["omitted_roots"] == {"ready": 1}
    assert raw["rows"][0]["needs_count"] == 4
    assert raw["rows"][0]["waiting_count"] == 3
    assert raw["rows"][0]["waiting_outside"] == 2
    assert all(x not in text for x in ("의견 요청", "인원", "외부", "식사", "회신-1"))
    assert focus.select(["계획", "예산"], snapshot=focus.snapshot).items == picked.items
    with pytest.raises(FrozenInstanceError):
        task.root = False
    with pytest.raises(FrozenInstanceError):
        picked.snapshot = "other"
    for keys in ([], ["예산", "예산"], [" 예산"]):
        with pytest.raises(ValueError):
            focus.select(keys, snapshot=focus.snapshot)
    with pytest.raises(TypeError):
        focus.select("계획", snapshot=focus.snapshot)
    with pytest.raises(KeyError):
        focus.select(["예산", "외부"], snapshot=focus.snapshot)
    with pytest.raises(ValueError):
        focus.select(["계획"], snapshot="wrong")


def test_checked_scope_guard_on_unselected_revisions():
    graph = example()
    graph.set_goal("추가", "미해결")
    first = graph.focus(["예약", "추가"])
    pick = first.select(["예약"], snapshot=first.snapshot)
    assert pick.checked_focus(first) is first
    before = api.export_history(graph)
    with pytest.raises(TypeError):
        graph.record(graph.begin("예약"), 5, evidence=["계산"], focus=pick)
    with pytest.raises(TypeError):
        pick.checked_focus(pick)
    with pytest.raises(api.StaleResult):
        graph.record(
            graph.begin("입력"), 5, evidence=["계산"], focus=pick.checked_focus(first)
        )
    assert api.export_history(graph) == before
    graph.set_goal("추가", "정정")
    second = graph.focus(first.roots)
    with pytest.raises(api.StaleResult):
        pick.checked_focus(second)
    before = api.export_history(graph)
    with pytest.raises(api.StaleResult):
        graph.record(
            graph.begin("예약"), 5, evidence=["계산"], focus=pick.checked_focus(first)
        )
    assert api.export_history(graph) == before
    fresh = second.select(["예약"], snapshot=second.snapshot)
    graph.set_goal("무관", "배경 작업")
    ticket = graph.begin("예약")
    saved = graph.record(
        ticket, 5, evidence=["계산"], focus=fresh.checked_focus(second)
    )
    recorded = graph.history()
    assert (
        graph.record(ticket, 5, evidence=["계산"], focus=fresh.checked_focus(second))
        is saved
    )
    assert graph.history() == recorded
    assert saved.value == 5


def test_result_null_stale_and_withdrawn():
    graph = example()
    earlier = graph.record(graph.begin("예약"), None, evidence=["메모"])
    first = graph.focus(["예약"])
    pick = first.select(["예약"], snapshot=first.snapshot)
    assert pick.items[0].current == earlier
    row = json.loads(pick.render(limit=900))["rows"][0]
    assert row["result"] == "inline" and row["value"] is None
    graph.record(graph.begin("입력"), 42, evidence=["별개"])
    second = graph.focus(first.roots)
    current = second.select(["예약"], snapshot=second.snapshot)
    assert current.items[0].status == "stale" and current.items[0].current is None
    assert earlier.id not in repr(current)
    assert "메모" not in current.render(limit=900)
    graph.withdraw("예약")
    final = graph.focus(first.roots)
    withdrawn = final.select(["예약"], snapshot=final.snapshot)
    assert withdrawn.items[0].description is None
    assert "인원" not in withdrawn.render(limit=900)
    assert pick.items[0].current.evidence == ("메모",)


def test_strict_budget_and_omitted_large_input(monkeypatch):
    graph = example()
    graph.set_goal("큰값", "검토")
    value = graph.record(graph.begin("큰값"), "X" * 50000, evidence=["거대"])
    focus = graph.focus(["예약", "큰값"])
    one = focus.select(["입력"], snapshot=focus.snapshot)
    import intent_lineage.focus as module

    original = module._display

    def display(raw):
        assert raw != value.data
        return original(raw)

    monkeypatch.setattr(module, "_display", display)
    with pytest.raises(api.FocusTooSmall) as failure:
        one.render(limit=1)
    minimum = failure.value.required
    body = one.render(limit=minimum)
    assert len(body.encode()) == minimum and "omitted" in body
    assert one.items[0].current.evidence == ("회신-1",)
    full = one.render(limit=900)
    size = len(full.encode())
    assert full == one.render(limit=size)
    assert body == one.render(limit=size - 1)
    assert full == one.render(
        limit=size + 15, measure=lambda text: len(text.encode()) + 15
    )
    assert body == one.render(
        limit=size + 14, measure=lambda text: len(text.encode()) + 15
    )
    with pytest.raises(api.FocusTooSmall):
        one.render(limit=minimum - 1)
    with pytest.raises(ValueError):
        one.render(limit=True)
    with pytest.raises(ValueError):
        one.render(limit=900, measure=lambda text: -1)


def test_earlier_selected_context_on_a_detached_database(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    db = source / "run.sqlite3"
    graph = example()
    versions = []
    for number in [3, 4]:
        event = graph.record(graph.begin("입력"), number, evidence=[f"입력-{number}"])
        focus = graph.focus(["예약"])
        selected = focus.select(["입력"], snapshot=focus.snapshot)
        versions.append(
            (
                api.save(graph, db),
                api.export_history(graph),
                selected.render(limit=900),
                event,
            )
        )
    copy = tmp_path / "isolated.sqlite3"
    shutil.copyfile(db, copy)
    source.rename(tmp_path / "removed")
    for receipt, expected, context, event in versions:
        loaded = api.restore(copy, receipt)
        assert api.export_history(loaded) == expected
        view = loaded.focus(["예약"])
        picked = view.select(["입력"], snapshot=json.loads(context)["snapshot"])
        assert picked.render(limit=900) == context
        assert picked.items[0].current == event
        assert picked.items[0].current.evidence == (f"입력-{event.value}",)


def test_every_selected_item_matches_its_focus_and_state():
    graph = example()
    graph.record(graph.begin("예약"), None, evidence=["회신"])

    def check():
        view = graph.focus(["예약"])
        selected = view.select(["예약", "입력"], snapshot=view.snapshot)
        for task in selected.items:
            state = graph.state(task.key)
            assert (task.goal_id, task.current) == view.resolve(
                task.key, snapshot=view.snapshot
            )
            assert (task.goal_id, task.current) == (state.goal.id, state.current)
            assert task.status == state.status and task.waiting == state.waiting_for
            assert task.needs == state.goal.needs
            assert task.description == (
                None if state.goal.withdrawn else state.goal.description
            )

    check()
    graph.record(graph.begin("입력"), 9, evidence=["바꿈"])
    check()
    graph.withdraw("입력")
    check()
