from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import httpx
import pytest

from qa_auto.pingcode.client import PingCodeClient
from qa_auto.pingcode.schemas import PingCodeTestCase

ROOT = Path(__file__).resolve().parents[2]


def run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)


def case_payload(case_id: str, library_id: str) -> dict[str, Any]:
    return {
        "id": case_id,
        "identifier": "CSK-1",
        "title": "Documented case",
        "library": {"id": library_id, "identifier": "CSK", "name": "Library"},
        "level": "P1",
        "steps": [{"description": "Act", "expected_value": "Observe"}],
        "updated_at": 1,
        "is_archived": 0,
        "is_deleted": 0,
    }


def test_phase0_contract_records_official_test_case_read_endpoint() -> None:
    contract = json.loads(
        (ROOT / "contracts" / "pingcode" / "phase0-contract.json").read_text(encoding="utf-8")
    )
    operations = {item["id"]: item for item in contract["operations"]}

    operation = operations["list_test_cases"]
    assert operation["method"] == "GET"
    assert operation["path"] == "/v1/testhub/cases"
    assert operation["response_shape"] == "page"
    assert operation["status"] == "documented-live-pending"


def test_testhub_case_reader_paginates_and_filters_library_without_guessed_query() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = int(request.url.params["page_index"])
        library_id = "library-1" if page == 0 else "other-library"
        return httpx.Response(
            200,
            json={
                "page_size": 1,
                "page_index": page,
                "total": 2,
                "values": [case_payload(str(page + 1) * 24, library_id)],
            },
        )

    http_client = httpx.AsyncClient(
        base_url="https://open.pingcode.com",
        transport=httpx.MockTransport(handler),
    )
    client = PingCodeClient("enterprise-token", client=http_client)

    async def collect() -> list[PingCodeTestCase]:
        return [item async for item in client.iter_test_cases("library-1")]

    cases = run(collect())
    run(http_client.aclose())

    assert [item.id for item in cases] == ["1" * 24]
    assert [request.url.params["page_index"] for request in requests] == ["0", "1"]
    assert all("library_id" not in request.url.params for request in requests)
    assert all("test_library_id" not in request.url.params for request in requests)


def test_get_test_case_validates_resource_id_and_response_schema() -> None:
    case_id = "a" * 24

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/testhub/cases/{case_id}"
        return httpx.Response(200, json=case_payload(case_id, "library-1"))

    http_client = httpx.AsyncClient(
        base_url="https://open.pingcode.com",
        transport=httpx.MockTransport(handler),
    )
    client = PingCodeClient("enterprise-token", client=http_client)

    assert run(client.get_test_case(case_id)).library.id == "library-1"
    with pytest.raises(ValueError, match="internal resource ID"):
        run(client.get_test_case("../escape"))
    run(http_client.aclose())
