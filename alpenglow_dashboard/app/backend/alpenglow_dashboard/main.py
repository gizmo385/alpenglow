"""App factory: routers, auth middleware, SPA static mount (work package A1)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import actions, agent_apply, broker_api, checkout_snapshot, agent_edit, agents, auth, builds, autoupdate, categories, digest, discord, egress, inventory, models, proving, proving_rules, repo_pull, security, status, streams, tags, upgrades
from .integrations import overview as overview_routes
from .integrations import updates as updates_routes

APP_VERSION = "0.1.0"

# Baked into the image by the Dockerfile; overridable for dev.
STATIC_DIR = Path(os.environ.get("STATIC_DIR", "/app/static"))


@contextlib.asynccontextmanager
async def lifespan(app):
    async with actions.lifespan(app), streams.lifespan(app), upgrades.lifespan(app), security.lifespan(app), autoupdate.lifespan(app), \
            digest.lifespan(app), overview_routes.lifespan(app):
        yield


def create_app() -> FastAPI:
    app = FastAPI(title="Alpenglow Dashboard", version=APP_VERSION, lifespan=lifespan)

    app.add_middleware(auth.AuthMiddleware)

    @app.get("/api/health")
    async def health() -> models.Health:
        return models.Health(status="ok", version=APP_VERSION)

    app.include_router(auth.router)
    app.include_router(inventory.router)
    app.include_router(egress.router)
    app.include_router(tags.router)
    app.include_router(categories.router)
    app.include_router(actions.router)
    app.include_router(builds.router)
    app.include_router(streams.router)
    app.include_router(overview_routes.router)
    app.include_router(updates_routes.router)
    app.include_router(upgrades.router)
    app.include_router(security.router)
    app.include_router(autoupdate.router)
    app.include_router(digest.router)
    app.include_router(agent_edit.router)
    app.include_router(agents.router)
    app.include_router(proving_rules.router)
    app.include_router(proving.router)
    app.include_router(agent_apply.router)
    app.include_router(repo_pull.router)
    app.include_router(discord.router)
    app.include_router(broker_api.router)
    app.include_router(checkout_snapshot.router)
    # Outside /api, so no identity or CSRF; Caddy only routes it from the
    # tailnet (status.py). Before the SPA catch-all, which would answer it.
    app.include_router(status.router)

    if STATIC_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str) -> FileResponse:
            candidate = STATIC_DIR / full_path
            if full_path and candidate.is_file() and candidate.resolve().is_relative_to(STATIC_DIR.resolve()):
                return FileResponse(candidate)
            # The page itself is revalidated on every load: it names the
            # hashed bundles of the current build, and without this Safari
            # (and an installed iOS web app) can keep serving an old copy
            # from its heuristic cache for days after a rebuild.
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
