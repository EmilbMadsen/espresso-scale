from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pyotp
import pytest
from mcp_owner_auth import OwnerAuthConfig
from mcp_owner_auth.store import AuthStore
from starlette.testclient import TestClient

from espresso_scale import app as app_module
from espresso_scale.app import Settings, create_app
from espresso_scale.db import Database
from espresso_scale.matching import find_matches, run_matching

PUBLIC = "https://scale.test"
INGEST = "ingest-token-0123456789abcdef"
MCP_TOKEN = "static-mcp-token-0123456789abcdef"
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
TOTP = pyotp.random_base32()


def now_ms() -> int:
    return int(time.time() * 1000)


def shot_payload(started_at_ms: int) -> dict[str, Any]:
    """3 s pre-roll at 0 g, drops from 3 s, 2 g/s until 20 s (34 g), then drips; 10 Hz."""
    t_ms, weight, flow = [], [], []
    for t in range(0, 26_000, 100):
        if t < 3000:
            w = 0.0
        elif t < 20_000:
            w = 2.0 * (t - 3000) / 1000
        else:
            w = 34.0 + 0.02 * (t - 20_000) / 1000
        t_ms.append(t)
        weight.append(round(w, 2))
        flow.append(2.0 if 3000 <= t < 20_000 else 0.0)
    return {
        "device": "atoms3-abc123",
        "fw": "0.1.0",
        "started_at_ms": started_at_ms,
        "detector": {"flow_start_ms": 3100, "flow_end_ms": 20_000, "ended_by_step": False},
        "scale": {"battery_pct": 80, "rssi": -60},
        "samples": {"t_ms": t_ms, "weight_g": weight, "flow_gps": flow},
    }


class FakeMachine:
    def __init__(self) -> None:
        self.shots: list[dict[str, Any]] = []
        self.calls = 0

    async def __call__(self) -> list[dict[str, Any]]:
        self.calls += 1
        return self.shots


@pytest.fixture
def machine() -> FakeMachine:
    return FakeMachine()


def make_client(
    tmp_path: Path, machine: FakeMachine, auth: OwnerAuthConfig
) -> Iterator[TestClient]:
    settings = Settings(state_dir=tmp_path, ingest_token=INGEST, auth=auth)
    with TestClient(create_app(settings, machine), base_url=PUBLIC) as c:
        yield c


@pytest.fixture
def client(
    tmp_path: Path, machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """MCP with a static bearer token (mcp-owner-auth's static_bearer mode)."""
    monkeypatch.setattr(app_module, "MATCH_DELAY_S", 3600.0)  # tests trigger matching explicitly
    bearer = tmp_path / "bearer"
    bearer.write_text(MCP_TOKEN)
    auth = OwnerAuthConfig(
        public_url=PUBLIC,
        state_dir=tmp_path,
        app_name="Espresso scale",
        command="espresso-scale-server",
        scope="espresso-scale:use",
        auth_mode="static_bearer",
        static_bearer_file=bearer,
    )
    yield from make_client(tmp_path, machine, auth)


def ingest(client: TestClient, payload: dict[str, Any], token: str = INGEST) -> Any:
    return client.post("/api/shots", json=payload, headers={"Authorization": f"Bearer {token}"})


def call(client: TestClient, tool: str, token: str = MCP_TOKEN, **arguments: Any) -> Any:
    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    if result.get("isError"):
        return {"error": result["content"][0]["text"]}
    return result["structuredContent"]


# -- ingest -------------------------------------------------------------------------------------


def test_ingest_computes_metrics(client: TestClient) -> None:
    r = ingest(client, shot_payload(now_ms() - 60_000))
    assert r.status_code == 201, r.text
    shot = call(client, "get_shot", shot_id=r.json()["id"], resolution_s=1.0)
    assert shot["yield_g"] == pytest.approx(34.1, abs=0.2)
    assert shot["baseline_g"] == 0
    assert shot["flow_duration_s"] == pytest.approx(16.7, abs=0.1)
    assert shot["main_flow_gps"] == pytest.approx(2.0, abs=0.05)
    assert shot["peak_flow_gps"] == pytest.approx(2.0, abs=0.1)
    assert shot["machine"] is None
    c = shot["curve"]
    assert len(c["t_s"]) == len(c["weight_g"]) == len(c["flow_gps"]) == 27  # 26 s at 1 s + last
    assert c["t_s"][0] == pytest.approx(-3.3)  # t=0 is first drops
    assert max(c["flow_gps"]) == pytest.approx(2.0, abs=0.1)


def test_duplicate_upload_is_idempotent(client: TestClient) -> None:
    payload = shot_payload(now_ms() - 60_000)
    first = ingest(client, payload)
    second = ingest(client, payload)
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["id"] == first.json()["id"]
    assert len(call(client, "list_shots")["shots"]) == 1


def test_ingest_and_mcp_tokens_are_separate(client: TestClient) -> None:
    payload = shot_payload(now_ms() - 60_000)
    assert ingest(client, payload, token="wrong").status_code == 401
    assert ingest(client, payload, token=MCP_TOKEN).status_code == 401
    r = client.post("/mcp", json={}, headers={**MCP_HEADERS, "Authorization": f"Bearer {INGEST}"})
    assert r.status_code == 401


def test_rejects_bad_payloads(client: TestClient) -> None:
    payload = shot_payload(now_ms())
    payload["samples"]["weight_g"].pop()
    assert ingest(client, payload).status_code == 422
    assert ingest(client, shot_payload(1000)).status_code == 422  # 1970
    payload = shot_payload(now_ms())
    payload["device"] = "bad device/../x"
    assert ingest(client, payload).status_code == 422


# -- MCP tools ----------------------------------------------------------------------------------


def test_annotate_and_ratio(client: TestClient) -> None:
    shot_id = ingest(client, shot_payload(now_ms() - 60_000)).json()["id"]
    shot = call(
        client, "annotate_shot", shot_id=shot_id, dose_g=18, roaster="La Cabra", coffee="Kenya AA"
    )
    assert shot["ratio"] == pytest.approx(34.1 / 18, abs=0.02)
    assert (shot["roaster"], shot["coffee"]) == ("La Cabra", "Kenya AA")
    shot = call(client, "annotate_shot", shot_id=shot_id, grind="8,3", notes="sour")
    # untouched fields stay
    assert (shot["coffee"], shot["grind"], shot["notes"]) == ("Kenya AA", "8,3", "sour")
    assert "No shot" in call(client, "annotate_shot", shot_id=999, notes="x")["error"]


def test_match_shots(client: TestClient, machine: FakeMachine) -> None:
    started = now_ms() - 60_000
    # pump ran 19 s and stopped 1.5 s before the scale saw the flow end
    machine.shots = [
        {"time": started + 20_000 - 1500, "extractionSeconds": 19.0, "targetTemperature": 94},
        {"time": started - 3_600_000, "extractionSeconds": 25.0},
    ]
    shot_id = ingest(client, shot_payload(started)).json()["id"]
    assert call(client, "match_shots") == {"matched": 1}
    shot = call(client, "get_shot", shot_id=shot_id)
    assert shot["machine"]["extraction_seconds"] == 19.0
    assert shot["machine"]["target_temperature"] == 94
    # pump start = started + 18.5 s - 19 s = started - 0.5 s; first drops at 3.3 s
    assert shot["machine"]["pump_to_first_drops_s"] == pytest.approx(3.8)
    assert call(client, "match_shots") == {"matched": 0}
    assert machine.calls == 1  # nothing pending: no second cloud call


def test_no_match_outside_window(client: TestClient, machine: FakeMachine) -> None:
    started = now_ms() - 60_000
    machine.shots = [{"time": started + 80_000, "extractionSeconds": 25.0}]
    ingest(client, shot_payload(started))
    assert call(client, "match_shots") == {"matched": 0}


def test_tools_are_listed_with_hints(client: TestClient) -> None:
    r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={**MCP_HEADERS, "Authorization": f"Bearer {MCP_TOKEN}"},
    )
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert set(tools) == {"list_shots", "get_shot", "annotate_shot", "match_shots"}
    assert tools["list_shots"]["annotations"]["readOnlyHint"] is True
    assert tools["annotate_shot"]["annotations"]["destructiveHint"] is False


# -- OAuth (the real mode on the VPS) -----------------------------------------------------------


@pytest.fixture
def oauth_client(
    tmp_path: Path, machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("ESPRESSO_SCALE_PUBLIC_URL", PUBLIC)
    AuthStore(tmp_path / "auth.db").save_credentials(
        username="owner",
        password="a long enough password",
        totp_secret=TOTP,
        client_id="client",
        client_secret="secret",
    )
    yield from make_client(tmp_path, machine, app_module.auth_config(tmp_path))


def test_oauth_flow(oauth_client: TestClient) -> None:
    client = oauth_client
    assert client.post("/mcp", json={}, headers=MCP_HEADERS).status_code == 401
    metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert metadata["scopes_supported"] == ["espresso-scale:use"]

    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    authorize = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": "client",
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": f"{PUBLIC}/mcp",
        },
        follow_redirects=False,
    )
    page = client.get(authorize.headers["location"].removeprefix(PUBLIC))
    assert "Espresso scale" in page.text
    form = {
        "request": re.findall(r'name=request value="([^"]+)"', page.text)[0],
        "csrf": re.findall(r'name=csrf value="([^"]+)"', page.text)[0],
    }
    client.post(
        "/login",
        data={
            **form,
            "username": "owner",
            "password": "a long enough password",
            "totp": pyotp.TOTP(TOTP).now(),
        },
        follow_redirects=False,
    )
    allowed = client.post("/consent", data={**form, "decision": "allow"}, follow_redirects=False)
    code = parse_qs(urlsplit(allowed.headers["location"]).query)["code"][0]
    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": "client",
            "client_secret": "secret",
            "code_verifier": verifier,
        },
    ).json()["access_token"]
    assert call(client, "list_shots", token=token) == {"shots": []}

    # the scale upload still works with its own token next to OAuth
    assert ingest(client, shot_payload(now_ms() - 60_000)).status_code == 201


# -- matching -----------------------------------------------------------------------------------


def test_matching_is_one_to_one() -> None:
    base = now_ms() - 600_000
    rows = [
        {"id": i + 1, "started_at_ms": start, "flow_end_ms": 20_000, "first_drops_ms": 3000}
        for i, start in enumerate((base, base + 40_000))
    ]
    machine = [{"time": base + 19_000, "extractionSeconds": 20.0}]
    assert [m.shot_id for m in find_matches(rows, machine, taken=set())] == [1]
    assert find_matches(rows, machine, taken={base + 19_000}) == []


async def test_run_matching_skips_when_nothing_pending(tmp_path: Path) -> None:
    db = Database(tmp_path / "x.db")
    fake = FakeMachine()
    assert await run_matching(db, fake) == 0
    assert fake.calls == 0
    db.close()
