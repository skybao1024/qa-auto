from __future__ import annotations

from abc import ABC, abstractmethod

from qa_auto.regression.models import (
    BugCandidateContract,
    BugQueryContract,
    BugQueryResult,
    BugQueryState,
)


class RegressionBugReader(ABC):
    @abstractmethod
    def list_candidates(self, query: BugQueryContract) -> BugQueryResult: ...


class DisabledPingCodeBugReader(RegressionBugReader):
    """No-network placeholder until exact Bug type/state search contracts are verified."""

    def list_candidates(self, query: BugQueryContract) -> BugQueryResult:
        reasons = [
            "live PingCode Bug query adapter is disabled",
            "exact Bug type and regression state IDs are not verified",
            "no PingCode request was sent",
        ]
        if not query.bug_type_ids:
            reasons.append("bug_type_ids are not configured")
        if not query.fixed_state_ids:
            reasons.append("fixed_state_ids are not configured")
        return BugQueryResult(state=BugQueryState.DISABLED, query=query, reasons=tuple(reasons))


class MockPingCodeBugReader(RegressionBugReader):
    """Filters provided contract fixtures without network I/O."""

    def __init__(self, candidates: tuple[BugCandidateContract, ...]) -> None:
        self.candidates = candidates
        self.queries: list[BugQueryContract] = []

    def list_candidates(self, query: BugQueryContract) -> BugQueryResult:
        self.queries.append(query)
        matches = tuple(
            item
            for item in self.candidates
            if item.project_id == query.project_id
            and item.type_id in query.bug_type_ids
            and item.state_id in query.fixed_state_ids
        )
        return BugQueryResult(
            state=BugQueryState.MOCK,
            query=query,
            candidates=matches,
            reasons=("mock contract only; no PingCode request was sent",),
        )
