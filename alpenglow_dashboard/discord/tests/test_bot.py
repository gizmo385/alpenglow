"""The bot's Discord objects build the payloads Discord expects, and refuse
people who aren't linked, without connecting to Discord."""

import types

import pytest

import discord

from agents_bot.bot import PR_PREFIX, AgentsBot, Conversation, PullRequestModal, RunModal, option_description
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
                 "triggers": {"manual": True}, "models": ["sonnet", "opus"]},
                {"name": "assistant", "description": "Talks", "sessions": True, "triggers": {"manual": True},
                 "models": ["sonnet", "opus", "haiku"]}]

    async def start(self, agent, request, requested_by, session=None, model=None):
        self.started.append((agent, request, requested_by, session) + ((model,) if model else ()))
        return "run1"

    async def run(self, run_id):
        return {"id": run_id, "profile": "assistant", "session_id": "abcdef012345", "status": "done",
                "changes": await self.run_changes(run_id)}

    async def session(self, session_id):
        return {"session": {"id": session_id, "pr_number": None}, "pull_requests": True,
                "runs": [{"id": "run1", "status": "done", "request": "Fix the flaky test\nmore"},
                         {"id": "run2", "status": "done", "request": "and the README"}]}

    async def run_changes(self, run_id):
        return {"run1": "diff --git a/x b/x", "run2": "diff --git a/x b/x"}.get(run_id)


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


async def test_modal_lists_every_manual_agent_and_serialises():
    b = bot(Person("chris@acbc.house", is_admin=True))
    i = interaction()
    await b.open_run_modal(i, prefill="> quoted\n\n")
    modal = i.response.modal
    assert isinstance(modal, RunModal)
    assert [o.value for o in modal.agent.options] == ["upgrade", "assistant"]
    payload = modal.to_dict()
    assert payload["title"] == "Run an agent"
    kinds = [c["type"] for c in payload["components"]]
    assert kinds == [18, 18, 18]  # Labels: the agent select, the prompt, the model
    model = payload["components"][2]["component"]
    assert [o["value"] for o in model["options"]] == ["sonnet", "opus", "haiku"] and model["required"] is False
    assert payload["components"][1]["component"]["value"] == "> quoted\n\n"


async def test_conversation_agents_need_a_text_channel():
    b = bot(Person("chris@acbc.house", is_admin=True))
    i = interaction()  # channel=None: not a text channel
    await b.start_run(i, "assistant", "hello")
    assert "text channel" in i.response.sent[0][0] and b.dispatcher.started == []


class FakeThread(discord.Thread):
    """Just enough of a thread for on_message."""

    starter_message = None  # not cached: fetched from the parent
    parent = None

    def __init__(self, id, starter=None):
        self.id = id
        self.replies = []

        async def fetch_message(message_id):
            if starter is None:
                raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "gone")
            return starter

        self.__dict__["parent"] = types.SimpleNamespace(fetch_message=fetch_message)


class FakeMessage:
    def __init__(self, thread, author_id=42, content="and now the tests?", bot=False):
        self.channel = thread
        self.author = types.SimpleNamespace(id=author_id, bot=bot)
        self.content = content
        self.replies = []

    async def reply(self, content=None, **kw):
        self.replies.append((content, kw))
        return types.SimpleNamespace(id=1, channel=self.channel)


async def test_a_message_in_a_conversation_thread_continues_its_session():
    b = bot(Person("chris@acbc.house", is_admin=True))
    thread = FakeThread(7)
    b.threads[7] = Conversation("abcdef012345", "assistant")
    spawned = []
    b.spawn = lambda coro: (spawned.append(coro), coro.close())
    msg = FakeMessage(thread)
    await b.on_message(msg)
    assert b.dispatcher.started == [("assistant", "and now the tests?", "chris@acbc.house", "abcdef012345")]
    assert msg.replies[0][0] == "-# assistant · ◌ *waiting for a slot*" and len(spawned) == 1


async def test_unlinked_people_in_a_thread_are_refused_and_nothing_runs():
    b = bot(None)
    thread = FakeThread(7)
    b.threads[7] = Conversation("abcdef012345", "assistant")
    msg = FakeMessage(thread)
    await b.on_message(msg)
    assert b.dispatcher.started == [] and "Link your Discord account" in msg.replies[0][0]


async def test_threads_that_arent_conversations_and_bots_are_ignored():
    b = bot(Person("chris@acbc.house", is_admin=True))
    b.threads[8] = None
    await b.on_message(FakeMessage(FakeThread(8)))
    b.threads[7] = Conversation("abcdef012345", "assistant")
    await b.on_message(FakeMessage(FakeThread(7), bot=True))
    assert b.dispatcher.started == []


async def test_answer_with_changes_offers_a_pull_request():
    b = bot(Person("chris@acbc.house", is_admin=True))
    view, changed = await b.answer_view("run1", "abcdef012345", {"status": "done", "changes": "diff --git a/x b/x"})
    pr = view.children[0]
    assert changed and pr.label == "Open pull request" and pr.custom_id == f"{PR_PREFIX}abcdef012345"
    plain, changed = await b.answer_view("run1", "abcdef012345", {"status": "done", "changes": None})
    assert not changed and [c.label for c in plain.children] == ["Steps", "Dashboard"]


async def test_a_turn_that_changed_nothing_new_has_no_diff_or_button():
    b = bot(Person("chris@acbc.house", is_admin=True))
    # run2's diff is the same as run1's: it only talked.
    view, changed = await b.answer_view("run2", "abcdef012345", {"status": "done", "changes": "diff --git a/x b/x"})
    assert not changed and [c.label for c in view.children] == ["Steps", "Dashboard"]
    view, changed = await b.answer_view("run2", "abcdef012345", {"status": "done", "changes": "diff --git a/y b/y"})
    assert changed and view.children[0].label == "Open pull request"


async def test_pull_request_button_opens_a_modal_with_the_first_ask_as_title():
    b = bot(Person("chris@acbc.house", is_admin=True))
    i = interaction()
    await b.pull_request_clicked(i, "abcdef012345")
    modal = i.response.modal
    assert isinstance(modal, PullRequestModal)
    payload = modal.to_dict()
    assert payload["title"] == "Open a pull request"
    assert payload["components"][0]["component"]["value"] == "Fix the flaky test"
    assert payload["components"][1]["component"]["required"] is False


async def test_a_thread_is_found_again_from_its_first_messages_dashboard_link():
    b = bot(Person("chris@acbc.house", is_admin=True))
    b._connection.user = types.SimpleNamespace(id=999)
    link = types.SimpleNamespace(url="https://acbc.house/agents/runs/0123456789ab")
    mine = types.SimpleNamespace(author=types.SimpleNamespace(id=999), components=[types.SimpleNamespace(children=[link])])
    assert await b.conversation(FakeThread(7, mine)) == Conversation("abcdef012345", "assistant")
    someone_elses = types.SimpleNamespace(author=types.SimpleNamespace(id=5), components=mine.components)
    assert await b.conversation(FakeThread(8, someone_elses)) is None
    assert await b.conversation(FakeThread(9)) is None


def test_agent_descriptions_fit_discords_100_characters_without_a_cut_word():
    long = ("Answers questions about the home server and makes changes in a copy of its repo. "
            "Replies continue the conversation.")
    assert option_description(long) == "Answers questions about the home server and makes changes in a copy of its repo."
    one = "word " * 40
    cut = option_description(one)
    assert len(cut) <= 100 and cut.endswith("word…")
    assert option_description("Short.") == "Short." and option_description("") is None


async def test_switching_the_model_in_a_thread_applies_to_the_next_reply():
    b = bot(Person("chris@acbc.house", is_admin=True))
    thread = FakeThread(7)
    b.threads[7] = Conversation("abcdef012345", "assistant")
    b.spawn = lambda coro: coro.close()
    i = interaction()
    i.channel = thread
    await b.switch_model(i, "gpt-9")
    assert "can't use gpt-9" in i.response.sent[0][0] and i.response.sent[0][1]["ephemeral"]
    i = interaction()
    i.channel = thread
    await b.switch_model(i, "opus")
    assert "**opus**" in i.response.sent[0][0]
    await b.on_message(FakeMessage(thread, content="go deeper"))
    await b.on_message(FakeMessage(thread, content="and again"))
    assert b.dispatcher.started == [("assistant", "go deeper", "chris@acbc.house", "abcdef012345", "opus"),
                                    ("assistant", "and again", "chris@acbc.house", "abcdef012345")]
