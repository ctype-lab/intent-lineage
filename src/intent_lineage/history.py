"""Keep the result of a task usable only while its declared inputs still apply."""

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from threading import RLock
from typing import Literal

from .focus import Focus, Selection
from .overview import Overview


class StaleResult(ValueError):
    """A goal, input or prior result changed after begin()."""


def _validate_text(value: str) -> None:
    # Explicit surrogate pairs and a single scalar otherwise have the same JSON.
    if not value.isascii():
        value.encode("utf-8")


def _name(value: str) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise ValueError("expected nonempty text without surrounding whitespace")
    _validate_text(value)
    return value


def _names(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise TypeError("expected separate identifiers")
    items = tuple(sorted(_name(v) for v in values))
    if len(items) != len(set(items)):
        raise ValueError("duplicate identifier")
    return items


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _payload(value) -> str:
    # Serialize first so the encoder rejects cycles and non-finite numbers.
    raw = _json(value)
    pending = [value]
    while pending:
        item = pending.pop()
        if type(item) is list:
            pending.extend(item)
        elif type(item) is dict:
            for key in item:
                if type(key) is not str:
                    raise TypeError("expected string keys")
                _validate_text(key)
            pending.extend(item.values())
        elif type(item) is str:
            _validate_text(item)
        elif item is not None and type(item) not in (bool, int, float):
            raise TypeError("expected a plain JSON value")
    return raw


def _id(*parts) -> str:
    return hashlib.sha256(_json(parts).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Goal:
    id: str
    key: str
    description: str
    needs: tuple[str, ...]
    previous: str | None
    withdrawn: bool


@dataclass(frozen=True, slots=True)
class Result:
    id: str
    key: str
    goal_id: str
    inputs: tuple[tuple[str, str], ...]
    previous: str | None
    evidence: tuple[str, ...]
    data: str

    def _matching_result(self, data: str, refs: tuple[str, ...]) -> "Result | None":
        return self if self.data == data and self.evidence == refs else None

    @property
    def value(self):
        """Return a new copy, including nested lists and objects."""
        return json.loads(self.data)


@dataclass(frozen=True, slots=True)
class Ticket:
    goal: Goal
    inputs: tuple[Result, ...]
    previous: str | None

    @property
    def values(self) -> dict:
        return {item.key: item.value for item in self.inputs}


@dataclass(frozen=True, slots=True)
class State:
    goal: Goal
    status: Literal["ready", "current", "blocked", "stale", "withdrawn"]
    current: Result | None
    last: Result | None
    waiting_for: tuple[str, ...]
    changed_inputs: tuple[str, ...]


class Lineage:
    """An in-memory history for one explicit project scope.

    Use set_goal() to declare intent, begin() to read a consistent set of inputs,
    and record() to publish an externally computed result with its evidence.
    """

    def __init__(self, scope: str):
        self._scope = _name(scope)
        self._goals: dict[str, Goal] = {}
        self._children: dict[str, set[str]] = {}
        self._last: dict[str, Result] = {}
        self._current: dict[str, Result] = {}
        self._events: list[Goal | Result] = []
        self._lock = RLock()

    @property
    def scope(self) -> str:
        return self._scope

    def history(self) -> tuple[Goal | Result, ...]:
        with self._lock:
            return tuple(self._events)

    def overview(self) -> Overview:
        """Freeze a task index without retaining results or the event history."""
        with self._lock:
            return Overview._capture(self.scope, (self.state(k) for k in self._goals))

    def focus(self, keys: Iterable[str]) -> Focus:
        """Freeze named tasks and their transitive inputs at one point in time."""
        roots = _names(keys)
        if not roots:
            raise ValueError("expected at least one task")
        with self._lock:
            return Focus._capture(self.scope, roots, self.state)

    def _invalidate(self, key: str):
        pending = [key]
        while pending:
            name = pending.pop()
            if self._current.pop(name, None) is not None:
                pending.extend(self._children[name])

    def _revise(self, key, description, needs, withdrawn):
        old = self._goals.get(key)
        if old and (old.description, old.needs, old.withdrawn) == (
            description,
            needs,
            withdrawn,
        ):
            return old
        prior = old.id if old else None
        token = _id("goal-v1", self.scope, key, description, needs, prior, withdrawn)
        goal = Goal(token, key, description, needs, prior, withdrawn)
        if old:
            self._invalidate(key)
            for parent in old.needs:
                self._children[parent].remove(key)
        self._children.setdefault(key, set())
        for parent in needs:
            self._children[parent].add(key)
        self._goals[key] = goal
        self._events.append(goal)
        return goal

    def set_goal(
        self, key: str, description: str, *, needs: Iterable[str] = ()
    ) -> Goal:
        """Declare or revise a goal. Dependencies are a set, not an ordering."""
        key, description, parents = _name(key), _name(description), _names(needs)
        with self._lock:
            for parent in parents:
                if parent not in self._goals or self._goals[parent].withdrawn:
                    raise ValueError(f"unknown or withdrawn input: {parent}")
            if key in self._goals:
                pending, visited = list(parents), set()
                while pending:
                    name = pending.pop()
                    if name == key:
                        raise ValueError("cyclic goal")
                    if name not in visited:
                        visited.add(name)
                        pending.extend(self._goals[name].needs)
            return self._revise(key, description, parents, False)

    def withdraw(self, key: str) -> Goal:
        """Retain historical results and block consumers until explicitly revised."""
        with self._lock:
            goal = self._goals[key]
            return self._revise(key, goal.description, (), True)

    def state(self, key: str) -> State:
        with self._lock:
            goal = self._goals[key]
            latest = self._last.get(key)
            current = self._current.get(key)
            waiting = tuple(k for k in goal.needs if k not in self._current)
            changed = ()
            if latest and not current:
                old = dict(latest.inputs)
                now = {k: self._current[k].id for k in goal.needs if k in self._current}
                keys = old.keys() | set(goal.needs)
                changed = tuple(
                    sorted(k for k in keys if k not in now or old.get(k) != now[k])
                )
            if goal.withdrawn:
                status = "withdrawn"
            elif waiting:
                status = "blocked"
            elif current:
                status = "current"
            else:
                status = "stale" if latest else "ready"
            return State(goal, status, current, latest, waiting, changed)

    def begin(self, key: str) -> Ticket:
        with self._lock:
            goal = self._goals[key]
            if goal.withdrawn or any(k not in self._current for k in goal.needs):
                raise ValueError("goal is withdrawn or missing inputs")
            inputs = tuple(self._current[k] for k in goal.needs)
            last = self._last.get(key)
            return Ticket(goal, inputs, last.id if last else None)

    def record(
        self,
        ticket: Ticket,
        value,
        *,
        evidence: Iterable[str],
        focus: Focus | None = None,
    ) -> Result:
        """Publish once. Pass the original focus to also check what was read before begin()."""
        if isinstance(focus, Selection):
            raise TypeError("use selection.checked_focus(original) for recording")
        refs = _names(evidence)
        if not refs:
            raise ValueError("missing evidence")
        data = _payload(value)
        key = ticket.goal.key
        with self._lock:
            if (
                self._goals.get(key) != ticket.goal
                or ticket.goal.withdrawn
                or tuple(self._current.get(k) for k in ticket.goal.needs)
                != ticket.inputs
            ):
                raise StaleResult("goal or inputs changed")
            if focus is not None and (
                type(focus) is not Focus
                or focus.scope != self.scope
                or key not in focus.roots
            ):
                raise StaleResult("task outside focus")
            current = self._current.get(key)
            match = current._matching_result(data, refs) if current else None
            if focus is not None:
                if any(k not in self._goals for k in focus.roots):
                    raise StaleResult("focus changed")
                now = self.focus(focus.roots)
                if now != focus and not (
                    match
                    and ticket.previous == match.previous
                    and focus._only_change(now, match)
                ):
                    raise StaleResult("focus changed")
            if match and ticket.previous in (match.previous, match.id):
                return match
            previous = self._last.get(key)
            if ticket.previous != (previous.id if previous else None):
                raise StaleResult("another result was recorded")
            inputs = tuple((item.key, item.id) for item in ticket.inputs)
            token = _id(
                "result-v1", ticket.goal.id, inputs, ticket.previous, refs, data
            )
            result = Result(
                token, key, ticket.goal.id, inputs, ticket.previous, refs, data
            )
            self._invalidate(key)
            self._last[key] = self._current[key] = result
            self._events.append(result)
            return result
