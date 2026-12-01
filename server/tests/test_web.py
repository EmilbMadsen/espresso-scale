from __future__ import annotations

import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp_owner_auth import ConfigError, OwnerAuthConfig
from starlette.testclient import TestClient
from test_app import INGEST, PUBLIC, FakeMachine, ingest, now_ms, shot_payload

from espresso_scale import app as app_module
from espresso_scale.app import Settings, create_app, web_access
from espresso_scale.web import CloudflareAccess

TEAM = "espresso.cloudflareaccess.com"
AUD = "a" * 64
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ORIGIN = {"Origin": PUBLIC}


class FakeKeys:
    """Stands in for jwt.PyJWKClient: always hands out the test key."""

    class _Key:
        key = KEY.public_key()

    def get_signing_key_from_jwt(self, token: str) -> Any:
        return self._Key()


def access_token(**overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "aud": [AUD],
        "iss": f"https://{TEAM}",
        "email": "owner@example.com",
        "sub": "user-1",
        "iat": now,
        "exp": now + 600,
        **overrides,
    }
    return jwt.encode(claims, KEY, algorithm="RS256")


def auth(token: str | None = None) -> dict[str, str]:
    return {"Cf-Access-Jwt-Assertion": token or access_token()}


def build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, web: Any, machine: FakeMachine | None = None
) -> Iterator[TestClient]:
    monkeypatch.setattr(app_module, "MATCH_DELAY_S", 3600.0)
    bearer = tmp_path / "bearer"
    bearer.write_text("static-mcp-token-0123456789abcdef-0123456789")
    config = OwnerAuthConfig(
        public_url=PUBLIC,
        state_dir=tmp_path,
        app_name="Espresso scale",
        command="espresso-scale-server",
        auth_mode="static_bearer",
        static_bearer_file=bearer,
    )
    settings = Settings(state_dir=tmp_path, ingest_token=INGEST, auth=config, web=web)
    with TestClient(create_app(settings, machine or FakeMachine()), base_url=PUBLIC) as c:
        yield c


@pytest.fixture
def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    access = CloudflareAccess(TEAM, AUD, jwks_client=FakeKeys())
    yield from build(tmp_path, monkeypatch, access)


def test_web_app_is_off_without_access_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for client in build(tmp_path, monkeypatch, None):
        assert client.get("/app/", headers=auth()).status_code == 404
        assert client.get("/app/api/shots", headers=auth()).status_code == 404


def test_requires_a_valid_access_token(web: TestClient) -> None:
    assert web.get("/app/api/shots").status_code == 401
    assert web.get("/app/api/shots", headers=auth("not-a-jwt")).status_code == 403
    for bad in (
        access_token(aud=["another-app"]),
        access_token(iss="https://evil.cloudflareaccess.com"),
        access_token(exp=int(time.time()) - 10),
    ):
        assert web.get("/app/api/shots", headers=auth(bad)).status_code == 403
    assert web.get("/app/api/shots", headers=auth()).status_code == 200
    web.cookies.set("CF_Authorization", access_token())
    assert web.get("/app/api/shots").status_code == 200


def test_page_and_static_files(web: TestClient) -> None:
    r = web.get("/app", headers=auth(), follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/app/"
    page = web.get("/app/", headers=auth())
    assert page.status_code == 200
    assert "script-src 'self'" in page.headers["content-security-policy"]
    # Every asset link carries a content hash, so phones fetch a new version after a deploy.
    assert re.search(r'<script src="app\.js\?v=[0-9a-f]{10}"', page.text)
    assert re.search(r'href="app\.css\?v=[0-9a-f]{10}"', page.text)
    assert web.get("/app/app.js?v=0123456789", headers=auth()).status_code == 200
    for name in ("app.js", "app.css", "manifest.webmanifest", "icon.svg", "icon-180.png"):
        assert web.get(f"/app/{name}", headers=auth()).status_code == 200, name
    assert web.get("/app/secrets.txt", headers=auth()).status_code == 404


def test_list_and_detail(web: TestClient) -> None:
    for offset in (120_000, 60_000):
        assert ingest(web, shot_payload(now_ms() - offset)).status_code == 201
    shots = web.get("/app/api/shots", headers=auth()).json()["shots"]
    assert [s["id"] for s in shots] == [2, 1]
    assert shots[0]["yield_g"] == pytest.approx(34.1, abs=0.2)
    assert len(shots[0]["thumb"]["t_s"]) == len(shots[0]["thumb"]["weight_g"]) > 10
    older = web.get("/app/api/shots?before_id=2", headers=auth()).json()["shots"]
    assert [s["id"] for s in older] == [1]
    assert web.get("/app/api/shots?limit=x", headers=auth()).status_code == 400

    shot = web.get("/app/api/shots/1", headers=auth()).json()
    assert shot["curve"]["t_s"][0] < 0 < shot["curve"]["t_s"][-1]
    assert web.get("/app/api/shots/99", headers=auth()).status_code == 404


def test_annotate(web: TestClient) -> None:
    ingest(web, shot_payload(now_ms() - 60_000))
    url = "/app/api/shots/1"

    r = web.patch(url, json={"dose_g": 18, "coffee": " Kenya "}, headers=auth())
    assert r.status_code == 403  # no Origin: refused as cross-site

    body = {"dose_g": 18, "roaster": "La Cabra", "coffee": " Kenya ", "grind": "8,3"}
    r = web.patch(url, json=body, headers={**auth(), **ORIGIN})
    assert r.status_code == 200
    got = r.json()
    assert (got["dose_g"], got["roaster"], got["coffee"], got["grind"], got["ratio"]) == (
        18,
        "La Cabra",
        "Kenya",
        "8,3",
        1.9,
    )

    r = web.patch(url, json={"notes": "God"}, headers={**auth(), **ORIGIN})
    assert (r.json()["coffee"], r.json()["notes"]) == ("Kenya", "God")  # coffee left alone

    r = web.patch(url, json={"coffee": "", "dose_g": None}, headers={**auth(), **ORIGIN})
    assert (r.json()["coffee"], r.json()["dose_g"], r.json()["notes"]) == (None, None, "God")

    bad = (
        {"dose_g": 0},
        {"dose_g": 150},
        {"coffee": "x" * 201},
        {"grind": "x" * 41},
        {"bean": "x"},
    )
    for invalid in bad:
        assert web.patch(url, json=invalid, headers={**auth(), **ORIGIN}).status_code == 422
    r = web.patch(url, content=b"bean=x", headers={**auth(), **ORIGIN})
    assert r.status_code == 415
    assert web.patch("/app/api/shots/99", json={}, headers={**auth(), **ORIGIN}).status_code == 404


def test_hints_offer_the_last_values(web: TestClient) -> None:
    base = now_ms() - 600_000
    for i in range(4):
        ingest(web, shot_payload(base + i * 60_000))

    def patch(shot_id: int, **body: Any) -> None:
        url = f"/app/api/shots/{shot_id}"
        assert web.patch(url, json=body, headers={**auth(), **ORIGIN}).status_code == 200

    patch(1, roaster="La Cabra", coffee="Bekele", grind="8,3", dose_g=18)
    patch(2, roaster="April", coffee="Beriti", grind="5")
    patch(3, coffee="Bekele", grind="8,1")

    hints = web.get("/app/api/shots/4", headers=auth()).json()["hints"]
    # Each field on its own: shot 3 has no roaster or dose, so those come from earlier shots.
    assert hints["previous"] == {"roaster": "April", "coffee": "Bekele", "dose_g": 18}
    assert hints["grind_by_coffee"] == {"Bekele": "8,1", "Beriti": "5"}
    assert hints["roaster_by_coffee"] == {"Bekele": "La Cabra", "Beriti": "April"}
    assert hints["roasters"] == ["April", "La Cabra"]

    # An older shot gets what came before it, not what came after.
    first = web.get("/app/api/shots/2", headers=auth()).json()["hints"]
    assert first["previous"] == {"roaster": "La Cabra", "coffee": "Bekele", "dose_g": 18}
    assert first["grind_by_coffee"] == {"Bekele": "8,3"}


def test_timeline_star_best_and_coffees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    machine = FakeMachine()
    access = CloudflareAccess(TEAM, AUD, jwks_client=FakeKeys())
    for web in build(tmp_path, monkeypatch, access, machine):
        base = now_ms() - 600_000
        for i in range(3):
            ingest(web, shot_payload(base + i * 60_000))
        # Shot 1: the pump ran 19 s and stopped 1.5 s before the scale saw the flow end (20 s).
        machine.shots = [{"time": base + 20_000 - 1500, "extractionSeconds": 19.0}]
        post = {**auth(), **ORIGIN}
        assert web.post("/app/api/match", headers=post).json() == {"matched": 1}

        def patch(shot_id: int, client: TestClient = web, **body: Any) -> Any:
            return client.patch(
                f"/app/api/shots/{shot_id}", json=body, headers={**auth(), **ORIGIN}
            )

        shot = web.get("/app/api/shots/1", headers=auth()).json()
        # Pump start is 0.5 s before the recording; first drops at 3.3 s into it.
        assert shot["timeline"]["first_drops_s"] == pytest.approx(3.8, abs=0.11)
        assert shot["timeline"]["pump_stop_s"] == 19.0
        assert shot["timeline"]["flow_end_s"] == pytest.approx(20.5, abs=0.11)
        assert shot["timeline"]["weight_at_pump_stop_g"] == pytest.approx(31.0, abs=0.3)
        assert shot["timeline"]["after_pump_stop_g"] == pytest.approx(3.1, abs=0.3)
        assert web.get("/app/api/shots/2", headers=auth()).json()["timeline"] is None

        # A star needs a coffee, and there is one best shot per coffee.
        assert patch(1, starred=True).status_code == 422
        for shot_id in (1, 2):
            patch(shot_id, coffee="Bekele", roaster="La Cabra", grind=f"8,{shot_id}")
        patch(3, coffee="Beriti")
        assert patch(1, starred=True).json()["starred"] is True
        two = web.get("/app/api/shots/2", headers=auth()).json()
        assert two["best"]["id"] == 1 and len(two["best"]["curve"]["t_s"]) > 10
        assert web.get("/app/api/shots/1", headers=auth()).json()["best"] is None  # itself
        assert web.get("/app/api/shots/3", headers=auth()).json()["best"] is None  # other coffee

        assert patch(2, starred=True).json()["starred"] is True
        assert web.get("/app/api/shots/1", headers=auth()).json()["starred"] is False
        coffees = web.get("/app/api/coffees", headers=auth()).json()["coffees"]
        assert [(c["coffee"], c["shots"], c["best_id"]) for c in coffees] == [
            ("Beriti", 1, None),
            ("Bekele", 2, 2),
        ]
        assert (coffees[1]["roaster"], coffees[1]["grind"]) == ("La Cabra", "8,2")
        assert patch(2, starred=False).json()["starred"] is False

        listed = web.get("/app/api/shots?coffee=Bekele", headers=auth()).json()["shots"]
        assert [s["id"] for s in listed] == [2, 1]


def test_match_endpoint(web: TestClient) -> None:
    assert web.post("/app/api/match", headers=auth()).status_code == 403
    r = web.post("/app/api/match", headers={**auth(), **ORIGIN})
    assert r.status_code == 200 and r.json() == {"matched": 0}


def test_delete_only_unmatched_shots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    machine = FakeMachine()
    access = CloudflareAccess(TEAM, AUD, jwks_client=FakeKeys())
    for web in build(tmp_path, monkeypatch, access, machine):
        started = now_ms() - 120_000
        ingest(web, shot_payload(started))
        ingest(web, shot_payload(started + 60_000))
        machine.shots = [{"time": started + 20_000 - 1500, "extractionSeconds": 19.0}]
        assert web.post("/app/api/match", headers={**auth(), **ORIGIN}).json() == {"matched": 1}

        assert web.delete("/app/api/shots/2", headers=auth()).status_code == 403  # no Origin
        r = web.delete("/app/api/shots/1", headers={**auth(), **ORIGIN})
        assert r.status_code == 409  # matched with the machine: kept
        assert web.delete("/app/api/shots/2", headers={**auth(), **ORIGIN}).status_code == 204
        assert web.delete("/app/api/shots/2", headers={**auth(), **ORIGIN}).status_code == 404
        shots = web.get("/app/api/shots", headers=auth()).json()["shots"]
        assert [s["id"] for s in shots] == [1]


def test_upload_does_not_need_access(web: TestClient) -> None:
    assert ingest(web, shot_payload(now_ms() - 60_000)).status_code == 201


def test_access_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ESPRESSO_SCALE_ACCESS_TEAM_DOMAIN", raising=False)
    monkeypatch.delenv("ESPRESSO_SCALE_ACCESS_AUD", raising=False)
    assert web_access() is None
    monkeypatch.setenv("ESPRESSO_SCALE_ACCESS_TEAM_DOMAIN", TEAM)
    with pytest.raises(ConfigError):
        web_access()
    monkeypatch.setenv("ESPRESSO_SCALE_ACCESS_AUD", "short")
    with pytest.raises(ConfigError):
        web_access()
    monkeypatch.setenv("ESPRESSO_SCALE_ACCESS_AUD", AUD)
    access = web_access()
    assert isinstance(access, CloudflareAccess) and access.issuer == f"https://{TEAM}"
    monkeypatch.setenv("ESPRESSO_SCALE_ACCESS_TEAM_DOMAIN", "example.com")
    with pytest.raises(ConfigError):
        web_access()
