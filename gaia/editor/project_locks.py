"""In-memory project lease locks to coordinate GAIA drawer vs external SIN Editor."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any


def _enqueue_latest(queue: asyncio.Queue, payload: dict[str, dict[str, Any]]) -> None:
    try:
        while queue.full():
            queue.get_nowait()
        queue.put_nowait(payload)
    except Exception:
        pass


class ProjectLockRegistry:
    """Thread-safe lease registry tracking GAIA projects currently open in external editors."""

    def __init__(self, default_ttl_seconds: float = 15.0) -> None:
        self.default_ttl_seconds = float(default_ttl_seconds)
        self._lock = threading.Lock()
        self._locks: dict[int, dict[str, dict[str, Any]]] = {}
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()

    def _prune_expired_locked(self, now: float) -> bool:
        changed = False
        for pid in list(self._locks.keys()):
            holders = self._locks[pid]
            expired = [cid for cid, meta in holders.items() if float(meta.get("expires_at", 0.0)) <= now]
            for cid in expired:
                holders.pop(cid, None)
            if not holders:
                self._locks.pop(pid, None)
                changed = True
        return changed

    @staticmethod
    def _build_lock_payload(project_id: int, holders: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
        if not holders:
            return {
                "project_id": int(project_id),
                "locked": False,
                "owners": [],
                "holder_count": 0,
            }
        owners = sorted({str(meta.get("owner") or "sin") for meta in holders.values()})
        return {
            "project_id": int(project_id),
            "locked": True,
            "owners": owners,
            "holder_count": len(holders),
        }

    def _snapshot_locks_locked(self) -> dict[str, dict[str, Any]]:
        return {
            str(pid): self._build_lock_payload(pid, holders)
            for pid, holders in self._locks.items()
            if holders
        }

    def _notify(self, subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]], snapshot: dict[str, dict[str, Any]]) -> None:
        for loop, queue in subscribers:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(_enqueue_latest, queue, snapshot)
            except Exception:
                pass

    def acquire(
        self,
        project_id: int,
        client_id: str,
        owner: str = "sin",
        ttl_seconds: float | None = None,
    ) -> dict[str, Any]:
        pid = int(project_id)
        cid = str(client_id or "").strip()
        if not cid:
            raise ValueError("client_id is required")
        clean_owner = str(owner or "sin").strip() or "sin"
        ttl = float(ttl_seconds) if ttl_seconds is not None else self.default_ttl_seconds
        now = time.monotonic()

        with self._lock:
            changed = self._prune_expired_locked(now)
            holders = self._locks.get(pid)
            was_locked = bool(holders)
            prev_owners = sorted({str(m.get("owner") or "sin") for m in holders.values()}) if holders else []
            if holders is None:
                holders = {}
                self._locks[pid] = holders
            holders[cid] = {
                "owner": clean_owner,
                "acquired_at": holders.get(cid, {}).get("acquired_at", now),
                "expires_at": now + ttl,
            }
            next_owners = sorted({str(m.get("owner") or "sin") for m in holders.values()})
            if not was_locked or next_owners != prev_owners:
                changed = True
            payload = self._build_lock_payload(pid, holders)
            subscribers = list(self._subscribers) if changed else []
            snapshot = self._snapshot_locks_locked() if changed else {}

        if changed and subscribers:
            self._notify(subscribers, snapshot)
        return payload

    def release(self, project_id: int, client_id: str) -> dict[str, Any]:
        pid = int(project_id)
        cid = str(client_id or "").strip()
        now = time.monotonic()

        with self._lock:
            changed = self._prune_expired_locked(now)
            holders = self._locks.get(pid)
            if holders and cid in holders:
                prev_owners = sorted({str(m.get("owner") or "sin") for m in holders.values()})
                holders.pop(cid, None)
                if not holders:
                    self._locks.pop(pid, None)
                    changed = True
                else:
                    next_owners = sorted({str(m.get("owner") or "sin") for m in holders.values()})
                    if next_owners != prev_owners:
                        changed = True
            payload = self._build_lock_payload(pid, self._locks.get(pid))
            subscribers = list(self._subscribers) if changed else []
            snapshot = self._snapshot_locks_locked() if changed else {}

        if changed and subscribers:
            self._notify(subscribers, snapshot)
        return payload

    def get_lock(self, project_id: int) -> dict[str, Any]:
        pid = int(project_id)
        now = time.monotonic()
        with self._lock:
            changed = self._prune_expired_locked(now)
            payload = self._build_lock_payload(pid, self._locks.get(pid))
            subscribers = list(self._subscribers) if changed else []
            snapshot = self._snapshot_locks_locked() if changed else {}
        if changed and subscribers:
            self._notify(subscribers, snapshot)
        return payload

    def list_locks(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            changed = self._prune_expired_locked(now)
            snapshot = self._snapshot_locks_locked()
            subscribers = list(self._subscribers) if changed else []
        if changed and subscribers:
            self._notify(subscribers, snapshot)
        return snapshot

    def is_locked(self, project_id: int) -> bool:
        pid = int(project_id)
        now = time.monotonic()
        with self._lock:
            changed = self._prune_expired_locked(now)
            locked = bool(self._locks.get(pid))
            subscribers = list(self._subscribers) if changed else []
            snapshot = self._snapshot_locks_locked() if changed else {}
        if changed and subscribers:
            self._notify(subscribers, snapshot)
        return locked

    def prune_and_notify(self) -> dict[str, dict[str, Any]] | None:
        now = time.monotonic()
        with self._lock:
            changed = self._prune_expired_locked(now)
            if not changed:
                return None
            snapshot = self._snapshot_locks_locked()
            subscribers = list(self._subscribers)
        if subscribers:
            self._notify(subscribers, snapshot)
        return snapshot

    def clear(self) -> None:
        with self._lock:
            had_locks = bool(self._locks)
            self._locks.clear()
            subscribers = list(self._subscribers) if had_locks else []
        if had_locks and subscribers:
            self._notify(subscribers, {})

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=16)
        with self._lock:
            self._subscribers.add((loop, queue))
        return queue

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard((loop, queue))


project_locks = ProjectLockRegistry()
