"""The bot's Discord objects build the payloads Discord expects, and refuse
people who aren't linked, without connecting to Discord."""

import types

import pytest

from agents_bot.bot import AgentsBot, RunModal
from agents_bot.clients import Person
from agents_bot.config import Config

CFG = Config("t", 123, "http://d", "dt", "http://dash", "it", "https://acbc.house")


class FakeIdentities:
    def __init__(self, person):
        self.person = person

    async def lookup(self, discord_id):
        return self.person


class FakeDispatcher:
    def __init__(self):
        self.started = []

    async def agents(self):
        return [{"name": "upgrade", "description": "Assesses one image upgrade", "sessions": False,
                 "triggers": {"manual": True}},
                {"name": "assistant", "description": "Talks", "sessions": True, "triggers": {"manual": True}}]

    async def start(self, agent, request, requested_by):
        self.started.append((agent, request, requested_by))
        return "run1"


class FakeResponse:
    def __init__(self):
        self.sent = []
        self.modal = None
        self._done = False

    def is_done(self):
        return self._done

    async def send_message(self, content=None, **kw):
        self.sent.append((content, kw))
        self._done = True

    async def send_modal(self, modal):
        self.modal = modal
        self._done = True


def interaction():
    return types.SimpleNamespace(user=types.SimpleNamespace(id=42), response=FakeResponse(), followup=None,
                                 channel=None)


def bot(person):
    return AgentsBot(CFG, FakeDispatcher(), FakeIdentities(person))


async def test_unlinked_users_are_refused_privately():
    b = bot(None)
    i = interaction()
    await b.open_run_modal(i, prefill="")
    (content, kw), = i.response.sent
    assert "link your Discord account" in content and kw["ephemeral"] is True and i.response.modal is None


async def test_non_admins_are_refused():
    b = bot(Person("guest@acbc.house", is_admin=False))
    i = interaction()
    await b.start_run(i, "upgrade", "hi")
    assert "admin group" in i.response.sent[0][0] and b.dispatcher.started == []


async def test_modal_lists_one_shot_agents_and_serialises():
    b = bot(Person("chris@acbc.house", is_admin=True))
    i = interaction()
    await b.open_run_modal(i, prefill="> quoted\n\n")
    modal = i.response.modal
    assert isinstance(modal, RunModal)
    assert [o.value for o in modal.agent.options] == ["upgrade"]  # sessions come in phase 2
    payload = modal.to_dict()
    assert payload["title"] == "Run an agent"
    kinds = [c["type"] for c in payload["components"]]
    assert kinds == [18, 18]  # two Labels: the agent select and the prompt
    assert payload["components"][1]["component"]["value"] == "> quoted\n\n"
