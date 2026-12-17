"""The Keycloak broker: list and read the realm's clients, and create one for
a new service once a person says yes.

It calls Keycloak's admin REST API itself, as a service account of its own
(client credentials: KEYCLOAK_CLIENT_ID and KEYCLOAK_CLIENT_SECRET in
.brokers_env, and the ``kc-admin-api`` client scope that Keycloak 26.8.2
asks of admin API tokens), over ``claude-brokers-keycloak``, a network only
the brokers and Keycloak share (../keycloak/compose.yaml creates it). Give
that account only realm-management's ``create-client`` and ``view-clients``:
it can then add clients (through the client registration service, which
takes create-client) and read them, and change or delete none.

What an agent gets is curated: never a client's secret, and nothing about
users. A new client has a fixed shape (NEW_CLIENT: the standard browser login
only, PKCE for a public client, the realm's default client scopes and no
protocol mappers of its own), and its URLs must be on the home server's
domains (KEYCLOAK_DOMAINS), so an agent can't point a login at a site of its
choosing. A confidential client's secret stays in Keycloak: the agent is
given the link to its Credentials tab, for a person to copy it from.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from urllib.parse import quote, urlsplit

import httpx

from ..config import Profile

TIMEOUT = 15
ADMIN_SCOPE = "kc-admin-api"
# What a client listing and a client show: never secrets, nor the
# attributes and settings agents have no use for.
SHOWN = ("clientId", "name", "description", "enabled", "publicClient", "rootUrl", "baseUrl", "redirectUris",
         "webOrigins", "standardFlowEnabled", "directAccessGrantsEnabled", "serviceAccountsEnabled")
CLIENT_ID = re.compile(r"[a-z0-9][a-z0-9._-]{1,62}")
# Keycloak's own clients: never shown as a service's.
BUILT_IN = {"account", "account-console", "admin-cli", "broker", "realm-management", "security-admin-console"}
NEW_CLIENT = {
    "protocol": "openid-connect",
    "enabled": True,
    "standardFlowEnabled": True,
    "implicitFlowEnabled": False,
    "directAccessGrantsEnabled": False,
    "serviceAccountsEnabled": False,
    "frontchannelLogout": True,
}


class KeycloakError(Exception):
    pass


class Admin:
    """The admin API as the brokers' service account, with its token kept
    until shortly before it expires."""

    def __init__(self, url: str, realm: str, client_id: str, secret: str,
                 transport: httpx.BaseTransport | None = None):
        self.url, self.realm = url.rstrip("/"), realm
        self.client_id, self.secret = client_id, secret
        self.transport = transport
        self.lock = threading.Lock()
        self.token: tuple[str, float] | None = None

    def _token(self, c: httpx.Client) -> str:
        with self.lock:
            if self.token and time.monotonic() < self.token[1]:
                return self.token[0]
        if not self.client_id or not self.secret:
            raise KeycloakError("the broker has no Keycloak service account (KEYCLOAK_CLIENT_ID, "
                                "KEYCLOAK_CLIENT_SECRET)")
        url = f"{self.url}/realms/{quote(self.realm)}/protocol/openid-connect/token"
        form = {"grant_type": "client_credentials", "client_id": self.client_id, "client_secret": self.secret}
        # Keycloak 26.8.2 and later only accept admin API tokens with the
        # kc-admin-api scope (an optional or default client scope of the
        # service account's client); before it, the scope doesn't exist.
        resp = c.post(url, data={**form, "scope": ADMIN_SCOPE})
        if resp.status_code == 400 and "invalid_scope" in resp.text:
            resp = c.post(url, data=form)
        if resp.status_code != 200:
            raise KeycloakError(f"Keycloak refused the broker's service account ({resp.status_code})")
        body = resp.json()
        token = str(body["access_token"])
        with self.lock:
            self.token = (token, time.monotonic() + max(10, int(body.get("expires_in") or 60) - 30))
        return token

    def register(self, body: dict) -> httpx.Response:
        """Create a client through Keycloak's client registration service,
        which takes the create-client role (the admin API's POST /clients
        wants manage-clients, which could change or delete any client). Its
        answer holds the new client's secret and a token to change it; the
        broker passes on neither."""
        try:
            with httpx.Client(transport=self.transport, timeout=TIMEOUT) as c:
                headers = {"authorization": f"Bearer {self._token(c)}"}
                return c.post(f"{self.url}/realms/{quote(self.realm)}/clients-registrations/default",
                              json=body, headers=headers)
        except httpx.HTTPError as err:
            raise KeycloakError(f"couldn't reach Keycloak: {type(err).__name__}") from err

    def request(self, method: str, path: str, body: dict | None = None) -> httpx.Response:
        try:
            with httpx.Client(transport=self.transport, timeout=TIMEOUT) as c:
                headers = {"authorization": f"Bearer {self._token(c)}"}
                return c.request(method, f"{self.url}/admin/realms/{quote(self.realm)}{path}",
                                 json=body, headers=headers)
        except httpx.HTTPError as err:
            raise KeycloakError(f"couldn't reach Keycloak: {type(err).__name__}") from err


def admin() -> Admin:
    return Admin(os.environ.get("KEYCLOAK_URL", "http://keycloak:8080"),
                 os.environ.get("KEYCLOAK_REALM", "acbc.house"),
                 os.environ.get("KEYCLOAK_CLIENT_ID", ""), os.environ.get("KEYCLOAK_CLIENT_SECRET", ""))


def domains() -> tuple[str, ...]:
    """The domains a client's URLs may be on, with their subdomains."""
    raw = os.environ.get("KEYCLOAK_DOMAINS", "acbc.house")
    return tuple(d.strip().lower() for d in raw.split(",") if d.strip())


def console_url(client_uuid: str, tab: str = "settings") -> str:
    """A client's page in Keycloak's admin console, for a person."""
    public = os.environ.get("KEYCLOAK_PUBLIC_URL", "https://sso.acbc.house").rstrip("/")
    realm = os.environ.get("KEYCLOAK_REALM", "acbc.house")
    return f"{public}/admin/master/console/#/{quote(realm)}/clients/{quote(client_uuid)}/{tab}"


def check_url(field: str, url: str, allowed: tuple[str, ...], wildcard: bool = False) -> str:
    """``url`` if it's https on an allowed domain; a redirect URI may end in
    ``/*`` (anything under that path), nothing else."""
    url = url if isinstance(url, str) else ""
    plain = url[:-2] if wildcard and url.endswith("/*") else url
    parts = urlsplit(plain)
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or "*" in plain or parts.username or parts.password or parts.query
            or parts.fragment or not any(host == d or host.endswith("." + d) for d in allowed)):
        where = ", ".join(allowed)
        raise ValueError(f"{field}: {url!r} isn't an https URL on {where}"
                         + (" (it may end in /*)" if wildcard else ""))
    return url


def tools(Tool, ToolError, connect=admin) -> list:  # the server's classes, passed in
    def grant(profile: Profile):
        if profile.brokers.keycloak is None:
            raise ToolError(f"{profile.name} may not use the keycloak broker")

    def call(method: str, path: str, body: dict | None = None) -> httpx.Response:
        try:
            resp = connect().request(method, path, body)
        except KeycloakError as err:
            raise ToolError(str(err)) from err
        if resp.status_code == 401:
            raise ToolError("Keycloak didn't accept the broker's token for its admin API: its client needs the "
                            f"{ADMIN_SCOPE} client scope (Keycloak 26.8.2 and later)")
        if resp.status_code == 403:
            raise ToolError("Keycloak says the broker's service account may not do that")
        return resp

    def shown(c: dict) -> dict:
        return {k: c[k] for k in SHOWN if k in c} | {"protocolMappers": [
            m.get("name") for m in c.get("protocolMappers") or []]}

    def find(client_id: str) -> dict | None:
        resp = call("GET", f"/clients?clientId={quote(client_id)}&search=false")
        if resp.status_code != 200:
            raise ToolError(f"Keycloak answered {resp.status_code}")
        found = [c for c in resp.json() if c.get("clientId") == client_id]
        return found[0] if found else None

    def clients(profile: Profile, args: dict) -> str:
        grant(profile)
        resp = call("GET", "/clients?max=500")
        if resp.status_code != 200:
            raise ToolError(f"Keycloak answered {resp.status_code}")
        rows = [
            "\t".join([str(c.get("clientId")), str(c.get("name") or "-"),
                       "public" if c.get("publicClient") else "confidential",
                       "enabled" if c.get("enabled") else "disabled", str(c.get("rootUrl") or "-")])
            for c in resp.json() if c.get("clientId") not in BUILT_IN
        ]
        if not rows:
            return "No clients besides Keycloak's own."
        return "client id\tname\ttype\tstate\troot URL\n" + "\n".join(sorted(rows))

    def client(profile: Profile, args: dict) -> str:
        grant(profile)
        client_id = str(args.get("client_id") or "")
        c = find(client_id)
        if c is None:
            raise ToolError(f"no client {client_id!r}; `clients` lists them")
        out = shown(c)
        post_logout = (c.get("attributes") or {}).get("post.logout.redirect.uris")
        if post_logout:
            out["postLogoutRedirectUris"] = post_logout.split("##")
        out["console"] = console_url(str(c.get("id")))
        return json.dumps(out, indent=1)

    def create_client(profile: Profile, args: dict) -> str:
        grant(profile)
        client_id = str(args.get("client_id") or "")
        if not CLIENT_ID.fullmatch(client_id):
            raise ToolError("client_id: 2-63 lowercase letters, digits, '.', '_' or '-', usually the service's "
                            "name")
        allowed = domains()
        try:
            root = check_url("root_url", str(args.get("root_url") or ""), allowed)
            redirects = [check_url("redirect_uris", u, allowed, wildcard=True)
                         for u in args.get("redirect_uris") or []]
            post_logout = [check_url("post_logout_redirect_uris", u, allowed, wildcard=True)
                           for u in args.get("post_logout_redirect_uris") or []]
            origins = [check_url("web_origins", u, allowed) for u in args.get("web_origins") or []]
        except ValueError as err:
            raise ToolError(str(err)) from err
        if not redirects:
            raise ToolError("redirect_uris: where Keycloak may send a person back after logging in "
                            "(the service's docs name it)")
        if find(client_id) is not None:
            raise ToolError(f"there's already a client {client_id!r}; `client` shows it")
        public = bool(args.get("public", False))
        new = {
            **NEW_CLIENT,
            "clientId": client_id,
            "name": str(args.get("name") or client_id)[:100],
            "description": str(args.get("description") or "")[:255],
            "rootUrl": root,
            "baseUrl": root,
            "redirectUris": redirects,
            "webOrigins": origins or ["+"],  # "+": the redirect URIs' origins
            "publicClient": public,
            "attributes": {"post.logout.redirect.uris": "##".join(post_logout) or "+",
                           **({"pkce.code.challenge.method": "S256"} if public else {})},
        }
        try:
            resp = connect().register(new)
        except KeycloakError as err:
            raise ToolError(str(err)) from err
        if resp.status_code != 201:
            try:
                why = str(resp.json().get("error_description") or resp.json().get("error") or "")[:300]
            except ValueError:
                why = ""
            raise ToolError(f"Keycloak didn't create it ({resp.status_code}{': ' + why if why else ''})")
        uuid = str(resp.json().get("id") or "")
        done = f"Created the {'public' if public else 'confidential'} client {client_id} in Keycloak."
        if public:
            return done + " It has no secret: the service logs people in with PKCE."
        return (done + " Its secret stays in Keycloak: tell the person to copy it from the client's Credentials "
                f"tab, {console_url(uuid, 'credentials')}, into the service's settings. Don't ask them to paste "
                "it here.")

    url_list = {"type": "array", "items": {"type": "string"}, "maxItems": 10}
    return [
        Tool("clients", "List the realm's clients (Keycloak's own left out): client id, name, public or "
             "confidential, enabled, root URL.",
             {"type": "object", "properties": {}, "additionalProperties": False}, clients),
        Tool("client", "One client's settings: URLs, login flows and protocol mappers. Never its secret.",
             {"type": "object", "properties": {"client_id": {"type": "string"}}, "required": ["client_id"],
              "additionalProperties": False}, client),
        Tool("create_client",
             "Create an OpenID Connect client for a service: the standard browser login only, enabled. All URLs "
             "must be https on the home server's domains; redirect URIs may end in /*. Confidential (the "
             "default) for a service with a server side, which gets a secret a person copies from Keycloak; "
             "public for a browser or mobile app, which uses PKCE. It gets the realm's default client scopes, so "
             "a 'groups' claim if the realm gives every client one; `client` on an existing client shows what "
             "it has.",
             {"type": "object", "properties": {
                 "client_id": {"type": "string", "description": "Usually the service's name, e.g. 'immich'."},
                 "name": {"type": "string", "description": "Shown on Keycloak's login page."},
                 "description": {"type": "string"},
                 "root_url": {"type": "string", "description": "The service's address, e.g. "
                                                               "https://photos.acbc.house"},
                 "redirect_uris": {**url_list, "description": "Where Keycloak may send a person back after "
                                                              "logging in, from the service's docs."},
                 "post_logout_redirect_uris": url_list,
                 "web_origins": {**url_list, "description": "Unset: the redirect URIs' origins."},
                 "public": {"type": "boolean", "description": "true for a browser or mobile app with no "
                                                              "server side. Default false."},
             }, "required": ["client_id", "root_url", "redirect_uris"], "additionalProperties": False},
             create_client,
             lambda a: f"Create the {'public' if a.get('public') else 'confidential'} Keycloak client "
                       f"{json.dumps(a.get('client_id'))} for {a.get('root_url')}"),
    ]
