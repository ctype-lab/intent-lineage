import json
import shutil
from dataclasses import FrozenInstanceError, asdict

import pytest

import intent_lineage as api


def put(graph, key, value, evidence):
    return graph.record(graph.begin(key), value, evidence=[evidence])


def test_unchanged_questions_waiting_and_distinct_versions():
    g = api.Lineage("여행")
    for key in ("a", "b", "질문"):
        g.set_goal(key, "시간 확인")
    g.set_goal("계획", "계획", needs=["a", "b"])
    roots = ["질문", "계획"]
    old = g.focus(roots)
    index = old.index()
    assert type(index) is api.FocusIndex
    g.set_goal("바깥", "별도 일정")
    same = g.focus(roots).compare(index)
    assert type(same) is api.FocusChanges
    assert same.open_roots == same.review_keys == ("계획", "질문")
    assert same.baseline == same.snapshot == index.snapshot
    assert same.updated == same.added == same.removed == ()
    put(g, "a", "시각", "첫 기록")
    newer = g.focus(roots)
    assert g.state("계획").status == "blocked"
    changed = newer.compare(index)
    assert changed.baseline == old.snapshot != changed.snapshot == newer.snapshot
    assert changed.updated == ("계획", "a")
    assert changed.review_keys == ("계획", "질문", "a")
    put(g, "a", "시각", "새 근거")
    assert g.focus(roots).compare(newer.index()).updated == ("a",)
    with pytest.raises(FrozenInstanceError):
        index.snapshot = "other"
    with pytest.raises(FrozenInstanceError):
        same.updated = ()


def test_membership_is_local_and_can_be_reversed():
    g = api.Lineage("주말")
    for key in ("u", "v", "w", "x"):
        g.set_goal(key, "직전 설명")
    g.set_goal("plan", "변경", needs=["u", "w", "x"])
    old = g.focus(["plan"])
    g.set_goal("plan", "변경", needs=["v", "w"])
    now = g.focus(["plan"])
    forward = now.compare(old.index())
    assert forward.added == ("v",)
    assert forward.removed == ("u", "x")
    assert forward.updated == ("plan",)
    assert forward.review_keys == ("plan", "v")
    assert g.state("u").status == "ready"
    reverse = old.compare(now.index())
    assert reverse.added == forward.removed and reverse.removed == forward.added
    g.withdraw("plan")
    final = g.focus(["plan"])
    withdrawn = final.compare(now.index())
    assert withdrawn.updated == withdrawn.review_keys == ("plan",)
    assert withdrawn.removed == ("v", "w") and withdrawn.open_roots == ()
    assert final.compare(final.index()).review_keys == ()


def test_no_payload_references_even_after_return_and_invalidation():
    g = api.Lineage("주말")
    g.set_goal("a", "비공개 설명")
    put(g, "a", 1, "비공개 근거")
    g.set_goal("plan", "제안", needs=["a"])
    put(g, "plan", "비공개 값", "확인")
    earlier = g.focus(["plan"])
    index = earlier.index()
    assert earlier.compare(index).review_keys == ()
    put(g, "a", 2, "두번째")
    put(g, "a", 1, "비공개 근거")
    now = g.focus(["plan"])
    diff = now.compare(index)
    assert diff.updated == ("plan", "a") and diff.open_roots == ("plan",)
    assert "비공개" not in json.dumps([asdict(index), asdict(diff)], ensure_ascii=False)
    selection = now.select(diff.review_keys, snapshot=diff.snapshot)
    assert selection.items[0].status == "stale" and selection.items[0].current is None
    assert selection.items[1].current.value == 1


def test_incompatible_views_and_unreviewed_write():
    a, b = api.Lineage("a"), api.Lineage("b")
    for graph in (a, b):
        graph.set_goal("기차", "시각")
        graph.set_goal("일정", "계획")
    view = a.focus(["기차", "일정"])
    index = view.index()
    for wrong in (a.focus(["기차"]), b.focus(view.roots)):
        with pytest.raises(ValueError):
            wrong.compare(index)
    part = view.select(["일정"], snapshot=view.snapshot)
    for invalid in (part, view, None):
        with pytest.raises(TypeError):
            view.compare(invalid)
    ticket = a.begin("일정")
    diff = view.compare(index)
    a.set_goal("기차", "새 시각")
    target = a.focus(view.roots)
    with pytest.raises(ValueError):
        target.select(diff.review_keys, snapshot=diff.snapshot)
    before = api.export_history(a)
    for wrong in (index, diff, part.checked_focus(view)):
        with pytest.raises(api.StaleResult):
            a.record(ticket, "저녁", evidence=["회신"], focus=wrong)
        assert api.export_history(a) == before
    pending = target.compare(index)
    fresh = target.select(pending.review_keys, snapshot=pending.snapshot)
    a.record(ticket, "저녁", evidence=["회신"], focus=fresh.checked_focus(target))
    assert a.focus(view.roots).compare(target.index()).updated == ("일정",)


def test_detached_sqlite_versions_evidence_and_index(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    db = source / "run.sqlite3"
    g = api.Lineage("일정")
    g.set_goal("날짜", "미팅")
    g.set_goal("추가", "변경 요청")
    views = []
    for value in [1, 2]:
        put(g, "날짜", value, f"회신 {value}")
        views.append(
            (api.save(g, db), api.export_history(g), g.focus(["날짜", "추가"]).index())
        )
    copy = tmp_path / "copy.sqlite3"
    shutil.copyfile(db, copy)
    source.rename(tmp_path / "away")
    for value, (receipt, expected, index) in enumerate(views, 1):
        restored = api.restore(copy, receipt)
        assert api.export_history(restored) == expected
        view = restored.focus(index.roots)
        assert view.index() == index
        result = view.resolve("날짜", snapshot=view.snapshot)[1]
        assert result.evidence == (f"회신 {value}",) and result.value == value
        change = view.compare(views[0][2])
        assert change.open_roots == ("추가",)
        assert change.updated == (("날짜",) if value == 2 else ())


def test_withdrawal_after_restore_and_new_write_behind_selection(tmp_path):
    g = api.Lineage("토요일")
    g.set_goal("메뉴", "정하기")
    meal = put(g, "메뉴", "카레", "결정1")
    g.set_goal("모임", "계획", needs=["메뉴"])
    g.set_goal("연락", "알림")
    roots = ["모임", "연락"]
    before = g.focus(roots)
    first = api.export_history(g)
    path = tmp_path / "run.sqlite3"
    one = api.save(g, path)
    picked = before.select(["연락"], snapshot=before.snapshot)
    g.withdraw("메뉴")
    second = api.export_history(g)
    two = api.save(g, path)
    isolated = tmp_path / "copy"
    isolated.mkdir()
    db = isolated / path.name
    shutil.copyfile(path, db)
    path.unlink()
    detached = api.restore(db, one)
    assert api.export_history(detached) == first
    assert detached.state("메뉴").current.evidence == ("결정1",)
    now = api.restore(db, two)
    assert api.export_history(now) == second
    assert now.state("메뉴").last == meal
    view = now.focus(roots)
    diff = view.compare(detached.focus(roots).index())
    assert diff.updated == ("모임", "메뉴") and diff.open_roots == ("모임", "연락")
    assert "카레" not in view.render(limit=9999)
    ticket = now.begin("연락")
    with pytest.raises(api.StaleResult):
        now.record(ticket, 0, evidence=["시험"], focus=picked.checked_focus(before))
    assert api.export_history(now) == second
    current = view.select(diff.review_keys, snapshot=diff.snapshot)
    now.record(ticket, 1, evidence=["다시 검토"], focus=current.checked_focus(view))
    assert now.state("연락").current.value == 1
