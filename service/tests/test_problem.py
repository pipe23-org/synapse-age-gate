import httpx
from fastapi import FastAPI, HTTPException

from synapse_age_gate_service.problem import install_problem_handlers


def client_for(target: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=target)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_http_exception_renders_problem_json(client: httpx.AsyncClient) -> None:
    response = await client.get("/no-such-route")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
        "detail": "Not Found",
    }


async def test_exception_headers_survive() -> None:
    gated = FastAPI()
    install_problem_handlers(gated)

    @gated.get("/locked")
    async def locked() -> None:
        raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"})

    async with client_for(gated) as client:
        response = await client.get("/locked")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["title"] == "Unauthorized"


async def test_validation_error_renders_problem_json() -> None:
    items = FastAPI()
    install_problem_handlers(items)

    @items.get("/items/{item_id}")
    async def read_item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    async with client_for(items) as client:
        response = await client.get("/items/not-a-number")
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["title"]
    assert body["status"] == 422
    assert body["detail"] == "Request validation failed."
    assert body["errors"][0]["loc"] == ["path", "item_id"]
