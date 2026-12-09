import json
import logging
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request

from synapse_age_gate_service.app import (
    CONFIG_ENV_VAR,
    app_factory,
    create_app,
    get_client,
    lifespan,
)
from synapse_age_gate_service.config import ConfigError, load_config
from tests.conftest import (
    AUDIENCE,
    CALLBACK_URL,
    SHARED_SECRET,
    VERIFIER_URL,
    MakeClient,
    Upstream,
    render_config,
)
from tests.helpers import signed_payload

NONCE = "Nonce_of-24-characters_"
CALLBACK_PATH = "/_synapse/client/age_gate/callback"
PRESENTATION_PATH = "/sessions/xyz/presentation"
PROBLEM_JSON = "application/problem+json"
VERIFIED = {"state": "verified", "result": {"age_over_18": True}, "verified_at": "x"}


def logged(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(str(record.msg) for record in caplog.records)


async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_page_for_valid_nonce(client: httpx.AsyncClient) -> None:
    response = await client.get(f"/start?nonce={NONCE}")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "/static/dc.js" in response.text


async def test_page_from_page_path(make_client: MakeClient, tmp_path: Path) -> None:
    path = tmp_path / "page.html"
    path.write_text("<!doctype html><title>Own page</title>")
    client = make_client(page_path=str(path))
    response = await client.get(f"/start?nonce={NONCE}")
    assert response.status_code == 200
    assert response.text == "<!doctype html><title>Own page</title>"


def test_unreadable_page_path_stops_startup(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(render_config(page_path=str(tmp_path / "missing.html")))
    with pytest.raises(ConfigError, match="page_path cannot be read"):
        create_app(load_config(path))


async def test_page_sends_no_referrer(client: httpx.AsyncClient) -> None:
    response = await client.get(f"/start?nonce={NONCE}")
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("nonce", ["a" * 16, "Z" * 128, "AZaz09_-AZaz09_-"])
async def test_page_accepts_nonce(client: httpx.AsyncClient, nonce: str) -> None:
    response = await client.get(f"/start?nonce={nonce}")
    assert response.status_code == 200


@pytest.mark.parametrize("nonce", ["a" * 15, "a" * 129, "a" * 16 + "=", "a" * 16 + "%0A", ""])
async def test_page_rejects_nonce(client: httpx.AsyncClient, nonce: str) -> None:
    response = await client.get(f"/start?nonce={nonce}")
    assert response.status_code == 400
    assert response.headers["content-type"] == PROBLEM_JSON


async def test_page_without_nonce(client: httpx.AsyncClient) -> None:
    response = await client.get("/start")
    assert response.status_code == 400
    assert response.headers["content-type"] == PROBLEM_JSON


async def test_session_opens_for_age_over_18(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.responses["/sessions"] = httpx.Response(
        201, json={"session_id": "abc", "transports": {"dc": {}}, "expires_at": "x"}
    )
    response = await client.post("/start/session", json={"checks": ["age_over_16"]})
    assert response.status_code == 201
    assert response.json() == {"session_id": "abc", "transports": {"dc": {}}, "expires_at": "x"}
    (forwarded,) = upstream.requests
    assert str(forwarded.url) == f"{VERIFIER_URL}/sessions"
    assert json.loads(forwarded.content) == {"checks": ["age_over_18"]}


async def test_response_verified_posts_token_and_reports_admitted(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=VERIFIED)
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.status_code == 200
    assert response.json() == VERIFIED | {"admitted": True}
    forwarded, callback = upstream.requests
    assert str(forwarded.url) == f"{VERIFIER_URL}{PRESENTATION_PATH}"
    assert forwarded.content == b'{"response":"b64url"}'
    assert str(callback.url) == CALLBACK_URL
    assert list(json.loads(callback.content)) == ["token"]


async def test_response_verified_posts_token_for_the_nonce(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=VERIFIED)
    before = int(time.time())
    await client.post(f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"})
    after = int(time.time())
    callback = upstream.requests[1]
    payload = signed_payload(json.loads(callback.content)["token"], SHARED_SECRET)
    exp = payload.pop("exp")
    assert before + 120 <= exp <= after + 120
    assert payload == {"aud": AUDIENCE, "nonce": NONCE, "over18": True, "v": 1}


async def test_response_verified_callback_refusal(
    client: httpx.AsyncClient, upstream: Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=VERIFIED)
    upstream.responses[CALLBACK_PATH] = httpx.Response(403, json={"errcode": "M_FORBIDDEN"})
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.status_code == 200
    assert response.json() == VERIFIED | {"admitted": False}
    (record,) = [r.msg for r in caplog.records if isinstance(r.msg, dict)]
    assert record["event"] == "callback-failed"
    assert record["error"] == "HTTPStatusError"
    assert record["status"] == 403
    assert NONCE not in logged(caplog)


async def test_response_verified_callback_answers_other_success(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=VERIFIED)
    upstream.responses[CALLBACK_PATH] = httpx.Response(204)
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.json() == VERIFIED | {"admitted": False}


async def test_response_verified_callback_unreachable(
    client: httpx.AsyncClient, upstream: Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=VERIFIED)
    upstream.errors[CALLBACK_PATH] = httpx.ConnectError("connection refused")
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.status_code == 200
    assert response.json() == VERIFIED | {"admitted": False}
    (record,) = [r.msg for r in caplog.records if isinstance(r.msg, dict)]
    assert record["event"] == "callback-failed"
    assert record["error"] == "ConnectError"
    assert record["status"] is None


async def test_response_verified_without_age_over_18_posts_nothing(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    verdict = {"state": "verified", "result": {"age_over_21": True}, "verified_at": "x"}
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=verdict)
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.json() == verdict
    assert [request.url.path for request in upstream.requests] == [PRESENTATION_PATH]


async def test_response_verified_with_age_over_18_false_posts_nothing(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    verdict = {"state": "verified", "result": {"age_over_18": False}, "verified_at": "x"}
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=verdict)
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.json() == verdict
    assert [request.url.path for request in upstream.requests] == [PRESENTATION_PATH]


async def test_response_verified_without_result_posts_nothing(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    verdict = {"state": "verified", "verified_at": "x"}
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=verdict)
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.json() == verdict
    assert [request.url.path for request in upstream.requests] == [PRESENTATION_PATH]


async def test_response_failed_relayed_untouched(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.responses[PRESENTATION_PATH] = httpx.Response(
        200, content=b'{"state": "failed", "reason": "decrypt-failed"}'
    )
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.status_code == 200
    assert response.content == b'{"state": "failed", "reason": "decrypt-failed"}'
    assert [request.url.path for request in upstream.requests] == [PRESENTATION_PATH]


async def test_response_passes_session_errors_through(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.responses[PRESENTATION_PATH] = httpx.Response(
        409, json={"title": "Conflict"}, headers={"content-type": PROBLEM_JSON}
    )
    response = await client.post(
        f"/start/response?session=xyz&nonce={NONCE}", json={"response": "b64url"}
    )
    assert response.status_code == 409
    assert response.headers["content-type"] == PROBLEM_JSON
    assert [request.url.path for request in upstream.requests] == [PRESENTATION_PATH]


@pytest.mark.parametrize("nonce", ["a" * 16, "Z" * 128, "AZaz09_-AZaz09_-"])
async def test_response_accepts_nonce(
    client: httpx.AsyncClient, upstream: Upstream, nonce: str
) -> None:
    upstream.responses[PRESENTATION_PATH] = httpx.Response(200, json=VERIFIED)
    response = await client.post(
        f"/start/response?session=xyz&nonce={nonce}", json={"response": "b64url"}
    )
    assert response.json() == VERIFIED | {"admitted": True}


@pytest.mark.parametrize("nonce", ["a" * 15, "a" * 129, "a" * 16 + "=", "a" * 16 + "%0A", ""])
async def test_response_rejects_nonce(
    client: httpx.AsyncClient, upstream: Upstream, nonce: str
) -> None:
    response = await client.post(
        f"/start/response?session=xyz&nonce={nonce}", json={"response": "b64url"}
    )
    assert response.status_code == 400
    assert response.headers["content-type"] == PROBLEM_JSON
    assert upstream.requests == []


async def test_response_without_nonce(client: httpx.AsyncClient, upstream: Upstream) -> None:
    response = await client.post("/start/response?session=xyz", json={"response": "b64url"})
    assert response.status_code == 400
    assert upstream.requests == []


@pytest.mark.parametrize("session", ["a", "Z" * 128, "AZaz09_-AZaz09_-AZaz09"])
async def test_response_accepts_session(
    client: httpx.AsyncClient, upstream: Upstream, session: str
) -> None:
    upstream.responses[f"/sessions/{session}/presentation"] = httpx.Response(200, json=VERIFIED)
    response = await client.post(
        "/start/response", params={"session": session, "nonce": NONCE}, json={"response": "b64url"}
    )
    assert response.json() == VERIFIED | {"admitted": True}
    assert str(upstream.requests[0].url) == f"{VERIFIER_URL}/sessions/{session}/presentation"


@pytest.mark.parametrize("session", ["x/../../sessions?", "..", "", "a" * 129])
async def test_response_rejects_session(
    client: httpx.AsyncClient, upstream: Upstream, session: str
) -> None:
    response = await client.post(
        "/start/response", params={"session": session, "nonce": NONCE}, json={"response": "b64url"}
    )
    assert response.status_code == 400
    assert response.headers["content-type"] == PROBLEM_JSON
    assert upstream.requests == []


async def test_response_without_session(client: httpx.AsyncClient, upstream: Upstream) -> None:
    response = await client.post(f"/start/response?nonce={NONCE}", json={"response": "b64url"})
    assert response.status_code == 400
    assert upstream.requests == []


async def test_static_module_is_served(client: httpx.AsyncClient) -> None:
    response = await client.get("/static/dc.js")
    assert response.status_code == 200
    assert "navigator.credentials.get" in response.text
    assert response.headers["cache-control"] == "no-cache"


async def test_lifespan_provides_client(config_file: Path) -> None:
    app = create_app(load_config(config_file))
    async with lifespan(app):
        request = Request({"type": "http", "app": app})
        assert isinstance(get_client(request), httpx.AsyncClient)


def test_app_factory_reads_config_from_env(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CONFIG_ENV_VAR, str(config_file))
    assert isinstance(app_factory(), FastAPI)
