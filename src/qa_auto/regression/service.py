from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from qa_auto.cases.assets import CaseAssetStore
from qa_auto.cases.models import TestCase
from qa_auto.config import load_config
from qa_auto.domain.runs import TriggerKind
from qa_auto.regression.gateways import DisabledPingCodeBugReader, RegressionBugReader
from qa_auto.regression.models import (
    BugQueryContract,
    BugQueryResult,
    BugQueryState,
    RegressionCandidate,
    RegressionExclusion,
    RegressionExecutionResult,
    RegressionScopePreview,
    RegressionSelectionReason,
    RegressionSuggestion,
)
from qa_auto.regression.publish import DisabledPingCodeRegressionPublisher, outcome_from_run
from qa_auto.security.redaction import redact_text
from qa_auto.services.automation import AutomationService
from qa_auto.storage.database import Database

TAG = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}$")


class RegressionService:
    def __init__(
        self,
        database: Database,
        project_root: Path,
        *,
        bug_reader: RegressionBugReader | None = None,
    ) -> None:
        self.database = database
        self.project_root = project_root.resolve()
        self.bug_reader = bug_reader or DisabledPingCodeBugReader()
        self.automation = AutomationService(database, self.project_root)

    def list_bug_candidates(self) -> BugQueryResult:
        config = load_config(self.project_root / "qa-auto.yaml")
        if config.pingcode.project_id is None:
            return BugQueryResult(
                state=BugQueryState.DISABLED,
                reasons=("pingcode project_id is not configured", "no PingCode request was sent"),
            )
        query = BugQueryContract(
            project_id=config.pingcode.project_id,
            bug_type_ids=tuple(config.regression.bug_type_ids),
            fixed_state_ids=tuple(config.regression.fixed_state_ids),
        )
        return self.bug_reader.list_candidates(query)

    def preview(
        self,
        *,
        work_item_id: str,
        profile: str,
        work_item_identifier: str | None = None,
        linked_case_ids: list[str] | None = None,
        module_tags: list[str] | None = None,
        suggestions: list[RegressionSuggestion] | None = None,
        environment: str = "local",
        revision: str = "unversioned",
    ) -> RegressionScopePreview:
        config = load_config(self.project_root / "qa-auto.yaml")
        if config.pingcode.project_id is None:
            raise ValueError("a configured PingCode project allowlist is required")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,255}", work_item_id):
            raise ValueError("work_item_id must be a stable identifier")
        if work_item_identifier is not None and not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,255}", work_item_identifier
        ):
            raise ValueError("work_item_identifier must be a stable identifier")
        regression_profile = config.regression.profiles.get(profile)
        if regression_profile is None:
            raise ValueError("regression profile is not configured")
        if any(
            re.fullmatch(r"[a-z0-9][a-z0-9._-]{7,127}", case_id) is None
            for case_id in (linked_case_ids or [])
        ):
            raise ValueError("linked case IDs must be stable local_case_id values")
        tags = module_tags or []
        if any(TAG.fullmatch(tag) is None for tag in tags):
            raise ValueError("module tags must be stable non-executable identifiers")
        suggestions = suggestions or []
        if len({item.local_case_id for item in suggestions}) != len(suggestions):
            raise ValueError("regression suggestions must not repeat local_case_id values")

        store = CaseAssetStore(self.project_root, config.cases.directory)
        cases = store.load_all()
        by_id = {item.local_case_id: item for item in cases}
        blocked: list[str] = []
        explicit_links = set(linked_case_ids or [])
        unknown_links = sorted(explicit_links - set(by_id))
        if unknown_links:
            blocked.append(
                "linked case IDs are missing from local assets: " + ", ".join(unknown_links)
            )
        unknown_suggestions = sorted(
            {item.local_case_id for item in suggestions} - set(by_id)
        )
        if unknown_suggestions:
            blocked.append(
                "suggested case IDs are missing from local assets: "
                + ", ".join(unknown_suggestions)
            )

        target_ids = {work_item_id.casefold()}
        if work_item_identifier is not None:
            target_ids.add(work_item_identifier.casefold())
        direct = {
            case.local_case_id
            for case in cases
            if any(
                source.type in {"pingcode_bug", "pingcode_work_item"}
                and source.id.casefold() in target_ids
                for source in case.source_refs
            )
        } | (explicit_links & set(by_id))
        smoke_tags = {tag.casefold() for tag in config.regression.smoke_tags}
        module_tag_set = {tag.casefold() for tag in tags}
        smoke = {
            case.local_case_id
            for case in cases
            if {tag.casefold() for tag in case.tags} & smoke_tags
        }
        same_module = {
            case.local_case_id
            for case in cases
            if {tag.casefold() for tag in case.tags} & module_tag_set
        }
        suggested = {item.local_case_id for item in suggestions if item.local_case_id in by_id}
        selected = direct | smoke | same_module | suggested
        suggestion_reasons = {
            item.local_case_id: redact_text(item.reason) for item in suggestions
        }

        candidates = tuple(
            self._candidate(
                by_id[case_id],
                direct=case_id in direct,
                smoke=case_id in smoke,
                same_module=case_id in same_module,
                suggested=case_id in suggested,
                suggestion_reason=suggestion_reasons.get(case_id),
            )
            for case_id in sorted(selected)
        )
        if not candidates:
            blocked.append("no local regression candidates matched the selected Bug and policy")
        profile_ids = set(regression_profile.local_case_ids)
        missing_assets = sorted(profile_ids - set(by_id))
        if missing_assets:
            blocked.append(
                "profile case IDs are missing from local assets: " + ", ".join(missing_assets)
            )
        not_executed = sorted(selected - profile_ids)
        unexpected = sorted(profile_ids - selected)
        if not_executed:
            blocked.append(
                "selected cases are not covered by the runner profile: " + ", ".join(not_executed)
            )
        if unexpected:
            blocked.append(
                "runner profile would execute unselected cases: " + ", ".join(unexpected)
            )
        for case_id in sorted(profile_ids & set(by_id)):
            case = by_id[case_id]
            if case.automation.status not in {"planned", "automated"}:
                blocked.append(f"profile case {case_id} is not marked planned or automated")
            if (
                case.automation.framework is not None
                and case.automation.framework != regression_profile.framework
            ):
                blocked.append(f"profile case {case_id} uses a different automation framework")

        runner_preview = self.automation.preview(
            framework=regression_profile.framework,
            selection=regression_profile.selection,
            environment=environment,
            revision=revision,
        )
        if not runner_preview.runner_available:
            blocked.append("configured regression runner is unavailable")
        exclusions = tuple(
            RegressionExclusion(
                local_case_id=case.local_case_id,
                title=redact_text(case.title),
                reason="not selected by direct-link, module, smoke, or explicit suggestion rules",
            )
            for case in cases
            if case.local_case_id not in selected
        )
        scope_payload = {
            "project_id": config.pingcode.project_id,
            "work_item_id": work_item_id,
            "work_item_identifier": work_item_identifier,
            "profile": profile,
            "runner_scope_id": runner_preview.scope_id,
            "candidates": [item.model_dump(mode="json") for item in candidates],
            "blocked_reasons": blocked,
        }
        scope_hash = hashlib.sha256(
            json.dumps(
                scope_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return RegressionScopePreview(
            scope_id=f"regression-{scope_hash}",
            runner_scope_id=runner_preview.scope_id,
            work_item_id=work_item_id,
            work_item_identifier=work_item_identifier,
            project_id=config.pingcode.project_id,
            profile=profile,
            framework=regression_profile.framework,
            runner_selection=regression_profile.selection,
            command_argv=runner_preview.command_argv,
            working_directory=runner_preview.working_directory,
            timeout_seconds=runner_preview.timeout_seconds,
            environment=environment,
            revision=revision,
            runner_available=runner_preview.runner_available,
            candidates=candidates,
            exclusions=exclusions,
            ready=not blocked,
            blocked_reasons=tuple(blocked),
        )

    @staticmethod
    def _candidate(
        case: TestCase,
        *,
        direct: bool,
        smoke: bool,
        same_module: bool,
        suggested: bool,
        suggestion_reason: str | None,
    ) -> RegressionCandidate:
        reasons: list[RegressionSelectionReason] = []
        if direct:
            reasons.append(RegressionSelectionReason.DIRECT_LINK)
        if same_module:
            reasons.append(RegressionSelectionReason.SAME_MODULE)
        if smoke:
            reasons.append(RegressionSelectionReason.SMOKE)
        if suggested:
            reasons.append(RegressionSelectionReason.AI_SUGGESTED)
        return RegressionCandidate(
            local_case_id=case.local_case_id,
            title=redact_text(case.title),
            mandatory=direct,
            reasons=tuple(reasons),
            suggestion_reasons=(suggestion_reason,) if suggestion_reason else (),
        )

    def execute(
        self,
        *,
        work_item_id: str,
        profile: str,
        confirmed_scope_id: str,
        confirmed: bool,
        work_item_identifier: str | None = None,
        linked_case_ids: list[str] | None = None,
        module_tags: list[str] | None = None,
        suggestions: list[RegressionSuggestion] | None = None,
        environment: str = "local",
        revision: str = "unversioned",
        run_id: str | None = None,
    ) -> RegressionExecutionResult:
        preview = self.preview(
            work_item_id=work_item_id,
            work_item_identifier=work_item_identifier,
            profile=profile,
            linked_case_ids=linked_case_ids,
            module_tags=module_tags,
            suggestions=suggestions,
            environment=environment,
            revision=revision,
        )
        if not preview.ready:
            raise ValueError("regression scope is blocked and cannot be executed")
        if not confirmed or confirmed_scope_id != preview.scope_id:
            raise ValueError("exact regression scope was not explicitly confirmed")
        run, report_path = self.automation.execute(
            framework=preview.framework,
            selection=preview.runner_selection,
            environment=environment,
            revision=revision,
            confirmed_scope_id=preview.runner_scope_id,
            confirmed=True,
            trigger=TriggerKind.PINGCODE_BUG_REGRESSION,
            work_item_id=work_item_id,
            run_id=run_id,
        )
        envelope = outcome_from_run(
            run,
            report_path,
            project_root=self.project_root,
            project_id=preview.project_id,
            work_item_id=work_item_id,
            confirmed_scope_id=preview.scope_id,
        )
        publish = DisabledPingCodeRegressionPublisher(self.database).publish(envelope)
        self.database.audit(
            trace_id=preview.scope_id,
            actor="local_tester",
            action="run_bug_regression",
            resource=work_item_id,
            outcome=run.status.value,
        )
        return RegressionExecutionResult(
            run=run,
            report_path=report_path.as_posix(),
            publish=publish,
        )
