"""The phone web app at /app: shot list, curves, comparisons and notes.

Cloudflare Access sits in front of /app and signs every request it lets through with a JWT
(``Cf-Access-Jwt-Assertion``). The app checks that JWT itself as well, so a gap in the Access
configuration does not expose the shots. Without Access settings the app is not served at all.

GET   /app                      the page (and its static files)
GET   /app/api/shots            recent shots with a small weight curve each (?limit, ?before_id,
                                ?coffee)
GET   /app/api/shots/{id}       one shot with its full curves, machine timeline, "som sidst"
                                hints and the best shot of its coffee
PATCH /app/api/shots/{id}       set or clear dose_g, roaster, coffee, grind, notes; starred
GET   /app/api/coffees          one entry per coffee: roaster, shots, last grind, best shot
DELETE /app/api/shots/{id}      delete a shot that isn't matched with a machine shot
POST  /app/api/match            match unmatched shots with the machine now
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from importlib import resources
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import jwt
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

from .db import Database
from .tools import curve, local_iso, present, timeline

_LOGGER = logging.getLogger(__name__)

ACCESS_HEADER = "cf-access-jwt-assertion"
ACCESS_COOKIE = "CF_Authorization"
MAX_PATCH_BYTES = 8_000

STATIC = {
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json",
    "icon.svg": "image/svg+xml",
    "icon-180.png": "image/png",
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class AccessDenied(Exception):
    """The request did not carry a valid Cloudflare Access token."""


class AccessVerifier(Protocol):
    async def verify(self, token: str) -> str:
        """Return who signed in (their email); raise AccessDenied otherwise."""
        ...


class SigningKeys(Protocol):
    """What CloudflareAccess needs from jwt.PyJWKClient (tests pass a fake)."""

    def get_signing_key_from_jwt(self, token: str) -> Any: ...


class CloudflareAccess:
    """Checks Cloudflare Access JWTs against the team's published signing keys."""

    def __init__(
        self, team_domain: str, audience: str, jwks_client: SigningKeys | None = None
    ) -> None:
        team = team_domain.strip().removeprefix("https://").rstrip("/")
        if not team.endswith(".cloudflareaccess.com") or "/" in team:
            raise ValueError("The Access team domain looks like <team>.cloudflareaccess.com.")
        if len(audience.strip()) < 32:
            raise ValueError("The Access audience (AUD) tag is a 64-character hex string.")
        self.issuer = f"https://{team}"
        self.audience = audience.strip()
        self._keys: SigningKeys = jwks_client or jwt.PyJWKClient(
            f"{self.issuer}/cdn-cgi/access/certs", cache_jwk_set=True, lifespan=3600
        )

    async def verify(self, token: str) -> str:
        try:
            key = await asyncio.to_thread(self._keys.get_signing_key_from_jwt, token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except jwt.PyJWTError as err:
            raise AccessDenied(str(err)) from err
        return str(claims.get("email") or claims.get("sub") or "")


class LocalDevNoAuth:
    """Lets every request in. Only for `serve --web-dev` on a loopback address."""

    async def verify(self, token: str) -> str:
        return "local-dev"


class Annotation(BaseModel):
    """A PATCH body. Fields left out are unchanged; null or "" clears a field."""

    model_config = ConfigDict(extra="forbid")
    dose_g: float | None = Field(default=None, gt=0, lt=100)
    roaster: str | None = Field(default=None, max_length=200)
    coffee: str | None = Field(default=None, max_length=200)
    grind: str | None = Field(default=None, max_length=40)
    starred: bool | None = None  # the best shot of its coffee
    notes: str | None = Field(default=None, max_length=2000)


def _static(name: str) -> bytes:
    return resources.files("espresso_scale").joinpath("web", name).read_bytes()


def _versioned_page() -> bytes:
    """index.html with ?v=<content hash> on every asset it links.

    Phones (iOS Safari, and above all a web app on the home screen) keep serving an old app.js
    or app.css despite no-cache. A new URL after each change is the one thing they always fetch.
    """
    html = _static("index.html").decode()
    for name in STATIC:
        version = hashlib.sha256(_static(name)).hexdigest()[:10]
        html = html.replace(f'"{name}"', f'"{name}?v={version}"')
    return html.encode()


def web_routes(
    db: Database,
    tz: ZoneInfo,
    match_now: Callable[[], Awaitable[int]],
    verifier: AccessVerifier,
    public_url: str,
) -> list[Route | Mount]:
    origin = public_url.rstrip("/")
    dev = isinstance(verifier, LocalDevNoAuth)

    def guarded(
        handler: Callable[[Request], Awaitable[Response]],
    ) -> Callable[[Request], Awaitable[Response]]:
        async def wrapper(request: Request) -> Response:
            token = request.headers.get(ACCESS_HEADER) or request.cookies.get(ACCESS_COOKIE)
            if not dev:
                if not token:
                    return _error("Sign in through Cloudflare Access first.", 401)
                try:
                    await verifier.verify(token)
                except AccessDenied as err:
                    _LOGGER.warning("web app: rejected Access token: %s", err)
                    return _error("Your sign-in is not valid for this app.", 403)
            if request.method not in ("GET", "HEAD") and request.headers.get("origin") != origin:
                return _error("Cross-site request refused.", 403)
            response = await handler(request)
            response.headers.update(SECURITY_HEADERS)
            return response

        return wrapper

    index = _versioned_page()

    async def page(_: Request) -> Response:
        return Response(
            index,
            media_type="text/html; charset=utf-8",
            headers={"Content-Security-Policy": CSP, "Cache-Control": "no-cache"},
        )

    async def static(request: Request) -> Response:
        name = request.path_params["name"]
        if name not in STATIC:
            return _error("Not found.", 404)
        return Response(
            _static(name), media_type=STATIC[name], headers={"Cache-Control": "no-cache"}
        )

    async def list_shots(request: Request) -> Response:
        try:
            limit = min(max(int(request.query_params.get("limit", "30")), 1), 100)
            before = request.query_params.get("before_id")
            before_id = int(before) if before else None
        except ValueError:
            return _error("limit and before_id must be whole numbers.", 400)
        coffee = request.query_params.get("coffee") or None
        shots = []
        for row in db.recent(limit, before_id, coffee):
            thumb = curve(row, 1.0)
            shots.append(
                {**present(row, tz), "thumb": {"t_s": thumb["t_s"], "weight_g": thumb["weight_g"]}}
            )
        return _json({"shots": shots})

    async def get_shot(request: Request) -> Response:
        row = db.get(request.path_params["shot_id"])
        if row is None:
            return _error("No such shot.", 404)
        hints = db.annotation_hints(int(row["started_at_ms"]))
        best = db.best_for(row["coffee"]) if row["coffee"] else None
        best_shot = None
        if best is not None and best["id"] != row["id"]:
            ghost = curve(best, 0.2)
            best_shot = {
                **present(best, tz),
                "curve": {"t_s": ghost["t_s"], "weight_g": ghost["weight_g"]},
            }
        return _json(
            {
                **present(row, tz),
                "timeline": timeline(row),
                "curve": curve(row, 0.2),
                "hints": hints,
                "best": best_shot,
            }
        )

    async def list_coffees(_: Request) -> Response:
        coffees = db.coffees()
        for c in coffees:
            c["last_at"] = local_iso(c.pop("last_ms"), tz)
            c["first_at"] = local_iso(c.pop("first_ms"), tz)
        return _json({"coffees": coffees})

    async def patch_shot(request: Request) -> Response:
        shot_id = request.path_params["shot_id"]
        if db.get(shot_id) is None:
            return _error("No such shot.", 404)
        if not request.headers.get("content-type", "").startswith("application/json"):
            return _error("Send JSON.", 415)
        body = await request.body()
        if len(body) > MAX_PATCH_BYTES:
            return _error("Body too large.", 413)
        try:
            update = Annotation.model_validate_json(body)
        except ValidationError as err:
            details = err.errors(include_url=False, include_context=False, include_input=False)
            return _json({"error": "Invalid notes.", "details": details}, 422)
        starred = update.starred if "starred" in update.model_fields_set else None
        fields: dict[str, Any] = {}
        for name in update.model_fields_set - {"starred"}:
            value = getattr(update, name)
            if isinstance(value, str):
                value = value.strip() or None
            fields[name] = value
        db.annotate(shot_id, fields)
        if starred is not None:
            current = db.get(shot_id)
            if starred and (current is None or not current["coffee"]):
                return _error("Skriv kaffen først: stjernen markerer bedste shot af en kaffe.", 422)
            db.set_starred(shot_id, starred, int(time.time() * 1000))
        return _json(present(db.get(shot_id), tz))

    async def delete_shot(request: Request) -> Response:
        shot_id = request.path_params["shot_id"]
        if db.delete_unmatched(shot_id):
            _LOGGER.info("web app: deleted shot %d", shot_id)
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        if db.get(shot_id) is None:
            return _error("No such shot.", 404)
        return _error("This shot is matched with a machine shot and can't be deleted.", 409)

    async def match(_: Request) -> Response:
        return _json({"matched": await match_now()})

    async def to_slash(_: Request) -> Response:
        return RedirectResponse("/app/", status_code=308)

    return [
        Route("/app", to_slash, methods=["GET"]),
        Mount(
            "/app",
            routes=[
                Route("/", guarded(page), methods=["GET"]),
                Route("/api/shots", guarded(list_shots), methods=["GET"]),
                Route("/api/shots/{shot_id:int}", guarded(get_shot), methods=["GET"]),
                Route("/api/shots/{shot_id:int}", guarded(patch_shot), methods=["PATCH"]),
                Route("/api/shots/{shot_id:int}", guarded(delete_shot), methods=["DELETE"]),
                Route("/api/match", guarded(match), methods=["POST"]),
                Route("/api/coffees", guarded(list_coffees), methods=["GET"]),
                Route("/{name}", guarded(static), methods=["GET"]),
            ],
        ),
    ]


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


def _error(message: str, status: int) -> JSONResponse:
    return _json({"error": message}, status)
