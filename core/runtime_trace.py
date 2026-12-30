from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import threading
from time import perf_counter
from typing import Any, Hashable, Iterator, Literal


RuntimeLevel = Literal["common", "warning", "debug", "error"]
TraceState = tuple[float, list[dict], dict[Hashable, Any], threading.RLock]
_active_trace: ContextVar[TraceState | None] = ContextVar(
    "sin_runtime_trace",
    default=None,
)


@contextmanager
def collect_runtime_trace() -> Iterator[list[dict]]:
    """Collect ordered render events for one request without sharing state across requests."""
    entries: list[dict] = []
    state: TraceState = (perf_counter(), entries, {}, threading.RLock())
    token = _active_trace.set(state)
    try:
        yield entries
    finally:
        try:
            _active_trace.reset(token)
        except ValueError:
            _active_trace.set(None)


def get_active_trace_state() -> TraceState | None:
    return _active_trace.get()


@contextmanager
def attach_trace_state(state: TraceState | None) -> Iterator[None]:
    """Attach a parent thread's active trace/cache state inside a worker thread."""
    if state is None:
        yield
        return
    token = _active_trace.set(state)
    try:
        yield
    finally:
        try:
            _active_trace.reset(token)
        except ValueError:
            _active_trace.set(None)


def trace_runtime(message: str, level: RuntimeLevel = "debug") -> None:
    active = _active_trace.get()
    if active is None:
        return
    started_at, entries, _, lock = active
    entry = {
        "level": level,
        "message": message,
        "offset_ms": round((perf_counter() - started_at) * 1000.0, 2),
    }
    with lock:
        entries.append(entry)


def get_runtime_cache(key: Hashable) -> Any:
    active = _active_trace.get()
    if active is None:
        return None
    with active[3]:
        return active[2].get(key)


def set_runtime_cache(key: Hashable, value: Any) -> None:
    active = _active_trace.get()
    if active is not None:
        with active[3]:
            active[2][key] = value
