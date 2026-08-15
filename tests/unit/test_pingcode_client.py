import asyncio
from collections.abc import Awaitable
from typing import Any

import httpx
import pytest

from qa_auto.domain.models import QaErrorCode
from qa_auto.pingcode.client import PingCodeClient
from qa_auto.pingcode.errors import PingCodeError


def run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)


def client_for(
    handler: Any,
    *,
    max_attempts: int = 3,
    sleeps: list[float] | None = None,
) -> PingCodeClient:
    async def fake_sleep(value: float) -> None:
        if sleeps is not None:
            sleeps.append(value)

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(base_url="https://open.pingcode.com", transport=transport)
    return PingCodeClient(
        "enterprise-token",
        client=http_client,
        max_attempts=max_attempts,
        sleep=fake_sleep,
    )


def test_pagination_is_zero_based_and_stops_at_total() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = int(request.url.params["page_index"])
        values = [{"id": f"p-{page}"}]
        return httpx.Response(
            200,
            json={"page_size": 1, "page_index": page, "total": 2, "values": values},
        )

    client = client_for(handler)

    async def collect() -> list[dict[str, Any]]:
        return [item async for item in client.iter_pages("/v1/project/projects")]

    values = run(collect())
    run(client._client.aclose())

    assert [item["id"] for item in values] == ["p-0", "p-1"]
    assert [request.url.params["page_index"] for request in requests] == ["0", "1"]
    assert all(request.url.params["page_size"] == "100" for request in requests)
    assert requests[0].headers["Authorization"] == "Bearer enterprise-token"


def test_429_honors_pingcode_retry_header() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                headers={"x-pc-retry-after": "2"},
                json={"code": "100038", "message": "rate limited"},
            )
        return httpx.Response(200, json={"values": []})

    client = client_for(handler, sleeps=sleeps)

    result = run(client.request("GET", "/v1/project/projects"))
    run(client._client.aclose())

    assert result == {"values": []}
    assert attempts == 2
    assert sleeps == [2.0]


@pytest.mark.parametrize(
    ("status", "remote_code", "expected"),
    [
        (401, "100028", QaErrorCode.AUTH_EXPIRED),
        (403, "100040", QaErrorCode.PERMISSION_DENIED),
        (404, None, QaErrorCode.RESOURCE_NOT_FOUND),
    ],
)
def test_error_mapping_is_stable(
    status: int, remote_code: str | None, expected: QaErrorCode
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        body = {"message": "do not expose response details"}
        if remote_code:
            body["code"] = remote_code
        return httpx.Response(status, json=body)

    client = client_for(handler, max_attempts=1)

    with pytest.raises(PingCodeError) as caught:
        run(client.request("GET", "/resource"))
    run(client._client.aclose())

    assert caught.value.code is expected
    assert "do not expose" not in str(caught.value)
    assert "user-token" not in str(caught.value)


def test_write_is_not_retried_without_idempotency_reservation() -> None:
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"code": "100000"})

    client = client_for(handler)

    with pytest.raises(PingCodeError):
        run(client.request("POST", "/v1/testhub/cases", json_body={"title": "case"}))
    run(client._client.aclose())

    assert attempts == 1


def test_reserved_write_can_retry() -> None:
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, json={"code": "100000"})
        return httpx.Response(200, json={"id": "remote-case"})

    client = client_for(handler, sleeps=[])

    result = run(
        client.request(
            "POST",
            "/v1/testhub/cases",
            json_body={"title": "case"},
            idempotency_key="reserved-in-local-ledger",
        )
    )
    run(client._client.aclose())

    assert result["id"] == "remote-case"
    assert attempts == 2
