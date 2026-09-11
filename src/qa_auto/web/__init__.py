"""Strict declarative Web automation v1 validation, planning, and run lifecycle."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from qa_auto.web.batch import WebRunBatchService
    from qa_auto.web.execution import WebRunExecutionService
    from qa_auto.web.planning import WebRunPlanningService
    from qa_auto.web.validation import WebAutomationService

__all__ = [
    "WebAutomationService",
    "WebRunBatchService",
    "WebRunExecutionService",
    "WebRunPlanningService",
]


def __getattr__(name: str) -> Any:
    if name == "WebAutomationService":
        from qa_auto.web.validation import WebAutomationService

        return WebAutomationService
    if name == "WebRunBatchService":
        from qa_auto.web.batch import WebRunBatchService

        return WebRunBatchService
    if name == "WebRunExecutionService":
        from qa_auto.web.execution import WebRunExecutionService

        return WebRunExecutionService
    if name == "WebRunPlanningService":
        from qa_auto.web.planning import WebRunPlanningService

        return WebRunPlanningService
    raise AttributeError(name)
