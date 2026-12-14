import shutil
from dataclasses import FrozenInstanceError, asdict

import pytest

import intent_lineage as api


def source(scope="여행"):
    g = api.Lineage(scope)
    for k in ("a", "b", "c"):
        g.set_goal(k, "장소")
        g.record(g.begin(k), f"이전-{k}", evidence=["이전 근거"])
    g.set_goal("plan", "계획", needs=["a", "b"])
    g.set_goal("ask", "미해결 요청")
    return g


def view(graph):
    return graph.focus(["plan", "ask"])


def test_partial_resume_same_revision_and_new_work():
    graph = source()
    old = view(graph)
    empty = old.review(old.index())
    assert type(empty) is api.FocusReview
    assert empty.pending == ("ask", "plan") and not empty.removed
    read = old.select(["ask"], snapshot=empty.snapshot)
    partial = empty.acknowledge(read)
    assert partial.pending == ("plan",)
    assert empty.pending == ("ask", "plan")
    graph.set_goal("outside", "기타")
    assert view(graph).review(partial) == partial
    with pytest.raises(ValueError):
        partial.completed()
    with pytest.raises(FrozenInstanceError):
        partial.pending = ()
    graph.record(graph.begin("b"), "새 주소", evidence=["변경"])
    now = view(graph)
    updated = now.review(partial)
    assert updated.pending == ("plan", "ask", "b")
    with pytest.raises(api.StaleResult):
        updated.acknowledge(read)
    with pytest.raises(TypeError):
        updated.acknowledge(now)
    with pytest.raises(ValueError):
        updated.acknowledge(now.select(["plan", "a"], snapshot=now.snapshot))
    assert updated.pending == ("plan", "ask", "b")
    part = now.select(["b", "plan"], snapshot=updated.snapshot)
    rest = updated.acknowledge(part)
    assert rest.pending == ("ask",)
    with pytest.raises(ValueError):
        rest.acknowledge(part)
    assert "새 주소" not in str(asdict(rest)) and "이전 근거" not in str(asdict(rest))
    done = rest.acknowledge(now.select(["ask"], snapshot=rest.snapshot))
    assert done.completed() == now.index()
    assert now.review(done).pending == ()
    assert now.review(done.completed()).pending == ("ask", "plan")
    graph.record(graph.begin("b"), "수정", evidence=["수정"])
    assert view(graph).review(done).pending == ("ask", "plan", "b")


def test_scope_changes_exit_and_reentry():
    graph = source()
    old = view(graph)
    graph.set_goal("plan", "계획", needs=["c"])
    now = view(graph)
    a = now.review(old.index())
    assert a.removed == ("a", "b") and a.pending == ("ask", "plan", "c")
    a = a.acknowledge(now.select(a.pending, snapshot=a.snapshot))
    with pytest.raises(ValueError):
        a.completed()
    for bad in ([], ["a", "a"], ["a", "c"]):
        with pytest.raises(ValueError):
            a.acknowledge_removed(bad, snapshot=a.snapshot)
    with pytest.raises(TypeError):
        a.acknowledge_removed("a", snapshot=a.snapshot)
    with pytest.raises(api.StaleResult):
        a.acknowledge_removed(["a"], snapshot=old.snapshot)
    assert a.removed == ("a", "b")
    b = a.acknowledge_removed(["a"], snapshot=a.snapshot)
    assert b.removed == ("b",)
    graph.set_goal("plan", "계획", needs=["b"])
    later = view(graph)
    c = later.review(b)
    assert c.removed == ("c",)
    assert c.pending == ("ask", "plan", "b")
    d = c.acknowledge_removed(["c"], snapshot=c.snapshot)
    assert (
        d.acknowledge(later.select(d.pending, snapshot=d.snapshot)).completed()
        == later.index()
    )
    graph.withdraw("plan")
    withdrawn = view(graph).review(c)
    assert withdrawn.removed == ("c", "b")
    assert withdrawn.pending == ("ask", "plan")
    with pytest.raises(ValueError):
        view(source("다른 여행")).review(c)
    with pytest.raises(ValueError):
        graph.focus(["plan"]).review(c)
    with pytest.raises(TypeError):
        later.review(old)


def test_interrupted_review_continues_in_detached_sqlite(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    db = source_dir / "run.sqlite3"
    graph = source()
    base = view(graph)
    first = view(graph).review(base.index())
    waiting = first.acknowledge(base.select(["ask"], snapshot=first.snapshot))
    expected = api.export_history(graph)
    one = api.save(graph, db)
    graph.record(graph.begin("a"), "다른 곳", evidence=["신규"])
    second = api.export_history(graph)
    two = api.save(graph, db)
    copy = tmp_path / "copy.sqlite3"
    shutil.copyfile(db, copy)
    source_dir.rename(tmp_path / "away")
    old = api.restore(copy, one)
    assert api.export_history(old) == expected
    assert old.state("a").current.evidence == ("이전 근거",)
    assert view(old).review(waiting) == waiting
    g = api.restore(copy, two)
    assert api.export_history(g) == second
    fresh = view(g)
    progress = fresh.review(waiting)
    assert progress.pending == ("plan", "ask", "a")
    part = fresh.select(progress.pending, snapshot=progress.snapshot)
    assert next(x for x in part.items if x.key == "a").current.evidence == ("신규",)
    finished = progress.acknowledge(part)
    assert finished.completed() == fresh.index()
    with pytest.raises(api.StaleResult):
        g.record(g.begin("plan"), "검토만", evidence=["임시"], focus=finished)
    assert api.export_history(g) == second
    g.record(g.begin("b"), "재변경", evidence=["다시"])
    changed = api.export_history(g)
    ticket = g.begin("plan")
    for guard in (part.checked_focus(fresh), finished):
        with pytest.raises(api.StaleResult):
            g.record(ticket, "옛 계획", evidence=["임시"], focus=guard)
        assert api.export_history(g) == changed
    newer = view(g)
    follow = newer.review(finished)
    again = newer.select(follow.pending, snapshot=follow.snapshot)
    g.record(ticket, "현재 계획", evidence=["확인"], focus=again.checked_focus(newer))
    assert g.state("plan").current.value == "현재 계획"
