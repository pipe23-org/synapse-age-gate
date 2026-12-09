"""Routes and application factory of the verification service."""

import os
import re
from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
import structlog
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from synapse_age_gate_service import handoff
from synapse_age_gate_service.config import Config, ConfigError, load_config
from synapse_age_gate_service.log import configure_logging
from synapse_age_gate_service.problem import install_problem_handlers

CONFIG_ENV_VAR = "SYNAPSE_AGE_GATE_CONFIG"
"""Environment variable naming the config file for the granian factory target.

Shares the config loader's ``SYNAPSE_AGE_GATE_`` env prefix; safe only because
pydantic-settings ignores unknown top-level prefixed variables.
"""

PACKAGE_DIR = Path(__file__).parent
NONCE = re.compile(r"[A-Za-z0-9_-]{16,128}")
SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}")

log = structlog.get_logger()


def load_page(path: Path | None) -> str:
    """Return the page served at ``/start``: the file at ``path``, or the built-in page."""
    file = PACKAGE_DIR / "texts" / "page.html" if path is None else path
    try:
        return file.read_text()
    except OSError as exc:
        raise ConfigError(f"page_path cannot be read: {exc}") from exc


class HealthStatus(BaseModel):
    """The ``/health`` 200 body."""

    status: Literal["ok"]


def failure(exc: Exception) -> dict[str, object]:
    """Return the exception's type and HTTP status, which hold no nonce or token."""
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    return {"error": type(exc).__name__, "status": status}


class RevalidatedStaticFiles(StaticFiles):
    """Static files that a browser checks with the server before each use."""

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: MutableMapping[str, Any],
        status_code: int = 200,
    ) -> Response:
        """Return the file's response with ``Cache-Control: no-cache``."""
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "no-cache"
        return response


def get_client(request: Request) -> httpx.AsyncClient:
    """Return the HTTP client for the verifier and the callback."""
    client: httpx.AsyncClient = request.app.state.client
    return client


def valid_nonce(nonce: str | None = None) -> str:
    """Return the ``nonce`` query parameter, or raise 400 when it is missing or malformed."""
    if nonce is None or NONCE.fullmatch(nonce) is None:
        raise HTTPException(400, "missing or malformed nonce")
    return nonce


def valid_session(session: str | None = None) -> str:
    """Return the ``session`` query parameter, or raise 400 when it is missing or malformed."""
    if session is None or SESSION.fullmatch(session) is None:
        raise HTTPException(400, "missing or malformed session")
    return session


Client = Annotated[httpx.AsyncClient, Depends(get_client)]
Nonce = Annotated[str, Depends(valid_nonce)]
Session = Annotated[str, Depends(valid_session)]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the HTTP client for the process lifetime."""
    async with httpx.AsyncClient() as client:
        app.state.client = client
        yield


async def hand_off(client: httpx.AsyncClient, nonce: str, config: Config) -> bool:
    """Post a signed token for ``nonce`` to the callback and report whether it answered 200."""
    token = handoff.issue(config.app.shared_secret, nonce, config.app.audience)
    try:
        answer = await client.post(config.app.callback_url, json={"token": token})
        if answer.status_code != 200:
            raise httpx.HTTPStatusError(
                "callback refused the token", request=answer.request, response=answer
            )
    except httpx.HTTPError as exc:
        log.warning("callback-failed", **failure(exc))
        return False
    return True


def reply(upstream: httpx.Response) -> Response:
    """Return the verifier's reply untouched."""
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
    )


def create_app(config: Config) -> FastAPI:
    """Build the verification service's ASGI application.

    Args:
        config: The validated service configuration.

    Returns:
        The configured application.

    Raises:
        ConfigError: The configured ``page_path`` cannot be read.
    """
    configure_logging()
    page_html = load_page(config.app.page_path)

    app = FastAPI(
        lifespan=lifespan,
        openapi_tags=[{"name": "health"}],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    install_problem_handlers(app)
    app.mount("/static", RevalidatedStaticFiles(directory=PACKAGE_DIR / "static"), name="static")

    @app.get(
        "/health",
        tags=["health"],
        operation_id="health",
        summary="Liveness probe",
        response_description="Service is up",
    )
    async def health() -> HealthStatus:
        """Report that the service process is up."""
        return HealthStatus(status="ok")

    @app.get("/start", response_class=HTMLResponse, include_in_schema=False)
    async def page(nonce: Nonce) -> HTMLResponse:
        """Serve the verification page for a well-formed nonce."""
        return HTMLResponse(page_html, headers={"Referrer-Policy": "no-referrer"})

    @app.post("/start/session")
    async def open_session(client: Client) -> Response:
        """Open a verifier session for the over-18 check and return the verifier's reply."""
        upstream = await client.post(
            f"{config.app.verifier_url}/sessions", json={"checks": ["age_over_18"]}
        )
        return reply(upstream)

    @app.post("/start/response")
    async def forward_response(
        request: Request, session: Session, nonce: Nonce, client: Client
    ) -> Response:
        """Relay a wallet response to the verifier, handing a token for the nonce if verified."""
        upstream = await client.post(
            f"{config.app.verifier_url}/sessions/{session}/presentation",
            content=await request.body(),
            headers={"content-type": request.headers.get("content-type", "application/json")},
        )
        verdict = upstream.json() if upstream.status_code == 200 else {}
        # The session id comes from the caller, so the verdict itself must state the over-18 result.
        if (
            verdict.get("state") == "verified"
            and verdict.get("result", {}).get("age_over_18") is True
        ):
            admitted = await hand_off(client, nonce, config)
            return JSONResponse(verdict | {"admitted": admitted})
        return reply(upstream)

    return app


def app_factory() -> FastAPI:
    """Load configuration from the environment and build the app (granian factory target)."""
    return create_app(load_config(os.environ[CONFIG_ENV_VAR]))
