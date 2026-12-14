"""Explicit append-only SQLite saves for a single Lineage scope."""

import hashlib
import json
import os
import re
import sqlite3
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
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


@dataclass(frozen=True, slots=True)
class Entry:
    """One original event and its status at a particular saved edition."""

    receipt: Receipt
    position: int
    event: Goal | Result
    is_current: bool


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


def _editions(db, visit=None):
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
    if visit is not None:
        visit(0, header)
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
            if visit is not None:
                visit(i, raw)
        if h.hexdigest() != checksum:
            raise ValueError("history checksum mismatch")
        yield Receipt(FORMAT, meta["scope"], count, checksum)
        done = count
        expected_serial += 1
    if done < 0 or next(events, None) is not None:
        raise ValueError("missing final edition")


def _extension(db, snapshot):
    matches = True

    def compare(seq, raw):
        nonlocal matches
        if seq >= len(snapshot) or snapshot[seq] != raw:
            matches = False

    # Complete checksum and ordering checks even after a prefix mismatch.
    for serial, edition in enumerate(_editions(db, compare), 1):
        pass
    if not matches:
        raise ValueError("history does not extend this archive")
    return edition.count + 1, serial + 1


def _append(db, snapshot, receipt, start, serial):
    db.executemany(
        "INSERT INTO events VALUES (?,?)", enumerate(snapshot[start:], start)
    )
    db.execute(
        "INSERT INTO editions VALUES (?,?,?)", (serial, receipt.count, receipt.sha256)
    )
    for latest in _editions(db):
        pass
    if latest != receipt:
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
        start, serial = _extension(db, snapshot)
        if start < len(snapshot):
            _append(db, snapshot, receipt, start, serial)
    return receipt


def _output_hash(data: str, refs: tuple[str, ...]) -> int:
    # Local inequality test only. A hit still requires exact content comparison.
    return hash((data, refs))


@dataclass(frozen=True, slots=True)
class _ResultPosition:
    """Only the fields needed for dependency checks in a private replay."""

    id: str
    key: str
    inputs: tuple[tuple[str, str], ...]
    seq: int
    checksum: bytes
    output_hash: int
    db: sqlite3.Connection

    def _matching_result(self, data: str, refs: tuple[str, ...]) -> Result | None:
        if self.output_hash != _output_hash(data, refs):
            return None
        return self.load(self.db)._matching_result(data, refs)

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


def _replay(selected, rows, *, overview_db=None, requested=None, index=None):
    graph = Lineage(selected.scope)
    keep_history = overview_db is None
    found = {}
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
                if previous is not None and previous.key == key:
                    old = graph._current.get(key)
                    if old is not None and old.id == previous.id:
                        graph._current[key] = graph._last[key] = previous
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
            if requested is not None and event.id in requested:
                if event.id in found:
                    raise ValueError("ambiguous event ID")
                found[event.id] = (i, event)
            if not keep_history:
                # Only this private temporary graph may drop replayed events.
                graph._events.clear()
                if isinstance(event, Result):
                    previous = event
                    graph._current[key] = graph._last[key] = _ResultPosition(
                        event.id,
                        key,
                        event.inputs,
                        i,
                        hashlib.sha256(raw).digest(),
                        _output_hash(event.data, event.evidence),
                        overview_db,
                    )
        except (TypeError, KeyError, ValueError) as exc:
            raise ValueError(f"invalid history event {i}") from exc
        if index is not None:
            index(i, event.id, raw)
    if i != selected.count:
        raise ValueError("unexpected event count")
    if keep_history:
        return graph
    if index is not None:
        active = {g.id for g in graph._goals.values() if not g.withdrawn}
        active.update(r.id for r in graph._current.values())
        return frozenset(active)
    if requested is None:
        return graph.overview()
    if len(found) != len(requested):
        raise KeyError("event not found in this edition")
    entries = []
    for token in requested:
        position, event = found[token]
        if isinstance(event, Goal):
            current = not event.withdrawn and graph._goals[event.key].id == token
        else:
            active = graph._current.get(event.key)
            current = active is not None and active.id == token
        entries.append(Entry(selected, position, event, current))
    return tuple(entries)


def restore(path: Path | str, receipt: Receipt | None = None) -> Lineage:
    """Rebuild one saved edition from a consistent read transaction."""
    valid = type(receipt) is Receipt and type(receipt.count) is int
    rows = deque()

    def retain(seq, raw):
        if seq and (receipt is None or (valid and seq <= receipt.count)):
            rows.append(raw)

    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("BEGIN")
        selected = None
        for edition in _editions(db, retain):
            if receipt is None or (valid and edition == receipt):
                selected = edition
    if selected is None:
        raise ValueError("unknown receipt")
    return _replay(selected, (rows.popleft() for _ in range(len(rows))))


def read_overview(path: Path | str, receipt: Receipt | None = None) -> Overview:
    """Check the entire archive and read one edition without retaining its log."""
    return _read(path, receipt, None)


def read_entries(
    path: Path | str, receipt: Receipt, event_ids: Iterable[str]
) -> tuple[Entry, ...]:
    """Read exact IDs in request order. A missing event raises KeyError."""
    if type(receipt) is not Receipt:
        raise ValueError("a saved receipt is required")
    return _read(path, receipt, _requested_ids(event_ids))


def _requested_ids(event_ids):
    if isinstance(event_ids, (str, bytes)):
        raise TypeError("expected separate event IDs")
    requested = {}
    for token in event_ids:
        if type(token) is not str or not re.fullmatch("[a-f0-9]{64}", token):
            raise ValueError("expected a complete event ID")
        if token in requested:
            raise ValueError("duplicate event ID")
        requested[token] = None
    if not requested:
        raise ValueError("at least one event ID is required")
    return requested


def _read(path, receipt, requested, *, index=None):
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
        return _replay(
            selected,
            (row[0] for row in cursor),
            overview_db=db,
            requested=requested,
            index=index,
        )


def _fingerprint(key, position, raw):
    # Bind rows to one verified copy. Keep the per-copy key out of SQLite.
    h = hashlib.blake2b(position.to_bytes(8, "big"), key=key, digest_size=32)
    h.update(raw)
    return h.digest()


def _indexed_entry(db, receipt, current, token, key):
    row = db.execute(
        "SELECT position, body, checksum FROM originals WHERE token = ?", (token,)
    ).fetchone()
    if row is None:
        raise KeyError("event not found in this edition")
    position, raw, checksum = row
    if (
        not 1 <= position <= receipt.count
        or _fingerprint(key, position, raw) != checksum
    ):
        raise ValueError("temporary entry changed")
    item = json.loads(raw)
    if item["id"] != token:
        raise ValueError("temporary entry ID mismatch")
    if item.pop("kind") == "goal":
        item["needs"] = tuple(item["needs"])
        event = Goal(**item)
    else:
        item["inputs"] = tuple(map(tuple, item["inputs"]))
        item["evidence"] = tuple(item["evidence"])
        event = Result(**item)
    if _event(event) != raw:
        raise ValueError("temporary entry did not reproduce")
    return Entry(receipt, position, event, token in current)


@contextmanager
def open_entries(
    path: Path | str, receipt: Receipt
) -> Iterator[Callable[[Iterable[str]], tuple[Entry, ...]]]:
    """Check once and query a private temporary copy on the calling thread.

    The default temporary filesystem may be RAM-backed. The source is closed
    before yielding. Duplicate event IDs anywhere in the edition are rejected.
    Use read_entries instead for one request or to avoid the temporary copy.
    """
    if type(receipt) is not Receipt:
        raise ValueError("a saved receipt is required")
    with (
        TemporaryDirectory() as folder,
        closing(sqlite3.connect(Path(folder) / "entries.sqlite3")) as index,
    ):
        key = os.urandom(32)

        def store(position, token, raw):
            row = (position, token, raw, _fingerprint(key, position, raw))
            try:
                index.execute("INSERT INTO originals VALUES (?, ?, ?, ?)", row)
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise
                raise ValueError(f"invalid history event {position}") from exc

        with index:
            index.execute(
                "CREATE TABLE originals(position INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, "
                "body BLOB NOT NULL, checksum BLOB NOT NULL)"
            )
            current = _read(path, receipt, None, index=store)
        index.execute("PRAGMA query_only = ON")

        def lookup(event_ids: Iterable[str]) -> tuple[Entry, ...]:
            if current is None:
                raise ValueError("entry lookup is closed")
            return tuple(
                _indexed_entry(index, receipt, current, token, key)
                for token in _requested_ids(event_ids)
            )

        try:
            yield lookup
        finally:
            current = None
            key = None
