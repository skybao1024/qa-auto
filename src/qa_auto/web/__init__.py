"""Strict declarative Web automation v1 validation, planning, and run lifecycle."""

from qa_auto.web.execution import WebRunExecutionService
from qa_auto.web.planning import WebRunPlanningService
from qa_auto.web.validation import WebAutomationService

__all__ = ["WebAutomationService", "WebRunExecutionService", "WebRunPlanningService"]
