from __future__ import annotations

import re

from qa_auto.cases.v2_models import CaseV2

_API_ACTION = re.compile(
    r"(?:\b(?:get|post|put|patch|delete|head|options)\b|\bapi\b|"
    r"调用接口|接口请求|json\s*(?:请求|响应|提交))",
    re.IGNORECASE,
)
_HTTP_STATUS_EXPECTATION = re.compile(
    r"(?:返回|响应|status|http)\s*(?:为|码|code|is)?\s*[1-5]\d{2}",
    re.IGNORECASE,
)
_SUBMISSION_ACTION = re.compile(r"(?:提交|发送|submit|request)", re.IGNORECASE)
_JSON_RESULT_EXPECTATION = re.compile(
    r"(?:`(?:items(?:\.length)?|total)`|空数组|json\s*(?:字段|响应))",
    re.IGNORECASE,
)
_QUERY_ACTION = re.compile(r"(?:查询|获取|list|query|fetch)", re.IGNORECASE)
_OPERATIONS_ACTION = re.compile(
    r"(?:终止|停止|杀死|重启|重新启动).*(?:进程|应用|服务|容器)|"
    r"(?:kill|terminate|restart|stop)\s+(?:the\s+)?(?:process|app|service|container)|"
    r"\b(?:systemctl|launchctl|docker)\b",
    re.IGNORECASE,
)
_WEB_CAPABILITY = re.compile(
    r"(?:设置|调整|改变).*(?:视口|窗口|屏幕|宽度|高度)|"
    r"(?:视口|窗口|屏幕).*(?:宽度|高度)|"
    r"(?:降低|限制|模拟).*(?:网络|网速|带宽|延迟)|"
    r"\b(?:viewport|resize|network\s+throttl|bandwidth|latency)\b",
    re.IGNORECASE,
)
_CONTROLLED_STATE_PRECONDITION = re.compile(
    r"(?:刚重启|刚重新启动|内存中已有|"
    r"连续.*(?:创建|提交).*(?:多条|\d+\s*(?:条|个|次))|"
    r"(?:已有|存在).*至少\s*\d+\s*(?:条|个).*(?:记录|数据)|"
    r"(?:空数据库|空数据集|初始总数为\s*0)|"
    r"\b(?:freshly\s+restart|seeded\s+with|at\s+least\s+\d+\s+records)\b)",
    re.IGNORECASE,
)


def missing_automation_reasons(case: CaseV2) -> tuple[str, ...]:
    """Classify which declarative adapter or setup a missing automation needs."""

    actions = " ".join(step.action for step in case.steps)
    expected = f"{' '.join(step.expected_result for step in case.steps)} {case.expected_result}"
    preconditions = " ".join(case.preconditions)
    reasons: set[str] = set()
    if (
        _API_ACTION.search(actions)
        or (
            _SUBMISSION_ACTION.search(actions)
            and _HTTP_STATUS_EXPECTATION.search(expected)
        )
        or (_QUERY_ACTION.search(actions) and _JSON_RESULT_EXPECTATION.search(expected))
    ):
        reasons.add("automation_api_generation_required")
    if _OPERATIONS_ACTION.search(actions):
        reasons.add("automation_unsupported_operations")
    if _WEB_CAPABILITY.search(f"{actions} {preconditions}"):
        reasons.add("automation_unsupported_web_capability")
    if _CONTROLLED_STATE_PRECONDITION.search(preconditions):
        reasons.add("automation_state_setup_required")
    return tuple(sorted(reasons))


def requires_controlled_state_setup(case: CaseV2) -> bool:
    """Return whether a case must declare setup before deterministic execution."""

    return _CONTROLLED_STATE_PRECONDITION.search(" ".join(case.preconditions)) is not None
