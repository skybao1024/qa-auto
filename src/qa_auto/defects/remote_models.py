from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from qa_auto.defects.models import DefectDraft


class PingCodeBugType(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    group: Literal["bug"] = "bug"


class PingCodeWorkItemState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=255)


class PingCodePropertyOption(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    text: str = Field(min_length=1, max_length=1000)


class PingCodeWorkItemProperty(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=255)
    options: tuple[PingCodePropertyOption, ...] = ()


class PingCodeBugSchema(BaseModel):
    """Allowlisted project metadata returned by PingCode and treated as untrusted data."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str = Field(min_length=1, max_length=255)
    bug_type: PingCodeBugType
    states: tuple[PingCodeWorkItemState, ...]
    properties: tuple[PingCodeWorkItemProperty, ...]
    default_state_id: str | None = None
    trust: Literal["untrusted_external_data"] = "untrusted_external_data"
    authorization_enforced_by: Literal["pingcode_api_credential"] = (
        "pingcode_api_credential"
    )


class PingCodeBugCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str = Field(min_length=1, max_length=255)
    type_id: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=20_000)
    state_id: str = Field(min_length=1, max_length=255)


class PingCodeBugSubmissionCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    draft: DefectDraft
    request: PingCodeBugCreatePayload
    existing_status: str | None = None
    existing_remote_work_item_id: str | None = None


class PingCodeBugSubmissionPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    preview_id: str = Field(pattern=r"^bug-submit-preview-[0-9a-f]{32}$")
    run_id: str
    bug_schema: PingCodeBugSchema
    candidates: tuple[PingCodeBugSubmissionCandidate, ...]
    read_only: Literal[True] = True
    requires_confirmation: Literal[True] = True
    authorization_enforced_by: Literal["pingcode_api_credential"] = (
        "pingcode_api_credential"
    )
    side_effects_if_created: tuple[str, ...] = (
        "creates one PingCode Bug for each non-duplicate failed or error test",
        "records local idempotency, defect mapping, and audit state",
        "does not add comments, upload attachments, transition state, or close Bugs",
    )


class PingCodeBugCreateResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_id: str
    state: Literal["created", "duplicate", "recovery_required"]
    remote_work_item_id: str | None = None
    remote_identifier: str | None = None
    reason: str | None = None


class PingCodeBugSubmissionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    preview_id: str
    run_id: str
    results: tuple[PingCodeBugCreateResult, ...]
    pingcode_writes: int = Field(ge=0)
    authorization_enforced_by: Literal["pingcode_api_credential"] = (
        "pingcode_api_credential"
    )


def safe_property_options(value: Any) -> tuple[PingCodePropertyOption, ...]:
    if not isinstance(value, list):
        return ()
    options: list[PingCodePropertyOption] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        option_id = item.get("_id")
        text = item.get("text")
        if isinstance(option_id, str) and isinstance(text, str) and option_id and text:
            options.append(PingCodePropertyOption(id=option_id, text=text[:1000]))
    return tuple(options)
