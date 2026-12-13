# Discord bot for the agents

`/agents run` in Discord starts a run of one of the dispatcher's agents and
answers in the channel: one message that quotes the question and shows
which agent is working and what it's doing, then the answer under the
question with a footer of what it did, how long it took and what it cost.
Agents with conversations answer in a thread instead, and every reply there
continues the conversation. It's
another client of the dispatcher's runs API, like the dashboard's Run button,
and can do nothing that API doesn't allow.

```
Discord ──gateway (outbound websocket)──▶ discord bot ──▶ dispatcher runs API (DISCORD_API_TOKEN)
                                               ├──────▶ dashboard identity lookup (DISCORD_IDENTITY_TOKEN)
                                               └──────▶ dashboard Commit to server (DISCORD_APPLY_TOKEN, optional)
                         all over the agents-bot network, which only these three share
```

This covers the design in the project files (the "Discord bot for the agent
factory" doc): agents that answer once, conversations in threads for agents
with `sessions: true`, pull requests from those conversations, and approving
sites while a turn runs.

## Who can use it

Only people whose Discord account is linked to a dashboard login in the admin
group, the same people who can press Run on the dashboard. The bot asks the
dashboard on every command, modal, button and thread message (`GET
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
  to 4,000 characters, and optionally a model the agent allows), `/agents
  model` (in a conversation's thread: switch the model for the next
  replies), `/agents status`, `/agents whoami`, `/agents link`,
  and **Apps → Ask an agent** on any message, which opens the same modal with
  that message quoted.
- **The run message:** the ask, quoted, then the agent's name and an
  activity line in Discord's small grey text, counting what it did by kind
  (`Ran 8 code searches, Read 5 files, Failed 4 code searches`) and, while
  running, what it's on now. When it ends, the answer goes right under the
  ask (split across a few messages if long; past 6,000 characters the rest
  is attached as `answer.md`), and the activity line becomes a footer with
  the time and cost, then any sites the egress proxy refused.
  **Steps** shows the full timeline to whoever presses it; **Dashboard**
  opens the run's page.
- The bot edits the message with its own token, so a run longer than the 15
  minutes Discord gives an interaction still gets its answer.

### Mentions

Start a message in a text channel with a mention of the bot and the rest is
a question for whichever agent fits: `@bot why did immich restart last
night?`. The bot puts 👀 on it while the dispatcher's router picks
(`claude-dispatcher/app/dispatcher/router.py`: a small model on the server's
Ollama, choosing only among agents with a `routing` block). Then:

- **It's sure:** the run starts as you, exactly as if you'd picked that agent
  in `/agents run`, and answers as a reply to your message. A conversation
  agent opens its thread off your message itself, and answers there.
  **Wrong agent?** on the answer opens the Run modal with the same question;
  the first run carries on.
- **It isn't:** a button for each likely agent and **Other…** (the Run modal,
  with your question in it). Nothing runs until someone linked presses one.
- **Nothing fits** (or the router is off or down): just **Other…**.

`@bot ops: …` names the agent and skips the router. A mention that replies to
another message quotes that message in, like **Ask an agent**. A mention
that isn't the first thing in a message starts nothing, and the bot checks
who you are before it asks the router, so people who aren't linked can't
spend it either. The router's reason, when shown, is escaped like any agent
text.

### Conversations

An agent with `sessions: true` answers in a thread. The channel gets the
question as written (not quoted) with a **Dashboard** link to the conversation, and a thread
opens off it. Each answer goes in the thread, without the question quoted
again, with the same footer. Every message anyone linked posts in the
thread is the next turn of the same session, started as them. A message
sent while the last one is still being answered is turned away (send it
again once it's done), and someone who isn't linked gets a note that
disappears after a minute.

Which session a thread belongs to is read from the Dashboard link on the
thread's first message (for a thread opened off a mention, the bot's first
message in it), so threads keep working after the bot restarts.
Conversations need a text channel: they can't start inside a thread or a DM.

### Pull requests

When a turn changes the agent's repo copy, its answer carries the diff so
far as `changes.diff`. A turn whose diff is the same as the one before (it
only talked) has neither the file nor the button. If the agent has a repo and the dispatcher's
GitHub App is set up, the answer also has **Open pull request**: it asks
for a title (the first ask, by default) and an optional description, then
opens a draft on a `claude/` branch, the same as the run page's button.
Once there's a pull request the button reads **Update pull request** and
adds the changes since, keeping its title and description. After it's
merged, the next turn starts from a fresh copy of main (carrying over
anything changed since the pull request), so the diff holds only the new
work and the button opens a new pull request. The pull request
links back to the conversation on the dashboard.

### Commit to server

If the agent allows it (`direct_apply`) and the bot has
`DISCORD_APPLY_TOKEN`, an answer with a diff also has **Commit to server**.
The bot asks the dashboard what would be applied: if it can't be (local
edits on the server, a link or binary file), only you see why. Otherwise a modal lists the files, +/- counts
and services, and asks for the commit message; submitting it applies the
diff to the server's checkout and commits it there (alpenglow_dashboard/app/README.md,
"Commit to server"). The thread gets the commit and a link to restart each
service it touched. The dashboard checks your link and admin group itself,
so the token can't apply anything for anyone else.

### Sites

For an agent with site approvals, the egress proxy holds a request to a
site outside its egress list for up to a minute while someone decides. The
thread gets a message for each one ("It wants to reach `pypi.org`...") that
pings whoever sent that turn, with **Allow** and **Deny**: Allow lets the held request through and the site
stays allowed for the rest of the conversation; Deny refuses it for the rest
of the conversation. Nobody answering in time refuses it, and the message
then offers **Allow and carry on**, which allows the site and, if the turn
has ended, starts the next one where it stopped. The message is edited as
the answer comes in, from Discord or the dashboard. Buttons name the hold by
its place in the run, so they keep working after a restart.

### Models

A model picked in the modal or with `/agents model` shows in the footer
(`assistant · opus · ✓ …`). In a conversation it sticks until switched
again. The first reply after a switch re-reads the whole conversation at
full price, because the prompt cache is per model.

## Safeguards

Agent text is untrusted, and Discord does two things with it the dashboard
doesn't:

- **Link previews.** Discord fetches URLs in a message to preview them, so a
  link in an answer would be requested by Discord with whatever the agent put
  in it. Every message the bot sends has embeds suppressed, and masked links
  (`[text](url)`) are rewritten to show the real URL.
- **Mentions.** Every message allows no mentions, so an answer can't ping
  `@everyone` or a role. The bot's only ping is of whoever sent a turn, when
  the proxy holds a site for them to answer.

The bot is only on its own `agents-bot` network, with the dispatcher and
the dashboard, so nothing else on the server can reach it. The dashboard and
the dispatcher are still on `board` as well, so the routes the bot calls stay
behind its tokens. It holds the Discord bot token and the two (or three, with Apply to
server) API tokens, nothing else: no
Docker socket, no database, read-only root, no capabilities. It needs the
Message Content intent to read replies in conversation threads and mentions.
It ignores every other message outside its own threads.

## Setup

1. **Discord Developer Portal** → New Application.
   - **Installation**: Guild Install only, install link None.
   - **Bot**: Reset Token (that's `DISCORD_BOT_TOKEN`), Public Bot off, and
     **Message Content Intent** on (the bot won't connect without it).
   - **OAuth2**: the Client ID and Secret go in the dashboard's `.env`, and
     add `https://acbc.house/api/discord/callback` under Redirects.
   - **OAuth2 → URL Generator**: scopes `bot` and `applications.commands`;
     permissions View Channels, Send Messages, Send Messages in Threads,
     Create Public Threads, Attach Files, Read Message History, Add Reactions
     (the 👀 on a mention while it's routed; without it, routing still works). Open the URL
     and add it to the server.
2. **Tokens**: two random values (`openssl rand -hex 32`).
   - `DISCORD_API_TOKEN` in `claude-dispatcher/.env` and in `.discord_env`.
   - `DISCORD_IDENTITY_TOKEN` in the dashboard's `.env` and in `.discord_env`.
   - Optional, for Commit to server: `DISCORD_APPLY_TOKEN` in both too.
3. `cp discord.env.example .discord_env && chmod 600 .discord_env` (in
   `alpenglow_dashboard/`, next to the dashboard's `.env`), fill in the bot token and server id.
4. Start the bot and the dashboard first (`sudo docker compose --profile
   discord up -d --build` here), which creates the bot's `agents-bot`
   network, then recreate the dispatcher (`sudo docker compose up -d` in
   `claude-dispatcher/`) so it joins that network and picks up its token.
5. In the dashboard, **Agents → Discord → Connect Discord**. Then `/agents run`.

Turn on 2FA for your Discord account: it can start agents now.

## Not yet

- Following a run survives a bot restart only on the dashboard: a run that
  was going when the bot restarted keeps its last activity line in Discord.
- The same goes for a conversation's turn: after a restart, the next message
  in the thread works, but the one that was running keeps its last activity
  line.


## Development

```sh
uv run pytest -q
```
