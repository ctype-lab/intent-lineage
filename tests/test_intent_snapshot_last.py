import json
import shutil
from hashlib import sha256

import pytest

import intent_lineage as api


def setup():
    g = api.Lineage('🌿"snapshot":true')
    g.set_goal("snapshot", '설명 "snapshot"')
    g.record(g.begin("snapshot"), {"snapshot": '한글🌞"\n'}, evidence=["참조"])
    g.set_goal("b", "옛 값")
    g.record(g.begin("b"), None, evidence=["값 없음"])
    g.set_goal("c", "검토", needs=["b"])
    return g


def views(g):
    focus = g.focus(["b", "snapshot", "c"])
    return focus, focus.select(focus.roots, snapshot=focus.snapshot)


def test_equal_cost_and_json_at_every_byte_limit():
    # Captured from the public 0.8.0 release wheel.
    digests = (
        "37961909f859a607b01618e3817fb0450eb701839220393f634f0c9a071e83b1",
        "33b7b4bbdfd7cfe4b1c8c62ebb742d657b0f52af6929e41c8ecda43a5ed9a74d",
    )
    for view, digest in zip(views(setup()), digests, strict=True):
        before = view.render(limit=10**4)
        assert sha256(before.encode()).hexdigest() == digest
        assert before == view.render(limit=10**4, snapshot_last=False)
        assert list(json.loads(before))[-1] == "rows"
        with pytest.raises(api.FocusTooSmall) as e:
            view.render(limit=1)
        with pytest.raises(api.FocusTooSmall) as f:
            view.render(limit=e.value.required - 1, snapshot_last=True)
        assert e.value.required == f.value.required
        for limit in range(e.value.required, len(before.encode()) + 1):
            text = view.render(limit=limit)
            other = view.render(limit=limit, snapshot_last=True)
            assert len(text.encode()) == len(other.encode()) <= limit
            assert json.loads(text) == json.loads(other)
            assert list(json.loads(other))[-1] == "snapshot"
            keys = [key for key, _ in json.loads(other, object_pairs_hook=list)]
            assert keys.count("snapshot") == 1
        for invalid in (0, 1, None, "yes", []):
            with pytest.raises(TypeError):
                view.render(limit=10**4, snapshot_last=invalid)


def test_measure_uses_final_order_including_mandatory_body():
    def cost(text):
        parsed = json.loads(text)
        return len(text.encode()) + 1000 * (list(parsed)[-1] == "snapshot")

    for v in views(setup()):
        with pytest.raises(api.FocusTooSmall) as e:
            v.render(limit=1, measure=cost)
        with pytest.raises(api.FocusTooSmall) as f:
            v.render(limit=e.value.required, measure=cost, snapshot_last=True)
        assert f.value.required == e.value.required + 1000
        body = v.render(limit=f.value.required, measure=cost, snapshot_last=True)
        assert cost(body) == f.value.required
        assert [r["result"] for r in json.loads(body)["rows"]] == [
            "omitted",
            "none",
            "omitted",
        ]
        front = v.render(limit=f.value.required, measure=cost)
        assert [r["result"] for r in json.loads(front)["rows"]] == [
            "inline",
            "none",
            "inline",
        ]


def test_reordered_selection_and_real_reopened_receipt(tmp_path):
    g = setup()
    old, part = views(g)
    raw = api.export_history(g)
    path = tmp_path / "live.sqlite3"
    first = api.save(g, path)
    selected = part.render(limit=4096, snapshot_last=True)
    g.record(g.begin("c"), "일정", evidence=["검토"], focus=part.checked_focus(old))
    second = api.save(g, path)
    current = api.export_history(g)
    copy = tmp_path / "copy.sqlite3"
    shutil.copyfile(path, copy)
    path.rename(tmp_path / "moved.sqlite3")
    prior = api.restore(copy, first)
    now = api.restore(copy, second)
    assert api.export_history(prior) == raw
    assert api.export_history(now) == current
    reopened, again = views(prior)
    assert (
        reopened.snapshot
        == "7a53ecdb2c5dcec7dc9562d7713a848b938fa6c4f4f9c42928a07d7018c4a0b3"
    )
    assert (
        sha256(raw).hexdigest()
        == "ff4e11784e9c3c79808352c6ba332fe9863f77f41226b2469ef021fb534f81d5"
    )
    assert again.render(limit=4096, snapshot_last=True) == selected
    assert reopened.snapshot == json.loads(selected)["snapshot"] == old.snapshot
    assert prior.state("snapshot").current.evidence == ("참조",)
    assert now.state("c").current.evidence == ("검토",)
    with pytest.raises(api.StaleResult):
        part.checked_focus(views(now)[0])
    assert api.export_history(now) == current
