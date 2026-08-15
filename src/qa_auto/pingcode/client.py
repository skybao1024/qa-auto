from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
from pydantic import SecretStr

from qa_auto.pingcode.errors import PingCodeError, error_code_for
from qa_auto.pingcode.schemas import PingCodeTestCase

Sleep = Callable[[float], Awaitable[None]]
PINGCODE_RESOURCE_ID = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)


class PingCodeClient:
    def __init__(
        self,
        access_token: SecretStr | str,
        *,
        base_url: str = "https://open.pingcode.com",
        timeout: float = 30.0,
        max_attempts: int = 3,
        client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        secret = (
            access_token.get_secret_value() if isinstance(access_token, SecretStr) else access_token
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
            timeout=timeout,
        )
        if client is not None:
            self._client.headers["Authorization"] = f"Bearer {secret}"
            self._client.headers.setdefault("Accept", "application/json")
        self.max_attempts = max(1, max_attempts)
        self._sleep = sleep

    async def __aenter__(self) -> PingCodeClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        normalized_method = method.upper()
        retry_safe = normalized_method in {"GET", "HEAD", "OPTIONS"} or idempotency_key is not None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = await self._client.request(
                    normalized_method,
                    path,
                    params=params,
                    json=json_body,
                )
            except httpx.TransportError as exc:
                if retry_safe and attempt < self.max_attempts:
                    await self._sleep(self._backoff(attempt))
                    continue
                raise PingCodeError(error_code_for(503, None), status_code=503) from exc
            if response.is_success:
                if not response.content:
                    return {}
                try:
                    return response.json()
                except ValueError as exc:
                    raise PingCodeError(error_code_for(502, None), status_code=502) from exc
            remote_code = self._remote_code(response)
            retry_after = self._retry_after(response)
            retryable_status = response.status_code == 429 or response.status_code >= 500
            if retry_safe and retryable_status and attempt < self.max_attempts:
                delay = retry_after if retry_after is not None else self._backoff(attempt)
                await self._sleep(delay)
                continue
            raise PingCodeError(
                error_code_for(response.status_code, remote_code),
                status_code=response.status_code,
                remote_code=remote_code,
                retry_after=retry_after,
            )
        raise AssertionError("unreachable")

    async def iter_pages(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        page_index = 0
        while True:
            query = dict(params or {})
            query.update({"page_size": 100, "page_index": page_index})
            payload = await self.request("GET", path, params=query)
            if not isinstance(payload, dict) or not isinstance(payload.get("values"), list):
                if isinstance(payload, list):
                    for item in payload:
                        if isinstance(item, dict):
                            yield item
                elif isinstance(payload, dict) and payload.get("id"):
                    yield payload
                return
            values = payload["values"]
            for item in values:
                if isinstance(item, dict):
                    yield item
            page_size = int(payload.get("page_size", len(values) or 100))
            total = int(payload.get("total", len(values)))
            if (page_index + 1) * page_size >= total or not values:
                return
            page_index += 1

    async def iter_test_cases(self, library_id: str) -> AsyncIterator[PingCodeTestCase]:
        """Read the documented global case list and enforce library scope locally.

        The official list page does not document a stable library query parameter, so the
        client deliberately avoids inventing one.
        """

        if not library_id.strip() or len(library_id) > 256:
            raise ValueError("library_id is invalid")
        async for item in self.iter_pages("/v1/testhub/cases"):
            test_case = PingCodeTestCase.model_validate(item)
            if test_case.library.id == library_id:
                yield test_case

    async def get_test_case(self, case_id: str) -> PingCodeTestCase:
        if PINGCODE_RESOURCE_ID.fullmatch(case_id) is None:
            raise ValueError("case_id must be a PingCode internal resource ID")
        payload = await self.request("GET", f"/v1/testhub/cases/{case_id}")
        return PingCodeTestCase.model_validate(payload)

    @staticmethod
    def _remote_code(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("code") is None:
            return None
        return str(payload["code"])

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        value = response.headers.get("x-pc-retry-after")
        if value is None:
            return None
        try:
            return max(0.0, min(float(value), 300.0))
        except ValueError:
            return None

    @staticmethod
    def _backoff(attempt: int) -> float:
        jitter = float(secrets.randbelow(251)) / 1000.0
        return float(min(0.5 * (2 ** (attempt - 1)) + jitter, 30.0))
