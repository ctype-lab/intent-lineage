import shutil

import pytest

from intent_lineage import Lineage, export_history, restore, save


@pytest.mark.parametrize("bad", [chr(0xD800), chr(0xDFFF), "\ud83d\ude00"])
def test_surrogates_never_become_history(tmp_path, bad):
    g = Lineage("일정")
    g.set_goal("😀", "calendar")
    g.set_goal("next", "next day", needs=["😀"])
    current = g.record(g.begin("😀"), 9, evidence=["original"])
    raw = export_history(g)
    path = tmp_path / "original.sqlite3"
    receipt = save(g, path)
    before = path.read_bytes()
    ticket = g.begin("😀")
    cases = (
        lambda: Lineage(bad),
        lambda: g.set_goal(bad, "calendar"),
        lambda: g.set_goal("😀", bad),
        lambda: g.set_goal("next", "next day", needs=[bad]),
        lambda: g.record(ticket, 10, evidence=[bad]),
        lambda: g.record(ticket, [{"name": [bad]}], evidence=["new"]),
        lambda: g.record(ticket, {"😀": 1, bad: 2}, evidence=["new"]),
        lambda: g.record(ticket, [{"x": {"😀": 1, bad: 2}}], evidence=["new"]),
    )
    for action in cases:
        with pytest.raises(ValueError):
            action()
        assert export_history(g) == raw
        assert g.state("😀").current == current
        assert save(g, path) == receipt
        assert path.read_bytes() == before
    copy = tmp_path / "backup.sqlite3"
    shutil.copyfile(path, copy)
    path.rename(tmp_path / "aside")
    recovered = restore(copy, receipt)
    assert export_history(recovered) == raw
    assert recovered.state("😀").current == current
    assert g.record(ticket, 11, evidence=["later"]).value == 11


def test_valid_forms_keep_original_identity(tmp_path):
    g = Lineage("일정😀")
    names = ["😀", "é", "e\u0301", "회의\n일정"]
    values = [{key: ["", "🌿", "\x00"]} for key in names]
    for name, payload in zip(names, values, strict=True):
        g.set_goal(name, "시간 확인")
        g.record(g.begin(name), payload, evidence=[name])
    raw = export_history(g)
    path = tmp_path / "original.sqlite3"
    receipt = save(g, path)
    other = tmp_path / "separate"
    other.mkdir()
    copy = other / "backup.sqlite3"
    shutil.copyfile(path, copy)
    path.rename(tmp_path / "aside")
    restored = restore(copy, receipt)
    assert export_history(restored) == raw
    assert [row.key for row in restored.overview().rows] == sorted(names)
    for key, expected in zip(names, values, strict=True):
        result = restored.state(key).current
        assert result.value == expected and result.evidence == (key,)
