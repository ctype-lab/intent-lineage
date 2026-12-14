"""Three independent clients of intent_lineage. Only built-in example data."""

import csv
import json
import statistics
import subprocess
import sys
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from intent_lineage import Lineage, StaleResult


def schedule():
    g = Lineage("calendar")
    for name, hours in (("team", [9, 11, 13]), ("room", [10, 11, 13])):
        g.set_goal(name, "Available hours")
        g.record(g.begin(name), hours, evidence=[name + "-v1"])
    g.set_goal("meeting", "Earliest shared hour", needs=["team", "room"])

    def choose(ticket):
        available = ticket.values
        return min(set(available["team"]) & set(available["room"]))

    earlier = g.begin("meeting")
    proposed = choose(earlier)
    g.record(g.begin("team"), [9, 13], evidence=["team-v2"])
    try:
        g.record(earlier, proposed, evidence=["intersection"])
    except StaleResult:
        pass
    else:
        raise AssertionError("accepted an outdated meeting time")
    now = g.begin("meeting")
    scheduled = g.record(now, choose(now), evidence=["intersection"])
    return {"rejected_hour": proposed, "scheduled_hour": scheduled.value}


def code_change():
    g = Lineage("format-duration")
    g.set_goal("code", "Format elapsed seconds as minutes:seconds")
    g.set_goal("tests", "Check two boundary values", needs=["code"])
    g.set_goal("inputs", "Preserve test inputs")
    cases = g.record(g.begin("inputs"), [59, 60], evidence=["boundary-cases"])
    g.set_goal("tests", "Check two boundary values", needs=["code", "inputs"])
    outputs = []
    # Only the two local literals below are run. No external source is loaded.
    with TemporaryDirectory() as tmp:
        file = Path(tmp) / "duration.py"
        for version, fmt in enumerate(("d", "02d"), 1):
            code = (
                "import sys\n"
                "for raw in sys.argv[1:]:\n"
                "    minutes, seconds = divmod(int(raw), 60)\n"
                "    print(f'{minutes}:{seconds:" + fmt + "}')\n"
            )
            g.record(g.begin("code"), code, evidence=[f"revision-{version}"])
            if version == 2 and g.state("tests").status != "stale":
                raise AssertionError("the old test result survived the change")
            ticket = g.begin("tests")
            data = ticket.values
            file.write_text(data["code"], encoding="utf-8")
            actual = subprocess.check_output(
                [sys.executable, "-I", str(file), *map(str, data["inputs"])],
                text=True,
                timeout=5,
            ).splitlines()
            result = g.record(ticket, actual, evidence=["python-output"])
            outputs.append(result.value)
    return {
        "before": outputs[0],
        "after": outputs[1],
        "inputs_retained": g.state("inputs").current == cases,
    }


def statistics_change():
    g = Lineage("delivery-times")
    data = list(csv.DictReader(StringIO("minutes\n5\n7\n48\n")))
    g.set_goal("sample", "Collect durations in minutes")
    g.record(
        g.begin("sample"),
        [int(r["minutes"]) for r in data],
        evidence=["observations-1"],
    )
    g.set_goal("count", "Count observations", needs=["sample"])
    counter = g.begin("count")
    saved = g.record(counter, len(counter.values["sample"]), evidence=["count"])
    results = []
    for fn in (statistics.mean, statistics.median):
        g.set_goal("summary", fn.__name__, needs=["sample"])
        ticket = g.begin("summary")
        result = g.record(ticket, fn(ticket.values["sample"]), evidence=[fn.__name__])
        results.append(result.value)
    return {
        "mean": results[0],
        "median": results[1],
        "count_retained": g.state("count").current == saved,
    }


if __name__ == "__main__":
    print(
        json.dumps(
            {"calendar": schedule(), "code": code_change(), "data": statistics_change()}
        )
    )
