/* Discord: link your Discord account so the agents bot knows it's you.
 *
 * Connect Discord sends you through Discord's consent screen (scope
 * "identify"), and the backend links the Discord account it reports to
 * whoever you're signed in as here. The bot refuses anyone without a link,
 * and anyone not in the admin group. See backend discord.py. */

import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ArrowLeftIcon, DiscordLogoIcon, LinkBreakIcon } from "@phosphor-icons/react";

import { ApiError, api } from "../api/client";
import type { DiscordLinks } from "../api/types";
import { Button, Card } from "../components";
import { relativeAgo } from "../lib/format";
import views from "./views.module.css";

export function DiscordSettings() {
  const [params, setParams] = useSearchParams();
  const [data, setData] = useState<DiscordLinks | null>(null);
  const [error, setError] = useState<string | null>(params.get("error"));
  const [busy, setBusy] = useState(false);
  const linked = params.get("linked");

  useEffect(() => {
    api.discord().then(setData, (e) => setError(e instanceof ApiError ? e.detail : "Couldn't load your links."));
  }, []);

  const unlink = async (discordId: string) => {
    setBusy(true);
    setError(null);
    try {
      setData({ ...(data as DiscordLinks), links: (await api.unlinkDiscord(discordId)).links });
      setParams({});
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : "Couldn't unlink.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={views.page}>
      <div className={views.pageHead}>
        <div>
          <h1>Discord</h1>
          <p className={views.pageSub}>Link your Discord account so the agents bot knows it's you.</p>
        </div>
        <Link className="btn btn-ghost" to="/agents">
          <ArrowLeftIcon size={14} /> Agents
        </Link>
      </div>

      <Card style={{ maxWidth: 640, padding: 20, display: "grid", gap: 14 }}>
        {linked && <p style={{ margin: 0 }}>Linked to {linked} on Discord. You can use /agents there now.</p>}
        {error && <p style={{ margin: 0, color: "var(--color-danger, #f08a8a)" }}>{error}</p>}
        {data == null ? (
          !error && <p style={{ margin: 0 }}>Loading…</p>
        ) : (
          <>
            {data.links.length === 0 ? (
              <p style={{ margin: 0 }}>No Discord account linked.</p>
            ) : (
              data.links.map((l) => (
                <div key={l.discordId} style={{ display: "flex", alignItems: "center", gap: 12 }}>
                  <DiscordLogoIcon size={20} />
                  <span style={{ flex: 1 }}>
                    <b>{l.discordName ?? l.discordId}</b>
                    <span style={{ opacity: 0.7 }}> · linked {relativeAgo(l.linkedAt)}</span>
                  </span>
                  <Button disabled={busy} onClick={() => void unlink(l.discordId)}>
                    <LinkBreakIcon size={14} /> Unlink
                  </Button>
                </div>
              ))
            )}
            {!data.isAdmin && (
              <p style={{ margin: 0, opacity: 0.8 }}>
                The bot only runs agents for the admin group, so a link won't let you start any yet.
              </p>
            )}
            <p style={{ margin: 0, opacity: 0.7, fontSize: 13 }}>
              The bot learns only your Discord user id and name. A link stops working if you don't open the dashboard
              for {data.linkDays} days; opening it again brings it back.
            </p>
            <div>
              {data.configured ? (
                <a className="btn btn-primary" href="/api/discord/connect">
                  <DiscordLogoIcon size={15} /> {data.links.length ? "Link a different account" : "Connect Discord"}
                </a>
              ) : (
                <p style={{ margin: 0 }}>
                  Linking isn't set up yet: DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET go in the dashboard's .env.
                </p>
              )}
            </div>
          </>
        )}
      </Card>
    </div>
  );
}
