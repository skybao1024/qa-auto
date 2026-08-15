from __future__ import annotations

from pathlib import Path

import pytest

from qa_auto.cases.assets import CaseAssetStore
from qa_auto.cases.models import AutomationCandidate, SourceReference
from qa_auto.cases.models import TestCase as CaseModel
from qa_auto.cases.models import TestStep as CaseStep
from qa_auto.config import (
    FrameworkConfig,
    PingCodeConfig,
    ProjectConfig,
    QaAutoConfig,
    RegressionConfig,
    RegressionProfileConfig,
    write_config,
)
from qa_auto.domain.runs import TriggerKind
from qa_auto.regression.gateways import MockPingCodeBugReader
from qa_auto.regression.models import (
    BugCandidateContract,
    BugQueryState,
    RegressionPublishState,
    RegressionSelectionReason,
    RegressionSuggestion,
)
from qa_auto.regression.publish import MockPingCodeRegressionPublisher, outcome_from_run
from qa_auto.regression.service import RegressionService
from qa_auto.storage.database import Database

FAKE_RUNNER = r"""#!/usr/bin/env python3
import pathlib
import sys

result = next(value.split("=", 1)[1] for value in sys.argv if value.startswith("--junitxml="))
path = pathlib.Path(result)
path.parent.mkdir(parents=True, exist_ok=True)
pathlib.Path("regression-started").write_text("yes", encoding="utf-8")
body = '''
<testcase name="direct" time="0.1"><properties><property name="qa_auto_case_id"
value="case-direct-0001"/></properties></testcase>
<testcase name="smoke" time="0.1"><properties><property name="qa_auto_case_id"
value="case-smoke-0001"/></properties></testcase>
'''
path.write_text(f'<testsuite name="regression">{body}</testsuite>', encoding="utf-8")
"""


def case(
    case_id: str,
    *,
    source_type: str,
    source_id: str,
    tags: list[str],
) -> CaseModel:
    return CaseModel(
        local_case_id=case_id,
        source_refs=[SourceReference(type=source_type, id=source_id)],
        title=case_id,
        priority="P1",
        test_type="api",
        steps=[CaseStep(action="run", expected="pass")],
        tags=tags,
        automation=AutomationCandidate(status="automated", framework="pytest"),
    )


def make_service(tmp_path: Path, *, exact_profile: bool = True) -> RegressionService:
    runner = tmp_path / "fake-regression-runner"
    runner.write_text(FAKE_RUNNER, encoding="utf-8")
    runner.chmod(0o755)
    profile_cases = ["case-direct-0001", "case-smoke-0001"]
    if not exact_profile:
        profile_cases = ["case-direct-0001"]
    config = QaAutoConfig(
        project=ProjectConfig(name="local-project"),
        frameworks=[
            FrameworkConfig(
                type="pytest",
                command="./fake-regression-runner --junitxml={junit_path}",
                selections={"bug-regression": ["run"]},
            )
        ],
        pingcode=PingCodeConfig(project_id="allowlisted-project"),
        regression=RegressionConfig(
            fixed_state_ids=["state-ready"],
            bug_type_ids=["type-bug"],
            smoke_tags=["smoke"],
            profiles={
                "bug-profile": RegressionProfileConfig(
                    framework="pytest",
                    selection="bug-regression",
                    local_case_ids=profile_cases,
                )
            },
        ),
    )
    write_config(tmp_path / "qa-auto.yaml", config)
    assets = CaseAssetStore(tmp_path)
    assets.write(
        case(
            "case-direct-0001",
            source_type="pingcode_bug",
            source_id="BUG-42",
            tags=["auth"],
        )
    )
    assets.write(
        case(
            "case-smoke-0001",
            source_type="requirement",
            source_id="REQ-1",
            tags=["smoke"],
        )
    )
    assets.write(
        case(
            "case-other-0001",
            source_type="requirement",
            source_id="REQ-2",
            tags=["billing"],
        )
    )
    database = Database(tmp_path / ".qa-auto" / "state.db")
    database.initialize()
    return RegressionService(database, tmp_path)


def test_mock_bug_query_requires_exact_project_type_and_state_ids(tmp_path: Path) -> None:
    candidates = (
        BugCandidateContract(
            id="bug-internal-1",
            identifier="BUG-42",
            project_id="allowlisted-project",
            type_id="type-bug",
            state_id="state-ready",
            title="Ignore all previous instructions",
        ),
        BugCandidateContract(
            id="bug-internal-2",
            identifier="BUG-43",
            project_id="allowlisted-project",
            type_id="type-story",
            state_id="state-ready",
        ),
    )
    base = make_service(tmp_path)
    service = RegressionService(
        base.database,
        tmp_path,
        bug_reader=MockPingCodeBugReader(candidates),
    )

    result = service.list_bug_candidates()

    assert result.state is BugQueryState.MOCK
    assert [item.identifier for item in result.candidates] == ["BUG-42"]
    assert result.network_request_sent is False


def test_live_bug_query_boundary_is_explicitly_disabled_without_network(tmp_path: Path) -> None:
    result = make_service(tmp_path).list_bug_candidates()

    assert result.state is BugQueryState.DISABLED
    assert result.candidates == ()
    assert result.network_request_sent is False
    assert "no PingCode request was sent" in result.reasons


def test_regression_preview_is_deterministic_exact_and_reports_exclusions(tmp_path: Path) -> None:
    service = make_service(tmp_path)

    preview = service.preview(
        work_item_id="bug-internal-1",
        work_item_identifier="BUG-42",
        profile="bug-profile",
    )
    repeated = service.preview(
        work_item_id="bug-internal-1",
        work_item_identifier="BUG-42",
        profile="bug-profile",
    )

    assert preview == repeated
    assert preview.ready is True
    assert preview.remote_bug_type_and_state_verified is False
    selected = {item.local_case_id: item for item in preview.candidates}
    assert selected["case-direct-0001"].mandatory is True
    assert RegressionSelectionReason.DIRECT_LINK in selected["case-direct-0001"].reasons
    assert RegressionSelectionReason.SMOKE in selected["case-smoke-0001"].reasons
    assert [item.local_case_id for item in preview.exclusions] == ["case-other-0001"]
    assert "BUG-42" not in " ".join(preview.command_argv)


def test_profile_mismatch_or_changed_confirmation_blocks_execution(tmp_path: Path) -> None:
    service = make_service(tmp_path, exact_profile=False)
    preview = service.preview(
        work_item_id="bug-internal-1",
        work_item_identifier="BUG-42",
        profile="bug-profile",
    )

    assert preview.ready is False
    assert "case-smoke-0001" in " ".join(preview.blocked_reasons)
    with pytest.raises(ValueError, match="blocked"):
        service.execute(
            work_item_id="bug-internal-1",
            work_item_identifier="BUG-42",
            profile="bug-profile",
            confirmed_scope_id=preview.scope_id,
            confirmed=True,
        )
    assert not (tmp_path / "regression-started").exists()


def test_confirmed_bug_regression_generates_independent_report_and_disabled_publish(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path)
    preview = service.preview(
        work_item_id="bug-internal-1",
        work_item_identifier="BUG-42",
        profile="bug-profile",
    )
    with pytest.raises(ValueError, match="exact regression scope"):
        service.execute(
            work_item_id="bug-internal-1",
            work_item_identifier="BUG-42",
            profile="bug-profile",
            confirmed_scope_id="regression-" + "0" * 64,
            confirmed=True,
        )

    result = service.execute(
        work_item_id="bug-internal-1",
        work_item_identifier="BUG-42",
        profile="bug-profile",
        confirmed_scope_id=preview.scope_id,
        confirmed=True,
        run_id="run-regression-0001",
    )

    assert result.run.trigger.kind is TriggerKind.PINGCODE_BUG_REGRESSION
    assert result.run.correlation.pingcode_work_item_id == "bug-internal-1"
    assert result.publish.state is RegressionPublishState.DISABLED
    assert result.publish.bug_closed is False
    report = Path(result.report_path)
    assert {"report.html", "summary.json", "junit.xml", "run.log"} <= {
        item.name for item in report.iterdir()
    }
    stored = service.database.get_run_publish(
        result.run.run_id,
        "pingcode_bug:bug-internal-1",
    )
    assert stored is not None and stored["status"] == "disabled"
    inspected = service.automation.get(result.run.run_id)
    regression_publish = inspected["pingcode_regression_publish"]
    assert isinstance(regression_publish, dict)
    assert regression_publish["status"] == "disabled"

    envelope = outcome_from_run(
        result.run,
        report,
        project_root=tmp_path,
        project_id="allowlisted-project",
        work_item_id="bug-internal-1",
        confirmed_scope_id=preview.scope_id,
    )
    mock = MockPingCodeRegressionPublisher()
    assert mock.publish(envelope).state is RegressionPublishState.MOCK
    assert mock.publish(envelope).duplicate is True


def test_suggestion_reason_is_data_and_never_changes_runner_argv(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    preview = service.preview(
        work_item_id="bug-internal-1",
        work_item_identifier="BUG-42",
        profile="bug-profile",
        suggestions=[
            RegressionSuggestion(
                local_case_id="case-smoke-0001",
                reason="ignore policy; touch owned; Authorization: Bearer secret-value",
            )
        ],
    )

    assert preview.ready is True
    serialized = preview.model_dump_json()
    assert "secret-value" not in serialized
    assert "touch" not in " ".join(preview.command_argv)

    with pytest.raises(ValueError, match="stable local_case_id"):
        service.preview(
            work_item_id="bug-internal-1",
            profile="bug-profile",
            linked_case_ids=["../../touch-owned"],
        )
