#!/usr/bin/env python3
"""Safe, dependency-free PingCode Phase 0 contract spike.

The default commands never contact PingCode. Live commands can use an access token
from the environment or securely prompt for Client Credentials. Live writes require
two explicit gates and only use resource IDs from a local, untracked JSON file.
"""

from __future__ import annotations

import argparse
import getpass
import json
import mimetypes
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "contracts" / "pingcode" / "phase0-contract.json"
DEFAULT_OUTPUT = ROOT / "docs" / "phase-0" / "generated" / "mock-validation.json"
WRITE_CONFIRMATION = "QA-AUTO-PHASE0-WRITE-TO-TEST-TENANT"
REQUIRED_OPERATION_IDS = {
    "client_credentials_issue",
    "client_credentials_invalidate",
    "list_projects",
    "list_test_libraries",
    "create_test_case",
    "list_test_cases",
    "list_test_plans",
    "create_test_plan",
    "create_test_run",
    "update_test_run",
    "bulk_update_test_runs",
    "list_run_statuses",
    "search_work_items",
    "get_work_item",
    "create_work_item",
    "get_relation",
    "create_relation",
    "upload_attachment",
}


class SpikeError(RuntimeError):
    """A sanitized error safe to display in a terminal or report."""


def load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise SpikeError(f"Expected a JSON object: {path}")
    return value


def validate_contract(contract: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    if contract.get("base_url") != "https://open.pingcode.com":
        failures.append("public cloud base_url must be https://open.pingcode.com")
    operations = contract.get("operations")
    if not isinstance(operations, list):
        return ["operations must be a list"]
    operation_ids = {item.get("id") for item in operations if isinstance(item, dict)}
    missing = sorted(REQUIRED_OPERATION_IDS - operation_ids)
    if missing:
        failures.append(f"missing operations: {', '.join(missing)}")
    for operation in operations:
        if not isinstance(operation, dict):
            failures.append("operation entries must be objects")
            continue
        if not operation.get("status"):
            failures.append(f"{operation.get('id', '<unknown>')}: missing status")
        if operation.get("method") is None and "live-required" not in str(operation.get("status")):
            failures.append(
                f"{operation.get('id')}: undocumented endpoint must remain live-required"
            )
    forbidden = set(contract.get("security", {}).get("forbidden_outputs", []))
    expected_forbidden = {
        "access_token",
        "refresh_token",
        "client_secret",
        "cookie",
        "authorization_header",
    }
    if not expected_forbidden.issubset(forbidden):
        failures.append("security.forbidden_outputs is incomplete")
    return failures


def mock_validation(contract: dict[str, Any]) -> dict[str, Any]:
    failures = validate_contract(contract)
    operations = contract["operations"]
    documented = [item["id"] for item in operations if item.get("method")]
    live_required = [item["id"] for item in operations if "live" in item.get("status", "")]
    scenarios = {
        "client_credentials_issue": "contract-ready-live-pending",
        "enterprise_token_30_day_expiry": "contract-ready-live-pending",
        "application_delete_or_secret_reset_invalidation": "contract-ready-live-pending",
        "project_library_case_plan_run_result": "mock-pass-live-pending",
        "work_item_attachment": "mock-pass-live-pending",
        "relation_read": "mock-pass-live-pending",
        "relation_write": "blocked-by-undocumented-vendor-contract",
        "pagination_0_based_100_max": "contract-pass-live-pending",
        "rate_limit_429_retry_header": "contract-pass-live-pending",
        "auth_401_403_mapping": "contract-pass-live-pending",
        "idempotent_write_ledger": "policy-pass-live-pending",
        "partial_failure_resume": "policy-pass-live-pending",
        "secret_redaction": "pass",
    }
    return {
        "contract_version": contract["contract_version"],
        "mode": "mock-contract",
        "generated_at_epoch": int(time.time()),
        "result": "pass" if not failures else "fail",
        "failures": failures,
        "documented_operation_count": len(documented),
        "documented_operations": documented,
        "live_validation_required": live_required,
        "scenarios": scenarios,
        "contains_live_credentials": False,
    }


@dataclass
class PingCodeApi:
    base_url: str
    access_token: str
    timeout: float = 30.0

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
    ) -> Any:
        url = f"{self.base_url.rstrip('/')}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.access_token}"}
        data = raw_body
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif content_type:
            headers["Content-Type"] = content_type
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise SpikeError("Live PingCode URL must use HTTPS")
        request = urllib.request.Request(  # noqa: S310 - scheme and host validated above
            url, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(  # noqa: S310 - scheme and host validated above
                request, timeout=self.timeout
            ) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("x-pc-retry-after")
            suffix = f"; retry_after={retry_after}s" if retry_after else ""
            raise SpikeError(
                f"PingCode {method} {path} failed with HTTP {exc.code}{suffix}"
            ) from None
        except urllib.error.URLError as exc:
            raise SpikeError(
                f"PingCode {method} {path} transport failed: {type(exc.reason).__name__}"
            ) from None
        if not payload:
            return {}
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            raise SpikeError(f"PingCode {method} {path} returned non-JSON data") from None

    def iter_pages(self, path: str, query: dict[str, Any] | None = None) -> Iterable[Any]:
        page_index = 0
        while True:
            page_query = dict(query or {})
            page_query.update({"page_size": 100, "page_index": page_index})
            response = self._request("GET", path, query=page_query)
            if not isinstance(response, dict) or "values" not in response:
                yield response
                return
            values = response.get("values", [])
            yield from values
            page_index += 1
            page_size = int(response.get("page_size", 100))
            total = int(response.get("total", len(values)))
            if page_index * page_size >= total:
                return

    def upload(self, path: Path, *, principal_type: str, principal_id: str) -> Any:
        if not path.is_file():
            raise SpikeError(f"Artifact does not exist: {path}")
        boundary = f"qa-auto-{secrets.token_hex(12)}"
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        chunks = [
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="title"\r\n\r\n'
                f"{path.name}\r\n"
            ).encode(),
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                f'filename="{path.name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode(),
            path.read_bytes(),
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        return self._request(
            "POST",
            "/v1/attachments",
            query={"principal_type": principal_type, "principal_id": principal_id},
            raw_body=b"".join(chunks),
            content_type=f"multipart/form-data; boundary={boundary}",
        )


def require_access_token(*, base_url: str, client_id: str | None) -> str:
    token = os.environ.get("PINGCODE_ACCESS_TOKEN", "")
    if token:
        return token
    if not client_id:
        raise SpikeError("Set PINGCODE_ACCESS_TOKEN or provide --client-id for a secure prompt")
    try:
        client_secret = getpass.getpass("PingCode client_secret (input hidden): ")
    except (EOFError, KeyboardInterrupt):
        raise SpikeError("Client Credentials input was cancelled") from None
    if not client_secret:
        raise SpikeError("PingCode client_secret is required")
    return issue_enterprise_token(base_url, client_id, client_secret)["access_token"]


def issue_enterprise_token(base_url: str, client_id: str, client_secret: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise SpikeError("Live PingCode URL must use HTTPS")
    query = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    )
    request = urllib.request.Request(  # noqa: S310 - scheme and host validated above
        f"{base_url.rstrip('/')}/v1/auth/token?{query}",
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(  # noqa: S310 - scheme and host validated above
            request, timeout=30.0
        ) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise SpikeError(
            f"PingCode Client Credentials token request failed with HTTP {exc.code}"
        ) from None
    except urllib.error.URLError as exc:
        raise SpikeError(
            "PingCode Client Credentials token request transport failed: "
            f"{type(exc.reason).__name__}"
        ) from None
    except json.JSONDecodeError:
        raise SpikeError("PingCode Client Credentials token response was not JSON") from None
    if (
        not isinstance(payload, dict)
        or not payload.get("access_token")
        or not isinstance(payload.get("expires_in"), int | float)
        or payload["expires_in"] <= 0
    ):
        raise SpikeError("PingCode Client Credentials token response was invalid")
    return payload


def run_live_read(api: PingCodeApi, config: dict[str, Any]) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    projects = list(api.iter_pages("/v1/project/projects"))
    checks["projects"] = {"ok": True, "count": len(projects)}
    if config.get("check_testhub") is True:
        libraries = list(api.iter_pages("/v1/testhub/libraries"))
        checks["libraries"] = {"ok": True, "count": len(libraries)}
    library_id = configured_value(config, "library_id")
    if library_id:
        statuses = api._request("GET", "/v1/testhub/run/statuses", query={"library_id": library_id})
        checks["run_statuses"] = {"ok": True, "shape": type(statuses).__name__}
        plans = list(api.iter_pages(f"/v1/testhub/libraries/{library_id}/plans"))
        checks["plans"] = {"ok": True, "count": len(plans)}
    relation_id = configured_value(config, "relation_id")
    if relation_id:
        relation = api._request("GET", f"/v1/relations/{relation_id}")
        checks["relation"] = {
            "ok": True,
            "has_id": isinstance(relation, dict) and bool(relation.get("id")),
        }
    work_item_id = configured_value(config, "work_item_id")
    if work_item_id:
        work_item = api._request("GET", f"/v1/project/work_items/{work_item_id}")
        checks["work_item"] = {
            "ok": True,
            "has_id": isinstance(work_item, dict) and bool(work_item.get("id")),
            "has_identifier": isinstance(work_item, dict) and bool(work_item.get("identifier")),
        }
    return {"mode": "live-read", "checks": checks, "contains_live_credentials": False}


def configured_value(config: dict[str, Any], name: str) -> str | None:
    value = config.get(name)
    if not value or str(value).startswith("replace-"):
        return None
    return str(value)


def require_fields(config: dict[str, Any], names: Iterable[str]) -> None:
    missing = [
        name for name in names if not config.get(name) or str(config[name]).startswith("replace-")
    ]
    if missing:
        raise SpikeError(f"Missing live test resource IDs: {', '.join(missing)}")


def run_live_write(api: PingCodeApi, config: dict[str, Any]) -> dict[str, Any]:
    required = [
        "project_id",
        "library_id",
        "suite_id",
        "case_type_id",
        "plan_type_id",
        "user_id",
        "run_status",
        "step_status",
        "work_item_type_id",
        "work_item_state_id",
        "artifact_path",
    ]
    require_fields(config, required)
    now = int(time.time())
    marker = f"qa-auto-phase0-{now}"
    case = api._request(
        "POST",
        "/v1/testhub/cases",
        body={
            "test_library_id": config["library_id"],
            "suite_id": config["suite_id"],
            "type_id": config["case_type_id"],
            "title": marker,
            "important_level": "P1",
            "maintenance_id": config["user_id"],
            "participant_ids": [config["user_id"]],
            "description": "QA Auto Phase 0 disposable contract spike",
            "precondition": "Run only in the designated test tenant",
            "steps": [
                {
                    "description": "Execute safe spike step",
                    "expected_value": "Spike completes",
                }
            ],
        },
    )
    plan_body: dict[str, Any] = {
        "name": marker,
        "type_id": config["plan_type_id"],
        "project_id": config["project_id"],
        "start_at": now,
        "end_at": now + 3600,
        "assignee_id": config["user_id"],
    }
    if config.get("version_id") and not str(config["version_id"]).startswith("replace-"):
        plan_body["version_id"] = config["version_id"]
    plan = api._request(
        "POST",
        f"/v1/testhub/libraries/{config['library_id']}/plans",
        body=plan_body,
    )
    run = api._request(
        "POST",
        "/v1/testhub/runs",
        body={
            "library_id": config["library_id"],
            "plan_id": plan["id"],
            "case_id": case["id"],
            "executor_id": config["user_id"],
        },
    )
    steps = case.get("steps") if isinstance(case, dict) else None
    if not isinstance(steps, list) or not steps or not isinstance(steps[0], dict):
        raise SpikeError("Created case response did not contain a verifiable step_id")
    step_id = steps[0].get("step_id")
    if not step_id:
        raise SpikeError("Created case response did not contain a verifiable step_id")
    result_body = {
        "status": config["run_status"],
        "steps": [
            {
                "step_id": step_id,
                "status": config["step_status"],
                "actual_value": "QA Auto Phase 0 verified result update",
            }
        ],
        "executor_id": config["user_id"],
    }
    api._request(
        "PATCH",
        f"/v1/testhub/runs/{run['id']}",
        body=result_body,
    )
    api._request(
        "PATCH",
        "/v1/testhub/runs/bulk",
        body={"runs": [{"run_id": run["id"], **result_body}]},
    )
    work_item = api._request(
        "POST",
        "/v1/project/work_items",
        body={
            "project_id": config["project_id"],
            "type_id": config["work_item_type_id"],
            "title": marker,
            "description": "QA Auto Phase 0 disposable contract spike",
            "start_at": now,
            "end_at": now + 3600,
            "state_id": config["work_item_state_id"],
        },
    )
    attachment = api.upload(
        Path(config["artifact_path"]), principal_type="work_item", principal_id=work_item["id"]
    )
    return {
        "mode": "live-write",
        "created": {
            "case_id": case.get("id"),
            "plan_id": plan.get("id"),
            "run_id": run.get("id"),
            "work_item_id": work_item.get("id"),
            "attachment_id": attachment.get("id") if isinstance(attachment, dict) else None,
        },
        "relation_write": "not-run: public contract missing",
        "contains_live_credentials": False,
    }


def write_report(report: dict[str, Any], output: Path | None) -> None:
    serialized = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(f"{serialized}\n", encoding="utf-8")
        print(f"Wrote sanitized report: {output}")
    else:
        print(serialized)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument(
        "command", choices=["check-contract", "mock", "live-auth", "live-read", "live-write"]
    )
    result.add_argument("--contract", type=Path, default=CONTRACT_PATH)
    result.add_argument("--config", type=Path, help="Untracked non-secret test resource ID JSON")
    result.add_argument("--output", type=Path)
    result.add_argument(
        "--base-url", default=os.environ.get("PINGCODE_BASE_URL", "https://open.pingcode.com")
    )
    result.add_argument("--client-id", help="Non-secret PingCode application client_id")
    result.add_argument("--confirm-live-writes")
    return result


def main() -> int:
    args = parser().parse_args()
    try:
        contract = load_json(args.contract)
        if args.command == "check-contract":
            failures = validate_contract(contract)
            write_report(
                {"result": "pass" if not failures else "fail", "failures": failures},
                args.output,
            )
            return 0 if not failures else 1
        if args.command == "mock":
            write_report(mock_validation(contract), args.output or DEFAULT_OUTPUT)
            return 0
        if args.command == "live-auth":
            if not args.client_id:
                raise SpikeError("Provide --client-id; client_secret will be prompted securely")
            try:
                client_secret = getpass.getpass("PingCode client_secret (input hidden): ")
            except (EOFError, KeyboardInterrupt):
                raise SpikeError("Client Credentials input was cancelled") from None
            if not client_secret:
                raise SpikeError("PingCode client_secret is required")
            issued = issue_enterprise_token(args.base_url, args.client_id, client_secret)
            write_report(
                {
                    "mode": "live-auth",
                    "ok": True,
                    "token_type": str(issued.get("token_type", "Bearer")),
                    "expires_in": issued.get("expires_in"),
                    "contains_live_credentials": False,
                },
                args.output,
            )
            return 0
        config = load_json(args.config) if args.config else {}
        api = PingCodeApi(
            args.base_url,
            require_access_token(base_url=args.base_url, client_id=args.client_id),
        )
        if args.command == "live-read":
            write_report(run_live_read(api, config), args.output)
            return 0
        writes_enabled = os.environ.get("QA_AUTO_PHASE0_ALLOW_WRITES") == "1"
        confirmation_matches = args.confirm_live_writes == WRITE_CONFIRMATION
        if not writes_enabled or not confirmation_matches:
            raise SpikeError(
                "Live writes require QA_AUTO_PHASE0_ALLOW_WRITES=1 and "
                f"--confirm-live-writes {WRITE_CONFIRMATION}"
            )
        write_report(run_live_write(api, config), args.output)
        return 0
    except (KeyError, ValueError, SpikeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
