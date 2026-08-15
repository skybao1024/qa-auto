import json
from datetime import UTC, datetime
from pathlib import Path

from qa_auto.domain.runs import (
    CaseResult,
    CaseStatus,
    RunnerInfo,
    RunStatus,
)
from qa_auto.domain.runs import (
    TestRun as RunModel,
)
from qa_auto.reporting import ArtifactCollector, ReportWriter


def completed_run() -> RunModel:
    queued = RunModel(
        run_id="run-report-0001",
        project_id="sample",
        runner=RunnerInfo(framework="junit", command_summary=("runner",)),
    )
    running = queued.transition(RunStatus.RUNNING, at=datetime(2026, 8, 15, tzinfo=UTC))
    return running.with_results(
        status=RunStatus.FAILED,
        case_results=(
            CaseResult(
                local_case_id="case-report",
                name="<script>external prompt</script>",
                status=CaseStatus.FAILED,
                failure_summary="authorization: Bearer report-secret",
            ),
        ),
        at=datetime(2026, 8, 15, 0, 1, tzinfo=UTC),
    )


def test_report_writer_recovers_partial_directory_then_commits_once(tmp_path: Path) -> None:
    run = completed_run()
    partial = tmp_path / ".qa-auto" / "runs" / run.run_id
    partial.mkdir(parents=True)
    (partial / "run.log").write_text("incomplete", encoding="utf-8")
    writer = ReportWriter(tmp_path)

    report = writer.write(run, "cookie: secret-cookie\npassword=hunter2")
    committed = (report / "summary.json").stat().st_mtime_ns
    writer.write(run, "this must not replace the committed report")

    assert (report / "summary.json").stat().st_mtime_ns == committed
    assert "secret-cookie" not in (report / "run.log").read_text(encoding="utf-8")
    assert "hunter2" not in (report / "run.log").read_text(encoding="utf-8")
    assert "<script>" not in (report / "report.html").read_text(encoding="utf-8")
    summary = json.loads((report / "summary.json").read_text(encoding="utf-8"))
    assert summary["run"]["run_id"] == run.run_id


def test_artifact_collector_skips_symlink_escape_and_unknown_types(tmp_path: Path) -> None:
    source = tmp_path / "test-results"
    source.mkdir()
    (source / "kept.png").write_bytes(b"image")
    (source / "ignored.exe").write_bytes(b"binary")
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (source / "escape.txt").symlink_to(outside)

    artifacts = ArtifactCollector(tmp_path).collect("run-artifact-0001", (source, outside))

    assert len(artifacts) == 1
    assert artifacts[0].relative_path.endswith("-kept.png")
    assert not any("escape" in item.relative_path for item in artifacts)
