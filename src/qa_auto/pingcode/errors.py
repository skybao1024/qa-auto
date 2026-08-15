from __future__ import annotations

from qa_auto.domain.models import QaErrorCode

PINGCODE_CODE_MAP = {
    "100025": QaErrorCode.AUTH_REQUIRED,
    "100026": QaErrorCode.AUTH_REQUIRED,
    "100027": QaErrorCode.PERMISSION_DENIED,
    "100028": QaErrorCode.AUTH_EXPIRED,
    "100031": QaErrorCode.AUTH_EXPIRED,
    "100034": QaErrorCode.AUTH_EXPIRED,
    "100035": QaErrorCode.PERMISSION_DENIED,
    "100037": QaErrorCode.PERMISSION_DENIED,
    "100038": QaErrorCode.RATE_LIMITED,
    "100040": QaErrorCode.PERMISSION_DENIED,
    "100045": QaErrorCode.RESOURCE_NOT_FOUND,
    "100046": QaErrorCode.ARTIFACT_UPLOAD_FAILED,
    "100053": QaErrorCode.REMOTE_CONFLICT,
}


class PingCodeError(RuntimeError):
    def __init__(
        self,
        code: QaErrorCode,
        *,
        status_code: int,
        remote_code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.remote_code = remote_code
        self.retry_after = retry_after
        super().__init__(f"PingCode request failed: {code.value} (HTTP {status_code})")


def error_code_for(status_code: int, remote_code: str | None) -> QaErrorCode:
    if remote_code in PINGCODE_CODE_MAP:
        return PINGCODE_CODE_MAP[remote_code]
    if status_code == 401:
        return QaErrorCode.AUTH_REQUIRED
    if status_code == 403:
        return QaErrorCode.PERMISSION_DENIED
    if status_code == 404:
        return QaErrorCode.RESOURCE_NOT_FOUND
    if status_code == 409:
        return QaErrorCode.REMOTE_CONFLICT
    if status_code == 429:
        return QaErrorCode.RATE_LIMITED
    return QaErrorCode.REMOTE_ERROR
