from pathlib import Path

import pytest

from qa_auto.domain.runs import CaseStatus
from qa_auto.runners.junit import parse_junit


def test_junit_parser_preserves_raw_statuses_duration_and_redacts(tmp_path: Path) -> None:
    path = tmp_path / "junit.xml"
    path.write_text(
        """<testsuites><testsuite name="suite">
<testcase name="pass" classname="demo" time="0.125"><properties>
<property name="qa_auto_case_id" value="case-pass"/></properties></testcase>
<testcase name="fail" classname="demo" time="1.5">
<failure message="assertion failed Authorization: Bearer abc.secret">password=hunter2</failure>
</testcase>
<testcase name="skip" time="invalid"><skipped message="not supported"/></testcase>
<testcase name="error"><error message="fixture crashed"/></testcase>
</testsuite></testsuites>""",
        encoding="utf-8",
    )

    results = parse_junit(path)

    assert [item.status for item in results] == [
        CaseStatus.PASSED,
        CaseStatus.FAILED,
        CaseStatus.SKIPPED,
        CaseStatus.ERROR,
    ]
    assert results[0].local_case_id == "case-pass"
    assert results[0].duration_ms == 125
    assert results[1].duration_ms == 1500
    assert "abc.secret" not in (results[1].failure_summary or "")
    assert "hunter2" not in (results[1].failure_summary or "")
    assert results[2].duration_ms == 0


def test_junit_parser_rejects_entities_oversize_and_symlinks(tmp_path: Path) -> None:
    entity = tmp_path / "entity.xml"
    entity.write_text('<!DOCTYPE x [<!ENTITY x "bad">]><testsuite/>', encoding="utf-8")
    with pytest.raises(ValueError, match="DTD or entity"):
        parse_junit(entity)

    target = tmp_path / "target.xml"
    target.write_text("<testsuite/>", encoding="utf-8")
    link = tmp_path / "link.xml"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="regular project file"):
        parse_junit(link)

    huge = tmp_path / "huge.xml"
    huge.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="10 MiB"):
        parse_junit(huge)
