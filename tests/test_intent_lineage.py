from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from intent_lineage import Lineage, StaleResult


def put(graph, key, value, source="fixture"):
    return graph.record(graph.begin(key), value, evidence=[source])


def snapshot(graph, *keys):
    return graph.history(), [graph.state(k) for k in keys]


def test_change_propagates_only_to_consumers_and_tracks_replacements():
    g = Lineage("project")
    for k, parents in (
        ("root", ()),
        ("left", ("root",)),
        ("right", ("root",)),
        ("other", ()),
        ("end", ("left", "right", "other")),
    ):
        g.set_goal(k, k, needs=parents)
        put(g, k, k)
    old = g.begin("end")
    first = g.state("end")
    count = len(g.history())
    assert g.set_goal("end", "end", needs=["other", "right", "left"]) == first.goal
    assert len(g.history()) == count
    g.set_goal("root", "changed")
    assert g.state("root").status == "stale"
    assert g.state("left").waiting_for == ("root",)
    assert g.state("end").waiting_for == ("left", "right")
    assert g.state("end").last == first.current
    assert g.state("other").current.id == dict(first.current.inputs)["other"]
    with pytest.raises(ValueError):
        g.begin("end")
    put(g, "root", "root")
    for k in ("left", "right"):
        assert g.state(k).changed_inputs == ("root",)
        put(g, k, k)
    assert g.state("end").changed_inputs == ("left", "right")
    assert g.state("end").status == "stale"
    before = snapshot(g, "root", "left", "right", "end")
    with pytest.raises(StaleResult):
        g.record(old, "end", evidence=["fixture"])
    assert snapshot(g, "root", "left", "right", "end") == before
    new = put(g, "end", "end")
    assert new.previous == first.current.id and new.id != first.current.id
    assert dict(new.inputs)["other"] == dict(first.current.inputs)["other"]


def test_same_value_new_source_and_a_return_to_the_first_source_are_distinct():
    g = Lineage("series")
    g.set_goal("raw", "raw data")
    g.set_goal("mean", "average", needs=["raw"])
    first = put(g, "raw", [3, 7], "a")
    mean = put(g, "mean", 5)
    old = g.begin("mean")
    second = put(g, "raw", [3, 7], "b")
    third = put(g, "raw", [3, 7], "a")
    assert len({first.id, second.id, third.id}) == 3
    assert g.state("mean").current is None and g.state("mean").last == mean
    with pytest.raises(StaleResult):
        g.record(old, 5, evidence=["fixture"])
    assert put(g, "mean", 5).inputs == (("raw", third.id),)


def test_snapshot_and_retries_are_independent_of_mutable_arguments():
    graph = Lineage("alpha")
    graph.set_goal("a", "input")
    ticket = graph.begin("a")
    payload = {"hours": [1, 2], "extra": False}
    refs = ["z", "a"]
    result = graph.record(ticket, payload, evidence=refs)
    payload["hours"].clear()
    refs.clear()
    result.value["hours"].clear()
    graph.set_goal("b", "total", needs=["a"])
    read = graph.begin("b")
    read.values["a"]["hours"].clear()
    assert read.values == {"a": {"hours": [1, 2], "extra": False}}
    assert result.evidence == ("a", "z")
    total = put(graph, "b", 3)
    for t in (ticket, graph.begin("a")):
        assert (
            graph.record(t, {"extra": False, "hours": [1, 2]}, evidence=["a", "z"])
            == result
        )
    assert graph.state("b").current == total and len(graph.history()) == 4


def test_old_goal_and_withdrawal_never_resurrect_results():
    g = Lineage("one")
    goal = g.set_goal("x", "A")
    ticket = g.begin("x")
    initial = put(g, "x", 1)
    g.set_goal("y", "copy", needs=["x"])
    put(g, "y", 1)
    g.set_goal("x", "B")
    assert g.set_goal("x", "A").id != goal.id
    assert g.state("x").current is None
    with pytest.raises(StaleResult):
        g.record(ticket, 1, evidence=["fixture"])
    middle = put(g, "x", 1)
    inactive = g.withdraw("x")
    assert g.withdraw("x") == inactive
    assert g.state("x").status == "withdrawn" and g.state("y").status == "blocked"
    with pytest.raises(ValueError):
        g.begin("x")
    with pytest.raises(ValueError):
        g.set_goal("z", "x", needs=["x"])
    resumed = g.set_goal("x", "A")
    assert resumed.previous == inactive.id and g.state("x").current is None
    final = put(g, "x", 1)
    assert len({initial.id, middle.id, final.id}) == 3
    assert g.state("y").status == "stale"


def test_adding_and_removing_dependencies_and_cycle_rejection():
    g = Lineage("dag")
    g.set_goal("a", "a")
    g.set_goal("b", "b", needs=["a"])
    g.set_goal("c", "c", needs=["b"])
    for k in "abc":
        put(g, k, 1)
    for bad in (["c"], ["a"], ["b", "b"], ["missing"]):
        before = snapshot(g, *"abc")
        with pytest.raises(ValueError):
            g.set_goal("a", "other", needs=bad)
        assert snapshot(g, *"abc") == before
    g.set_goal("b", "b")
    assert g.state("b").changed_inputs == ("a",)
    put(g, "b", 2)
    latest = put(g, "c", 2)
    put(g, "a", 3)
    assert g.state("c").current == latest
    g.set_goal("b", "b", needs=["a"])
    assert g.state("b").changed_inputs == ("a",)
    assert g.state("c").waiting_for == ("b",)


def test_concurrent_and_cross_project_submissions():
    g = Lineage("counter")
    other = Lineage("independent")
    for x in g, other:
        x.set_goal("task", "same")
    with pytest.raises(StaleResult):
        g.record(other.begin("task"), 1, evidence=["a"])
    sync = Barrier(2)

    def race(n):
        ticket = g.begin("task")
        sync.wait(timeout=5)
        try:
            return g.record(ticket, n, evidence=["data"])
        except StaleResult:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(race, [1, 2]))
    assert outcomes.count(None) == 1 and g.state("task").current in outcomes
    assert len(g.history()) == 2


@pytest.mark.parametrize(
    "value, evidence",
    [
        (1, []),
        (1, [""]),
        (1, ["a", "a"]),
        (1, "a"),
        (float("nan"), ["a"]),
        ({2: "two"}, ["a"]),
        ({"key": (1, 2)}, ["a"]),
    ],
)
def test_invalid_inputs_never_replace_a_current_result(value, evidence):
    g = Lineage("trial")
    g.set_goal("task", "test")
    put(g, "task", 1)
    before = snapshot(g, "task")
    with pytest.raises((TypeError, ValueError)):
        g.record(g.begin("task"), value, evidence=evidence)
    assert snapshot(g, "task") == before


def test_unpublished_ticket_does_not_survive_withdrawal_and_return():
    g = Lineage("retire")
    first = g.set_goal("x", "A")
    pending = g.begin("x")
    g.withdraw("x")
    assert g.set_goal("x", "A").id != first.id
    before = snapshot(g, "x")
    with pytest.raises(StaleResult):
        g.record(pending, True, evidence=["decision"])
    assert snapshot(g, "x") == before


def test_numeric_types_and_pending_parent_changes_are_visible():
    from enum import IntEnum

    class Code(IntEnum):
        ONE = 1

    g = Lineage("types")
    g.set_goal("x", "A")
    values = [put(g, "x", {"x": [v]}) for v in (1, True, 1.0)]
    assert len({v.id for v in values}) == 3
    with pytest.raises(TypeError):
        put(g, "x", {"x": [Code.ONE]})
    g.set_goal("new", "input")
    g.set_goal("x", "A", needs=["new"])
    assert g.state("x").waiting_for == g.state("x").changed_inputs == ("new",)


def test_retired_parent_can_be_detached_reactivated_and_reattached():
    g = Lineage("revisions")
    for key in ["a", "b"]:
        g.set_goal(key, key)
        put(g, key, 1)
    g.set_goal("use", "copy", needs=["a"])
    original = put(g, "use", 1)
    g.withdraw("a")
    g.set_goal("use", "copy", needs=["b"])
    second = put(g, "use", 1)
    g.set_goal("a", "a")
    put(g, "a", 1)
    assert g.state("use").current == second
    g.set_goal("use", "copy", needs=["a"])
    final = put(g, "use", 1)
    assert len({original.id, second.id, final.id}) == 3
    before = snapshot(g, "a", "b", "use")
    assert put(g, "use", 1) == final
    assert snapshot(g, "a", "b", "use") == before
