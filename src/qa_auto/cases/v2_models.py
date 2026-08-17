from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


TagV2 = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),
]


class CaseSourceRefV2(_FrozenModel):
    type: Literal["local_document", "pingcode_work_item"]
    id: str = Field(min_length=1, max_length=255, pattern=r"\S")
    reference: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    snapshot_ref: str = Field(
        min_length=1,
        max_length=512,
        pattern=r"^qa-tests/sources/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$",
    )
    fingerprint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CaseStepV2(_FrozenModel):
    step_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    action: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    expected_result: str = Field(min_length=1, max_length=8000, pattern=r"\S")


class CaseMetadataV2(_FrozenModel):
    created_at: datetime
    updated_at: datetime
    generator_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}$")
    content_fingerprint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CaseReviewChangeV2(_FrozenModel):
    case_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
    status: Literal["draft", "approved", "deprecated"]


class CaseV2(_FrozenModel):
    schema_name: Literal["qa-auto.case/v2"] = Field(
        default="qa-auto.case/v2",
        alias="schema",
        serialization_alias="schema",
    )
    version: Literal[2] = 2
    case_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
    title: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    objective: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    status: Literal["draft", "approved", "deprecated"]
    priority: Literal["P0", "P1", "P2", "P3"]
    tags: tuple[TagV2, ...] = ()
    source_refs: tuple[CaseSourceRefV2, ...] = Field(min_length=1, max_length=32)
    preconditions: tuple[str, ...] = ()
    data_requirements: tuple[str, ...] = ()
    steps: tuple[CaseStepV2, ...] = Field(min_length=1, max_length=200)
    expected_result: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    risk: Literal["readonly", "mutating", "destructive"]
    automation_ref: str | None = Field(
        default=None,
        pattern=(
            r"^qa-tests/automation/[A-Za-z0-9._-]+"
            r"(?:/[A-Za-z0-9._-]+)*\.(?:json|ya?ml)$"
        ),
    )
    metadata: CaseMetadataV2

    @model_validator(mode="after")
    def validate_collections(self) -> CaseV2:
        if len(set(self.tags)) != len(self.tags):
            raise ValueError("case tags must be unique")
        if any(
            not value.strip()
            for value in (*self.preconditions, *self.data_requirements)
        ):
            raise ValueError("case list text must not be blank")
        if len({item.step_id for item in self.steps}) != len(self.steps):
            raise ValueError("case step IDs must be unique")
        source_keys = {(item.type, item.id, item.reference) for item in self.source_refs}
        if len(source_keys) != len(self.source_refs):
            raise ValueError("case source references must be unique")
        paths = [item.snapshot_ref for item in self.source_refs]
        if self.automation_ref is not None:
            paths.append(self.automation_ref)
        if any(".." in PurePosixPath(path).parts for path in paths):
            raise ValueError("case paths cannot contain traversal segments")
        return self
