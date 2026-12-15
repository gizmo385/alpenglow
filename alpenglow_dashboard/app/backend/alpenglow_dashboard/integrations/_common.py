"""Shared helpers for the B4 external integrations.

- ``env_url`` / ``env`` — config from the environment with the documented
  defaults (mirrors ``.env.example``).
- ``AsyncTTLCache`` — a tiny per-integration async cache: a single in-flight
  fetch is shared across concurrent callers and its result is reused for
  ``ttl`` seconds. ``inventory.service_enrichment()`` calls the updates fetch on
  every request, so caching here is load-bearing, not just an optimisation.
- ``ago`` — humanise a "seconds ago" delta into the compact strings the tiles
  render ("3h ago", "4d ago").
- ``tracker_pending`` — whether an image-updates-tracker entry is a real update.

Every integration degrades on failure: helpers here swallow transport errors and
let callers substitute ``None`` fields rather than 500.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Awaitable, Callable, Optional, TypeVar

import httpx

T = TypeVar("T")

log = logging.getLogger("alpenglow.cache")

# Short, uniform timeout for every live integration call.
DEFAULT_TIMEOUT = httpx.Timeout(4.0, connect=2.0)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def env_url(name: str, default: str) -> str:
    """A base URL from the environment, trailing slash stripped."""
    return os.environ.get(name, default).rstrip("/")


class AsyncTTLCache:
    """Single-slot async cache with request coalescing.

    ``get(loader)`` returns the cached value while fresh; otherwise it awaits
    ``loader`` once (concurrent callers share the same in-flight task) and caches
    the result. If ``loader`` raises, the exception propagates to *this* call and
    nothing is cached, so callers can degrade to ``None`` and a later call retries.

    With ``stale_while_revalidate``, an expired value is still served at once
    while a single background task reloads it, so a slow loader (registry
    lookups, Vikunja) only ever blocks the very first call. A failed background
    reload keeps the old value and the next call tries again. ``invalidate()``
    still drops the value outright: callers use it after a change they made, and
    the next read must see that change.
    """

    def __init__(self, ttl: float, *, stale_while_revalidate: bool = False) -> None:
        self.ttl = ttl
        self.stale_while_revalidate = stale_while_revalidate
        self._value: object = None
        self._has_value = False
        self._expires: float = 0.0
        self._lock = asyncio.Lock()
        self._refresh: Optional[asyncio.Task] = None
        self._generation = 0

    async def get(self, loader: Callable[[], Awaitable[T]]) -> T:
        now = time.monotonic()
        if now < self._expires:
            return self._value  # type: ignore[return-value]
        if self.stale_while_revalidate and self._has_value:
            if self._refresh is None or self._refresh.done():
                self._refresh = asyncio.create_task(self._reload(loader, self._generation))
            return self._value  # type: ignore[return-value]
        async with self._lock:
            now = time.monotonic()
            if now < self._expires:
                return self._value  # type: ignore[return-value]
            generation = self._generation
            value = await loader()
            self._store(value, generation)
            return value

    async def _reload(self, loader: Callable[[], Awaitable[T]], generation: int) -> None:
        try:
            async with self._lock:
                if time.monotonic() < self._expires:
                    return
                self._store(await loader(), generation)
        except Exception:  # noqa: BLE001 - keep serving the old value
            log.warning("cache: background refresh failed", exc_info=True)

    def _store(self, value: object, generation: int) -> None:
        # A load that started before invalidate() may hold pre-change data.
        if generation != self._generation:
            return
        self._value = value
        self._has_value = True
        self._expires = time.monotonic() + self.ttl

    def invalidate(self) -> None:
        self._expires = 0.0
        self._has_value = False
        self._generation += 1

    @property
    def warm(self) -> bool:
        """Whether a value (fresh or stale) can be served without waiting."""
        return self._has_value and (self.stale_while_revalidate or time.monotonic() < self._expires)


async def within(coro: Awaitable[T], seconds: float, fallback: T) -> T:
    """Await ``coro`` for at most ``seconds``; past that return ``fallback``.

    The work carries on in the background (it is shielded, not cancelled), so a
    slow cache fill started here still lands for the next caller.
    """
    task = asyncio.ensure_future(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    try:
        return await asyncio.wait_for(asyncio.shield(task), seconds)
    except asyncio.TimeoutError:
        task.add_done_callback(_consume)
        return fallback


# Tasks ``within`` left running; held so they aren't garbage collected.
_background: set[asyncio.Future] = set()


def _consume(task: asyncio.Future) -> None:
    if not task.cancelled():
        task.exception()  # mark retrieved; the caller already degraded


def ago(seconds: Optional[float]) -> Optional[str]:
    """Compact 'time since' label: 45s, 12m, 3h, 4d ago (None → None)."""
    if seconds is None:
        return None
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


def _bare_version(v: object) -> str:
    s = str(v or "").strip()
    return s[1:] if s[:1] in ("v", "V") else s


def tracker_pending(entry: dict) -> bool:
    """Whether an image-updates-tracker entry is an update to offer.

    ``has_updates`` alone isn't enough: when the tracker can't work out the
    running version it has reported the version already running as the latest
    (redis ``8.12.2-alpine`` -> ``8.12.2-alpine``, a row Update could never
    clear). The tracker only knows releases, so an entry whose latest is what
    runs is never one. A rebuild of the running tag is the dashboard's own
    registry check (``follows.py``) and doesn't come through here.
    """
    if not entry.get("has_updates"):
        return False
    current = _bare_version(entry.get("current_version"))
    latest = {_bare_version(entry.get(k)) for k in ("latest_tag", "latest_version")} - {""}
    return not current or current not in latest
