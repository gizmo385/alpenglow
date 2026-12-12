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


class SiteDispatcher(FakeDispatcher):
    def __init__(self, carry_on_run=None):
        super().__init__()
        self.allowed, self.blocked, self.carry_on_run = [], [], carry_on_run

    async def run(self, run_id):
        return {"id": run_id, "profile": "assistant", "session_id": "abcdef012345", "status": "running",
                "holds": [{"host": "pypi.org", "state": "waiting", "until": "2026-12-05T19:00:00+00:00"}]}

    async def answer_permission(self, session_id, kind, subject, allow, by, carry_on=False):
        assert kind == "site"
        if not allow:
            self.blocked.append((session_id, subject, by))
            return {"ok": True}
        self.allowed.append((session_id, subject, by, carry_on))
        return {"ok": True, "run": self.carry_on_run if carry_on else None}


class EditingResponse(FakeResponse):
    def __init__(self):
        super().__init__()
        self.edited = None

    async def edit_message(self, **kw):
        self.edited = kw
        self._done = True


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kw):
        self.sent.append(content)
        return types.SimpleNamespace(id=5, channel=self)


def site_interaction():
    i = interaction()
    i.response = EditingResponse()
    i.channel = FakeChannel()
    return i


async def test_allow_and_deny_a_held_site_by_its_place_in_the_runs_holds():
    from agents_bot.bot import hold_view

    view = hold_view("0123456789ab", 0, "waiting")
    assert [(c.label, c.custom_id) for c in view.children] == [
        ("Allow", "agents:site:allow:0123456789ab:0"), ("Deny", "agents:site:deny:0123456789ab:0")]
    assert hold_view("0123456789ab", 0, "allowed") is None
    assert hold_view("0123456789ab", 0, "refused").children[0].label == "Allow and carry on"

    b = AgentsBot(CFG, SiteDispatcher(), FakeIdentities(Person("chris@acbc.house", is_admin=True)))
    i = site_interaction()
    await b.site_clicked(i, "allow", "0123456789ab", 0)
    assert b.dispatcher.allowed == [("abcdef012345", "pypi.org", "chris@acbc.house", False)]
    assert i.response.edited == {"content": "-# ✓ `pypi.org` allowed by chris@acbc.house", "view": None}
    i = site_interaction()
    await b.site_clicked(i, "deny", "0123456789ab", 0)
    assert b.dispatcher.blocked == [("abcdef012345", "pypi.org", "chris@acbc.house")]
    assert "denied" in i.response.edited["content"]
    i = site_interaction()
    await b.site_clicked(i, "allow", "0123456789ab", 3)  # no such hold
    assert "isn't held" in i.response.sent[0][0]


async def test_allow_and_carry_on_follows_the_new_turn_in_the_thread():
    b = AgentsBot(CFG, SiteDispatcher(carry_on_run="fedcba987654"),
                  FakeIdentities(Person("chris@acbc.house", is_admin=True)))
    spawned = []
    b.spawn = lambda coro: (spawned.append(coro), coro.close())
    i = site_interaction()
    await b.site_clicked(i, "retry", "0123456789ab", 0)
    assert b.dispatcher.allowed[-1][3] is True and len(spawned) == 1
    assert i.channel.sent == ["-# assistant · ◌ *waiting for a slot*"]


LINK = {"id": 9, "kind": "link", "subject": "abs -> youtube-rss:8000", "state": "waiting", "by": None,
        "detail": {"stack": "abs", "target": "youtube-rss", "port": 8000, "reason": "To import a feed.",
                   "guarded": True}}


class LinkDispatcher(FakeDispatcher):
    def __init__(self):
        super().__init__()
        self.answers = []

    async def run(self, run_id):
        return {"id": run_id, "profile": "assistant", "session_id": "abcdef012345", "status": "done",
                "holds": [], "links": [LINK]}

    async def answer_permission(self, session_id, kind, subject, allow, by, carry_on=False):
        self.answers.append((session_id, kind, subject, allow, by))
        return {"ok": True, "run": None}


async def test_allow_and_block_a_link_by_its_id():
    from agents_bot.bot import link_buttons

    view = link_buttons("0123456789ab", 9, "waiting")
    assert [(c.label, c.custom_id) for c in view.children] == [
        ("Allow for this stack", "agents:link:allow:0123456789ab:9"),
        ("Keep blocked", "agents:link:deny:0123456789ab:9")]
    assert link_buttons("0123456789ab", 9, "allowed") is None

    b = AgentsBot(CFG, LinkDispatcher(), FakeIdentities(Person("chris@acbc.house", is_admin=True)))
    i = site_interaction()
    await b.link_clicked(i, "allow", "0123456789ab", 9)
    assert b.dispatcher.answers == [("abcdef012345", "link", "abs -> youtube-rss:8000", True, "chris@acbc.house")]
    assert i.response.edited == {"content": "-# ✓ `abs` may reach `youtube-rss:8000`, allowed by chris@acbc.house",
                                 "view": None}
    i = site_interaction()
    await b.link_clicked(i, "deny", "0123456789ab", 9)
    assert b.dispatcher.answers[-1][3] is False and "blocked by" in i.response.edited["content"]
    i = site_interaction()
    await b.link_clicked(i, "allow", "0123456789ab", 10)  # not one this run asked for
    assert "is gone" in i.response.sent[0][0] and len(b.dispatcher.answers) == 2
    # Through the button's id, as Discord sends it.
    i = site_interaction()
    i.type = __import__("discord").InteractionType.component
    i.data = {"custom_id": "agents:link:allow:0123456789ab:9"}
    await b.on_interaction(i)
    assert len(b.dispatcher.answers) == 3


async def test_strangers_cant_answer_a_link():
    b = AgentsBot(CFG, LinkDispatcher(), FakeIdentities(None))
    i = site_interaction()
    await b.link_clicked(i, "allow", "0123456789ab", 9)
    assert b.dispatcher.answers == [] and "link your Discord account" in i.response.sent[0][0]


async def test_strangers_cant_answer_a_held_site():
    b = AgentsBot(CFG, SiteDispatcher(), FakeIdentities(None))
    i = site_interaction()
    await b.site_clicked(i, "allow", "0123456789ab", 0)
    assert b.dispatcher.allowed == [] and "link your Discord account" in i.response.sent[0][0]


async def test_a_held_site_pings_whoever_sent_the_turn_once(monkeypatch):
    import agents_bot.bot as botmod

    polls = iter([
        {"status": "running", "holds": [{"host": "pypi.org", "state": "waiting"}]},
        {"status": "running", "holds": [{"host": "pypi.org", "state": "refused"}]},
        {"status": "running", "holds": [{"host": "pypi.org", "state": "waiting"}]},  # held again
        {"status": "done", "result": "ok", "holds": [{"host": "pypi.org", "state": "allowed", "by": "chris"}]},
    ])

    class D(SiteDispatcher):
        async def steps(self, run_id, after=-1):
            return []

        async def run(self, run_id):
            return next(polls)

    class Sent:
        def __init__(self, content, kw):
            self.content, self.kw, self.edits = content, kw, []

        async def edit(self, **kw):
            self.edits.append(kw)

    class Channel:
        def __init__(self):
            self.sent = []

        async def send(self, content=None, **kw):
            self.sent.append(Sent(content, kw))
            return self.sent[-1]

    channel = Channel()
    message = Sent("", {})
    message.channel = channel
    real_follow = botmod.follow
    monkeypatch.setattr(botmod, "follow", lambda *a, **kw: real_follow(*a, **{**kw, "poll": 0, "min_gap": 0}))
    b = AgentsBot(CFG, D(), FakeIdentities(Person("chris@acbc.house", is_admin=True)))
    asker = types.SimpleNamespace(id=42, mention="<@42>")
    await b.follow_run(message, "0123456789ab", "assistant", "hi", session_id="abcdef012345", asker=asker)
    first, again = channel.sent
    assert first.content.startswith("<@42> ⏸ It wants to reach `pypi.org`")
    assert [u.id for u in first.kw["allowed_mentions"].users] == [42]
    assert "nobody answered" in first.edits[0]["content"] and first.edits[-1] == {"view": None}
    # Held again after it was refused: a fresh message that pings again.
    assert again.content.startswith("<@42> ⏸") and again.kw["allowed_mentions"].users[0].id == 42
    assert again.edits[0]["content"] == "-# ✓ `pypi.org` allowed by chris" and again.edits[0]["view"] is None


# ── Apply to server ─────────────────────────────────────────────────────

class FakeApplier:
    def __init__(self, preview):
        self.preview_body, self.applied = preview, []

    async def preview(self, session_id, discord_id):
        return self.preview_body

    async def apply(self, session_id, discord_id, sha256, message, link):
        self.applied.append((session_id, discord_id, sha256, message, link))
        return {"commit": "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
                "files": [{"path": "linkwarden/compose.yaml"}], "services": ["linkwarden"]}


PREVIEW = {"patch": "diff", "sha256": "ab" * 32, "title": "Use curl for the healthcheck", "canApply": True,
           "problems": [], "services": ["linkwarden"], "sinceApplied": False,
           "files": [{"path": "linkwarden/compose.yaml", "status": "modified", "added": 2, "removed": 1}]}


class ApplyDispatcher(FakeDispatcher):
    async def session(self, session_id):
        return {**await super().session(session_id), "direct_apply": True}


def apply_bot(person, preview=PREVIEW):
    return AgentsBot(CFG, ApplyDispatcher(), FakeIdentities(person), FakeApplier(preview))


async def test_apply_button_only_with_direct_apply_and_a_token():
    from agents_bot.bot import APPLY_PREFIX

    b = apply_bot(Person("chris@acbc.house", is_admin=True))
    view, _ = await b.answer_view("run1", "abcdef012345", {"status": "done", "changes": "diff --git a/x b/x"})
    labels = [c.label for c in view.children]
    assert labels == ["Open pull request", "Commit to server", "Steps", "Dashboard"]
    assert view.children[1].custom_id == f"{APPLY_PREFIX}abcdef012345"
    # Without the bot's token there's no button, whatever the agent allows.
    b.applier = None
    view, _ = await b.answer_view("run1", "abcdef012345", {"status": "done", "changes": "diff --git a/x b/x"})
    assert "Commit to server" not in [c.label for c in view.children]


async def test_apply_opens_a_modal_that_says_what_it_touches():
    from agents_bot.bot import ApplyModal

    b = apply_bot(Person("chris@acbc.house", is_admin=True))
    i = interaction()
    await b.apply_clicked(i, "abcdef012345")
    modal = i.response.modal
    assert isinstance(modal, ApplyModal)
    payload = modal.to_dict()
    assert payload["title"] == "Commit to server"
    text = payload["components"][0]["content"]
    assert "linkwarden/compose.yaml" in text and "+2 −1" in text and "local checkout" in text
    assert not payload["components"][1]["component"].get("value")


async def test_apply_refused_by_policy_says_why_and_opens_nothing():
    b = apply_bot(Person("chris@acbc.house", is_admin=True),
                  {**PREVIEW, "canApply": False, "problems": ["claude-dispatcher/x: only through a pull request"]})
    i = interaction()
    await b.apply_clicked(i, "abcdef012345")
    (content, kw), = i.response.sent
    assert "needs a pull request" in content and "claude-dispatcher/x" in content and kw["ephemeral"]
    assert i.response.modal is None


async def test_apply_refuses_non_admins():
    b = apply_bot(Person("guest@acbc.house", is_admin=False))
    i = interaction()
    await b.apply_clicked(i, "abcdef012345")
    assert "admin group" in i.response.sent[0][0] and i.response.modal is None


async def test_applying_posts_the_commit_and_what_to_restart():
    b = apply_bot(Person("chris@acbc.house", is_admin=True))
    sent = []

    async def followup(content=None, **kw):
        sent.append((content, kw))

    i = interaction()
    i.followup = types.SimpleNamespace(send=followup)
    await b.send_apply(i, "abcdef012345", PREVIEW, "Use curl")
    assert b.applier.applied == [("abcdef012345", 42, "ab" * 32, "Use curl", "https://acbc.house/agents/runs/run2")]
    content = sent[0][0]
    assert "`4b825dc642cb`" in content and "Restart [linkwarden](<https://acbc.house/services/linkwarden>)" in content
    assert content.startswith("Applied to the server's checkout as `4b825dc642cb`: `linkwarden/compose.yaml`.")
