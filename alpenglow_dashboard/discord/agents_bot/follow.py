"""Following a run until it ends, publishing its message as it changes.

Kept apart from discord.py so it can be tested with fakes: ``publish`` gets
the rendered message texts each time they change (at most once every
``min_gap`` seconds while running, and always for the final state)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from . import render
from .clients import Dispatcher, DispatcherError

log = logging.getLogger(__name__)

Publish = Callable[[list[str], str | None, dict], Awaitable[None]]


async def follow(
    dispatcher: Dispatcher, run_id: str, agent: str, request: str, publish: Publish,
    poll: float = 2.0, min_gap: float = 3.0, give_up_after: float = 3 * 3600, quote: bool = True,
    watch=None,
) -> dict:
    """Poll the run's steps and status, publishing as they change, until it's
    done or failed. Returns the final run."""
    steps: list[dict] = []
    last_seq = -1
    shown = None
    last_publish = float("-inf")
    started = time.monotonic()
    run: dict = {"status": "queued"}
    while True:
        try:
            new = await dispatcher.steps(run_id, last_seq)
            if new:
                steps.extend(new)
                last_seq = new[-1]["seq"]
            run = await dispatcher.run(run_id)
        except (DispatcherError, OSError) as err:
            log.warning("run %s: couldn't poll the dispatcher: %s", run_id, err)
        except Exception:  # httpx errors and anything odd: keep trying
            log.exception("run %s: poll failed", run_id)
        final = run.get("status") in ("done", "failed")
        if not final and time.monotonic() - started > give_up_after:
            run = {**run, "status": "failed",
                   "result": "The bot stopped following this run. Its page on the dashboard has the answer."}
            final = True
        if watch is not None:
            try:
                await watch(run)  # every poll: sites held for a person
            except Exception:
                log.exception("run %s: watching it failed", run_id)
        messages, attach = render.run_messages(agent, request, run, steps, quote=quote)
        due = time.monotonic() - last_publish >= min_gap
        if messages != shown and (final or due):
            try:
                await publish(messages, attach, run)
                shown = messages
                last_publish = time.monotonic()
            except Exception:
                log.exception("run %s: couldn't update its Discord message", run_id)
        if final:
            return run
        await asyncio.sleep(poll)
