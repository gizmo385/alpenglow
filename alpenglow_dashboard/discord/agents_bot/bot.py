"""The Discord side: commands, the Run an agent modal, conversations in
threads, pull requests, and run replies.

Every interaction (command, modal submit, button) and every message in a
conversation's thread checks who's asking with the dashboard first: the
Discord account must be linked to a dashboard login in the admin group.
Anyone else is refused, and nothing runs.

An agent that answers once replies where it was asked: the question quoted
over a live activity line, edited with the bot's own token (not the
interaction's, which Discord expires after 15 minutes), then the answer under
the question with the activity line as a footer.

An agent with sessions gets a thread instead. The channel message quotes the
question, the thread holds the answers, and every message posted in the
thread is the next turn of the same session. Which session a thread belongs
to is read back from the Dashboard link on its first message, so threads
keep working after the bot restarts. When a turn changes the agent's repo
copy, its answer carries the diff as changes.diff and, if the agent can open
pull requests, a button that asks for a title and description. If the agent
allows it (direct_apply) and the bot has DISCORD_APPLY_TOKEN, there's also
Apply to server: the dashboard applies the diff to the server's checkout and
commits it there, after a modal that says what it touches. A turn that
changed nothing new has neither. When the egress proxy holds a request to a
site the agent isn't allowed, the thread gets Allow and Deny buttons for it
while the proxy waits, pinging whoever sent that turn; unanswered, it's refused, and "Allow and carry on"
allows it and continues the conversation. Once a pull request is merged, the
dispatcher starts the repo copy over from main, so the next diff and pull
request hold only what came after.

A message in a text channel that starts by mentioning the bot is a question
for whichever agent the dispatcher's router picks (POST /route): started at
once as whoever asked when the router is sure, otherwise a button per likely
agent and Other… for the Run modal.

Nobody is pinged, except whoever sent a turn when a site is held for them.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import re
from dataclasses import dataclass

import discord
from discord import app_commands

from . import render
from .clients import Applier, Dispatcher, DispatcherError, Identities, Person
from .config import Config
from .follow import follow

log = logging.getLogger(__name__)

NO_MENTIONS = discord.AllowedMentions.none()
STEPS_PREFIX = "agents:steps:"
PR_PREFIX = "agents:pr:"
APPLY_PREFIX = "agents:apply:"
SITE_PREFIX = "agents:site:"  # agents:site:<allow|deny|retry>:<run id>:<hold index>
SITE_ID = re.compile(r"(allow|deny|retry):([0-9a-f]{12}):(\d{1,3})")
LINK_PREFIX = "agents:link:"  # agents:link:<allow|deny>:<run id>:<link id>
LINK_ID = re.compile(r"(allow|deny):([0-9a-f]{12}):(\d{1,12})")
ACTION_PREFIX = "agents:action:"  # agents:action:<allow|deny>:<run id>:<action id>
ACTION_ID = LINK_ID
ROUTE_PREFIX = "agents:route:"  # agents:route:<agent>, or * for the Run modal
REROUTE_PREFIX = "agents:reroute:"  # agents:reroute:<run id>
AGENT = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
LOOKING = "👀"
PROMPT_MAX = 4000
RUN_LINK = re.compile(r"/agents/runs/([0-9a-f]{12})$")
SESSION_ID = re.compile(r"[0-9a-f]{12}")


def link_view(cfg: Config) -> discord.ui.View:
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Link account on the dashboard", url=f"{cfg.public_url}/settings/discord"))
    return view


def reroute_button(run_id: str) -> discord.ui.Button:
    """On a run a mention started: the Run modal with the same question, to
    ask another agent."""
    return discord.ui.Button(label="Wrong agent?", style=discord.ButtonStyle.secondary,
                             custom_id=f"{REROUTE_PREFIX}{run_id}")


def route_view(candidates: list[str]) -> discord.ui.View:
    """A button per agent the router thought likely, and Other… for the Run
    modal."""
    view = discord.ui.View(timeout=None)
    for name in candidates[:4]:
        view.add_item(discord.ui.Button(label=name, style=discord.ButtonStyle.primary,
                                        custom_id=f"{ROUTE_PREFIX}{name}"))
    view.add_item(discord.ui.Button(label="Other…", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{ROUTE_PREFIX}*"))
    return view


def run_view(cfg: Config, run_id: str, pr_label: str | None = None, session_id: str | None = None,
             apply: bool = False, reroute: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if reroute:
        view.add_item(reroute_button(run_id))
    if pr_label and session_id:
        view.add_item(discord.ui.Button(label=pr_label, style=discord.ButtonStyle.primary,
                                        custom_id=f"{PR_PREFIX}{session_id}"))
    if apply and session_id:
        view.add_item(discord.ui.Button(label="Commit to server", style=discord.ButtonStyle.secondary,
                                        custom_id=f"{APPLY_PREFIX}{session_id}"))
    view.add_item(discord.ui.Button(label="Steps", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{STEPS_PREFIX}{run_id}"))
    view.add_item(discord.ui.Button(label="Dashboard", url=f"{cfg.public_url}/agents/runs/{run_id}"))
    return view


def link_buttons(run_id: str, link_id: int, state: str | None) -> discord.ui.View | None:
    """Allow and Deny for a link an agent asked for, while it waits."""
    if state != "waiting":
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Allow for this stack", style=discord.ButtonStyle.success,
                                    custom_id=f"{LINK_PREFIX}allow:{run_id}:{link_id}"))
    view.add_item(discord.ui.Button(label="Keep blocked", style=discord.ButtonStyle.danger,
                                    custom_id=f"{LINK_PREFIX}deny:{run_id}:{link_id}"))
    return view


def action_buttons(run_id: str, action_id: int, state: str | None, fits: bool = True) -> discord.ui.View | None:
    """Allow once and Keep blocked for a broker call waiting for a person;
    none if the card can't show the whole call (render.action_fits)."""
    if state != "waiting" or not fits:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Allow this once", style=discord.ButtonStyle.success,
                                    custom_id=f"{ACTION_PREFIX}allow:{run_id}:{action_id}"))
    view.add_item(discord.ui.Button(label="Keep blocked", style=discord.ButtonStyle.danger,
                                    custom_id=f"{ACTION_PREFIX}deny:{run_id}:{action_id}"))
    return view


def hold_view(run_id: str, index: int, state: str | None) -> discord.ui.View | None:
    """Allow and Deny while the proxy holds the request; Allow (and carry on,
    if the turn is over) once it was refused for want of an answer."""
    view = discord.ui.View(timeout=None)
    if state == "waiting":
        view.add_item(discord.ui.Button(label="Allow", style=discord.ButtonStyle.success,
                                        custom_id=f"{SITE_PREFIX}allow:{run_id}:{index}"))
        view.add_item(discord.ui.Button(label="Deny", style=discord.ButtonStyle.danger,
                                        custom_id=f"{SITE_PREFIX}deny:{run_id}:{index}"))
        return view
    if state == "refused":
        view.add_item(discord.ui.Button(label="Allow and carry on", style=discord.ButtonStyle.primary,
                                        custom_id=f"{SITE_PREFIX}retry:{run_id}:{index}"))
        return view
    return None


def conversation_view(cfg: Config, run_id: str, reroute: bool = False) -> discord.ui.View:
    """The thread's first message: a link to the conversation on the
    dashboard, which is also how the bot finds the session again."""
    view = discord.ui.View(timeout=None)
    if reroute:
        view.add_item(reroute_button(run_id))
    view.add_item(discord.ui.Button(label="Dashboard", url=f"{cfg.public_url}/agents/runs/{run_id}"))
    return view


def option_description(text: str, limit: int = 100) -> str | None:
    """An agent's description for the modal's list, where Discord allows 100
    characters: as many whole sentences as fit, else cut at a word."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text or None
    kept = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        joined = f"{kept} {sentence}".strip()
        if len(joined) > limit:
            break
        kept = joined
    if kept:
        return kept
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def diff_file(changes: str) -> discord.File:
    return discord.File(io.BytesIO(changes.encode()), filename="changes.diff")


@dataclass(frozen=True)
class Conversation:
    session_id: str
    agent: str


class AgentsBot(discord.Client):
    def __init__(self, cfg: Config, dispatcher: Dispatcher, identities: Identities, applier: Applier | None = None):
        # Message Content (privileged, switched on in the Developer Portal) so
        # replies in a conversation's thread can be read. Messages anywhere
        # else are ignored.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=NO_MENTIONS)
        self.cfg = cfg
        self.dispatcher = dispatcher
        self.identities = identities
        self.applier = applier
        self.tree = app_commands.CommandTree(self)
        self.tasks: set[asyncio.Task] = set()
        self.threads: dict[int, Conversation | None] = {}  # thread id → its conversation (None: not one)
        self.next_model: dict[int, str] = {}  # thread id → model for its next turn (/agents model)
        self._register()

    # ── setup ───────────────────────────────────────────────────────────

    def _register(self) -> None:
        group = app_commands.Group(name="agents", description="Run the home server's agents")
        guild = discord.Object(id=self.cfg.guild_id) if self.cfg.guild_id else None

        @group.command(name="run", description="Run an agent")
        async def run(interaction: discord.Interaction) -> None:
            await self.open_run_modal(interaction, prefill="")

        @group.command(name="whoami", description="Which server account your Discord account is linked to")
        async def whoami(interaction: discord.Interaction) -> None:
            person = await self.identities.lookup(interaction.user.id)
            if person is None:
                await self.refuse(interaction)
                return
            role = "admin" if person.is_admin else "not in the admin group, so agents are off for you"
            await interaction.response.send_message(f"Linked to **{person.user}** ({role}).", ephemeral=True,
                                                    view=link_view(self.cfg))

        @group.command(name="link", description="Link your Discord account to your server account")
        async def link(interaction: discord.Interaction) -> None:
            await interaction.response.send_message(
                "Sign in on the dashboard and press **Connect Discord**. Discord will ask you to confirm.",
                ephemeral=True, view=link_view(self.cfg))

        @group.command(name="status", description="Runs going now and today's count")
        async def status(interaction: discord.Interaction) -> None:
            if await self.allowed(interaction) is None:
                return
            try:
                lim = await self.dispatcher.limits()
            except DispatcherError as err:
                await interaction.response.send_message(f"Couldn't reach the dispatcher: {err.detail}", ephemeral=True)
                return
            await interaction.response.send_message(
                f"{lim.get('running', 0)} running, {lim.get('queued', 0)} queued · "
                f"{lim.get('runs_today', 0)} of {lim.get('jobs_per_day', '?')} runs today.", ephemeral=True)

        @group.command(name="model", description="Switch the model for this conversation's next replies")
        @app_commands.describe(model="One the agent allows")
        async def model(interaction: discord.Interaction, model: str) -> None:
            await self.switch_model(interaction, model.strip())

        @model.autocomplete("model")
        async def model_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
            return [app_commands.Choice(name=m, value=m) for m in await self.models_here(interaction)
                    if current.lower() in m.lower()][:25]

        @app_commands.context_menu(name="Ask an agent")
        async def ask(interaction: discord.Interaction, message: discord.Message) -> None:
            quoted = "\n".join(f"> {line}" for line in (message.content or "(no text)").splitlines())
            prefill = f"From {message.author.display_name}:\n{quoted}"[: PROMPT_MAX - 200] + "\n\n"
            await self.open_run_modal(interaction, prefill=prefill)

        self.tree.add_command(group, guild=guild)
        self.tree.add_command(ask, guild=guild)

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.cfg.guild_id) if self.cfg.guild_id else None
        synced = await self.tree.sync(guild=guild)
        log.info("registered %d commands %s", len(synced), f"in guild {self.cfg.guild_id}" if guild else "globally")

    async def on_ready(self) -> None:
        log.info("connected as %s", self.user)

    # ── auth ────────────────────────────────────────────────────────────

    async def refuse(self, interaction: discord.Interaction, why: str | None = None) -> None:
        text = why or ("You need to link your Discord account to the server before you can run agents. "
                       "Sign in on the dashboard, then press Connect Discord.")
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True, view=link_view(self.cfg))
        else:
            await interaction.response.send_message(text, ephemeral=True, view=link_view(self.cfg))

    async def allowed(self, interaction: discord.Interaction) -> Person | None:
        """The linked admin behind this interaction, or None after refusing."""
        person = await self.identities.lookup(interaction.user.id)
        if person is None:
            await self.refuse(interaction)
            return None
        if not person.is_admin:
            await self.refuse(interaction, f"{person.user} isn't in the dashboard's admin group, so it can't run agents.")
            return None
        return person

    # ── running ─────────────────────────────────────────────────────────

    async def open_run_modal(self, interaction: discord.Interaction, prefill: str) -> None:
        if await self.allowed(interaction) is None:
            return
        try:
            agents = await self.dispatcher.agents()
        except DispatcherError as err:
            await interaction.response.send_message(f"Couldn't reach the dispatcher: {err.detail}", ephemeral=True)
            return
        if not agents:
            await interaction.response.send_message("No agents can be run from Discord yet.", ephemeral=True)
            return
        await interaction.response.send_modal(RunModal(self, agents[:25], prefill))

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def start_run(self, interaction: discord.Interaction, agent: str, request: str,
                        model: str | None = None) -> None:
        person = await self.allowed(interaction)
        if person is None:
            return
        request = request.strip()
        if not request:
            await interaction.response.send_message("The prompt was empty, so nothing ran.", ephemeral=True)
            return
        try:
            info = next((a for a in await self.dispatcher.agents() if a.get("name") == agent), None)
        except DispatcherError as err:
            await interaction.response.send_message(f"Couldn't reach the dispatcher: {err.detail}", ephemeral=True)
            return
        conversation = bool(info and info.get("sessions"))
        if conversation and not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                f"{agent} has conversations, which need a thread. Start it from a text channel, not a thread or DM.",
                ephemeral=True)
            return
        try:
            run_id = await self.dispatcher.start(agent, request, person.user, model=model)
        except DispatcherError as err:
            await interaction.response.send_message(f"The run didn't start: {err.detail}", ephemeral=True)
            return
        log.info("%s (%s) started %s run %s", person.user, interaction.user.id, agent, run_id)
        if conversation:
            await self.open_conversation(interaction, run_id, agent, request)
            return
        messages, _ = render.run_messages(agent, request, {"status": "queued"}, [])
        await interaction.response.send_message(messages[0], view=run_view(self.cfg, run_id), suppress_embeds=True,
                                                allowed_mentions=NO_MENTIONS)
        message = await self.own_message(interaction, run_id)
        self.spawn(self.follow_run(message, run_id, agent, request))

    async def own_message(self, interaction: discord.Interaction, run_id: str):
        """The interaction's reply as a plain channel message, which can be
        edited with the bot's own token for as long as the run takes; the
        interaction's token lasts 15 minutes."""
        sent = await interaction.original_response()
        if interaction.channel is not None and hasattr(interaction.channel, "fetch_message"):
            try:
                return await interaction.channel.fetch_message(sent.id)
            except discord.HTTPException:
                log.warning("run %s: can't fetch my own message; edits stop after 15 minutes", run_id)
        return sent

    async def open_conversation(self, interaction: discord.Interaction, run_id: str, agent: str, request: str) -> None:
        """The question in the channel, and a thread off it for the
        answers and every reply after."""
        await interaction.response.send_message(render.starter(agent, request), view=conversation_view(self.cfg, run_id),
                                                suppress_embeds=True, allowed_mentions=NO_MENTIONS)
        starter = await self.own_message(interaction, run_id)
        try:
            run = await self.dispatcher.run(run_id)
            thread = await starter.create_thread(name=render.thread_name(request), auto_archive_duration=1440)
        except (DispatcherError, discord.HTTPException) as err:
            log.warning("run %s: couldn't open its thread: %s", run_id, err)
            await interaction.followup.send("Couldn't open a thread for this conversation. It's still running on the "
                                            "dashboard.", ephemeral=True)
            return
        self.threads[thread.id] = Conversation(str(run.get("session_id")), agent)
        live, _ = render.run_messages(agent, request, {"status": "queued"}, [], quote=False)
        message = await thread.send(live[0], suppress_embeds=True, allowed_mentions=NO_MENTIONS)
        self.spawn(self.follow_run(message, run_id, agent, request, session_id=run.get("session_id"),
                                   asker=interaction.user))

    async def follow_run(self, message, run_id: str, agent: str, request: str, session_id: str | None = None,
                         asker: discord.abc.User | None = None, quote: bool | None = None,
                         reroute: bool = False) -> None:
        """Keep the run's message up to date until it's answered. In a
        conversation the question isn't quoted (it's the message above), and
        the answer brings the changes so far and the pull request button.
        Neither is it for a mention, whose answer replies to the question."""
        quote = session_id is None if quote is None else quote
        view = run_view(self.cfg, run_id, reroute=reroute)

        # An InteractionMessage (the fallback) can't set suppress; its embeds
        # were already suppressed when it was sent.
        extra_kw = {} if isinstance(message, discord.InteractionMessage) else {"suppress": True}

        async def publish(messages: list[str], attach: str | None, run: dict) -> None:
            final = run.get("status") in ("done", "failed")
            last_view = view
            files: list[discord.File] = []
            if final and session_id:
                last_view, changed = await self.answer_view(run_id, session_id, run)
                if changed:
                    files.append(diff_file(run["changes"]))
            # The buttons (and changes.diff) go under the footer, on the last message.
            alone = len(messages) == 1
            edit_kw = dict(extra_kw)
            if final and alone and files:
                edit_kw["attachments"] = files
            await message.edit(content=messages[0], view=last_view if alone else None, allowed_mentions=NO_MENTIONS,
                               **edit_kw)
            if not final:
                return
            for i, extra in enumerate(messages[1:], start=2):
                kw: dict = {}
                if i == len(messages):
                    kw = {"view": last_view, "files": files} if files else {"view": last_view}
                await message.channel.send(extra, suppress_embeds=True, allowed_mentions=NO_MENTIONS, **kw)
            if attach:
                await message.channel.send(file=discord.File(io.BytesIO(attach.encode()), filename="answer.md"),
                                           allowed_mentions=NO_MENTIONS)

        # Sites the egress proxy holds for a person: one message each, with
        # Allow and Deny, edited as the answer comes in.
        held: dict[int, tuple[object, str | None]] = {}
        # Links to real services it asked for (proving stacks): one message
        # each, by the link's id. They wait for as long as it takes.
        asked: dict[int, tuple[object, str | None]] = {}
        # Broker calls waiting for a person (restart a container, change a
        # monitor, create a Keycloak client): one message each, by the action's id.
        acting: dict[int, tuple[object, str | None]] = {}

        async def watch(run: dict) -> None:
            if not session_id:
                return
            for act in run.get("actions") or []:
                action_id, state = act.get("id"), act.get("state")
                if not isinstance(action_id, int):
                    continue
                if action_id not in acting:
                    text, mentions = render.action_text(act), NO_MENTIONS
                    if asker is not None and state == "waiting":
                        text = f"{asker.mention} {text}"
                        mentions = discord.AllowedMentions(users=[asker], everyone=False, roles=False)
                    sent = await message.channel.send(text, view=action_buttons(run_id, action_id, state,
                                                                                    render.action_fits(act)),
                                                      suppress_embeds=True, allowed_mentions=mentions)
                    acting[action_id] = (sent, state)
                elif acting[action_id][1] != state:
                    await acting[action_id][0].edit(content=render.action_text(act),
                                                    view=action_buttons(run_id, action_id, state, render.action_fits(act)))
                    acting[action_id] = (acting[action_id][0], state)
            for link in run.get("links") or []:
                link_id, state = link.get("id"), link.get("state")
                if not isinstance(link_id, int):
                    continue
                if link_id not in asked:
                    text, mentions = render.link_text(link), NO_MENTIONS
                    if asker is not None and state == "waiting":
                        text = f"{asker.mention} {text}"
                        mentions = discord.AllowedMentions(users=[asker], everyone=False, roles=False)
                    sent = await message.channel.send(text, view=link_buttons(run_id, link_id, state),
                                                      suppress_embeds=True, allowed_mentions=mentions)
                    asked[link_id] = (sent, state)
                elif asked[link_id][1] != state:
                    await asked[link_id][0].edit(content=render.link_text(link),
                                                 view=link_buttons(run_id, link_id, state))
                    asked[link_id] = (asked[link_id][0], state)
            for i, hold in enumerate(run.get("holds") or []):
                state = hold.get("state")
                # A host held again keeps its place in holds and goes back to
                # waiting: that's a new question, so a new message (and ping).
                if i in held and state == "waiting" and held[i][1] != "waiting":
                    await held[i][0].edit(view=None)
                    del held[i]
                if i not in held:
                    # The one ping the bot makes: whoever sent this turn, so a
                    # held request isn't missed in the minute it waits.
                    text, mentions = render.hold_text(hold), NO_MENTIONS
                    if asker is not None and state == "waiting":
                        text = f"{asker.mention} {text}"
                        mentions = discord.AllowedMentions(users=[asker], everyone=False, roles=False)
                    sent = await message.channel.send(text, view=hold_view(run_id, i, state),
                                                      suppress_embeds=True, allowed_mentions=mentions)
                    held[i] = (sent, state)
                elif held[i][1] != state:
                    await held[i][0].edit(content=render.hold_text(hold), view=hold_view(run_id, i, state))
                    held[i] = (held[i][0], state)

        await follow(self.dispatcher, run_id, agent, request, publish, quote=quote, watch=watch)

    async def answer_view(self, run_id: str, session_id: str, run: dict) -> tuple[discord.ui.View, bool]:
        """The answer's buttons, and whether this turn changed the repo copy.
        Steps and Dashboard always; Open or Update pull request only when
        this turn's changes differ from the turn before's, so a reply that
        touched nothing doesn't bring the diff and button back."""
        plain = run_view(self.cfg, run_id)
        if not run.get("changes") or run.get("status") != "done":
            return plain, False
        try:
            sess = await self.dispatcher.session(session_id)
            ids = [r.get("id") for r in sess.get("runs") or []]
            before = ids[ids.index(run_id) - 1] if run_id in ids and ids.index(run_id) > 0 else None
            if before and (await self.dispatcher.run(before)).get("changes") == run["changes"]:
                return plain, False
        except DispatcherError as err:
            log.warning("session %s: couldn't load it: %s", session_id, err.detail)
            return plain, True
        apply = bool(sess.get("direct_apply") and self.applier is not None)
        if not sess.get("pull_requests") and not apply:
            return plain, True
        label = None
        if sess.get("pull_requests"):
            label = "Update pull request" if (sess.get("session") or {}).get("pr_number") else "Open pull request"
        return run_view(self.cfg, run_id, pr_label=label, session_id=session_id, apply=apply), True

    # ── conversations ───────────────────────────────────────────────────

    def _run_link(self, message) -> str | None:
        """The run id in a Dashboard link on one of the bot's own messages."""
        if message is None or self.user is None or message.author.id != self.user.id:
            return None
        return next((m.group(1) for row in message.components for c in getattr(row, "children", [])
                     if (m := RUN_LINK.search(getattr(c, "url", None) or ""))), None)

    async def conversation(self, thread: discord.Thread) -> Conversation | None:
        """The conversation a thread belongs to, or None if it isn't one of
        the bot's. Remembered, and otherwise read from the Dashboard link on
        the message the thread was opened from, or, for a thread opened off
        someone's mention, on the bot's first message in it."""
        if thread.id in self.threads:
            return self.threads[thread.id]
        found = None
        try:
            starter = thread.starter_message or await thread.parent.fetch_message(thread.id)
        except (discord.HTTPException, AttributeError):
            starter = None
        run_id = self._run_link(starter)
        if run_id is None and starter is not None and self.user is not None and starter.author.id != self.user.id \
                and self.mentions_me(starter):
            try:
                async for first in thread.history(limit=5, oldest_first=True):
                    if self.user is not None and first.author.id == self.user.id:
                        run_id = self._run_link(first)
                        break
            except discord.HTTPException as err:
                log.warning("thread %s: couldn't read its first messages: %s", thread.id, err)
                return None  # don't remember: it may work next time
        if run_id:
            try:
                run = await self.dispatcher.run(run_id)
                if run.get("session_id"):
                    found = Conversation(str(run["session_id"]), str(run["profile"]))
            except DispatcherError as err:
                log.warning("thread %s: couldn't look up run %s: %s", thread.id, run_id, err.detail)
                return None  # don't remember: it may work next time
        self.threads[thread.id] = found
        return found

    async def on_message(self, message: discord.Message) -> None:
        """A message in a conversation's thread is the next turn, and a
        message in a text channel that starts by mentioning the bot is a
        question for whichever agent the router picks."""
        if message.author.bot:
            return
        if isinstance(message.channel, discord.TextChannel):
            question = self.mention_question(message)
            if question is not None:
                await self.on_mention(message, question)
            return
        if not isinstance(message.channel, discord.Thread):
            return
        conv = await self.conversation(message.channel)
        if conv is None:
            if self.mentions_me(message):
                await message.reply("Mention me in a text channel to ask an agent: conversations open a thread "
                                    "there.", mention_author=False, allowed_mentions=NO_MENTIONS, delete_after=60)
            return
        text = self.without_mention(message.content or "").strip()
        if not text:
            return
        person = await self.identities.lookup(message.author.id)
        if person is None or not person.is_admin:
            why = ("Link your Discord account on the dashboard to talk to agents." if person is None
                   else f"{person.user} isn't in the dashboard's admin group, so it can't talk to agents.")
            await message.reply(why, view=link_view(self.cfg), mention_author=False, allowed_mentions=NO_MENTIONS,
                                delete_after=60)
            return
        try:
            run_id = await self.dispatcher.start(conv.agent, text, person.user, session=conv.session_id,
                                                 model=self.next_model.get(message.channel.id))
            # The dispatcher keeps it for the conversation from here.
            self.next_model.pop(message.channel.id, None)
        except DispatcherError as err:
            why = ("It's still answering the last message. Send this again once that's done." if err.status == 409
                   else f"That didn't start: {err.detail}")
            await message.reply(why, mention_author=False, allowed_mentions=NO_MENTIONS)
            return
        log.info("%s (%s) replied in %s session %s: run %s", person.user, message.author.id, conv.agent,
                 conv.session_id, run_id)
        live, _ = render.run_messages(conv.agent, text, {"status": "queued"}, [], quote=False)
        reply = await message.reply(live[0], mention_author=False, suppress_embeds=True, allowed_mentions=NO_MENTIONS)
        self.spawn(self.follow_run(reply, run_id, conv.agent, text, session_id=conv.session_id,
                                   asker=message.author))

    # ── mentions ────────────────────────────────────────────────────────

    def _mention(self) -> re.Pattern | None:
        if self.user is None:
            return None
        return re.compile(rf"\s*<@!?{self.user.id}>\s*", re.S)

    def mentions_me(self, message) -> bool:
        pattern = self._mention()
        return bool(pattern and pattern.match(getattr(message, "content", None) or ""))

    def without_mention(self, text: str) -> str:
        pattern = self._mention()
        return pattern.sub("", text, count=1) if pattern and pattern.match(text) else text

    def mention_question(self, message) -> str | None:
        """The question in a message that starts by mentioning the bot, with
        the message it replies to quoted above it (like Ask an agent), or
        None if it doesn't start with a mention. A mention anywhere else in
        a message is just talk, and starts nothing."""
        if not self.mentions_me(message):
            return None
        question = self.without_mention(message.content or "").strip()
        ref = getattr(message, "reference", None)
        replied = getattr(ref, "resolved", None) if ref is not None else None
        if isinstance(replied, discord.Message) and (replied.content or "").strip():
            quoted = "\n".join(f"> {line}" for line in replied.content.splitlines())
            question = f"From {replied.author.display_name}:\n{quoted}"[: PROMPT_MAX - 500] + "\n\n" + question
        return question[:PROMPT_MAX]

    async def on_mention(self, message, question: str) -> None:
        """Ask the router which agent should take it. Confident: start it now
        as the person who asked, replying to their message. Otherwise a
        button for each likely agent, and Other… for the Run modal."""
        person = await self.identities.lookup(message.author.id)
        if person is None or not person.is_admin:
            why = ("Link your Discord account on the dashboard to ask agents." if person is None
                   else f"{person.user} isn't in the dashboard's admin group, so it can't ask agents.")
            await message.reply(why, view=link_view(self.cfg), mention_author=False, allowed_mentions=NO_MENTIONS,
                                delete_after=60)
            return
        if not question.strip():
            await message.reply("Ask me something after the mention, like \"why did immich restart last night?\". "
                                "Start with an agent's name and a colon (`ops: …`) to pick the agent yourself.",
                                mention_author=False, allowed_mentions=NO_MENTIONS)
            return
        with contextlib.suppress(discord.HTTPException):
            await message.add_reaction(LOOKING)
        try:
            decision = await self.dispatcher.route(question)
        except DispatcherError as err:
            why = "routing is off" if err.status == 404 else err.detail
            await message.reply(f"Couldn't pick an agent for this ({why}). Pick one:", view=route_view([]),
                                mention_author=False, allowed_mentions=NO_MENTIONS, suppress_embeds=True)
            return
        finally:
            if self.user is not None:
                with contextlib.suppress(discord.HTTPException):
                    await message.remove_reaction(LOOKING, self.user)
        agent = decision.get("agent")
        request = (decision.get("request") or question).strip()
        log.info("%s (%s) mentioned the bot: routed to %s (confident=%s, %s)", person.user, message.author.id,
                 agent, decision.get("confident"), decision.get("backend"))
        if isinstance(agent, str) and AGENT.fullmatch(agent) and decision.get("confident"):
            await self.start_from_message(message, person, agent, request)
            return
        candidates = [c for c in decision.get("candidates") or [] if isinstance(c, str) and AGENT.fullmatch(c)]
        await message.reply(render.route_question(candidates, decision.get("reason")), view=route_view(candidates),
                            mention_author=False, allowed_mentions=NO_MENTIONS, suppress_embeds=True)

    async def start_from_message(self, message, person: Person, agent: str, request: str) -> None:
        """start_run, for a mention: the same run, started as the person who
        asked, answering as a reply to their message (there's no interaction
        to answer). A conversation's thread opens off their message itself."""
        try:
            info = next((a for a in await self.dispatcher.agents() if a.get("name") == agent), None)
            run_id = await self.dispatcher.start(agent, request, person.user)
        except DispatcherError as err:
            await message.reply(f"{agent} didn't start: {err.detail}", mention_author=False,
                                allowed_mentions=NO_MENTIONS)
            return
        log.info("%s (%s) started %s run %s from a mention", person.user, message.author.id, agent, run_id)
        if not (info and info.get("sessions")):
            live, _ = render.run_messages(agent, request, {"status": "queued"}, [], quote=False)
            sent = await message.reply(live[0], view=run_view(self.cfg, run_id, reroute=True), mention_author=False,
                                       suppress_embeds=True, allowed_mentions=NO_MENTIONS)
            self.spawn(self.follow_run(sent, run_id, agent, request, quote=False, reroute=True))
            return
        # The thread opens off the question itself. Its first message carries
        # the Dashboard link, which is how the thread is found again after a
        # restart (conversation()).
        try:
            run = await self.dispatcher.run(run_id)
            thread = await message.create_thread(name=render.thread_name(request), auto_archive_duration=1440)
        except (DispatcherError, discord.HTTPException) as err:
            log.warning("run %s: couldn't open its thread: %s", run_id, err)
            await message.reply("Couldn't open a thread for this conversation. It's still running on the dashboard.",
                                view=conversation_view(self.cfg, run_id), mention_author=False,
                                allowed_mentions=NO_MENTIONS)
            return
        self.threads[thread.id] = Conversation(str(run.get("session_id")), agent)
        live, _ = render.run_messages(agent, request, {"status": "queued"}, [], quote=False)
        first = await thread.send(live[0], view=run_view(self.cfg, run_id, reroute=True), suppress_embeds=True,
                                  allowed_mentions=NO_MENTIONS)
        self.spawn(self.follow_run(first, run_id, agent, request, session_id=run.get("session_id"),
                                   asker=message.author, reroute=True))

    async def routed_question(self, interaction: discord.Interaction) -> str | None:
        """The question behind a route button: the mention its message
        replies to, read again (custom ids are too short to carry it)."""
        ref = getattr(interaction.message, "reference", None)
        channel = interaction.channel
        if ref is None or ref.message_id is None or channel is None or not hasattr(channel, "fetch_message"):
            return None
        try:
            original = await channel.fetch_message(ref.message_id)
        except discord.HTTPException:
            return None
        question = self.mention_question(original)
        return question.strip() if question and question.strip() else None

    async def route_clicked(self, interaction: discord.Interaction, target: str) -> None:
        if await self.allowed(interaction) is None:
            return
        question = await self.routed_question(interaction)
        if question is None:
            await interaction.response.send_message("Couldn't find the question (was it deleted?). Use /agents run.",
                                                    ephemeral=True)
            return
        if target == "*":
            await self.open_run_modal(interaction, prefill=question)
            return
        await self.start_run(interaction, target, question)
        if interaction.message is not None:
            with contextlib.suppress(discord.HTTPException):
                await interaction.message.edit(content=f"Sent to {target}.", view=None)

    async def reroute_clicked(self, interaction: discord.Interaction, run_id: str) -> None:
        """Wrong agent? on a routed run: the Run modal with its question.
        The first run carries on; this starts another."""
        if await self.allowed(interaction) is None:
            return
        try:
            request = (await self.dispatcher.run(run_id)).get("request") or ""
        except DispatcherError as err:
            await interaction.response.send_message(f"Couldn't load that run: {err.detail}", ephemeral=True)
            return
        await self.open_run_modal(interaction, prefill=request[:PROMPT_MAX])

    async def models_here(self, interaction: discord.Interaction) -> list[str]:
        """The models the conversation in this thread may switch to."""
        if not isinstance(interaction.channel, discord.Thread):
            return []
        conv = await self.conversation(interaction.channel)
        if conv is None:
            return []
        try:
            agent = next((a for a in await self.dispatcher.agents() if a.get("name") == conv.agent), None)
        except DispatcherError:
            return []
        return list((agent or {}).get("models") or [])

    async def switch_model(self, interaction: discord.Interaction, model: str) -> None:
        if await self.allowed(interaction) is None:
            return
        conv = (await self.conversation(interaction.channel)
                if isinstance(interaction.channel, discord.Thread) else None)
        if conv is None:
            await interaction.response.send_message("Use this in a conversation's thread.", ephemeral=True)
            return
        allowed = await self.models_here(interaction)
        if model not in allowed:
            choice = ", ".join(allowed) or "none"
            await interaction.response.send_message(f"{conv.agent} can't use {model}. It allows: {choice}.",
                                                    ephemeral=True)
            return
        self.next_model[interaction.channel.id] = model
        await interaction.response.send_message(
            f"-# Replies here use **{model}** from the next message on. The first one re-reads the conversation "
            "at full price, since the cache is per model.", allowed_mentions=NO_MENTIONS)

    # ── sites ───────────────────────────────────────────────────────────

    async def site_clicked(self, interaction: discord.Interaction, action: str, run_id: str, index: int) -> None:
        """Allow or Deny what an agent is waiting on a person for (a site the
        proxy held, or another kind of permission request), by its place in
        the run's holds (a host is too long for a button's id)."""
        person = await self.allowed(interaction)
        if person is None:
            return
        try:
            run = await self.dispatcher.run(run_id)
            holds = run.get("holds") or []
            if index >= len(holds) or not run.get("session_id"):
                await interaction.response.send_message("That request isn't held any more.", ephemeral=True)
                return
            (kind, host), session_id = render.hold_kind(holds[index]), str(run["session_id"])
            if action == "deny":
                await self.dispatcher.answer_permission(session_id, kind, host, False, person.user)
                state = "blocked"
                out = {}
            else:
                out = await self.dispatcher.answer_permission(session_id, kind, host, True, person.user,
                                                              carry_on=action == "retry")
                state = "allowed"
        except DispatcherError as err:
            await interaction.response.send_message(f"That didn't go through: {err.detail}", ephemeral=True)
            return
        log.info("%s %s %s in session %s", person.user, state, host, session_id)
        await interaction.response.edit_message(
            content=render.hold_text({"kind": kind, "subject": host, "state": state, "by": person.user}), view=None)
        if out.get("run") and interaction.channel is not None:
            # Allowed after the turn ended: the conversation carries on.
            request = f"{host} is allowed now. Carry on from where you stopped."
            agent = str(run.get("profile"))
            live, _ = render.run_messages(agent, request, {"status": "queued"}, [], quote=False)
            sent = await interaction.channel.send(live[0], suppress_embeds=True, allowed_mentions=NO_MENTIONS)
            self.spawn(self.follow_run(sent, str(out["run"]), agent, request, session_id=session_id,
                                       asker=interaction.user))

    async def link_clicked(self, interaction: discord.Interaction, action: str, run_id: str, link_id: int) -> None:
        """Allow or keep blocked a link a run asked for. The dispatcher only
        takes the answer for a link that run's conversation asked for."""
        person = await self.allowed(interaction)
        if person is None:
            return
        try:
            run = await self.dispatcher.run(run_id)
            link = next((ln for ln in run.get("links") or [] if ln.get("id") == link_id), None)
            if link is None or not run.get("session_id"):
                await interaction.response.send_message("That request is gone (its stack was taken down).",
                                                        ephemeral=True)
                return
            allow = action == "allow"
            await self.dispatcher.answer_permission(str(run["session_id"]), "link", str(link["subject"]), allow,
                                                    person.user)
        except DispatcherError as err:
            await interaction.response.send_message(f"That didn't go through: {err.detail}", ephemeral=True)
            return
        log.info("%s %s link %s", person.user, "allowed" if allow else "blocked", link["subject"])
        await interaction.response.edit_message(
            content=render.link_text({**link, "state": "allowed" if allow else "blocked", "by": person.user}),
            view=None)

    async def action_clicked(self, interaction: discord.Interaction, choice: str, run_id: str,
                             action_id: int) -> None:
        """Allow once or keep blocked a broker call a run asked a person for.
        The dispatcher only takes the answer for an action that run's
        conversation asked for. Allowed once the run has stopped, it runs
        then and the conversation carries on with the result."""
        person = await self.allowed(interaction)
        if person is None:
            return
        try:
            run = await self.dispatcher.run(run_id)
            act = next((a for a in run.get("actions") or [] if a.get("id") == action_id), None)
            if act is None or not run.get("session_id"):
                await interaction.response.send_message("That request is gone.", ephemeral=True)
                return
            allow = choice == "allow"
            if allow and not render.action_fits(act):
                await interaction.response.send_message(
                    "That call is too long to show here in full; answer it on the conversation's page.",
                    ephemeral=True)
                return
            session_id = str(run["session_id"])
            sess = await self.dispatcher.session(session_id)
            busy = any(r.get("status") in ("queued", "running") for r in sess.get("runs") or [])
            out = await self.dispatcher.answer_permission(session_id, "action", str(act["subject"]), allow,
                                                          person.user, carry_on=allow and not busy)
        except DispatcherError as err:
            await interaction.response.send_message(f"That didn't go through: {err.detail}", ephemeral=True)
            return
        log.info("%s %s action %s", person.user, "allowed" if allow else "blocked", act["subject"])
        await interaction.response.edit_message(
            content=render.action_text({**act, "state": "allowed" if allow else "blocked", "by": person.user}),
            view=None)
        if out.get("run") and interaction.channel is not None:
            # Allowed after the turn ended: it ran, and the conversation carries on with its result.
            request = f"{act['subject']} is allowed and has run. Carry on from where you stopped."
            agent = str(run.get("profile"))
            live, _ = render.run_messages(agent, request, {"status": "queued"}, [], quote=False)
            sent = await interaction.channel.send(live[0], suppress_embeds=True, allowed_mentions=NO_MENTIONS)
            self.spawn(self.follow_run(sent, str(out["run"]), agent, request, session_id=session_id,
                                       asker=interaction.user))

    # ── pull requests ───────────────────────────────────────────────────

    async def pull_request_clicked(self, interaction: discord.Interaction, session_id: str) -> None:
        person = await self.allowed(interaction)
        if person is None:
            return
        try:
            sess = await self.dispatcher.session(session_id)
        except DispatcherError as err:
            await interaction.response.send_message(f"Couldn't load the conversation: {err.detail}", ephemeral=True)
            return
        runs = sess.get("runs") or []
        if any(r.get("status") in ("queued", "running") for r in runs):
            await interaction.response.send_message("Wait for it to finish answering, then try again.", ephemeral=True)
            return
        if (sess.get("session") or {}).get("pr_number"):
            # An existing pull request keeps its title and description.
            await interaction.response.defer(thinking=True)
            await self.send_pull_request(interaction, person, session_id, runs)
            return
        first = next((r.get("request") or r.get("title") for r in runs if r.get("request") or r.get("title")), "")
        await interaction.response.send_modal(PullRequestModal(self, session_id, runs, first))

    async def send_pull_request(self, interaction: discord.Interaction, person: Person, session_id: str,
                                runs: list[dict], title: str | None = None, description: str | None = None) -> None:
        """Open or update it (the interaction is already deferred) and say so
        in the thread."""
        latest = runs[-1]["id"] if runs else None
        link = f"{self.cfg.public_url}/agents/runs/{latest}" if latest else None
        try:
            pr = await self.dispatcher.pull_request(session_id, person.user, title, description, link)
        except DispatcherError as err:
            await interaction.followup.send(f"The pull request didn't go through: {err.detail}", ephemeral=True)
            return
        what = "Opened draft pull request" if pr.get("created") else "Added the latest changes to pull request"
        await interaction.followup.send(f"{what} [#{pr.get('number')}](<{pr.get('url')}>).",
                                        allowed_mentions=NO_MENTIONS)

    # ── apply to server ─────────────────────────────────────────────────

    async def apply_clicked(self, interaction: discord.Interaction, session_id: str) -> None:
        """What would be applied, from the dashboard; refused there if it
        can't be, otherwise a modal that says what it touches and asks for
        the commit message."""
        if await self.allowed(interaction) is None:
            return
        if self.applier is None:
            await interaction.response.send_message("Commit to server isn't set up for the bot.", ephemeral=True)
            return
        try:
            preview = await self.applier.preview(session_id, interaction.user.id)
        except DispatcherError as err:
            await interaction.response.send_message(f"Can't apply it: {err.detail}", ephemeral=True)
            return
        if not preview.get("canApply"):
            reasons = "\n".join(f"- {p}" for p in (preview.get("problems") or [])[:8])
            await interaction.response.send_message(
                f"This can't be applied directly, so it needs a pull request:\n{reasons}"[:1900], ephemeral=True,
                allowed_mentions=NO_MENTIONS)
            return
        await interaction.response.send_modal(ApplyModal(self, session_id, preview))

    async def send_apply(self, interaction: discord.Interaction, session_id: str, preview: dict,
                         message: str | None) -> None:
        """Apply it (the interaction is already deferred) and say so in the thread."""
        try:
            sess = await self.dispatcher.session(session_id)
            runs = sess.get("runs") or []
        except DispatcherError:
            runs = []
        link = f"{self.cfg.public_url}/agents/runs/{runs[-1]['id']}" if runs else None
        try:
            done = await self.applier.apply(session_id, interaction.user.id, preview["sha256"], message, link)
        except DispatcherError as err:
            await interaction.followup.send(f"It wasn't applied: {err.detail}", ephemeral=True,
                                            allowed_mentions=NO_MENTIONS)
            return
        await interaction.followup.send(render.applied_text(done, self.cfg.public_url), allowed_mentions=NO_MENTIONS,
                                        suppress_embeds=True)

    # ── buttons ─────────────────────────────────────────────────────────

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Buttons on run messages, by custom id, so they keep working after
        the bot restarts."""
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if custom_id.startswith(ROUTE_PREFIX):
            target = custom_id.removeprefix(ROUTE_PREFIX)
            if target == "*" or AGENT.fullmatch(target):
                await self.route_clicked(interaction, target)
            return
        if custom_id.startswith(REROUTE_PREFIX):
            run_id = custom_id.removeprefix(REROUTE_PREFIX)
            if SESSION_ID.fullmatch(run_id):
                await self.reroute_clicked(interaction, run_id)
            return
        if custom_id.startswith(SITE_PREFIX):
            if m := SITE_ID.fullmatch(custom_id.removeprefix(SITE_PREFIX)):
                await self.site_clicked(interaction, m.group(1), m.group(2), int(m.group(3)))
            return
        if custom_id.startswith(LINK_PREFIX):
            if m := LINK_ID.fullmatch(custom_id.removeprefix(LINK_PREFIX)):
                await self.link_clicked(interaction, m.group(1), m.group(2), int(m.group(3)))
            return
        if custom_id.startswith(ACTION_PREFIX):
            if m := ACTION_ID.fullmatch(custom_id.removeprefix(ACTION_PREFIX)):
                await self.action_clicked(interaction, m.group(1), m.group(2), int(m.group(3)))
            return
        if custom_id.startswith(APPLY_PREFIX):
            session_id = custom_id.removeprefix(APPLY_PREFIX)
            if SESSION_ID.fullmatch(session_id):
                await self.apply_clicked(interaction, session_id)
            return
        if custom_id.startswith(PR_PREFIX):
            session_id = custom_id.removeprefix(PR_PREFIX)
            if SESSION_ID.fullmatch(session_id):
                await self.pull_request_clicked(interaction, session_id)
            return
        if not custom_id.startswith(STEPS_PREFIX):
            return
        if await self.allowed(interaction) is None:
            return
        run_id = custom_id.removeprefix(STEPS_PREFIX)
        try:
            steps = await self.dispatcher.steps(run_id)
        except DispatcherError as err:
            await interaction.response.send_message(f"Couldn't load the steps: {err.detail}", ephemeral=True)
            return
        await interaction.response.send_message(render.steps_text(steps), ephemeral=True,
                                                view=run_view(self.cfg, run_id), allowed_mentions=NO_MENTIONS)


class RunModal(discord.ui.Modal, title="Run an agent"):
    def __init__(self, bot: AgentsBot, agents: list[dict], prefill: str):
        super().__init__(timeout=900)
        self.bot = bot
        self.agent = discord.ui.Select(
            placeholder="Pick an agent",
            options=[discord.SelectOption(label=a["name"][:100], value=a["name"],
                                          description=option_description(a.get("description") or ""))
                     for a in agents],
            min_values=1, max_values=1,
        )
        self.prompt = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=PROMPT_MAX,
                                           default=prefill or None, placeholder="What should it look into?")
        self.add_item(discord.ui.Label(text="Agent", component=self.agent))
        self.add_item(discord.ui.Label(text="Prompt", description="Up to 4,000 characters", component=self.prompt))
        models = list(dict.fromkeys(m for a in agents for m in a.get("models") or []))
        self.model: discord.ui.Select | None = None
        if models:
            self.model = discord.ui.Select(
                placeholder="The agent's default",
                options=[discord.SelectOption(label=m[:100], value=m) for m in models[:25]],
                min_values=0, max_values=1, required=False,
            )
            self.add_item(discord.ui.Label(text="Model", description="Optional. Not every agent allows every model.",
                                           component=self.model))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        model = self.model.values[0] if self.model is not None and self.model.values else None
        await self.bot.start_run(interaction, self.agent.values[0], self.prompt.value, model)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("run modal failed", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong starting that run.", ephemeral=True)


class PullRequestModal(discord.ui.Modal, title="Open a pull request"):
    def __init__(self, bot: AgentsBot, session_id: str, runs: list[dict], first_request: str):
        super().__init__(timeout=900)
        self.bot = bot
        self.session_id = session_id
        self.runs = runs
        default = (first_request or "").strip().splitlines()[0][:120] if (first_request or "").strip() else None
        self.pr_title = discord.ui.TextInput(style=discord.TextStyle.short, max_length=120, default=default,
                                             placeholder="What the change does")
        self.description = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=PROMPT_MAX,
                                                required=False, placeholder="Why, and anything a reviewer should know")
        self.add_item(discord.ui.Label(text="Title", component=self.pr_title))
        self.add_item(discord.ui.Label(text="Description", description="Optional. Left empty, it lists what was asked.",
                                       component=self.description))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        person = await self.bot.allowed(interaction)
        if person is None:
            return
        await interaction.response.defer(thinking=True)
        await self.bot.send_pull_request(interaction, person, self.session_id, self.runs,
                                         self.pr_title.value.strip() or None, self.description.value.strip() or None)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("pull request modal failed", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong opening that pull request.", ephemeral=True)


class ApplyModal(discord.ui.Modal, title="Commit to server"):
    """Submitting it is the confirmation: it says which files and services
    change, and carries the hash of the diff the dashboard showed, so a newer
    turn can't swap in something else."""

    def __init__(self, bot: AgentsBot, session_id: str, preview: dict):
        super().__init__(timeout=900)
        self.bot = bot
        self.session_id = session_id
        self.preview = preview
        self.add_item(discord.ui.TextDisplay(render.apply_summary(preview)))
        self.message = discord.ui.TextInput(style=discord.TextStyle.short, max_length=100,
                                            placeholder="What the fix does")
        self.add_item(discord.ui.Label(text="Commit message", component=self.message))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if await self.bot.allowed(interaction) is None:
            return
        await interaction.response.defer(thinking=True)
        await self.bot.send_apply(interaction, self.session_id, self.preview, self.message.value.strip() or None)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("apply modal failed", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong applying that.", ephemeral=True)
