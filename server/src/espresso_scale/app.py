"""The HTTP app: an MCP server behind mcp-owner-auth, plus the scale bridge's upload endpoint.

POST /api/shots   the AtomS3 bridge uploads a shot (static ingest token; the device can't do OAuth)
/app              the phone web app, behind Cloudflare Access (see web.py); off unless configured
everything else   mcp-owner-auth: /mcp (OAuth), /authorize, /token, /login, /healthz, ...

Commands: ``espresso-scale-server serve`` and ``espresso-scale-server auth <action>``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import logging
import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mcp_owner_auth import ConfigError, OwnerAuthConfig, build_app
from mcp_owner_auth import cli as auth_cli
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from .db import Database
from .ingest import MAX_BODY_BYTES, ShotUpload, health_summary, store_upload
from .matching import LaMarzoccoFetcher, MachineFetcher, run_matching
from .tools import build_server
from .web import AccessVerifier, CloudflareAccess, LocalDevNoAuth, web_routes

_LOGGER = logging.getLogger(__name__)

ENV_PREFIX = "ESPRESSO_SCALE"
APP_NAME = "Espresso scale"
COMMAND = "espresso-scale-server"
MATCH_DELAY_S = 30.0  # let La Marzocco's cloud register the shot first
MATCH_INTERVAL_S = 600.0  # retry for shots that didn't match right away


def state_dir() -> Path:
    raw = os.environ.get(f"{ENV_PREFIX}_STATE_DIR", "").strip()
    path = Path(raw).expanduser() if raw else Path("~/.config/espresso-scale").expanduser()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def read_ingest_token() -> str:
    """ESPRESSO_SCALE_INGEST_TOKEN_FILE (a Docker secret) or ESPRESSO_SCALE_INGEST_TOKEN."""
    if path := os.environ.get(f"{ENV_PREFIX}_INGEST_TOKEN_FILE"):
        value = Path(path).read_text(encoding="utf-8").strip()
    else:
        value = os.environ.get(f"{ENV_PREFIX}_INGEST_TOKEN", "").strip()
    if len(value) < 24:
        raise ConfigError(f"Set {ENV_PREFIX}_INGEST_TOKEN_FILE to a token of 24+ characters.")
    return value


def web_access() -> AccessVerifier | None:
    """Cloudflare Access settings for the web app; both or neither must be set."""
    team = os.environ.get(f"{ENV_PREFIX}_ACCESS_TEAM_DOMAIN", "").strip()
    aud = os.environ.get(f"{ENV_PREFIX}_ACCESS_AUD", "").strip()
    if not team and not aud:
        return None
    if not team or not aud:
        raise ConfigError(
            f"Set both {ENV_PREFIX}_ACCESS_TEAM_DOMAIN and {ENV_PREFIX}_ACCESS_AUD, or neither "
            "(then the web app at /app is off)."
        )
    try:
        return CloudflareAccess(team, aud)
    except ValueError as err:
        raise ConfigError(str(err)) from err


def auth_config(directory: Path) -> OwnerAuthConfig:
    return OwnerAuthConfig.from_env(
        ENV_PREFIX,
        state_dir=directory,
        app_name=APP_NAME,
        command=COMMAND,
        scope="espresso-scale:use",
        consent="access to your espresso shots from the scale (read them and add dose, coffee "
        "and notes)",
    )


@dataclass
class Settings:
    state_dir: Path
    ingest_token: str
    auth: OwnerAuthConfig
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("Europe/Copenhagen"))
    web: AccessVerifier | None = None  # None: no web app

    @classmethod
    def from_env(cls) -> Settings:
        directory = state_dir()
        return cls(
            state_dir=directory,
            ingest_token=read_ingest_token(),
            auth=auth_config(directory),
            tz=ZoneInfo(os.environ.get(f"{ENV_PREFIX}_TZ", "Europe/Copenhagen")),
            web=web_access(),
        )


def create_app(settings: Settings, fetch_machine_shots: MachineFetcher | None = None) -> Starlette:
    db = Database(settings.state_dir / "shots.db")
    fetcher = fetch_machine_shots or LaMarzoccoFetcher()
    match_lock = asyncio.Lock()
    background: set[asyncio.Task[Any]] = set()

    async def match_now() -> int:
        async with match_lock:
            try:
                return await run_matching(db, fetcher)
            except Exception:
                _LOGGER.exception("matching with La Marzocco failed")
                return 0

    async def match_later() -> None:
        await asyncio.sleep(MATCH_DELAY_S)
        await match_now()

    mcp_app = build_app(build_server(db, settings.tz, match_now), settings.auth)
    expected = settings.ingest_token.encode()

    async def ingest(request: Request) -> JSONResponse:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), expected):
            return JSONResponse({"error": "invalid token"}, status_code=401)
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return JSONResponse({"error": "missing or too large body"}, status_code=413)
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"error": "body too large"}, status_code=413)
        try:
            upload = ShotUpload.model_validate_json(body)
        except ValidationError as err:
            details = err.errors(include_url=False, include_context=False, include_input=False)
            return JSONResponse({"error": "invalid shot", "details": details}, status_code=422)
        stored = store_upload(db, upload)
        if stored.created:
            _LOGGER.info(
                "shot %d: %.1f g from %s %s (%s)",
                stored.shot_id,
                stored.yield_g,
                upload.device,
                upload.fw or "?",
                health_summary(upload),
            )
            task = asyncio.create_task(match_later())
            background.add(task)
            task.add_done_callback(background.discard)
        return JSONResponse(
            {"id": stored.shot_id, "created": stored.created, "yield_g": stored.yield_g},
            status_code=201 if stored.created else 200,
        )

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async def periodic() -> None:
            while True:
                await asyncio.sleep(MATCH_INTERVAL_S)
                await match_now()

        task = asyncio.create_task(periodic())
        # The MCP app (inside mcp-owner-auth's guard) has its own lifespan: the session manager.
        inner: Any = getattr(mcp_app, "app", mcp_app)
        try:
            async with inner.router.lifespan_context(inner):
                yield
        finally:
            task.cancel()
            for t in background:
                t.cancel()
            if isinstance(fetcher, LaMarzoccoFetcher):
                await fetcher.close()
            db.close()

    routes: list[Route | Mount] = [Route("/api/shots", ingest, methods=["POST"])]
    if settings.web is not None:
        routes += web_routes(db, settings.tz, match_now, settings.web, settings.auth.public_url)
    routes.append(Mount("/", app=mcp_app))
    return Starlette(routes=routes, lifespan=lifespan)


def _serve(host: str, port: int, web_dev: bool = False) -> int:
    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        settings = Settings.from_env()
        if web_dev:
            if host not in ("127.0.0.1", "localhost", "::1"):
                raise ConfigError("--web-dev turns off sign-in, so it only runs on 127.0.0.1.")
            settings.web = LocalDevNoAuth()
        app = create_app(settings)
    except (ConfigError, OSError, ValueError) as err:
        print(f"Cannot start: {err}", file=sys.stderr)
        return 2
    print(f"Serving {settings.auth.resource} on {host}:{port}", file=sys.stderr)
    uvicorn.run(
        app,
        host=host,
        port=port,
        proxy_headers=False,
        server_header=False,
        date_header=False,
        timeout_keep_alive=5,
        limit_concurrency=64,
        log_level="warning",
    )
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog=COMMAND, description="Espresso scale MCP server.")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="serve MCP (OAuth) and the scale upload endpoint")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument(
        "--web-dev",
        action="store_true",
        help="serve /app without sign-in, for local development (loopback only)",
    )
    auth_cli.add_parser(commands)
    args = parser.parse_args(argv)

    if args.command == "auth":
        sys.exit(
            auth_cli.run(
                args.action,
                auth_db=state_dir() / "auth.db",
                app_name=APP_NAME,
                command=COMMAND,
                force=args.force,
                redirect_uris=args.redirect_uri,
            )
        )
    sys.exit(_serve(args.host, args.port, args.web_dev))
