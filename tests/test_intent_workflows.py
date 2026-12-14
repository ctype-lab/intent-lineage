from examples.intent_workflows import code_change, schedule, statistics_change


def test_calendar():
    assert schedule() == {"rejected_hour": 11, "scheduled_hour": 13}


def test_code():
    assert code_change() == {
        "before": ["0:59", "1:0"],
        "after": ["0:59", "1:00"],
        "inputs_retained": True,
    }


def test_data():
    assert statistics_change() == {"mean": 20, "median": 7, "count_retained": True}
