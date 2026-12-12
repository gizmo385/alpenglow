# Audiobookshelf

Podcast server at https://podcasts.acbc.house (LAN and Tailnet only),
login through Keycloak. Its main job is playing the podcast feeds from
`youtube_rss_manager` (episodes download to `podcasts/`).

Replaces the old `podcasts.acbc.house` redirect to youtube-rss (now only `yt.`).

## Setup

```sh
sudo useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin audiobookshelf
mkdir config metadata podcasts
sudo chown -R audiobookshelf: config metadata podcasts
sudo docker compose up -d
```

The container runs as that user (987:981 in `compose.yaml`; change it if the ids differ).

Open the site and create the root user. Then add a library of type **Podcast**
with the folder `/podcasts`: the folder has to be one of the mounted ones, or
downloads fail with `ENOENT`.

### Keycloak

Create a confidential client `audiobookshelf` (standard flow) with the valid
redirect URIs `https://podcasts.acbc.house/auth/openid/callback`,
`https://podcasts.acbc.house/audiobookshelf/auth/openid/callback` and
`https://podcasts.acbc.house/auth/openid/mobile-redirect` (the mobile app
needs the last). The server runs under its default `/audiobookshelf` base
path but also answers on bare paths, so the callback can arrive either way. Then in Audiobookshelf, Settings → Authentication → OpenID
Connect: Issuer URL `https://sso.acbc.house/realms/<realm>`, press
Auto-populate, enter the client id and secret, and tick "Auto Register" if new
Keycloak users should get an account. The secret lives in Audiobookshelf's
database, not in `.env`. Keep local login on until a Keycloak login works.
Users are matched by username or email; admin rights come from a group claim
and a Keycloak mapper, or are set by hand in Audiobookshelf.

### Linking `youtube_rss_manager`

`SSRF_REQUEST_FILTER_WHITELIST` in `compose.yaml` lets Audiobookshelf fetch
feeds from `youtube-rss.acbc.house`; without it, it refuses private addresses.
Progress sync and the "Add to Audiobookshelf" buttons need a youtube-rss-manager
build with Audiobookshelf support, which isn't the image `youtube_rss_manager/`
runs yet. Once it is, in that app's Settings use the URL
`http://audiobookshelf:80` (both are on the `caddy` network) and an API key
from Audiobookshelf's Settings → API Keys, for an admin user.
