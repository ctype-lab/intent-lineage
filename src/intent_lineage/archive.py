"""Explicit append-only SQLite saves for a single Lineage scope."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .history import Goal, Lineage, Result, _json
from .overview import Overview

FORMAT = "intent-lineage/1"


@dataclass(frozen=True, slots=True)
class Receipt:
    format: str
    scope: str
    count: int
    sha256: str


def _line(obj) -> bytes:
    return (_json(obj) + "\n").encode("utf-8")


def _event(event: Goal | Result) -> bytes:
    kind = "goal" if isinstance(event, Goal) else "result"
    return _line({"kind": kind, **asdict(event)})


def _snapshot(graph: Lineage) -> tuple[bytes, ...]:
    events = graph.history()
    header = _line({"format": FORMAT, "scope": graph.scope})
    return (header, *map(_event, events))


def export_history(graph: Lineage) -> bytes:
    """Canonical newline-delimited JSON with a header, including historical values."""
    return b"".join(_snapshot(graph))


def _editions(db, rows=None):
    """Exhaust this iterator to check the entire archive, including its tail."""
    events = db.execute("SELECT seq, body FROM events ORDER BY seq")
    seq, header = next(events, (None, None))
    if seq != 0 or type(header) is not bytes:
        raise ValueError("no header")
    meta = json.loads(header)
    if (
        not isinstance(meta, dict)
        or meta.get("format") != FORMAT
        or not isinstance(meta.get("scope"), str)
        or _line({"format": FORMAT, "scope": meta["scope"]}) != header
    ):
        raise ValueError("invalid history header")
    if rows is not None:
        rows.append(header)
    h = hashlib.sha256(header)
    done = -1
    expected_serial = 1
    for serial, count, checksum in db.execute(
        "SELECT serial, event_count, checksum FROM editions ORDER BY serial"
    ):
        if serial != expected_serial or type(count) is not int or count <= done:
            raise ValueError("invalid edition order")
        for i in range(max(1, done + 1), count + 1):
            seq, raw = next(events, (None, None))
            if seq != i or type(raw) is not bytes:
                raise ValueError("missing or invalid history row")
            h.update(raw)
            if rows is not None:
                rows.append(raw)
        if h.hexdigest() != checksum:
            raise ValueError("history checksum mismatch")
        yield Receipt(FORMAT, meta["scope"], count, checksum)
        done = count
        expected_serial += 1
    if done < 0 or next(events, None) is not None:
        raise ValueError("missing final edition")


def _inspect(db):
    rows = []
    receipts = list(_editions(db, rows))
    return rows, receipts


def _append(db, snapshot, receipt, start, serial):
    db.executemany(
        "INSERT INTO events VALUES (?,?)", enumerate(snapshot[start:], start)
    )
    db.execute(
        "INSERT INTO editions VALUES (?,?,?)", (serial, receipt.count, receipt.sha256)
    )
    if _inspect(db)[1][-1] != receipt:
        raise ValueError("stored edition differs from snapshot")


def save(graph: Lineage, path: Path | str) -> Receipt:
    """Capture before waiting for a writer. Reject divergent or truncated histories."""
    snapshot = _snapshot(graph)
    h = hashlib.sha256()
    for row in snapshot:
        h.update(row)
    receipt = Receipt(FORMAT, graph.scope, len(snapshot) - 1, h.hexdigest())
    target = Path(path).absolute()
    if not target.exists():
        with TemporaryDirectory(dir=target.parent) as folder:
            new = Path(folder) / "new.sqlite3"
            with closing(sqlite3.connect(new)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE events(seq INTEGER PRIMARY KEY, body BLOB NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE editions(serial INTEGER PRIMARY KEY, event_count INTEGER UNIQUE NOT NULL, checksum TEXT NOT NULL)"
                )
                _append(db, snapshot, receipt, 0, 1)
            try:
                os.link(new, target)
                return receipt
            except FileExistsError:
                pass
    with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows, editions = _inspect(db)
        if len(rows) > len(snapshot) or any(
            snapshot[i] != raw for i, raw in enumerate(rows)
        ):
            raise ValueError("history does not extend this archive")
        if len(rows) < len(snapshot):
            _append(db, snapshot, receipt, len(rows), len(editions) + 1)
    return receipt


@dataclass(frozen=True, slots=True)
class _ResultPosition:
    """Only the fields needed for dependency checks in a private replay."""

    id: str
    key: str
    inputs: tuple[tuple[str, str], ...]
    seq: int
    checksum: bytes

    def load(self, db) -> Result:
        row = db.execute(
            "SELECT body FROM events WHERE seq = ?", (self.seq,)
        ).fetchone()
        if row is None or hashlib.sha256(row[0]).digest() != self.checksum:
            raise ValueError("previous result changed")
        item = json.loads(row[0])
        return Result(
            self.id,
            self.key,
            item["goal_id"],
            self.inputs,
            item["previous"],
            tuple(item["evidence"]),
            item["data"],
        )


def _replay(selected, rows, *, overview_db=None):
    graph = Lineage(selected.scope)
    keep_history = overview_db is None
    previous = None
    i = 0
    for i, raw in enumerate(rows, start=1):
        try:
            item = json.loads(raw)
            key = item["key"]
            if item["kind"] == "goal":
                event = (
                    graph.withdraw(key)
                    if item["withdrawn"]
                    else graph.set_goal(key, item["description"], needs=item["needs"])
                )
            elif item["kind"] == "result":
                # Only a same-key, still-current result can be a duplicate.
                # Restore its exact contents before using normal record rules.
                old = graph._current.get(key)
                if isinstance(old, _ResultPosition):
                    graph._current[key] = graph._last[key] = (
                        previous
                        if previous is not None
                        and previous.key == key
                        and previous.id == old.id
                        else old.load(overview_db)
                    )
                event = graph.record(
                    graph.begin(key),
                    json.loads(item["data"]),
                    evidence=item["evidence"],
                )
            else:
                raise ValueError("unknown kind")
            if _event(event) != raw:
                raise ValueError("event did not reproduce")
            if len(graph._events) != (i if keep_history else 1):
                raise ValueError("repeated history event")
            if not keep_history:
                # Only this private temporary graph may drop replayed events.
                graph._events.clear()
                if isinstance(event, Result):
                    previous = event
                    graph._current[key] = graph._last[key] = _ResultPosition(
                        event.id, key, event.inputs, i, hashlib.sha256(raw).digest()
                    )
        except (TypeError, KeyError, ValueError) as exc:
            raise ValueError(f"invalid history event {i}") from exc
    if i != selected.count:
        raise ValueError("unexpected event count")
    return graph if keep_history else graph.overview()


def restore(path: Path | str, receipt: Receipt | None = None) -> Lineage:
    """Rebuild one saved edition from a consistent read transaction."""
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("BEGIN")
        rows, editions = _inspect(db)
    selected = editions[-1] if receipt is None else receipt
    if (
        type(selected) is not Receipt
        or type(selected.count) is not int
        or selected not in editions
    ):
        raise ValueError("unknown receipt")
    return _replay(selected, (rows[i] for i in range(1, selected.count + 1)))


def read_overview(path: Path | str, receipt: Receipt | None = None) -> Overview:
    """Check the entire archive and read one edition without retaining its log."""
    if receipt is not None and (
        type(receipt) is not Receipt or type(receipt.count) is not int
    ):
        raise ValueError("unknown receipt")
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("BEGIN")
        selected = None
        for edition in _editions(db):
            if receipt is None or receipt == edition:
                selected = edition
        if selected is None:
            raise ValueError("unknown receipt")
        cursor = db.execute(
            "SELECT body FROM events WHERE seq > 0 AND seq <= ? ORDER BY seq",
            (selected.count,),
        )
        return _replay(selected, (row[0] for row in cursor), overview_db=db)
