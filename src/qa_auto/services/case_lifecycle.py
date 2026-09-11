from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from qa_auto.cases.v2_models import (
    CaseMetadataV2,
    CaseSourceRefV2,
    CaseStepV2,
    CaseV2,
)
from qa_auto.runtime import RuntimeContext, resolve_runtime_context
from qa_auto.services.requirement_sources import (
    PingCodeRequirementReader,
    RequirementSource,
    RequirementSourceService,
)

GENERATOR_VERSION = "2.2.0-local"
CASE_SUFFIX = ".case.json"
LEDGER_PATH = "case-generation-ledger.json"
MAX_CASE_BYTES = 1_048_576
MAX_LEDGER_BYTES = 1_048_576
MAX_PREVIEWS = 128
MAX_PARALLEL_SHARDS = 16
MAX_CASES_PER_SHARD = 50
SAFE_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
CaseStatus = Literal["draft", "approved", "deprecated"]


class CaseLifecycleError(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


@dataclass(frozen=True)
class _GenerationItem:
    case_path: str
    observed_case: str
    observed_ledger: dict[str, str] | None
    draft: CaseV2
    action: Literal["create", "update", "unchanged", "conflict"]
    conflict_reason: str | None


@dataclass(frozen=True)
class _GenerationPlan:
    context: RuntimeContext
    source_id: str
    source_fingerprint: str
    snapshot_path: str
    snapshot_bytes: bytes
    observed_snapshot: str
    observed_ledger_file: str
    items: tuple[_GenerationItem, ...]
    preview: dict[str, object]


@dataclass(frozen=True)
class _BundleItem:
    generation_item: _GenerationItem
    candidate: CaseV2
    action: Literal["create", "update", "approve", "unchanged", "conflict"]
    conflict_reason: str | None


@dataclass(frozen=True)
class _CaseBundlePlan:
    context: RuntimeContext
    generation_plan: _GenerationPlan
    items: tuple[_BundleItem, ...]
    preview: dict[str, object]


@dataclass(frozen=True)
class _AtomicWriteItem:
    target: Path
    content: bytes
    expected: str


@dataclass(frozen=True)
class _AcceptanceScenario:
    identifier: str
    title: str
    precondition: str | None
    action: str
    expected_result: str


@dataclass(frozen=True)
class _DraftSet:
    cases: tuple[CaseV2, ...]
    generation_mode: Literal[
        "acceptance_scenarios", "requirement_rows", "fallback_review"
    ]
    source_item_count: int


@dataclass(frozen=True)
class _ReviewItem:
    case_id: str
    case_path: str
    observed_case: str
    prior_state: CaseStatus
    new_state: CaseStatus
    updated_case: CaseV2 | None
    conflict: str | None


@dataclass(frozen=True)
class _ReviewPlan:
    context: RuntimeContext
    items: tuple[_ReviewItem, ...]
    preview: dict[str, object]


_GENERATION_PREVIEWS: OrderedDict[tuple[str, str], _GenerationPlan] = OrderedDict()
_BUNDLE_PREVIEWS: OrderedDict[tuple[str, str], _CaseBundlePlan] = OrderedDict()
_REVIEW_PREVIEWS: OrderedDict[tuple[str, str], _ReviewPlan] = OrderedDict()


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _hash(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _file_hash(path: Path) -> str:
    if not os.path.lexists(path):
        return "absent"
    if path.is_symlink() or not path.is_file():
        return "unsafe"
    try:
        return f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"
    except OSError:
        return "unreadable"


def _case_content_payload(case: CaseV2) -> dict[str, object]:
    value = case.model_dump(mode="json", exclude_none=True, by_alias=True)
    value.pop("metadata", None)
    return value


def _case_content_fingerprint(case: CaseV2) -> str:
    return _hash(_case_content_payload(case))


def _with_fingerprint(case: CaseV2) -> CaseV2:
    fingerprint = _case_content_fingerprint(case)
    metadata = case.metadata.model_copy(
        update={"content_fingerprint_sha256": fingerprint}
    )
    return case.model_copy(update={"metadata": metadata})


def _with_status(case: CaseV2, status: CaseStatus, now: datetime) -> CaseV2:
    if case.status == status:
        return case
    metadata = case.metadata.model_copy(update={"updated_at": now})
    return _with_fingerprint(case.model_copy(update={"status": status, "metadata": metadata}))


def _case_bytes(case: CaseV2) -> bytes:
    return json.dumps(
        case.model_dump(mode="json", exclude_none=True, by_alias=True),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ).encode("utf-8") + b"\n"


def _safe_root(context: RuntimeContext, relative: str) -> Path:
    unresolved = context.workspace_root / relative
    if unresolved.is_symlink():
        raise CaseLifecycleError(
            "CASE_CONFLICT",
            "a QA Auto case/source directory is a symbolic link",
            recovery="replace it with a workspace-owned regular directory",
        )
    try:
        root = unresolved.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CaseLifecycleError(
            "CASE_INDEX_UNAVAILABLE",
            "the initialized QA Auto case/source directory is unavailable",
            recovery="run workspace setup and retry",
        ) from exc
    if not root.is_relative_to(context.workspace_root) or not root.is_dir():
        raise CaseLifecycleError(
            "CASE_INDEX_UNAVAILABLE",
            "the QA Auto case/source directory escaped workspace_root",
            recovery="repair the initialized workspace directories",
        )
    return root


def _schema(context: RuntimeContext) -> dict[str, Any]:
    path = context.plugin_root / "contracts" / "qa-auto-v2" / "case.schema.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CaseLifecycleError(
            "CASE_INDEX_UNAVAILABLE",
            "the packaged Case v2 schema is unavailable",
            recovery="reinstall a verified QA Auto plugin package",
        ) from exc
    if not isinstance(value, dict):
        raise CaseLifecycleError(
            "CASE_INDEX_UNAVAILABLE",
            "the packaged Case v2 schema is invalid",
            recovery="reinstall a verified QA Auto plugin package",
        )
    return value


def _validate_case(context: RuntimeContext, value: object) -> CaseV2:
    try:
        Draft202012Validator(
            _schema(context), format_checker=FormatChecker()
        ).validate(value)
        case = CaseV2.model_validate(value)
    except (ValidationError, ValueError) as exc:
        raise CaseLifecycleError(
            "CASE_CONFLICT",
            "a local case does not satisfy the frozen Case v2 contract",
            recovery="repair the case as valid qa-auto.case/v2 without losing reviewed content",
        ) from exc
    if _case_content_fingerprint(case) != case.metadata.content_fingerprint_sha256:
        raise CaseLifecycleError(
            "CASE_CONFLICT",
            "a local case content fingerprint is stale",
            recovery="review and repair the case metadata before applying changes",
        )
    return case


def _read_case(context: RuntimeContext, path: Path) -> CaseV2:
    if path.is_symlink() or not path.is_file():
        raise CaseLifecycleError(
            "CASE_CONFLICT",
            "the selected case is not a regular workspace-owned file",
            recovery="replace symbolic links or special files with a valid Case v2 asset",
        )
    try:
        if path.stat().st_size > MAX_CASE_BYTES:
            raise OSError("case is too large")
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CaseLifecycleError(
            "CASE_CONFLICT",
            "the selected case cannot be read safely",
            recovery="repair the case as bounded UTF-8 JSON",
        ) from exc
    return _validate_case(context, value)


def _load_cases(context: RuntimeContext) -> dict[str, tuple[CaseV2, Path]]:
    root = _safe_root(context, "qa-tests/cases")
    result: dict[str, tuple[CaseV2, Path]] = {}
    for path in sorted(root.rglob(f"*{CASE_SUFFIX}")):
        if path.is_symlink():
            raise CaseLifecycleError(
                "CASE_INDEX_UNAVAILABLE",
                "the case index contains a symbolic link",
                recovery="replace it with a regular Case v2 JSON file",
            )
        case = _read_case(context, path)
        if case.case_id in result:
            raise CaseLifecycleError(
                "CASE_INDEX_UNAVAILABLE",
                "the case index contains duplicate stable case IDs",
                recovery="resolve the duplicate assets without overwriting reviewed content",
            )
        result[case.case_id] = (case, path)
    return result


def load_case_index(context: RuntimeContext) -> dict[str, tuple[CaseV2, Path]]:
    """Load the strict workspace Case v2 index without modifying local state."""

    return _load_cases(context)


def _ledger(context: RuntimeContext) -> dict[str, dict[str, str]]:
    path = context.state_root / LEDGER_PATH
    if not os.path.lexists(path):
        return {}
    if path.is_symlink() or not path.is_file():
        raise CaseLifecycleError(
            "CASE_INDEX_UNAVAILABLE",
            "the internal case generation ledger is unsafe",
            recovery="restore the workspace-local .qa-auto state boundary",
        )
    try:
        if path.stat().st_size > MAX_LEDGER_BYTES:
            raise OSError("ledger too large")
        value = json.loads(path.read_text(encoding="utf-8"))
        mappings = value["mappings"]
        if value["version"] != 1 or not isinstance(mappings, dict):
            raise ValueError
        result: dict[str, dict[str, str]] = {}
        for case_id, item in mappings.items():
            if not isinstance(case_id, str) or not isinstance(item, dict):
                raise ValueError
            if not all(isinstance(item.get(key), str) for key in ("file_hash", "source_id")):
                raise ValueError
            result[case_id] = {
                "file_hash": item["file_hash"],
                "source_id": item["source_id"],
            }
        return result
    except (KeyError, OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise CaseLifecycleError(
            "CASE_INDEX_UNAVAILABLE",
            "the internal case generation ledger is invalid",
            recovery="restore or remove only the corrupted workspace-local ledger",
        ) from exc


def _atomic_write(
    context: RuntimeContext,
    target: Path,
    content: bytes,
    *,
    expected: str,
) -> None:
    if target.is_symlink():
        raise CaseLifecycleError(
            "LOCAL_WRITE_FAILED",
            "a confirmed target became a symbolic link",
            recovery="remove the link and generate a fresh preview",
        )
    try:
        parent = target.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CaseLifecycleError(
            "LOCAL_WRITE_FAILED",
            "a confirmed target parent cannot be resolved safely",
            recovery="repair workspace directories and generate a fresh preview",
        ) from exc
    if not parent.is_relative_to(context.workspace_root) or not parent.is_dir():
        raise CaseLifecycleError(
            "LOCAL_WRITE_FAILED",
            "a confirmed target escaped workspace_root",
            recovery="repair workspace directories and generate a fresh preview",
        )
    descriptor, temp_name = tempfile.mkstemp(prefix=".qa-auto-case-", dir=parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if _file_hash(target) != expected:
            raise CaseLifecycleError(
                "SCOPE_MISMATCH",
                "a confirmed Case v2 target changed during apply",
                recovery="discard the stale scope and generate a fresh preview",
            )
        os.replace(temp, target)
    except CaseLifecycleError:
        raise
    except OSError as exc:
        raise CaseLifecycleError(
            "LOCAL_WRITE_FAILED",
            "a confirmed Case v2 asset could not be written atomically",
            recovery="inspect workspace permissions and generate a fresh preview",
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temp.unlink(missing_ok=True)


def _atomic_write_batch(
    context: RuntimeContext,
    writes: tuple[_AtomicWriteItem, ...],
) -> None:
    originals: dict[Path, bytes | None] = {}
    applied: list[tuple[_AtomicWriteItem, str]] = []
    try:
        for item in writes:
            if item.expected == "absent":
                originals[item.target] = None
            else:
                originals[item.target] = item.target.read_bytes()
        for item in writes:
            new_hash = f"sha256:{hashlib.sha256(item.content).hexdigest()}"
            _atomic_write(
                context,
                item.target,
                item.content,
                expected=item.expected,
            )
            applied.append((item, new_hash))
    except (CaseLifecycleError, OSError) as exc:
        rollback_failed = False
        for item, new_hash in reversed(applied):
            original = originals[item.target]
            try:
                if _file_hash(item.target) != new_hash:
                    raise OSError("bundle target changed during rollback")
                if original is None:
                    item.target.unlink()
                else:
                    _atomic_write(
                        context,
                        item.target,
                        original,
                        expected=new_hash,
                    )
            except (CaseLifecycleError, OSError):
                rollback_failed = True
        if rollback_failed:
            raise CaseLifecycleError(
                "LOCAL_WRITE_FAILED",
                "the final case bundle failed and local rollback was incomplete",
                recovery="restore the affected local Case assets from version control or backup",
            ) from exc
        if isinstance(exc, CaseLifecycleError):
            raise
        raise CaseLifecycleError(
            "LOCAL_WRITE_FAILED",
            "the final case bundle could not be written atomically",
            recovery="inspect workspace permissions and generate a fresh final bundle",
        ) from exc


def _remember[T](registry: OrderedDict[tuple[str, str], T], key: tuple[str, str], plan: T) -> None:
    registry[key] = plan
    registry.move_to_end(key)
    while len(registry) > MAX_PREVIEWS:
        registry.popitem(last=False)


def _slug(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return (normalized or "requirement")[:40]


def _title(source: RequirementSource) -> str:
    for line in source.content.splitlines():
        value = line.strip().lstrip("#").strip()
        if value:
            return value[:200]
    return "Requirement review"


def _snapshot(source: RequirementSource) -> tuple[str, bytes]:
    name = f"{_slug(source.reference)}-{source.fingerprint[:12]}.source.json"
    relative = f"qa-tests/sources/{name}"
    content = json.dumps(
        {
            "schema": "qa-auto.source-snapshot/v1",
            "source_id": source.source_id,
            "source_type": source.source_type,
            "reference": source.reference,
            "locator": source.locator,
            "fingerprint": source.fingerprint,
            "trust": source.trust,
            "content": source.content,
        },
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ).encode("utf-8") + b"\n"
    return relative, content


_TABLE_COLUMNS = {
    "identifier": frozenset(
        {
            "场景编号",
            "用例编号",
            "验收编号",
            "scenarioid",
            "caseid",
            "acceptanceid",
        }
    ),
    "title": frozenset({"场景", "用例", "标题", "scenario", "case", "title"}),
    "precondition": frozenset(
        {"前置条件", "precondition", "preconditions", "given"}
    ),
    "action": frozenset(
        {"操作概要", "操作", "步骤", "action", "actions", "step", "steps", "when"}
    ),
    "expected_result": frozenset(
        {"预期结果", "期望结果", "expected", "expectedresult", "then"}
    ),
}
_REQUIREMENT_TABLE_COLUMNS = {
    "identifier": frozenset(
        {
            "需求编号",
            "需求id",
            "requirementid",
            "requirementidentifier",
        }
    ),
    "description": frozenset(
        {
            "需求描述",
            "需求内容",
            "requirementdescription",
            "description",
        }
    ),
    "expected_result": frozenset(
        {
            "验收标准",
            "验收条件",
            "acceptancecriteria",
            "acceptancecriterion",
        }
    ),
}
_EMPTY_PRECONDITIONS = frozenset({"", "-", "--", "无", "none", "n/a", "na"})
_DESTRUCTIVE_ACTION_MARKERS = (
    "删除",
    "终止",
    "移除",
    "销毁",
    "重启服务",
    "停止服务",
    "清空数据",
    "清空记录",
    "清空数据库",
    "清空存储",
    "kill ",
    "terminate",
    "delete ",
    "drop ",
    "restart service",
    "stop service",
    "truncate ",
)
_MUTATING_ACTION_MARKERS = (
    "提交",
    "创建",
    "新增",
    "修改",
    "更新",
    "上传",
    "发送",
    "重启",
    "post ",
    "put ",
    "patch ",
    "submit",
    "create",
    "update",
    "upload",
)
_BLOCKED_BROWSER_REQUEST_MARKERS = (
    "浏览器阻止请求",
    "浏览器阻止提交",
    "不会发送请求",
    "未发送请求",
    "request is blocked by the browser",
    "browser blocks the request",
)
_CONTROLLED_STATE_PRECONDITION = re.compile(
    r"(?:刚重启|刚重新启动|内存中已有|"
    r"连续.*(?:创建|提交).*(?:多条|\d+\s*(?:条|个|次))|"
    r"(?:已有|存在).*至少\s*\d+\s*(?:条|个).*(?:记录|数据)|"
    r"(?:空数据库|空数据集|初始总数为\s*0)|"
    r"\b(?:freshly\s+restart|seeded\s+with|at\s+least\s+\d+\s+records)\b)",
    re.IGNORECASE,
)


def _normalized_header(value: str) -> str:
    return re.sub(r"[\s_./-]+", "", value.strip().strip("`").casefold())


def _markdown_cells(line: str) -> tuple[str, ...] | None:
    text = line.strip()
    if not text.startswith("|") or not text.endswith("|"):
        return None
    cells: list[str] = []
    current: list[str] = []
    escaped = False
    for character in text[1:-1]:
        if escaped:
            if character != "|":
                current.append("\\")
            current.append(character)
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(character)
    if escaped:
        current.append("\\")
    cells.append("".join(current).strip())
    return tuple(cells)


def _is_table_separator(cells: tuple[str, ...]) -> bool:
    return bool(cells) and all(
        re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) is not None
        for cell in cells
    )


def _column_indexes(headers: tuple[str, ...]) -> dict[str, int] | None:
    normalized = [_normalized_header(header) for header in headers]
    result: dict[str, int] = {}
    for role, aliases in _TABLE_COLUMNS.items():
        matches = [index for index, value in enumerate(normalized) if value in aliases]
        if len(matches) > 1:
            return None
        if matches:
            result[role] = matches[0]
    if not {"identifier", "title", "action", "expected_result"} <= set(result):
        return None
    return result


def _requirement_column_indexes(headers: tuple[str, ...]) -> dict[str, int] | None:
    normalized = [_normalized_header(header) for header in headers]
    result: dict[str, int] = {}
    for role, aliases in _REQUIREMENT_TABLE_COLUMNS.items():
        matches = [index for index, value in enumerate(normalized) if value in aliases]
        if len(matches) != 1:
            return None
        result[role] = matches[0]
    return result


def _acceptance_scenarios(content: str) -> tuple[_AcceptanceScenario, ...]:
    lines = content.splitlines()
    scenarios: list[_AcceptanceScenario] = []
    seen: set[str] = set()
    index = 0
    while index + 1 < len(lines):
        headers = _markdown_cells(lines[index])
        separator = _markdown_cells(lines[index + 1])
        if (
            headers is None
            or separator is None
            or len(headers) != len(separator)
            or not _is_table_separator(separator)
        ):
            index += 1
            continue
        columns = _column_indexes(headers)
        if columns is None:
            index += 2
            continue
        row_index = index + 2
        while row_index < len(lines):
            cells = _markdown_cells(lines[row_index])
            if cells is None or len(cells) != len(headers):
                break
            values = {
                role: cells[column].strip()
                for role, column in columns.items()
            }
            required = (
                values["identifier"],
                values["title"],
                values["action"],
                values["expected_result"],
            )
            if any(not value or value in {"-", "--"} for value in required):
                raise CaseLifecycleError(
                    "GENERATION_FAILED",
                    "an acceptance table row is missing its ID, title, action, or expected result",
                    recovery="complete the reviewable acceptance row and generate a fresh preview",
                )
            if any(len(value) > 8000 for value in values.values()):
                raise CaseLifecycleError(
                    "GENERATION_FAILED",
                    "an acceptance table cell exceeds the frozen Case v2 text limit",
                    recovery="split the acceptance scenario into bounded reviewable content",
                )
            identifier_key = values["identifier"].casefold()
            if identifier_key in seen:
                raise CaseLifecycleError(
                    "GENERATION_FAILED",
                    "an acceptance table contains duplicate scenario identifiers",
                    recovery="make every acceptance scenario ID unique before generation",
                )
            seen.add(identifier_key)
            raw_precondition = values.get("precondition", "")
            precondition = (
                None
                if raw_precondition.casefold() in _EMPTY_PRECONDITIONS
                else raw_precondition
            )
            scenarios.append(
                _AcceptanceScenario(
                    identifier=values["identifier"],
                    title=values["title"],
                    precondition=precondition,
                    action=values["action"],
                    expected_result=values["expected_result"],
                )
            )
            row_index += 1
        index = row_index
    return tuple(scenarios)


def _requirement_scenarios(content: str) -> tuple[_AcceptanceScenario, ...]:
    lines = content.splitlines()
    scenarios: list[_AcceptanceScenario] = []
    seen: set[str] = set()
    index = 0
    while index + 1 < len(lines):
        headers = _markdown_cells(lines[index])
        separator = _markdown_cells(lines[index + 1])
        if (
            headers is None
            or separator is None
            or len(headers) != len(separator)
            or not _is_table_separator(separator)
        ):
            index += 1
            continue
        columns = _requirement_column_indexes(headers)
        if columns is None:
            index += 2
            continue
        row_index = index + 2
        while row_index < len(lines):
            cells = _markdown_cells(lines[row_index])
            if cells is None or len(cells) != len(headers):
                break
            identifier = cells[columns["identifier"]].strip()
            description = cells[columns["description"]].strip()
            expected_result = cells[columns["expected_result"]].strip()
            if any(
                not value or value in {"-", "--"}
                for value in (identifier, description, expected_result)
            ):
                raise CaseLifecycleError(
                    "GENERATION_FAILED",
                    "a requirement table row is missing its ID, description, or "
                    "acceptance criteria",
                    recovery="complete the reviewable requirement row and generate a fresh preview",
                )
            if any(
                len(value) > 7900
                for value in (identifier, description, expected_result)
            ):
                raise CaseLifecycleError(
                    "GENERATION_FAILED",
                    "a requirement table cell exceeds the bounded Case v2 text limit",
                    recovery="split the requirement into bounded independently reviewable rows",
                )
            identifier_key = identifier.casefold()
            if identifier_key in seen:
                raise CaseLifecycleError(
                    "GENERATION_FAILED",
                    "requirement tables contain duplicate requirement identifiers",
                    recovery="make every generated requirement row ID unique before generation",
                )
            seen.add(identifier_key)
            scenarios.append(
                _AcceptanceScenario(
                    identifier=identifier,
                    title=description,
                    precondition=None,
                    action=f"验证需求 {identifier}: {description}",
                    expected_result=expected_result,
                )
            )
            row_index += 1
        index = row_index
    return tuple(scenarios)


def _scenario_case_id(source: RequirementSource, identifier: str) -> str:
    token = _slug(identifier)[:48]
    digest = _hash({"source_id": source.source_id, "scenario_id": identifier.casefold()})
    return f"CASE-{token}-{digest[:12]}"


def _scenario_tag(identifier: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", identifier).strip("-._")[:64]
    return value if value and value[0].isalnum() else "acceptance"


def _scenario_risk(scenario: _AcceptanceScenario) -> Literal[
    "readonly", "mutating", "destructive"
]:
    action = scenario.action.casefold()
    expected = scenario.expected_result.casefold()
    if any(marker in action for marker in _DESTRUCTIVE_ACTION_MARKERS):
        return "destructive"
    if any(marker in expected for marker in _BLOCKED_BROWSER_REQUEST_MARKERS):
        return "readonly"
    if any(marker in action for marker in _MUTATING_ACTION_MARKERS):
        return "mutating"
    return "readonly"


def _draft_for_scenario(
    source: RequirementSource,
    snapshot_path: str,
    scenario: _AcceptanceScenario,
    *,
    created_at: datetime,
    updated_at: datetime,
) -> CaseV2:
    title = f"{scenario.identifier} {scenario.title}".strip()
    case = CaseV2(
        case_id=_scenario_case_id(source, scenario.identifier),
        title=title,
        objective=f"验证验收场景 {scenario.identifier}: {scenario.title}",
        status="draft",
        priority="P2",
        tags=(_scenario_tag(scenario.identifier),),
        source_refs=(
            CaseSourceRefV2(
                type=source.source_type,
                id=source.locator,
                reference=f"{source.reference} / {scenario.identifier}",
                snapshot_ref=snapshot_path,
                fingerprint_sha256=source.fingerprint,
            ),
        ),
        preconditions=(scenario.precondition,) if scenario.precondition is not None else (),
        data_requirements=(),
        steps=(
            CaseStepV2(
                step_id=f"perform-{_slug(scenario.identifier)}",
                action=scenario.action,
                expected_result=scenario.expected_result,
            ),
        ),
        expected_result=scenario.expected_result,
        risk=_scenario_risk(scenario),
        metadata=CaseMetadataV2(
            created_at=created_at,
            updated_at=updated_at,
            generator_version=GENERATOR_VERSION,
            content_fingerprint_sha256="0" * 64,
        ),
    )
    return _with_fingerprint(case)


def _fallback_draft(
    source: RequirementSource,
    snapshot_path: str,
    *,
    created_at: datetime,
    updated_at: datetime,
) -> CaseV2:
    title = _title(source)
    case_id = f"CASE-{_slug(title)}-{_hash({'source_id': source.source_id})[:12]}"
    case = CaseV2(
        case_id=case_id,
        title=title,
        objective=f"Review and verify the behavior described by the source: {title}",
        status="draft",
        priority="P2",
        tags=(),
        source_refs=(
            CaseSourceRefV2(
                type=source.source_type,
                id=source.locator,
                reference=source.reference,
                snapshot_ref=snapshot_path,
                fingerprint_sha256=source.fingerprint,
            ),
        ),
        preconditions=(),
        data_requirements=("Define concrete test data during case review.",),
        steps=(
            CaseStepV2(
                step_id="verify-requirement",
                action=f"Verify the testable behavior documented for: {title}",
                expected_result="The reviewed acceptance criteria are satisfied.",
            ),
        ),
        expected_result="The reviewed requirement behavior matches its acceptance criteria.",
        risk="readonly",
        metadata=CaseMetadataV2(
            created_at=created_at,
            updated_at=updated_at,
            generator_version=GENERATOR_VERSION,
            content_fingerprint_sha256="0" * 64,
        ),
    )
    return _with_fingerprint(case)


def _drafts(
    source: RequirementSource,
    snapshot_path: str,
    *,
    created_at: datetime,
    updated_at: datetime,
) -> _DraftSet:
    scenarios = _acceptance_scenarios(source.content)
    generation_mode: Literal[
        "acceptance_scenarios", "requirement_rows", "fallback_review"
    ] = "acceptance_scenarios"
    if not scenarios:
        scenarios = _requirement_scenarios(source.content)
        generation_mode = "requirement_rows"
    if not scenarios:
        fallback = _fallback_draft(
            source,
            snapshot_path,
            created_at=created_at,
            updated_at=updated_at,
        )
        return _DraftSet(
            cases=(fallback,),
            generation_mode="fallback_review",
            source_item_count=0,
        )
    return _DraftSet(
        cases=tuple(
            _draft_for_scenario(
                source,
                snapshot_path,
                scenario,
                created_at=created_at,
                updated_at=updated_at,
            )
            for scenario in scenarios
        ),
        generation_mode=generation_mode,
        source_item_count=len(scenarios),
    )


def _preserve_created_at(draft: CaseV2, existing: CaseV2, now: datetime) -> CaseV2:
    metadata = draft.metadata.model_copy(
        update={"created_at": existing.metadata.created_at, "updated_at": now}
    )
    return _with_fingerprint(draft.model_copy(update={"metadata": metadata}))


def _normalized_semantic_text(value: str) -> str:
    return " ".join(value.casefold().split())


_SEMANTIC_HEADING_IDENTIFIER = re.compile(
    r"\b[A-Za-z][A-Za-z0-9]*(?:[-._][A-Za-z0-9]+)*"
    r"[-._]\d[A-Za-z0-9]*(?:[-._][A-Za-z0-9]+)*\b"
)


def _normalized_semantic_heading(value: str) -> str:
    return _normalized_semantic_text(_SEMANTIC_HEADING_IDENTIFIER.sub(" ", value))


def _case_semantic_key(case: CaseV2) -> str:
    return _hash(
        {
            "title": _normalized_semantic_heading(case.title),
            "objective": _normalized_semantic_heading(case.objective),
            "preconditions": [
                _normalized_semantic_text(value) for value in case.preconditions
            ],
            "data_requirements": [
                _normalized_semantic_text(value) for value in case.data_requirements
            ],
            "steps": [
                {
                    "action": _normalized_semantic_text(step.action),
                    "expected_result": _normalized_semantic_text(step.expected_result),
                }
                for step in case.steps
            ],
            "expected_result": _normalized_semantic_text(case.expected_result),
            "risk": case.risk,
        }
    )


def _duplicate_groups(cases: dict[str, CaseV2]) -> list[dict[str, object]]:
    selected = sorted(cases)
    parents = {case_id: case_id for case_id in selected}
    signals: dict[tuple[str, str], set[str]] = {}

    def find(case_id: str) -> str:
        while parents[case_id] != case_id:
            parents[case_id] = parents[parents[case_id]]
            case_id = parents[case_id]
        return case_id

    def union(left: str, right: str) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parents[max(left_root, right_root)] = min(left_root, right_root)

    for index, left_id in enumerate(selected):
        left = cases[left_id]
        left_sources = {item.fingerprint_sha256 for item in left.source_refs}
        left_semantic = _case_semantic_key(left)
        for right_id in selected[index + 1 :]:
            right = cases[right_id]
            if left_semantic != _case_semantic_key(right):
                continue
            pair_signals = {"semantic_key"}
            if left_sources & {item.fingerprint_sha256 for item in right.source_refs}:
                pair_signals.add("source_fingerprint")
            union(left_id, right_id)
            signals[(left_id, right_id)] = pair_signals

    components: dict[str, list[str]] = {}
    for case_id in selected:
        components.setdefault(find(case_id), []).append(case_id)
    groups: list[dict[str, object]] = []
    for case_group in sorted(
        sorted(values) for values in components.values() if len(values) > 1
    ):
        group_signals = sorted(
            {
                signal
                for (left, right), pair_signals in signals.items()
                if left in case_group and right in case_group
                for signal in pair_signals
            }
        )
        groups.append(
            {
                "case_ids": case_group,
                "confidence": (
                    "high" if "source_fingerprint" in group_signals else "medium"
                ),
                "signals": group_signals,
            }
        )
    return groups


def plan_case_execution(
    cases: tuple[CaseV2, ...],
    *,
    max_parallel_shards: int,
    target_cases_per_shard: int,
) -> dict[str, object]:
    if (
        isinstance(max_parallel_shards, bool)
        or not 1 <= max_parallel_shards <= MAX_PARALLEL_SHARDS
        or isinstance(target_cases_per_shard, bool)
        or not 1 <= target_cases_per_shard <= MAX_CASES_PER_SHARD
    ):
        raise CaseLifecycleError(
            "VALIDATION_FAILED",
            "case sharding limits are outside the supported bounded range",
            recovery=(
                f"use max_parallel_shards between 1 and {MAX_PARALLEL_SHARDS} and "
                f"target_cases_per_shard between 1 and {MAX_CASES_PER_SHARD}"
            ),
        )

    by_risk = {
        risk: sorted(
            (case for case in cases if case.risk == risk),
            key=lambda case: case.case_id,
        )
        for risk in ("readonly", "mutating", "destructive")
    }
    shards: list[dict[str, object]] = []
    parallel_cases: dict[str, list[CaseV2]] = {"readonly": [], "mutating": []}
    serial_cases: dict[tuple[str, str], list[CaseV2]] = {}
    for risk in ("readonly", "mutating"):
        for case in by_risk[risk]:
            preconditions = " ".join(case.preconditions)
            if _CONTROLLED_STATE_PRECONDITION.search(preconditions):
                serial_cases.setdefault(
                    (risk, "controlled_state_setup_required"), []
                ).append(case)
            else:
                parallel_cases[risk].append(case)

    desired = {
        risk: (len(risk_cases) + target_cases_per_shard - 1)
        // target_cases_per_shard
        for risk, risk_cases in parallel_cases.items()
        if risk_cases
    }
    allocated = {risk: 0 for risk in desired}
    remaining = max_parallel_shards
    risk_rank = {"readonly": 0, "mutating": 1}
    while remaining and any(allocated[risk] < desired[risk] for risk in desired):
        risk = min(
            (risk for risk in desired if allocated[risk] < desired[risk]),
            key=lambda item: (
                -(desired[item] - allocated[item]),
                -len(parallel_cases[item]),
                risk_rank[item],
            ),
        )
        allocated[risk] += 1
        remaining -= 1

    for risk in ("readonly", "mutating"):
        risk_cases = parallel_cases[risk]
        shard_count = allocated.get(risk, 0)
        if risk_cases and shard_count == 0:
            serial_cases[(risk, "parallel_capacity_exhausted")] = risk_cases
            continue
        bins: list[list[CaseV2]] = [[] for _ in range(shard_count)]
        weights = [0] * shard_count
        for case in sorted(risk_cases, key=lambda item: (-len(item.steps), item.case_id)):
            target_index = min(
                range(shard_count),
                key=lambda index: (weights[index], len(bins[index]), index),
            )
            bins[target_index].append(case)
            weights[target_index] += len(case.steps)
        for index, bucket in enumerate(bins, start=1):
            case_ids = sorted(case.case_id for case in bucket)
            shards.append(
                {
                    "shard_id": (
                        f"{risk}-{index:02d}-"
                        f"{_hash({'risk': risk, 'case_ids': case_ids})[:10]}"
                    ),
                    "wave": 1,
                    "execution_mode": "parallel",
                    "parallel_safe": True,
                    "risk": risk,
                    "case_ids": case_ids,
                    "case_count": len(case_ids),
                    "estimated_steps": sum(len(case.steps) for case in bucket),
                    "requires_separate_authorization": False,
                    "isolation_strategy": (
                        "independent_browser_context"
                        if risk == "readonly"
                        else "stable_case_id_test_data_namespace"
                    ),
                }
            )

    next_wave = 2 if shards else 1
    for (risk, reason), risk_cases in sorted(serial_cases.items()):
        bucket_size = target_cases_per_shard
        for offset in range(0, len(risk_cases), bucket_size):
            bucket = risk_cases[offset : offset + bucket_size]
            case_ids = [case.case_id for case in bucket]
            shard_number = offset // bucket_size + 1
            shards.append(
                {
                    "shard_id": (
                        f"serial-{risk}-{shard_number:02d}-"
                        f"{_hash({'risk': risk, 'reason': reason, 'case_ids': case_ids})[:10]}"
                    ),
                    "wave": next_wave,
                    "execution_mode": "serial",
                    "parallel_safe": False,
                    "risk": risk,
                    "case_ids": case_ids,
                    "case_count": len(case_ids),
                    "estimated_steps": sum(len(case.steps) for case in bucket),
                    "requires_separate_authorization": False,
                    "serialization_reason": reason,
                }
            )
            next_wave += 1

    for index, case in enumerate(by_risk["destructive"], start=1):
        case_ids = [case.case_id]
        shards.append(
            {
                "shard_id": (
                    f"destructive-{index:02d}-"
                    f"{_hash({'risk': 'destructive', 'case_ids': case_ids})[:10]}"
                ),
                "wave": next_wave,
                "execution_mode": "serial",
                "parallel_safe": False,
                "risk": "destructive",
                "case_ids": case_ids,
                "case_count": 1,
                "estimated_steps": len(case.steps),
                "requires_separate_authorization": True,
                "serialization_reason": "destructive_risk_boundary",
            }
        )
        next_wave += 1

    parallel_shards = sum(
        item["execution_mode"] == "parallel" for item in shards
    )
    return {
        "strategy": "state_aware_risk_isolated_v1",
        "max_parallel_shards": max_parallel_shards,
        "target_cases_per_shard": target_cases_per_shard,
        "shard_count": len(shards),
        "parallel_session_count": parallel_shards,
        "serial_session_count": len(shards) - parallel_shards,
        "shards": shards,
    }


class CaseLifecycleService:
    def __init__(
        self,
        context: RuntimeContext,
        *,
        pingcode_reader: PingCodeRequirementReader | None = None,
    ) -> None:
        self.context = context
        self.sources = RequirementSourceService(
            context,
            pingcode_reader=pingcode_reader,
        )

    async def read_requirement_source(
        self, source: str, section: str | None = None
    ) -> dict[str, object]:
        return (await self.sources.read(source, section)).model_dump(mode="json")

    async def preview_generation(
        self,
        source_id: str,
        *,
        case_ids: list[str] | None = None,
        generation_policy: dict[str, object] | None = None,
    ) -> dict[str, object]:
        policy = generation_policy or {"mode": "draft_skeleton"}
        if policy != {"mode": "draft_skeleton"}:
            raise CaseLifecycleError(
                "GENERATION_FAILED",
                "only the deterministic draft_skeleton generation policy is available",
                recovery="omit generation_policy or use mode=draft_skeleton",
            )
        source = await self.sources.read_source_id(source_id)
        snapshot_path, snapshot_bytes = _snapshot(source)
        snapshot_target = self.context.workspace_root / snapshot_path
        observed_snapshot = _file_hash(snapshot_target)
        expected_snapshot = f"sha256:{hashlib.sha256(snapshot_bytes).hexdigest()}"
        now = datetime.now(UTC)
        draft_set = _drafts(
            source,
            snapshot_path,
            created_at=now,
            updated_at=now,
        )
        initial_drafts = draft_set.cases
        if case_ids is not None:
            if any(SAFE_CASE_ID.fullmatch(case_id) is None for case_id in case_ids):
                raise CaseLifecycleError(
                    "VALIDATION_FAILED",
                    "case_ids contains an invalid stable Case v2 ID",
                    recovery="use stable case IDs returned by a prior preview",
                )
            available = {draft.case_id for draft in initial_drafts}
            requested = set(case_ids)
            if not requested or not requested <= available:
                raise CaseLifecycleError(
                    "CASE_CONFLICT",
                    "case_ids contains a case outside the deterministic source cases",
                    recovery="omit case_ids or select only stable case IDs from the preview",
                )
            initial_drafts = tuple(
                draft for draft in initial_drafts if draft.case_id in requested
            )
        _safe_root(self.context, "qa-tests/cases")
        _safe_root(self.context, "qa-tests/sources")
        ledger = _ledger(self.context)
        ledger_target = self.context.state_root / LEDGER_PATH
        observed_ledger_file = _file_hash(ledger_target)
        items: list[_GenerationItem] = []
        for initial in initial_drafts:
            case_path = f"qa-tests/cases/{initial.case_id}{CASE_SUFFIX}"
            target = self.context.workspace_root / case_path
            observed_case = _file_hash(target)
            observed_ledger = ledger.get(initial.case_id)
            draft = initial
            action: Literal["create", "update", "unchanged", "conflict"] = "create"
            conflict_reason: str | None = None
            if observed_case != "absent":
                try:
                    existing = _read_case(self.context, target)
                except CaseLifecycleError:
                    action = "conflict"
                    conflict_reason = "invalid_or_unsafe_case_asset"
                else:
                    if existing.status != "draft":
                        action = "conflict"
                        conflict_reason = "reviewed_case_is_protected"
                        draft = existing
                    elif (
                        observed_ledger is None
                        or observed_ledger.get("file_hash") != observed_case
                    ):
                        action = "conflict"
                        conflict_reason = "draft_changed_outside_generation"
                        draft = existing
                    elif existing.source_refs[0].fingerprint_sha256 == source.fingerprint:
                        action = "unchanged"
                        draft = existing
                    else:
                        action = "update"
                        draft = _preserve_created_at(initial, existing, now)
            if observed_snapshot not in {"absent", expected_snapshot}:
                action = "conflict"
                conflict_reason = "source_snapshot_conflict"
            elif action == "unchanged" and observed_snapshot == "absent":
                action = "update"
            _validate_case(
                self.context,
                draft.model_dump(mode="json", exclude_none=True, by_alias=True),
            )
            items.append(
                _GenerationItem(
                    case_path=case_path,
                    observed_case=observed_case,
                    observed_ledger=observed_ledger,
                    draft=draft,
                    action=action,
                    conflict_reason=conflict_reason,
                )
            )
        scope = {
            "operation": "case_generation_v2",
            "workspace_root": str(self.context.workspace_root),
            "source_id": source.source_id,
            "source_fingerprint": source.fingerprint,
            "snapshot_path": snapshot_path,
            "snapshot_hash": hashlib.sha256(snapshot_bytes).hexdigest(),
            "observed_snapshot": observed_snapshot,
            "observed_ledger_file": observed_ledger_file,
            "items": [
                {
                    "case_path": item.case_path,
                    "observed_case": item.observed_case,
                    "observed_ledger": item.observed_ledger,
                    "action": item.action,
                    "draft": item.draft.model_dump(
                        mode="json", exclude_none=True, by_alias=True
                    ),
                }
                for item in items
            ],
        }
        digest = _hash(scope)
        preview: dict[str, object] = {
            "preview_id": f"case-generation-{digest}",
            "scope_digest": f"sha256:{digest}",
            "generation_summary": {
                "mode": draft_set.generation_mode,
                "source_item_count": draft_set.source_item_count,
                "candidate_count": len(items),
                "complete_source_coverage": (
                    case_ids is None
                    and draft_set.source_item_count > 0
                    and len(items) == draft_set.source_item_count
                ),
                "review_warning": (
                    "structured_acceptance_evidence_not_found"
                    if draft_set.generation_mode == "fallback_review"
                    else None
                ),
            },
            "drafts": [
                item.draft.model_dump(mode="json", exclude_none=True, by_alias=True)
                for item in items
            ],
            "creates": [
                item.draft.case_id for item in items if item.action == "create"
            ],
            "updates": [
                item.draft.case_id for item in items if item.action == "update"
            ],
            "conflicts": [
                {"case_id": item.draft.case_id, "reason": item.conflict_reason}
                for item in items
                if item.conflict_reason is not None
            ],
        }
        plan = _GenerationPlan(
            context=self.context,
            source_id=source.source_id,
            source_fingerprint=source.fingerprint,
            snapshot_path=snapshot_path,
            snapshot_bytes=snapshot_bytes,
            observed_snapshot=observed_snapshot,
            observed_ledger_file=observed_ledger_file,
            items=tuple(items),
            preview=preview,
        )
        key = (str(self.context.workspace_root), str(preview["preview_id"]))
        _remember(_GENERATION_PREVIEWS, key, plan)
        return preview

    async def preview_bundle(
        self,
        source_id: str,
        *,
        case_ids: list[str] | None = None,
        generation_policy: dict[str, object] | None = None,
        max_parallel_shards: int = 4,
        target_cases_per_shard: int = 5,
    ) -> dict[str, object]:
        """Prepare one final candidate set for a single tester confirmation."""

        generation_preview = await self.preview_generation(
            source_id,
            case_ids=case_ids,
            generation_policy=generation_policy,
        )
        generation_key = (
            str(self.context.workspace_root),
            str(generation_preview["preview_id"]),
        )
        generation_plan = _GENERATION_PREVIEWS.pop(generation_key, None)
        if generation_plan is None:
            raise CaseLifecycleError(
                "GENERATION_FAILED",
                "the internal generation plan could not be promoted to a case bundle",
                recovery="generate a fresh final case bundle",
            )
        generation_summary = generation_preview["generation_summary"]

        now = datetime.now(UTC)
        items: list[_BundleItem] = []
        for generation_item in generation_plan.items:
            action: Literal[
                "create", "update", "approve", "unchanged", "conflict"
            ]
            conflict_reason = generation_item.conflict_reason
            same_source = any(
                source.fingerprint_sha256 == generation_plan.source_fingerprint
                for source in generation_item.draft.source_refs
            )
            if generation_item.action == "conflict":
                if (
                    conflict_reason == "reviewed_case_is_protected"
                    and generation_item.draft.status == "approved"
                    and same_source
                ):
                    action = "unchanged"
                    conflict_reason = None
                else:
                    action = "conflict"
            elif generation_item.action == "create":
                action = "create"
            elif generation_item.action == "update":
                action = "update"
            elif generation_item.draft.status == "approved":
                action = "unchanged"
            else:
                action = "approve"
            candidate = (
                generation_item.draft
                if action in {"conflict", "unchanged"}
                else _with_status(generation_item.draft, "approved", now)
            )
            items.append(
                _BundleItem(
                    generation_item=generation_item,
                    candidate=candidate,
                    action=action,
                    conflict_reason=conflict_reason,
                )
            )

        candidate_index = {
            item.candidate.case_id: item.candidate
            for item in items
            if item.action != "conflict"
        }
        duplicate_groups = _duplicate_groups(candidate_index)
        execution_plan = plan_case_execution(
            tuple(candidate_index.values()),
            max_parallel_shards=max_parallel_shards,
            target_cases_per_shard=target_cases_per_shard,
        )
        conflicts = [
            {"case_id": item.candidate.case_id, "reason": item.conflict_reason}
            for item in items
            if item.action == "conflict"
        ]
        scope = {
            "operation": "case_bundle_v2",
            "workspace_root": str(self.context.workspace_root),
            "source_id": generation_plan.source_id,
            "source_fingerprint": generation_plan.source_fingerprint,
            "snapshot_path": generation_plan.snapshot_path,
            "snapshot_hash": hashlib.sha256(generation_plan.snapshot_bytes).hexdigest(),
            "observed_snapshot": generation_plan.observed_snapshot,
            "observed_ledger_file": generation_plan.observed_ledger_file,
            "items": [
                {
                    "case_path": item.generation_item.case_path,
                    "observed_case": item.generation_item.observed_case,
                    "observed_ledger": item.generation_item.observed_ledger,
                    "action": item.action,
                    "conflict_reason": item.conflict_reason,
                    "candidate": item.candidate.model_dump(
                        mode="json", exclude_none=True, by_alias=True
                    ),
                }
                for item in items
            ],
            "duplicate_groups": duplicate_groups,
            "execution_plan": execution_plan,
            "generation_summary": generation_summary,
        }
        digest = _hash(scope)
        preview: dict[str, object] = {
            "preview_id": f"case-bundle-{digest}",
            "scope_digest": f"sha256:{digest}",
            "candidates": [
                item.candidate.model_dump(
                    mode="json", exclude_none=True, by_alias=True
                )
                for item in items
            ],
            "creates": [
                item.candidate.case_id for item in items if item.action == "create"
            ],
            "updates": [
                item.candidate.case_id for item in items if item.action == "update"
            ],
            "approvals": [
                item.candidate.case_id
                for item in items
                if item.action in {"create", "update", "approve"}
            ],
            "unchanged": [
                item.candidate.case_id for item in items if item.action == "unchanged"
            ],
            "conflicts": conflicts,
            "duplicate_groups": duplicate_groups,
            "execution_plan": execution_plan,
            "generation_summary": generation_summary,
            "ready": not conflicts,
            "confirmation_required": True,
        }
        plan = _CaseBundlePlan(
            context=self.context,
            generation_plan=generation_plan,
            items=tuple(items),
            preview=preview,
        )
        key = (str(self.context.workspace_root), str(preview["preview_id"]))
        _remember(_BUNDLE_PREVIEWS, key, plan)
        return preview

    async def apply_bundle(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        """Persist and approve an unchanged final candidate set after one confirmation."""

        if not confirmed:
            raise CaseLifecycleError(
                "AUTHORIZATION_REQUIRED",
                "the final case bundle requires one explicit business confirmation",
                recovery="review the complete candidate set and confirm the final bundle",
            )
        key = (str(self.context.workspace_root), preview_id)
        plan = _BUNDLE_PREVIEWS.get(key)
        if plan is None or plan.preview["scope_digest"] != scope_digest:
            raise CaseLifecycleError(
                "SCOPE_MISMATCH",
                "the final case bundle is missing or belongs to another scope",
                recovery="generate and confirm a fresh final case bundle",
            )
        conflicts = [item for item in plan.items if item.action == "conflict"]
        if conflicts:
            raise CaseLifecycleError(
                "CASE_CONFLICT",
                "the final case bundle contains protected or changed cases",
                recovery="resolve the displayed business conflicts and generate a fresh bundle",
            )

        generation = plan.generation_plan
        source = await self.sources.read_source_id(generation.source_id)
        ledger_target = self.context.state_root / LEDGER_PATH
        current_ledger_data = _ledger(self.context)
        if (
            source.fingerprint != generation.source_fingerprint
            or _file_hash(self.context.workspace_root / generation.snapshot_path)
            != generation.observed_snapshot
            or _file_hash(ledger_target) != generation.observed_ledger_file
            or any(
                _file_hash(
                    self.context.workspace_root / item.generation_item.case_path
                )
                != item.generation_item.observed_case
                or current_ledger_data.get(item.candidate.case_id)
                != item.generation_item.observed_ledger
                for item in plan.items
            )
        ):
            raise CaseLifecycleError(
                "SCOPE_MISMATCH",
                "the source, case, or generation ledger changed after final review",
                recovery="discard the stale scope and generate a fresh final bundle",
            )

        writable = tuple(
            item
            for item in plan.items
            if item.action in {"create", "update", "approve"}
        )
        writes: list[_AtomicWriteItem] = []
        if writable:
            snapshot_target = self.context.workspace_root / generation.snapshot_path
            expected_snapshot = (
                f"sha256:{hashlib.sha256(generation.snapshot_bytes).hexdigest()}"
            )
            if _file_hash(snapshot_target) != expected_snapshot:
                writes.append(
                    _AtomicWriteItem(
                        target=snapshot_target,
                        content=generation.snapshot_bytes,
                        expected=generation.observed_snapshot,
                    )
                )

        for item in writable:
            case_target = self.context.workspace_root / item.generation_item.case_path
            case_content = _case_bytes(item.candidate)
            writes.append(
                _AtomicWriteItem(
                    target=case_target,
                    content=case_content,
                    expected=item.generation_item.observed_case,
                )
            )
            current_ledger_data[item.candidate.case_id] = {
                "file_hash": f"sha256:{hashlib.sha256(case_content).hexdigest()}",
                "source_id": generation.source_id,
            }
        if writable:
            ledger_content = json.dumps(
                {"version": 1, "mappings": current_ledger_data},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ).encode("utf-8") + b"\n"
            writes.append(
                _AtomicWriteItem(
                    target=ledger_target,
                    content=ledger_content,
                    expected=generation.observed_ledger_file,
                )
            )
        _atomic_write_batch(self.context, tuple(writes))

        _BUNDLE_PREVIEWS.pop(key, None)
        return {
            "operation_id": f"case-bundle-{scope_digest.removeprefix('sha256:')}",
            "scope_digest": scope_digest,
            "created": [
                item.candidate.case_id for item in plan.items if item.action == "create"
            ],
            "updated": [
                item.candidate.case_id for item in plan.items if item.action == "update"
            ],
            "approved": [
                item.candidate.case_id
                for item in plan.items
                if item.candidate.status == "approved"
            ],
            "unchanged": [
                item.candidate.case_id
                for item in plan.items
                if item.action == "unchanged"
            ],
            "execution_plan": plan.preview["execution_plan"],
            "generation_summary": plan.preview["generation_summary"],
            "conflicts": [],
        }

    async def apply_generation(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        if not confirmed:
            raise CaseLifecycleError(
                "AUTHORIZATION_REQUIRED",
                "case generation apply requires explicit confirmation",
                recovery="review the exact preview and retry with confirmed=true",
            )
        key = (str(self.context.workspace_root), preview_id)
        plan = _GENERATION_PREVIEWS.get(key)
        if plan is None or plan.preview["scope_digest"] != scope_digest:
            raise CaseLifecycleError(
                "SCOPE_MISMATCH",
                "the case generation preview is missing or belongs to another scope",
                recovery="generate and confirm a fresh preview in this workspace",
            )
        source = await self.sources.read_source_id(plan.source_id)
        ledger_target = self.context.state_root / LEDGER_PATH
        current_ledger_data = _ledger(self.context)
        if (
            source.fingerprint != plan.source_fingerprint
            or _file_hash(self.context.workspace_root / plan.snapshot_path)
            != plan.observed_snapshot
            or _file_hash(ledger_target) != plan.observed_ledger_file
            or any(
                _file_hash(self.context.workspace_root / item.case_path)
                != item.observed_case
                or current_ledger_data.get(item.draft.case_id)
                != item.observed_ledger
                for item in plan.items
            )
        ):
            raise CaseLifecycleError(
                "SCOPE_MISMATCH",
                "the source, case, or generation ledger changed after preview",
                recovery="discard the stale scope and generate a fresh preview",
            )
        created: list[str] = []
        updated: list[str] = []
        conflicts: list[str] = []
        writable = tuple(
            item for item in plan.items if item.action in {"create", "update"}
        )
        if writable:
            snapshot_target = self.context.workspace_root / plan.snapshot_path
            if _file_hash(snapshot_target) != (
                f"sha256:{hashlib.sha256(plan.snapshot_bytes).hexdigest()}"
            ):
                _atomic_write(
                    self.context,
                    snapshot_target,
                    plan.snapshot_bytes,
                    expected=plan.observed_snapshot,
                )
        for item in plan.items:
            if item.action == "conflict":
                conflicts.append(item.draft.case_id)
                continue
            if item.action not in {"create", "update"}:
                continue
            case_target = self.context.workspace_root / item.case_path
            case_content = _case_bytes(item.draft)
            _atomic_write(
                self.context,
                case_target,
                case_content,
                expected=item.observed_case,
            )
            current_ledger_data[item.draft.case_id] = {
                "file_hash": f"sha256:{hashlib.sha256(case_content).hexdigest()}",
                "source_id": plan.source_id,
            }
            if item.action == "create":
                created.append(item.draft.case_id)
            else:
                updated.append(item.draft.case_id)
        if writable:
            ledger_content = json.dumps(
                {"version": 1, "mappings": current_ledger_data},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ).encode("utf-8") + b"\n"
            _atomic_write(
                self.context,
                ledger_target,
                ledger_content,
                expected=plan.observed_ledger_file,
            )
        _GENERATION_PREVIEWS.pop(key, None)
        return {
            "operation_id": f"case-generation-{scope_digest.removeprefix('sha256:')}",
            "scope_digest": scope_digest,
            "created": created,
            "updated": updated,
            "conflicts": conflicts,
        }

    def preview_review(self, changes: list[dict[str, str]]) -> dict[str, object]:
        if not changes:
            raise CaseLifecycleError(
                "VALIDATION_FAILED",
                "case review changes cannot be empty",
                recovery="select at least one exact case state change",
            )
        requested: dict[str, CaseStatus] = {}
        for change in changes:
            if set(change) != {"case_id", "status"}:
                raise CaseLifecycleError(
                    "VALIDATION_FAILED",
                    "each review change must contain only case_id and status",
                    recovery="submit exact structured Case v2 state changes",
                )
            case_id = change["case_id"]
            status = change["status"]
            if SAFE_CASE_ID.fullmatch(case_id) is None or status not in {
                "draft",
                "approved",
                "deprecated",
            }:
                raise CaseLifecycleError(
                    "VALIDATION_FAILED",
                    "a review change contains an invalid case ID or state",
                    recovery="use a known Case v2 ID and frozen lifecycle state",
                )
            if case_id in requested:
                raise CaseLifecycleError(
                    "CASE_CONFLICT",
                    "a case appears more than once in the review change set",
                    recovery="submit one target state per stable case ID",
                )
            requested[case_id] = status  # type: ignore[assignment]
        cases = _load_cases(self.context)
        allowed = {
            "draft": {"draft", "approved", "deprecated"},
            "approved": {"approved", "deprecated"},
            "deprecated": {"deprecated"},
        }
        now = datetime.now(UTC)
        items: list[_ReviewItem] = []
        preview_changes: list[dict[str, object]] = []
        conflicts: list[dict[str, str]] = []
        for case_id, new_state in requested.items():
            current = cases.get(case_id)
            if current is None:
                conflicts.append({"case_id": case_id, "reason": "case_not_found"})
                continue
            case, path = current
            relative = path.relative_to(self.context.workspace_root).as_posix()
            conflict = None
            updated_case: CaseV2 | None = case
            if new_state not in allowed[case.status]:
                conflict = "invalid_case_transition"
                updated_case = None
                conflicts.append({"case_id": case_id, "reason": conflict})
            elif new_state != case.status:
                metadata = case.metadata.model_copy(update={"updated_at": now})
                updated_case = _with_fingerprint(
                    case.model_copy(update={"status": new_state, "metadata": metadata})
                )
            items.append(
                _ReviewItem(
                    case_id=case_id,
                    case_path=relative,
                    observed_case=_file_hash(path),
                    prior_state=case.status,
                    new_state=new_state,
                    updated_case=updated_case,
                    conflict=conflict,
                )
            )
            preview_changes.append(
                {"case_id": case_id, "prior_state": case.status, "new_state": new_state}
            )
        scope = {
            "operation": "case_review_v2",
            "workspace_root": str(self.context.workspace_root),
            "items": [
                {
                    "case_id": item.case_id,
                    "case_path": item.case_path,
                    "observed_case": item.observed_case,
                    "prior_state": item.prior_state,
                    "new_state": item.new_state,
                    "conflict": item.conflict,
                }
                for item in items
            ],
            "missing_conflicts": conflicts,
        }
        digest = _hash(scope)
        preview: dict[str, object] = {
            "preview_id": f"case-review-{digest}",
            "scope_digest": f"sha256:{digest}",
            "changes": preview_changes,
            "conflicts": conflicts,
        }
        plan = _ReviewPlan(context=self.context, items=tuple(items), preview=preview)
        key = (str(self.context.workspace_root), str(preview["preview_id"]))
        _remember(_REVIEW_PREVIEWS, key, plan)
        return preview

    def apply_review(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        if not confirmed:
            raise CaseLifecycleError(
                "AUTHORIZATION_REQUIRED",
                "case review apply requires explicit confirmation",
                recovery="review the exact state changes and retry with confirmed=true",
            )
        key = (str(self.context.workspace_root), preview_id)
        plan = _REVIEW_PREVIEWS.get(key)
        if plan is None or plan.preview["scope_digest"] != scope_digest:
            raise CaseLifecycleError(
                "SCOPE_MISMATCH",
                "the case review preview is missing or belongs to another scope",
                recovery="generate and confirm a fresh review preview",
            )
        raw_conflicts = plan.preview["conflicts"]
        if isinstance(raw_conflicts, list) and raw_conflicts:
            raise CaseLifecycleError(
                "CASE_CONFLICT",
                "the review preview contains unresolved case conflicts",
                recovery="resolve conflicts and generate a fresh review preview",
            )
        if any(
            _file_hash(self.context.workspace_root / item.case_path) != item.observed_case
            for item in plan.items
        ):
            raise CaseLifecycleError(
                "SCOPE_MISMATCH",
                "a reviewed case changed after preview",
                recovery="discard the stale scope and generate a fresh review preview",
            )
        results: dict[str, str] = {}
        for item in plan.items:
            if item.conflict is not None or item.updated_case is None:
                continue
            if item.new_state != item.prior_state:
                _atomic_write(
                    self.context,
                    self.context.workspace_root / item.case_path,
                    _case_bytes(item.updated_case),
                    expected=item.observed_case,
                )
            results[item.case_id] = item.new_state
        _REVIEW_PREVIEWS.pop(key, None)
        return {
            "operation_id": f"case-review-{scope_digest.removeprefix('sha256:')}",
            "scope_digest": scope_digest,
            "results": results,
        }

    def find_duplicates(self, case_ids: list[str] | None = None) -> dict[str, object]:
        cases = _load_cases(self.context)
        selected = sorted(cases)
        if case_ids is not None:
            unknown = sorted(set(case_ids) - set(cases))
            if unknown:
                raise CaseLifecycleError(
                    "CASE_NOT_FOUND",
                    "one or more selected cases do not exist",
                    recovery="refresh the case index and select known stable IDs",
                )
            selected = sorted(set(case_ids))
        groups = _duplicate_groups(
            {case_id: cases[case_id][0] for case_id in selected}
        )
        return {
            "groups": groups,
            "signals": ["stable_case_id", "source_fingerprint", "semantic_key"],
        }


def case_lifecycle_service(
    workspace_root: str | Path,
    *,
    plugin_root: str | Path | None = None,
    pingcode_reader: PingCodeRequirementReader | None = None,
) -> CaseLifecycleService:
    return CaseLifecycleService(
        resolve_runtime_context(workspace_root, plugin_root=plugin_root),
        pingcode_reader=pingcode_reader,
    )
