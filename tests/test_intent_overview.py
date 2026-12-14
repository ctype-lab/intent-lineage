import json
import shutil
from dataclasses import FrozenInstanceError

import pytest

from intent_lineage import Lineage, PageTooSmall, export_history, restore, save


def test_current_rows_and_tallies():
    g = Lineage("공통")
    g.set_goal("a", "private goal")
    g.set_goal("b", "sum", needs=["a"])
    g.set_goal("c", "new")
    g.set_goal("d", "old")
    g.set_goal("e", "missing", needs=["d"])
    g.record(g.begin("a"), 1, evidence=["first"])
    old = g.record(g.begin("b"), 1, evidence=["private evidence"])
    current = g.record(g.begin("a"), "private value", evidence=["second"])
    g.withdraw("d")
    before = g.history()
    view = g.overview()
    page = view.page(max_bytes=2048)
    raw = json.loads(page.data)
    assert page.next_offset is None
    assert raw["scope"] == "공통"
    assert (raw["start"], raw["stop"], raw["total"]) == (0, 4, 4)
    assert raw["counts"] == {
        "current": 1,
        "stale": 1,
        "ready": 1,
        "blocked": 1,
        "withdrawn": 1,
    }
    assert [r["key"] for r in raw["rows"]] == list("abce")
    assert [r["status"] for r in raw["rows"]] == [
        "current",
        "stale",
        "ready",
        "blocked",
    ]
    assert [r["current_id"] for r in raw["rows"]] == [current.id, None, None, None]
    assert [r["changed"] for r in raw["rows"]] == [0, 1, 0, 0]
    assert [r["waiting"] for r in raw["rows"]] == [0, 0, 0, 1]
    assert b"private" not in page.data and old.id.encode() not in page.data
    assert before == g.history()
    with pytest.raises(FrozenInstanceError):
        view.rows[0].status = "ready"


@pytest.mark.parametrize("key", [None, '입력\n"표"\t🌱', "a" * 4096, "가\u2028나"])
def test_exact_wire_boundary(key):
    g = Lineage("메모")
    if key:
        g.set_goal(key, "first")
    view = g.overview()
    data = view.page(max_bytes=65536).data
    size = len(data)
    assert view.page(max_bytes=size).data == data
    assert [r["key"] for r in json.loads(data)["rows"]] == ([key] if key else [])
    assert b"\n" not in data
    with pytest.raises(PageTooSmall) as exc:
        view.page(max_bytes=size - 1)
    assert exc.value.required == size


def test_later_oversized_row_cannot_disappear():
    g = Lineage("test")
    g.set_goal("a", "first")
    g.set_goal("z" * 2048, "second")
    v = g.overview()
    page = v.page(max_bytes=512)
    assert page.next_offset == 1
    with pytest.raises(PageTooSmall) as exc:
        v.page(offset=1, max_bytes=512)
    with pytest.raises(PageTooSmall):
        v.page(offset=1, max_bytes=exc.value.required - 1)
    last = v.page(offset=1, max_bytes=exc.value.required)
    assert last.next_offset is None and json.loads(last.data)["stop"] == 2
    for bad in (-1, True, 0.5, None, 2):
        with pytest.raises(ValueError):
            v.page(max_bytes=512, offset=bad)
    for bad in (0, -1, False, 0.5, None):
        with pytest.raises(ValueError):
            v.page(max_bytes=bad)


def test_pinned_edition_after_reordering_and_reopen(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    db = folder / "run.sqlite3"
    g = Lineage("calendar")
    keys = [f"회의-{i:02}" for i in range(25)]
    for key in reversed(keys):
        g.set_goal(key, "시간")
    first = g.record(g.begin(keys[0]), 9, evidence=["calendar-one"])
    raw = export_history(g)
    ticket = save(g, db)
    view = g.overview()

    def read_all(v):
        result, seen, offset = [], [], 0
        while offset is not None:
            page = v.page(max_bytes=512, offset=offset)
            assert len(page.data) <= 512
            body = json.loads(page.data)
            assert body["start"] == len(seen)
            assert body["total"] == len(keys)
            assert body["rows"]
            seen.extend(r["key"] for r in body["rows"])
            assert body["stop"] == len(seen)
            assert page.next_offset == (len(seen) if len(seen) < len(keys) else None)
            offset = page.next_offset
            result.append(page.data)
        assert seen == keys
        return result

    pages = read_all(view)
    assert len(pages) > 1
    g.set_goal("0", "다른 일정")
    g.withdraw(keys[-1])
    g.record(g.begin(keys[0]), 9, evidence=["calendar-two"])
    save(g, db)
    assert export_history(g).startswith(raw)
    assert read_all(view) == pages
    assert g.overview().page(max_bytes=512).data != pages[0]
    copy = tmp_path / "backup.sqlite3"
    shutil.copyfile(db, copy)
    folder.rename(tmp_path / "aside")
    old = restore(copy, ticket)
    assert export_history(old) == raw
    assert old.state(keys[0]).current == first
    assert read_all(old.overview()) == pages


def test_withdrawn_only_and_reopened():
    g = Lineage("work")
    g.set_goal("a", "first")
    g.withdraw("a")
    v = g.overview()
    data = json.loads(v.page(max_bytes=512).data)
    assert data["counts"]["withdrawn"] == 1
    assert data["total"] == 0 and not data["rows"]
    goal = g.set_goal("a", "second")
    assert g.overview().rows[0].goal_id == goal.id
    assert not v.rows


@pytest.mark.parametrize("invalid", ["\ud800", "\ud83d\ude00"])
def test_no_lossy_json_keys(invalid):
    g = Lineage("names")
    g.set_goal("😀", "first")
    with pytest.raises(ValueError):
        g.set_goal(invalid, "second")
        g.overview().page(max_bytes=1024)
    with pytest.raises(ValueError):
        Lineage(invalid).overview().page(max_bytes=1024)
