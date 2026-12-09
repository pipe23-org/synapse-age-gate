from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from synapse_age_gate_service.app import create_app, get_client
from synapse_age_gate_service.config import load_config

VERIFIER_URL = "http://verifier:8000"
CALLBACK_URL = "http://synapse:8008/_synapse/client/age_gate/callback"
SHARED_SECRET = "test-secret-of-at-least-32-characters"
AUDIENCE = "https://hs1.example"

MakeClient = Callable[..., httpx.AsyncClient]


def render_config(**app: str) -> str:
    """A ``config.toml`` body whose ``[app]`` table holds the required keys and any given."""
    keys = {
        "verifier_url": VERIFIER_URL,
        "callback_url": CALLBACK_URL,
        "shared_secret": SHARED_SECRET,
        "audience": AUDIENCE,
    } | app
    lines = ["[app]"] + [f'{key} = "{value}"' for key, value in keys.items()]
    return "\n".join(lines) + "\n"


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(render_config())
    return path


@dataclass
class Upstream:
    """A stub verifier and callback: records requests, answers or raises for paths from maps."""

    requests: list[httpx.Request] = field(default_factory=list)
    responses: dict[str, httpx.Response] = field(
        default_factory=lambda: {"/_synapse/client/age_gate/callback": httpx.Response(200, json={})}
    )
    errors: dict[str, httpx.HTTPError] = field(default_factory=dict)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path in self.errors:
            raise self.errors[request.url.path]
        return self.responses.get(request.url.path, httpx.Response(404))


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
async def make_client(tmp_path: Path, upstream: Upstream) -> AsyncIterator[MakeClient]:
    """Yield a factory for a client of a service configured with the ``[app]`` keys given."""
    opened: list[httpx.AsyncClient] = []

    def _make(**app: str) -> httpx.AsyncClient:
        path = tmp_path / "config.toml"
        path.write_text(render_config(**app))
        service = create_app(load_config(path))
        verifier = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))
        service.dependency_overrides[get_client] = lambda: verifier
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service), base_url="http://test"
        )
        opened.extend([verifier, client])
        return client

    yield _make
    for client in opened:
        await client.aclose()


@pytest.fixture
def client(make_client: MakeClient) -> httpx.AsyncClient:
    return make_client()
