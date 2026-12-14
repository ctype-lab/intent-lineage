"""A fixed, read-only index of work, with byte-limited JSON pages."""

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .history import State


class PageTooSmall(ValueError):
    """Even the minimum page at this position exceeds the requested limit."""

    def __init__(self, required: int):
        self.required = required
        super().__init__(f"page requires at least {required} bytes")


@dataclass(frozen=True, slots=True)
class TaskRow:
    key: str
    status: str
    goal_id: str
    current_id: str | None
    waiting: int
    changed: int


@dataclass(frozen=True, slots=True)
class Page:
    data: bytes
    next_offset: int | None


def _encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class Overview:
    scope: str
    rows: tuple[TaskRow, ...]
    counts: tuple[tuple[str, int], ...]

    @classmethod
    def _capture(cls, scope: str, states: Iterable["State"]) -> "Overview":
        counts = {"ready": 0, "current": 0, "blocked": 0, "stale": 0, "withdrawn": 0}
        rows = []
        for state in states:
            counts[state.status] += 1
            if state.status != "withdrawn":
                rows.append(
                    TaskRow(
                        state.goal.key,
                        state.status,
                        state.goal.id,
                        state.current.id if state.current else None,
                        len(state.waiting_for),
                        len(state.changed_inputs),
                    )
                )
        rows.sort(key=lambda row: row.key)
        return cls(scope, tuple(rows), tuple(counts.items()))

    def page(self, *, max_bytes: int, offset: int = 0) -> Page:
        """Return whole rows. Use next_offset only with this same overview."""
        total = len(self.rows)
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        if type(offset) is not int or not 0 <= offset < max(total, 1):
            raise ValueError("offset must identify a row or start an empty list")

        meta = _encode(
            {
                "scope": self.scope,
                "counts": dict(self.counts),
                "total": total,
                "start": offset,
            }
        )
        head = meta[:-1] + b',"rows":['

        def tail(stop):
            return b'],"stop":' + str(stop).encode("ascii") + b"}"

        stop = offset
        body = bytearray(head)
        if not total and len(head) + len(tail(0)) > max_bytes:
            raise PageTooSmall(len(head) + len(tail(0)))
        while stop < total:
            row = _encode(asdict(self.rows[stop]))
            separator = b"," if stop > offset else b""
            required = len(body) + len(separator) + len(row) + len(tail(stop + 1))
            if required > max_bytes:
                if stop == offset:
                    raise PageTooSmall(required)
                break
            body.extend(separator)
            body.extend(row)
            stop += 1
        body.extend(tail(stop))
        return Page(bytes(body), stop if stop < total else None)
