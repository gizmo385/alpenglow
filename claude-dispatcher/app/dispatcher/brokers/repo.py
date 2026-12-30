"""The repo broker: an agent in a conversation asks for a newer copy of its
repo, as the run page's Update copy does.

The copy can only be swapped between turns (the snapshot goes in on the
job's stdin when it starts), so the tool only sets the mark; the next turn
does the rest, with the conversation's changes merged onto the new copy.
It changes nothing but the agent's own sandbox, so it doesn't ask a person.
The broker reaches the dispatcher's ``/brokers/repo-update`` the way the
agents broker reaches ``/brokers/runs``, and the dispatcher checks the grant
and that the run is in a conversation.
"""

from __future__ import annotations

from ..config import Profile
from . import proving
from .agents import DispatcherError, dispatcher


def tools(Tool, ToolError, connect=dispatcher) -> list:  # the server's classes, passed in
    def request_update(profile: Profile, args: dict) -> str:
        if profile.brokers.repo is None:
            raise ToolError(f"{profile.name} may not use the repo broker")
        run_id = proving.CURRENT_RUN.get()
        if not run_id:
            raise ToolError("no run to update the copy for")
        try:
            got = connect().post("/brokers/repo-update", {"by_agent": profile.name, "by_run": run_id})
        except DispatcherError as err:
            raise ToolError(str(err)) from err
        return got.get("detail") or "Update requested for the next turn."

    return [
        Tool("request_update", "Ask for a newer copy of the repo from GitHub. It arrives at the start of the next "
             "turn, with your changes so far merged onto it; nothing changes during this turn.",
             {"type": "object", "properties": {}, "additionalProperties": False}, request_update),
    ]
