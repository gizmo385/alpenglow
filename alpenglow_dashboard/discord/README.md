# Discord bot for the agents

`/agents run` in Discord starts a run of one of the dispatcher's agents and
answers in the channel: one message that quotes the question and shows which agent and what
the agent is doing while it works, then the answer under the question with a
footer of what it did, how long it took and what it cost. Nobody is pinged. It's
another client of the dispatcher's runs API, like the dashboard's Run button,
and can do nothing that API doesn't allow.

```
Discord ──gateway (outbound websocket)──▶ discord bot ──▶ dispatcher runs API (DISCORD_API_TOKEN)
                                               └──────▶ dashboard identity lookup (DISCORD_IDENTITY_TOKEN)
```

This is phase 1 of the design in the project files
(the "Discord bot for the agent factory" doc): agents that answer once. Agents with
`sessions: true` (threads, replies, pull requests) and live site approvals come
later, so they're left out of the agent list for now.

## Who can use it

Only people whose Discord account is linked to a dashboard login in the admin
group, the same people who can press Run on the dashboard. The bot asks the
dashboard on every command, modal and button (`GET
/internal/discord/identity/<id>`), and anyone else gets a message only they
can see, with a link to the dashboard's **Agents → Discord** page. Nothing is
cached, so **Unlink** there takes effect on the next click. If the dashboard
can't be reached, the bot refuses everyone.

Linking happens on the dashboard, behind Keycloak, with Discord's own OAuth2
(`alpenglow_dashboard/app/README.md`, "Discord links"). It starts from the
signed-in side on purpose: a link code the bot handed out could be forwarded
to you by someone else, tying their Discord account to your login.

## What it posts

- **Commands:** `/agents run` (a modal: pick the agent, type the prompt, up
  to 4,000 characters), `/agents status`, `/agents whoami`, `/agents link`,
  and **Apps → Ask an agent** on any message, which opens the same modal with
  that message quoted.
- **The run message:** the agent and the ask, then an activity line in
  Discord's small grey text, counting what it did by kind (`Ran 8 code
  searches, Read 5 files, Failed 4 code searches`) and, while running, what
  it's on now. When it ends, the answer goes in the same message (split
  across a few if long; past 6,000 characters the rest is attached as
  `answer.md`), with sites the egress proxy refused listed under it.
  **Steps** shows the full timeline to whoever presses it; **Dashboard**
  opens the run's page.
- The bot edits the message with its own token, so a run longer than the 15
  minutes Discord gives an interaction still gets its answer.

## Safeguards

Agent text is untrusted, and Discord does two things with it the dashboard
doesn't:

- **Link previews.** Discord fetches URLs in a message to preview them, so a
  link in an answer would be requested by Discord with whatever the agent put
  in it. Every message the bot sends has embeds suppressed, and masked links
  (`[text](url)`) are rewritten to show the real URL.
- **Mentions.** Every message allows no mentions, so an answer can't ping
  `@everyone` or a role. The bot doesn't ping anyone either.

The bot holds the Discord bot token and the two API tokens, nothing else: no
Docker socket, no database, read-only root, no capabilities. It needs no
privileged intents (it reads no messages, only interactions). Threads,
messages from anyone in the channel and more will need Message Content in
phase 2.

## Setup

1. **Discord Developer Portal** → New Application.
   - **Installation**: Guild Install only, install link None.
   - **Bot**: Reset Token (that's `DISCORD_BOT_TOKEN`), Public Bot off.
   - **OAuth2**: the Client ID and Secret go in the dashboard's `.env`, and
     add `https://acbc.house/api/discord/callback` under Redirects.
   - **OAuth2 → URL Generator**: scopes `bot` and `applications.commands`;
     permissions View Channels, Send Messages, Send Messages in Threads,
     Create Public Threads, Attach Files, Read Message History. Open the URL
     and add it to the server.
2. **Tokens**: two random values (`openssl rand -hex 32`).
   - `DISCORD_API_TOKEN` in `claude-dispatcher/.env` and in `.discord_env`.
   - `DISCORD_IDENTITY_TOKEN` in the dashboard's `.env` and in `.discord_env`.
3. `cp discord.env.example .discord_env && chmod 600 .discord_env` (in
   `alpenglow_dashboard/`, next to the dashboard's `.env`), fill in the bot token and server id.
4. Restart the dispatcher and the dashboard so they pick up their tokens, then
   start the bot: `sudo docker compose --profile discord up -d --build`.
5. In the dashboard, **Agents → Discord → Connect Discord**. Then `/agents run`.

Turn on 2FA for your Discord account: it can start agents now.

## Not yet

- Following a run survives a bot restart only on the dashboard: a run that
  was going when the bot restarted keeps its last activity line in Discord.
- Threads for session agents, pull requests from Discord, and live site
  approvals (phases 2 to 4 of the design).

## Development

```sh
uv run pytest -q
```
