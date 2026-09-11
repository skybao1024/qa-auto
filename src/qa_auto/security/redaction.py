from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

REDACTED = "[REDACTED]"
SENSITIVE_KEYS = {
    "access_token",
    "api_key",
    "authorization",
    "client_secret",
    "cookie",
    "credential",
    "id_token",
    "password",
    "private_key",
    "proxy_authorization",
    "refresh_token",
    "session",
    "session_token",
    "set-cookie",
    "token",
    "x_api_key",
}
NORMALIZED_SENSITIVE_KEYS = {item.casefold().replace("-", "_") for item in SENSITIVE_KEYS}
AUTH_SCHEME_PATTERN = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
QUERY_SECRET_PATTERN = re.compile(
    r"(?i)(access_token|api_key|refresh_token|client_secret|code|id_token|password)="
    r"([^&\s]+)"
)
HEADER_SECRET_PATTERN = re.compile(
    r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key)\s*:\s*[^\r\n]+"
)
ASSIGNMENT_SECRET_PATTERN = re.compile(
    r"(?i)\b(access[_-]?token|api[_-]?key|refresh[_-]?token|client[_-]?secret|token|"
    r"id[_-]?token|password|private[_-]?key|session[_-]?token)"
    r"\s*([=:])\s*([^\s&;,]+)"
)


def redact_text(value: str) -> str:
    value = AUTH_SCHEME_PATTERN.sub(lambda match: f"{match.group(1)} {REDACTED}", value)
    value = QUERY_SECRET_PATTERN.sub(lambda match: f"{match.group(1)}={REDACTED}", value)
    value = HEADER_SECRET_PATTERN.sub(lambda match: f"{match.group(1)}: {REDACTED}", value)
    return ASSIGNMENT_SECRET_PATTERN.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", value
    )


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).casefold().replace("-", "_") in NORMALIZED_SENSITIVE_KEYS:
                result[str(key)] = REDACTED
            else:
                result[str(key)] = redact(item)
        return result
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item) for item in value)
    return value
