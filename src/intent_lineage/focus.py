"""Read the current, explicitly linked part of a project within a text budget."""

import hashlib
import json
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .history import Result, State


class FocusTooSmall(ValueError):
    """The mandatory instructions and status rows alone exceeded the limit."""

    def __init__(self, required: int):
        self.required = required
        super().__init__(f"mandatory focus costs {required}")


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _display(data: str) -> str:
    """Unescape Unicode in Result.data without reparsing nested structures."""
    if "\\u" not in data:
        return data
    decoder = json.JSONDecoder()
    parts = []
    end = 0
    while (start := data.find('"', end)) >= 0:
        parts.append(data[end:start])
        value, end = decoder.raw_decode(data, start)
        parts.append(_json(value))
    parts.append(data[end:])
    return "".join(parts)


_Version = tuple[str, str | None, str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class _Row:
    key: str
    goal_id: str
    status: str
    description: str | None
    needs: tuple[str, ...]
    waiting: tuple[str, ...]
    last_id: str | None
    current: "Result | None"

    def _version(self) -> _Version:
        return self.goal_id, self.last_id, self.status, self.waiting

    def _render(self, inline: bool) -> str:
        fields = {
            "key": self.key,
            "status": self.status,
            "description": self.description,
            "needs": self.needs,
            "waiting": self.waiting,
        }
        return _result_text(fields, self.current, inline)


def _result_text(fields: dict, result: "Result | None", inline: bool) -> str:
    fields["result"] = "none" if result is None else "inline" if inline else "omitted"
    if result is None or not inline:
        return _json(fields)
    fields["evidence"] = result.evidence
    return _json(fields)[:-1] + ',"value":' + _display(result.data) + "}"


@dataclass(frozen=True, slots=True)
class SelectedTask:
    """Current information for one task. Only roots can be recorded with this focus."""

    key: str
    goal_id: str
    status: str
    description: str | None
    needs: tuple[str, ...]
    waiting: tuple[str, ...]
    current: "Result | None"
    root: bool
    waiting_outside: int

    def _render(self, inline: bool) -> str:
        fields = {
            "key": self.key,
            "root": self.root,
            "status": self.status,
            "description": self.description,
            "needs_count": len(self.needs),
            "waiting_count": len(self.waiting),
            "waiting_outside": self.waiting_outside,
        }
        return _result_text(fields, self.current, inline)


@dataclass(frozen=True, slots=True)
class Selection:
    """Partial read, including omission counts only within the original focus."""

    scope: str
    snapshot: str
    items: tuple[SelectedTask, ...]
    omitted_roots: tuple[tuple[str, int], ...]
    omitted_inputs: tuple[tuple[str, int], ...]

    def checked_focus(self, original: "Focus") -> "Focus":
        """Pair this read with its full snapshot for record(..., focus=...)."""
        from .history import StaleResult

        if type(original) is not Focus:
            raise TypeError("expected a full Focus")
        if self.scope != original.scope or self.snapshot != original.snapshot:
            raise StaleResult("different focus snapshot")
        return original

    def render(
        self,
        *,
        limit: int,
        measure: Callable[[str], int] = _size,
        snapshot_last: bool = False,
    ) -> str:
        """Show selected tasks with dependency counts. See Focus.render for layout."""
        meta = {
            "kind": "selection",
            "scope": self.scope,
            "snapshot": self.snapshot,
            "omitted_roots": dict(self.omitted_roots),
            "omitted_inputs": dict(self.omitted_inputs),
        }
        return _render(meta, self.items, limit, measure, snapshot_last)


@dataclass(frozen=True, slots=True)
class FocusIndex:
    """In-memory comparison baseline, retaining keys and revisions without results."""

    scope: str
    roots: tuple[str, ...]
    snapshot: str
    _versions: tuple[tuple[str, _Version], ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class FocusChanges:
    """Endpoint differences within one focus. Removed keys may still exist elsewhere.

    Skip select() for empty review_keys. Advance the baseline from the same
    reviewed Focus only after handling all required changes, including removals.
    """

    baseline: str
    snapshot: str
    added: tuple[str, ...]
    updated: tuple[str, ...]
    removed: tuple[str, ...]
    open_roots: tuple[str, ...]

    @property
    def review_keys(self) -> tuple[str, ...]:
        """Unfinished roots followed by additions and updates, once each."""
        return tuple(dict.fromkeys(self.open_roots + self.added + self.updated))


@dataclass(frozen=True, slots=True)
class FocusReview:
    """Unacknowledged keys at the latest observed snapshot, without task payloads.

    Keep this object across interruptions and pass it to the next Focus.review().
    Acknowledging a read conveys no permission to record a result.
    """

    _index: FocusIndex = field(repr=False)
    pending: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def snapshot(self) -> str:
        return self._index.snapshot

    def acknowledge(self, selection: Selection) -> "FocusReview":
        """Call after reviewing every selected task, including any omitted values needed."""
        from .history import StaleResult

        if type(selection) is not Selection:
            raise TypeError("expected a Selection")
        if selection.snapshot != self.snapshot or selection.scope != self._index.scope:
            raise StaleResult("different review snapshot")
        keys = {item.key for item in selection.items}
        if (
            not keys
            or len(keys) != len(selection.items)
            or not keys.issubset(self.pending)
        ):
            raise ValueError("expected pending review keys")
        return replace(self, pending=tuple(k for k in self.pending if k not in keys))

    def acknowledge_removed(
        self, keys: Iterable[str], *, snapshot: str
    ) -> "FocusReview":
        """Confirm observed departures from this focus, independently of current reads."""
        from .history import StaleResult, _names

        if snapshot != self.snapshot:
            raise StaleResult("different review snapshot")
        done = set(_names(keys))
        if not done or not done.issubset(self.removed):
            raise ValueError("expected removed review keys")
        return replace(self, removed=tuple(k for k in self.removed if k not in done))

    def completed(self) -> FocusIndex:
        """Return a new comparison baseline only after both lists were reviewed."""
        if self.pending or self.removed:
            raise ValueError("unfinished review")
        return self._index


@dataclass(frozen=True, slots=True)
class Focus:
    """A fixed view. Resolve omitted results on this instance using the printed digest."""

    scope: str
    roots: tuple[str, ...]
    snapshot: str
    _rows: tuple[_Row, ...] = field(repr=False)

    @classmethod
    def _capture(
        cls, scope: str, roots: tuple[str, ...], state: Callable[[str], "State"]
    ) -> "Focus":
        pending = deque(roots)
        seen = set(roots)
        rows = []
        versions = []
        while pending:
            key = pending.popleft()
            item = state(key)
            goal = item.goal
            rows.append(
                _Row(
                    key,
                    goal.id,
                    item.status,
                    None if goal.withdrawn else goal.description,
                    goal.needs,
                    item.waiting_for,
                    item.last.id if item.last else None,
                    item.current,
                )
            )
            versions.append((key, goal.id, item.status, rows[-1].last_id))
            for parent in goal.needs:
                if parent not in seen:
                    pending.append(parent)
                    seen.add(parent)
        digest = hashlib.sha256(_json(["focus-v1", scope, roots, versions]).encode())
        return cls(scope, roots, digest.hexdigest(), tuple(rows))

    def index(self) -> FocusIndex:
        """Remember a reviewed view without retaining task descriptions or payloads."""
        return FocusIndex(
            self.scope,
            self.roots,
            self.snapshot,
            tuple((row.key, row._version()) for row in self._rows),
        )

    def compare(self, baseline: FocusIndex) -> FocusChanges:
        """Compare revisions, status and waiting keys against a reviewed view.

        Neither ancestry nor the direction of time is checked. Unfinished roots
        remain review candidates even when the two snapshots are identical.
        """
        if type(baseline) is not FocusIndex:
            raise TypeError("expected a FocusIndex")
        if baseline.scope != self.scope or baseline.roots != self.roots:
            raise ValueError("different focus scope or roots")
        prior = dict(baseline._versions)
        added = []
        updated = []
        roots = set(self.roots)
        pending = []
        for row in self._rows:
            key = row.key
            if key in roots and row.status not in ("current", "withdrawn"):
                pending.append(key)
            previous = prior.pop(key, None)
            if previous is None:
                added.append(key)
            elif previous != row._version():
                updated.append(key)
        return FocusChanges(
            baseline.snapshot,
            self.snapshot,
            tuple(added),
            tuple(updated),
            tuple(prior),
            tuple(pending),
        )

    def review(self, previous: FocusIndex | FocusReview) -> FocusReview:
        """Start from a reviewed index or resume unfinished reads at this snapshot.

        Observe snapshots in order. Outstanding keys retain priority, with only
        their latest membership and contents relevant. A new snapshot requests
        all open roots again, even if they were previously acknowledged.
        """
        if type(previous) is FocusIndex:
            diff = self.compare(previous)
            return FocusReview(self.index(), diff.review_keys, diff.removed)
        if type(previous) is not FocusReview:
            raise TypeError("expected a FocusIndex or FocusReview")
        diff = self.compare(previous._index)
        if previous.snapshot == self.snapshot:
            return previous
        left = set(diff.removed)
        entered = set(diff.added)
        pending = tuple(k for k in previous.pending if k not in left)
        removed = tuple(k for k in previous.removed if k not in entered)
        return FocusReview(
            self.index(),
            tuple(dict.fromkeys(pending + diff.review_keys)),
            removed + diff.removed,
        )

    def _only_change(self, now: "Focus", result: "Result") -> bool:
        """A retry may account for its own write, never a change to another row."""
        if self.roots != now.roots or self.scope != now.scope:
            return False
        expected = []
        for row in self._rows:
            if row.key == result.key:
                if row.last_id != result.previous or row.waiting:
                    return False
                row = replace(row, status="current", last_id=result.id, current=result)
            expected.append(row)
        return tuple(expected) == now._rows

    def resolve(self, key: str, *, snapshot: str) -> "tuple[str, Result | None]":
        """Return the goal ID and current result at the specified snapshot."""
        if snapshot != self.snapshot:
            raise ValueError("different focus snapshot")
        for row in self._rows:
            if row.key == key:
                return row.goal_id, row.current
        raise KeyError(key)

    def select(self, keys: Iterable[str], *, snapshot: str) -> Selection:
        """Read named rows from this revision without retaining unselected rows."""
        from .history import _names

        if self.snapshot != snapshot:
            raise ValueError("different focus snapshot")
        requested = set(_names(keys))
        if not requested:
            raise ValueError("expected at least one task")
        roots = set(self.roots)
        items = []
        omitted_roots, omitted_inputs = Counter(), Counter()
        for row in self._rows:
            root = row.key in roots
            if row.key not in requested:
                omitted = omitted_roots if root else omitted_inputs
                omitted[row.status] += 1
                continue
            items.append(
                SelectedTask(
                    row.key,
                    row.goal_id,
                    row.status,
                    row.description,
                    row.needs,
                    row.waiting,
                    row.current,
                    root,
                    sum(k not in requested for k in row.waiting),
                )
            )
        if len(items) != len(requested):
            raise KeyError(min(requested.difference(item.key for item in items)))
        return Selection(
            self.scope,
            self.snapshot,
            tuple(items),
            tuple(sorted(omitted_roots.items())),
            tuple(sorted(omitted_inputs.items())),
        )

    def render(
        self,
        *,
        limit: int,
        measure: Callable[[str], int] = _size,
        snapshot_last: bool = False,
    ) -> str:
        """Keep every instruction and status. Try whole results in breadth-first order.

        The default cost is UTF-8 bytes. A custom cost function must return the
        same nonnegative integer for the same text, including any prompt wrapper.
        With snapshot_last=True, the snapshot follows the rows so changes to
        the digest leave more of the text prefix intact. The cost function
        sees that final order and may admit a different set of inline results.
        """
        meta = {"scope": self.scope, "roots": self.roots, "snapshot": self.snapshot}
        return _render(meta, self._rows, limit, measure, snapshot_last)


def _render(meta, rows, limit, measure, snapshot_last):
    if type(snapshot_last) is not bool:
        raise TypeError("snapshot_last must be a bool")
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")

    def cost(text):
        value = measure(text)
        if type(value) is not int or value < 0:
            raise ValueError("measure must return a nonnegative integer")
        return value

    tail = (
        '],"snapshot":' + _json(meta.pop("snapshot")) + "}" if snapshot_last else "]}"
    )
    head = _json(meta)[:-1] + ',"rows":['
    parts = [row._render(False) for row in rows]

    def assemble():
        return head + ",".join(parts) + tail

    used = cost(assemble())
    if used > limit:
        raise FocusTooSmall(used)
    for i, row in enumerate(rows):
        if row.current is None:
            continue
        old = parts[i]
        parts[i] = row._render(True)
        if measure is _size:
            candidate = used + _size(parts[i]) - _size(old)
        else:
            candidate = cost(assemble())
        if candidate <= limit:
            used = candidate
        else:
            parts[i] = old
    return assemble()
