from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

from qa_auto.config_v2 import PingCodeLocalConfigV2, pingcode_local_config
from qa_auto.runtime import RuntimeContext
from qa_auto.services.credential_aliases import (
    CredentialAliasService,
    CredentialAliasState,
    CredentialAliasStatus,
)


class PingCodePrerequisiteState(StrEnum):
    KEYCHAIN_UNAVAILABLE = "keychain_unavailable"
    CREDENTIALS_MISSING = "credentials_missing"
    READY_FOR_READONLY_CHECK = "ready_for_readonly_check"


class SetupDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    recovery: str


class PingCodeConnectionPrerequisites(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    state: PingCodePrerequisiteState
    principal_type: Literal["enterprise_application"] = "enterprise_application"
    config: PingCodeLocalConfigV2
    credential: CredentialAliasStatus
    diagnostics: tuple[SetupDiagnostic, ...] = ()
    pingcode_network_requests: Literal[0] = 0
    pingcode_writes: Literal[0] = 0
    secret_values_returned: Literal[0] = 0


def inspect_pingcode_prerequisites(
    context: RuntimeContext,
    credential_service: CredentialAliasService,
) -> PingCodeConnectionPrerequisites:
    config = pingcode_local_config(context)
    credential = credential_service.status(config.credential_alias)
    diagnostics: tuple[SetupDiagnostic, ...]
    if credential.state is CredentialAliasState.KEYCHAIN_UNAVAILABLE:
        state = PingCodePrerequisiteState.KEYCHAIN_UNAVAILABLE
        diagnostics = (
            SetupDiagnostic(
                code="KEYCHAIN_UNAVAILABLE",
                message="the configured credential alias cannot be checked",
                recovery="unlock or configure the OS Keychain before a connection check",
            ),
        )
    elif not credential.credentials_present:
        state = PingCodePrerequisiteState.CREDENTIALS_MISSING
        diagnostics = (
            SetupDiagnostic(
                code="AUTH_REQUIRED",
                message="the configured PingCode credential alias has no stored credentials",
                recovery="store Client Credentials under the configured alias",
            ),
        )
    else:
        state = PingCodePrerequisiteState.READY_FOR_READONLY_CHECK
        diagnostics = ()
    return PingCodeConnectionPrerequisites(
        state=state,
        config=config,
        credential=credential,
        diagnostics=diagnostics,
    )
