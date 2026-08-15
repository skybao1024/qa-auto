from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

from qa_auto.cases.models import SourceReference, TestCase
from qa_auto.pingcode.schemas import PingCodeTestCase

WHITESPACE = re.compile(r"\s+")


def normalize_text(value: str) -> str:
    return WHITESPACE.sub(" ", unicodedata.normalize("NFC", value).strip())


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(value: Any) -> str:
    return f"sha256:{hashlib.sha256(canonical_json(value).encode('utf-8')).hexdigest()}"


def canonical_case_payload(test_case: TestCase) -> dict[str, Any]:
    source_refs = sorted(
        (
            {"type": normalize_text(item.type).casefold(), "id": normalize_text(item.id)}
            for item in test_case.source_refs
        ),
        key=lambda item: (item["type"], item["id"].casefold()),
    )
    tags = sorted(
        {normalize_text(value).casefold() for value in test_case.tags},
    )
    return {
        "source_refs": source_refs,
        "title": normalize_text(test_case.title),
        "priority": test_case.priority,
        "test_type": test_case.test_type,
        "preconditions": [normalize_text(value) for value in test_case.preconditions],
        "steps": [
            {
                "action": normalize_text(step.action),
                "expected": normalize_text(step.expected),
            }
            for step in test_case.steps
        ],
        "tags": tags,
        "automation": {
            "status": test_case.automation.status,
            "framework": test_case.automation.framework,
            "rationale": (
                normalize_text(test_case.automation.rationale)
                if test_case.automation.rationale is not None
                else None
            ),
        },
        "unknowns": [normalize_text(value) for value in test_case.unknowns],
    }


def content_fingerprint(test_case: TestCase) -> str:
    return _sha256(canonical_case_payload(test_case))


def stable_local_case_id(
    source_refs: list[SourceReference],
    title: str,
    *,
    discriminator: str = "default",
) -> str:
    """Create the initial stable ID; persisted IDs are never recomputed on later edits."""

    seed = {
        "source_refs": sorted(
            (
                {"type": normalize_text(item.type).casefold(), "id": normalize_text(item.id)}
                for item in source_refs
            ),
            key=lambda item: (item["type"], item["id"].casefold()),
        ),
        "title": normalize_text(title).casefold(),
        "discriminator": normalize_text(discriminator).casefold(),
    }
    digest = hashlib.sha256(canonical_json(seed).encode("utf-8")).hexdigest()[:24]
    return f"case-{digest}"


def remote_case_fingerprint(test_case: PingCodeTestCase) -> str:
    """Hash only documented remote fields; remote text remains untrusted data."""

    payload = {
        "title": normalize_text(test_case.title),
        "level": normalize_text(test_case.level) if test_case.level else None,
        "description": normalize_text(test_case.description) if test_case.description else None,
        "precondition": normalize_text(test_case.precondition) if test_case.precondition else None,
        "steps": [
            {
                "description": normalize_text(step.description),
                "expected_value": normalize_text(step.expected_value),
            }
            for step in test_case.steps
        ],
        "type_id": test_case.type.id if test_case.type else None,
        "suite_id": test_case.suite.id if test_case.suite else None,
        "properties": test_case.properties,
        "is_archived": bool(test_case.is_archived),
        "is_deleted": bool(test_case.is_deleted),
    }
    return _sha256(payload)
