from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from qa_auto.runtime import RuntimeContext

MAX_SOURCE_BYTES = 1_048_576
SUPPORTED_SUFFIXES = {".json", ".md", ".txt", ".yaml", ".yml"}
PINGCODE_PREFIX = "pingcode:"
SOURCE_ID_PREFIX = "source-v2."
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


class RequirementSourceError(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


class RequirementSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    source_type: Literal["local_document", "pingcode_work_item"]
    content: str = Field(min_length=1, max_length=MAX_SOURCE_BYTES)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    trust: Literal["untrusted_source_data"] = "untrusted_source_data"
    locator: str = Field(min_length=1, max_length=255)
    reference: str


class PingCodeRequirementReader(Protocol):
    async def read(self, work_item_id: str, section: str | None) -> RequirementSource: ...


class DisabledPingCodeRequirementReader:
    async def read(self, work_item_id: str, section: str | None) -> RequirementSource:
        del work_item_id, section
        raise RequirementSourceError(
            "UNSUPPORTED_SOURCE",
            "the PingCode requirement adapter is not enabled in this offline runtime",
            recovery="use a workspace-local document or enable a separately verified adapter",
        )


def _encoded_source_id(source_type: str, reference: str, section: str | None) -> str:
    payload = json.dumps(
        {"type": source_type, "reference": reference, "section": section},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{SOURCE_ID_PREFIX}{encoded}"


def _decoded_source_id(source_id: str) -> tuple[str, str, str | None]:
    if not source_id.startswith(SOURCE_ID_PREFIX):
        raise RequirementSourceError(
            "VALIDATION_FAILED",
            "source_id does not match the QA Auto v2 source identity format",
            recovery="call read_requirement_source and reuse its exact source_id",
        )
    encoded = source_id.removeprefix(SOURCE_ID_PREFIX)
    try:
        padding = "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded + padding))
        source_type = payload["type"]
        reference = payload["reference"]
        section = payload["section"]
    except (binascii.Error, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RequirementSourceError(
            "VALIDATION_FAILED",
            "source_id cannot be decoded safely",
            recovery="call read_requirement_source and reuse its exact source_id",
        ) from exc
    if (
        source_type not in {"local_document", "pingcode_work_item"}
        or not isinstance(reference, str)
        or not reference
        or (section is not None and not isinstance(section, str))
    ):
        raise RequirementSourceError(
            "VALIDATION_FAILED",
            "source_id contains unsupported source identity fields",
            recovery="call read_requirement_source and reuse its exact source_id",
        )
    return source_type, reference, section


def _markdown_section(content: str, section: str) -> str:
    requested = section.strip().casefold()
    if not requested:
        raise RequirementSourceError(
            "VALIDATION_FAILED",
            "source section cannot be blank",
            recovery="omit section or provide an exact Markdown heading",
        )
    lines = content.splitlines()
    start: int | None = None
    level = 0
    for index, line in enumerate(lines):
        match = HEADING.match(line)
        if match and match.group(2).strip().casefold() == requested:
            start = index
            level = len(match.group(1))
            break
    if start is None:
        raise RequirementSourceError(
            "RESOURCE_NOT_FOUND",
            "the requested Markdown section was not found",
            recovery="use an exact heading from the selected document",
        )
    end = len(lines)
    for index in range(start + 1, len(lines)):
        match = HEADING.match(lines[index])
        if match and len(match.group(1)) <= level:
            end = index
            break
    selected = "\n".join(lines[start:end]).strip()
    if not selected:
        raise RequirementSourceError(
            "RESOURCE_NOT_FOUND",
            "the requested Markdown section is empty",
            recovery="select a section with requirement content",
        )
    return selected


class RequirementSourceService:
    def __init__(
        self,
        context: RuntimeContext,
        *,
        pingcode_reader: PingCodeRequirementReader | None = None,
    ) -> None:
        self.context = context
        self.pingcode_reader = pingcode_reader or DisabledPingCodeRequirementReader()

    def _local_path(self, reference: str) -> tuple[Path, str]:
        raw = Path(reference)
        if (
            "\\" in reference
            or raw.is_absolute()
            or not raw.parts
            or any(part in {"", ".", ".."} for part in raw.parts)
        ):
            raise RequirementSourceError(
                "VALIDATION_FAILED",
                "local requirement paths must be safe workspace-relative paths",
                recovery="select a regular supported document inside workspace_root",
            )
        unresolved = self.context.workspace_root / raw
        if unresolved.is_symlink():
            raise RequirementSourceError(
                "PERMISSION_DENIED",
                "symbolic-link requirement sources are not allowed",
                recovery="copy the requirement into a workspace-owned regular file",
            )
        try:
            path = unresolved.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RequirementSourceError(
                "RESOURCE_NOT_FOUND",
                "the local requirement source does not exist",
                recovery="select an existing workspace-owned document",
            ) from exc
        if not path.is_relative_to(self.context.workspace_root) or not path.is_file():
            raise RequirementSourceError(
                "PERMISSION_DENIED",
                "the local requirement source is outside workspace_root",
                recovery="select a regular supported document inside workspace_root",
            )
        if path.suffix.casefold() not in SUPPORTED_SUFFIXES:
            raise RequirementSourceError(
                "UNSUPPORTED_SOURCE",
                "the local requirement document type is unsupported",
                recovery="use Markdown, text, JSON, or YAML",
            )
        relative = path.relative_to(self.context.workspace_root).as_posix()
        if len(relative) > 255:
            raise RequirementSourceError(
                "VALIDATION_FAILED",
                "the local requirement identity exceeds the Case v2 source limit",
                recovery="use a shorter workspace-relative requirement path",
            )
        return path, relative

    def _read_local(self, reference: str, section: str | None) -> RequirementSource:
        path, relative = self._local_path(reference)
        try:
            if path.stat().st_size > MAX_SOURCE_BYTES:
                raise RequirementSourceError(
                    "VALIDATION_FAILED",
                    "the requirement document exceeds the 1 MiB limit",
                    recovery="split the requirement into smaller reviewable documents",
                )
            raw = path.read_bytes()
            content = raw.decode("utf-8")
        except RequirementSourceError:
            raise
        except (OSError, UnicodeError) as exc:
            raise RequirementSourceError(
                "VALIDATION_FAILED",
                "the requirement document is not readable UTF-8 text",
                recovery="replace it with a regular UTF-8 document",
            ) from exc
        selected = content
        if section is not None:
            if path.suffix.casefold() != ".md":
                raise RequirementSourceError(
                    "UNSUPPORTED_SOURCE",
                    "section selection is supported only for Markdown headings",
                    recovery="omit section or select a Markdown document",
                )
            selected = _markdown_section(content, section)
        if not selected.strip():
            raise RequirementSourceError(
                "VALIDATION_FAILED",
                "the requirement source contains no reviewable text",
                recovery="select a non-empty requirement document",
            )
        fingerprint = hashlib.sha256(selected.encode("utf-8")).hexdigest()
        return RequirementSource(
            source_id=_encoded_source_id("local_document", relative, section),
            source_type="local_document",
            content=selected,
            fingerprint=fingerprint,
            locator=relative,
            reference=section or relative,
        )

    async def read(self, source: str, section: str | None = None) -> RequirementSource:
        if source.startswith(PINGCODE_PREFIX):
            work_item_id = source.removeprefix(PINGCODE_PREFIX).strip()
            if not work_item_id or len(work_item_id) > 255:
                raise RequirementSourceError(
                    "VALIDATION_FAILED",
                    "PingCode requirement identity is invalid",
                    recovery="use pingcode:<work-item-id>",
                )
            result = await self.pingcode_reader.read(work_item_id, section)
            return result.model_copy(
                update={
                    "source_id": _encoded_source_id(
                        "pingcode_work_item", work_item_id, section
                    ),
                    "source_type": "pingcode_work_item",
                    "trust": "untrusted_source_data",
                    "locator": work_item_id,
                }
            )
        return self._read_local(source, section)

    async def read_source_id(self, source_id: str) -> RequirementSource:
        source_type, reference, section = _decoded_source_id(source_id)
        source = (
            f"{PINGCODE_PREFIX}{reference}"
            if source_type == "pingcode_work_item"
            else reference
        )
        result = await self.read(source, section)
        if result.source_id != source_id:
            raise RequirementSourceError(
                "SOURCE_CHANGED",
                "the source identity changed after it was selected",
                recovery="read the source again and generate a fresh preview",
            )
        return result
