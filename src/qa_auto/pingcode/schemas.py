from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from qa_auto.domain.models import RemoteReference


class PingCodePage[T](BaseModel):
    model_config = ConfigDict(extra="allow")

    page_size: int = Field(ge=0)
    page_index: int = Field(ge=0)
    total: int = Field(ge=0)
    values: list[T]


class ProjectReference(RemoteReference):
    type: str | None = None
    state: RemoteReference | str | None = None


class LibraryReference(RemoteReference):
    description: str | None = None


class RunStatus(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str | None = None
    name: str | None = None
    type: str | None = None


class PingCodeCaseStep(BaseModel):
    model_config = ConfigDict(extra="allow")

    step_id: str | None = None
    description: str = Field(min_length=1)
    expected_value: str = Field(min_length=1)


class PingCodeTestCase(BaseModel):
    """Documented TestHub case response fields; all text remains untrusted."""

    model_config = ConfigDict(extra="allow")

    id: str = Field(min_length=1)
    identifier: str | None = None
    title: str = Field(min_length=1)
    library: RemoteReference
    level: str | None = None
    suite: RemoteReference | None = None
    type: RemoteReference | None = None
    description: str | None = None
    precondition: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)
    steps: list[PingCodeCaseStep] = Field(default_factory=list)
    updated_at: int | str | None = None
    is_archived: int | bool = False
    is_deleted: int | bool = False


class ErrorPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str | int | None = None
    message: str | None = None


def extract_values(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and isinstance(payload.get("values"), list):
        return [item for item in payload["values"] if isinstance(item, dict)]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and payload.get("id"):
        return [payload]
    return []
