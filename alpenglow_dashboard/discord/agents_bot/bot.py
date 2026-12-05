"""The Discord side: commands, the Run an agent modal, and run replies.

Every interaction (command, modal submit, button) checks who's asking with the
dashboard first: the Discord account must be linked to a dashboard login in
the admin group. Anyone else gets a reply only they can see, and nothing runs.

Phase 1 runs agents that answer once (no ``sessions``). Their answer replaces
the activity line in the same message, which the bot keeps editing with its
own token (not the interaction's, which Discord expires after 15 minutes),
then a short reply pings whoever asked.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time

import discord
from discord import app_commands

from . import render
from .clients import Dispatcher, DispatcherError, Identities, Person
from .config import Config
from .follow import follow

log = logging.getLogger(__name__)

NO_MENTIONS = discord.AllowedMentions.none()
STEPS_PREFIX = "agents:steps:"
PROMPT_MAX = 4000


def link_view(cfg: Config) -> discord.ui.View:
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Link account on the dashboard", url=f"{cfg.public_url}/settings/discord"))
    return view


def run_view(cfg: Config, run_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Steps", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{STEPS_PREFIX}{run_id}"))
    view.add_item(discord.ui.Button(label="Dashboard", url=f"{cfg.public_url}/agents/runs/{run_id}"))
    return view


class AgentsBot(discord.Client):
    def __init__(self, cfg: Config, dispatcher: Dispatcher, identities: Identities):
        # No privileged intents: phase 1 reads no messages, only interactions.
        super().__init__(intents=discord.Intents.none(), allowed_mentions=NO_MENTIONS)
        self.cfg = cfg
        self.dispatcher = dispatcher
        self.identities = identities
        self.tree = app_commands.CommandTree(self)
        self.tasks: set[asyncio.Task] = set()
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
            agents = [a for a in await self.dispatcher.agents() if not a.get("sessions")]
        except DispatcherError as err:
            await interaction.response.send_message(f"Couldn't reach the dispatcher: {err.detail}", ephemeral=True)
            return
        if not agents:
            await interaction.response.send_message("No agents can be run from Discord yet.", ephemeral=True)
            return
        await interaction.response.send_modal(RunModal(self, agents[:25], prefill))

    async def start_run(self, interaction: discord.Interaction, agent: str, request: str) -> None:
        person = await self.allowed(interaction)
        if person is None:
            return
        request = request.strip()
        if not request:
            await interaction.response.send_message("The prompt was empty, so nothing ran.", ephemeral=True)
            return
        try:
            run_id = await self.dispatcher.start(agent, request, person.user)
        except DispatcherError as err:
            await interaction.response.send_message(f"The run didn't start: {err.detail}", ephemeral=True)
            return
        log.info("%s (%s) started %s run %s", person.user, interaction.user.id, agent, run_id)
        messages, _ = render.run_messages(agent, request, {"status": "queued"}, [])
        await interaction.response.send_message(messages[0], view=run_view(self.cfg, run_id), suppress_embeds=True,
                                                allowed_mentions=NO_MENTIONS)
        sent = await interaction.original_response()
        # A plain channel message can be edited with the bot's own token for as
        # long as the run takes; the interaction's token lasts 15 minutes.
        message: discord.Message | discord.InteractionMessage = sent
        if interaction.channel is not None and hasattr(interaction.channel, "fetch_message"):
            try:
                message = await interaction.channel.fetch_message(sent.id)
            except discord.HTTPException:
                log.warning("run %s: can't fetch my own message; edits stop after 15 minutes", run_id)
        task = asyncio.create_task(self.follow_and_reply(message, interaction.user, run_id, agent, request))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def follow_and_reply(self, message, user: discord.abc.User, run_id: str, agent: str, request: str) -> None:
        started = time.monotonic()
        view = run_view(self.cfg, run_id)

        # An InteractionMessage (the fallback) can't set suppress; its embeds
        # were already suppressed when it was sent.
        extra_kw = {} if isinstance(message, discord.InteractionMessage) else {"suppress": True}

        async def publish(messages: list[str], attach: str | None, run: dict) -> None:
            await message.edit(content=messages[0], view=view, allowed_mentions=NO_MENTIONS, **extra_kw)
            if run.get("status") not in ("done", "failed"):
                return
            for extra in messages[1:]:
                await message.channel.send(extra, suppress_embeds=True, allowed_mentions=NO_MENTIONS)
            if attach:
                await message.channel.send(file=discord.File(io.BytesIO(attach.encode()), filename="answer.md"),
                                           allowed_mentions=NO_MENTIONS)

        run = await follow(self.dispatcher, run_id, agent, request, publish)
        minutes = max(1, round((time.monotonic() - started) / 60))
        cost = f" · ${run['cost_usd']:.2f}" if isinstance(run.get("cost_usd"), (int, float)) else ""
        outcome = "finished" if run.get("status") == "done" else "stopped"
        try:
            await message.reply(f"{user.mention} {agent} {outcome} · {minutes} min{cost}",
                                allowed_mentions=discord.AllowedMentions(users=[user], everyone=False, roles=False),
                                mention_author=False)
        except discord.HTTPException:
            log.exception("run %s: couldn't ping %s", run_id, user.id)

    # ── buttons ─────────────────────────────────────────────────────────

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Buttons on run messages, by custom id, so they keep working after
        the bot restarts."""
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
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
                                          description=(a.get("description") or "")[:100] or None)
                     for a in agents],
            min_values=1, max_values=1,
        )
        self.prompt = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=PROMPT_MAX,
                                           default=prefill or None, placeholder="What should it look into?")
        self.add_item(discord.ui.Label(text="Agent", component=self.agent))
        self.add_item(discord.ui.Label(text="Prompt", description="Up to 4,000 characters", component=self.prompt))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.bot.start_run(interaction, self.agent.values[0], self.prompt.value)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("run modal failed", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong starting that run.", ephemeral=True)
