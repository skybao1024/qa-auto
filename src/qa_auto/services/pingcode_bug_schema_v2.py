from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.keychain import CredentialStore, TokenStoreError
from qa_auto.auth.tokens import AccessToken, ClientCredentials
from qa_auto.config_v2 import ConfigV2Error, PingCodeLocalConfigV2, pingcode_local_config
from qa_auto.domain.models import QaErrorCode
from qa_auto.pingcode.client import PingCodeClient
from qa_auto.pingcode.errors import PingCodeError
from qa_auto.runtime import RuntimeContext
from qa_auto.security.redaction import redact_text

Sleep = Callable[[float], Awaitable[None]]


class PingCodeBugSchemaError(RuntimeError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        self.code = code
        self.message = message
        self.recovery = recovery
        super().__init__(f"{code}: {message} Recovery: {recovery}")


class PingCodeBugTypeV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    group: Literal["bug"] = "bug"


class PingCodeBugInitialStateV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    type: Literal["pending"] = "pending"


class PingCodeBugRequiredFieldV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=255)


class PingCodeBugPriorityV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)


class PingCodeBugPropertyOptionV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    text: str = Field(min_length=1, max_length=255)


class PingCodeBugPropertyV2(BaseModel):
    """Bounded, redacted property metadata used only for exact value resolution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=255)
    options: tuple[PingCodeBugPropertyOptionV2, ...] = ()
    option_count: int = Field(ge=0, le=5000)


class PingCodeBugSchemaDiagnosticV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=500)
    recoverable: bool
    recovery: str = Field(min_length=1, max_length=500)


class PingCodeBugSchemaResultV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str = Field(min_length=1, max_length=255)
    bug_type: PingCodeBugTypeV2
    initial_states: tuple[PingCodeBugInitialStateV2, ...]
    required_fields: tuple[PingCodeBugRequiredFieldV2, ...]
    confidence: Literal[
        "live_readonly",
        "live_readonly_required_fields_unavailable",
    ]
    properties: tuple[PingCodeBugPropertyV2, ...]
    priorities: tuple[PingCodeBugPriorityV2, ...]
    diagnostics: tuple[PingCodeBugSchemaDiagnosticV2, ...]
    trust: Literal["untrusted_remote_data"] = "untrusted_remote_data"
    cache_hit: bool = False
    pingcode_read_operations: int = Field(ge=0, le=5)
    pingcode_writes: Literal[0] = 0
    keychain_writes: Literal[0] = 0
    secret_values_returned: Literal[0] = 0


class PingCodeBugSchemaGateway(Protocol):
    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken: ...

    async def list_work_item_types(
        self,
        access_token: SecretStr,
        project_id: str,
    ) -> tuple[dict[str, Any], ...]: ...

    async def list_work_item_states(
        self,
        access_token: SecretStr,
        project_id: str,
        work_item_type_id: str,
    ) -> tuple[dict[str, Any], ...]: ...

    async def list_work_item_properties(
        self,
        access_token: SecretStr,
        project_id: str,
        work_item_type_id: str,
    ) -> tuple[dict[str, Any], ...]: ...

    async def list_work_item_priorities(
        self,
        access_token: SecretStr,
    ) -> tuple[dict[str, Any], ...]: ...

    async def close(self) -> None: ...


class _Identified(Protocol):
    @property
    def id(self) -> str: ...


class HttpPingCodeBugSchemaGateway:
    """Use only the documented, read-only Bug schema endpoints."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        max_attempts: int = 3,
        sleep: Sleep | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if (
            parts.scheme != "https"
            or parts.hostname is None
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("PingCode base URL is not safe for credentials")
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=30.0,
            follow_redirects=False,
        )
        self._issuer = PingCodeClientCredentialsIssuer(client=self._client)
        self._max_attempts = max_attempts
        self._sleep = sleep

    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken:
        return await self._issuer.issue(credentials)

    def _pingcode_client(self, access_token: SecretStr) -> PingCodeClient:
        options: dict[str, object] = {
            "client": self._client,
            "max_attempts": self._max_attempts,
        }
        if self._sleep is not None:
            options["sleep"] = self._sleep
        return PingCodeClient(access_token, **options)  # type: ignore[arg-type]

    async def _list(
        self,
        access_token: SecretStr,
        path: str,
        params: dict[str, str],
    ) -> tuple[dict[str, Any], ...]:
        client = self._pingcode_client(access_token)
        return tuple([item async for item in client.iter_pages(path, params=params)])

    async def list_work_item_types(
        self,
        access_token: SecretStr,
        project_id: str,
    ) -> tuple[dict[str, Any], ...]:
        return await self._list(
            access_token,
            "/v1/project/work_item/types",
            {"project_id": project_id},
        )

    async def list_work_item_states(
        self,
        access_token: SecretStr,
        project_id: str,
        work_item_type_id: str,
    ) -> tuple[dict[str, Any], ...]:
        return await self._list(
            access_token,
            "/v1/project/work_item/states",
            {
                "project_id": project_id,
                "work_item_type_id": work_item_type_id,
            },
        )

    async def list_work_item_properties(
        self,
        access_token: SecretStr,
        project_id: str,
        work_item_type_id: str,
    ) -> tuple[dict[str, Any], ...]:
        return await self._list(
            access_token,
            "/v1/project/work_item/properties",
            {
                "project_id": project_id,
                "work_item_type_id": work_item_type_id,
            },
        )

    async def list_work_item_priorities(
        self,
        access_token: SecretStr,
    ) -> tuple[dict[str, Any], ...]:
        return await self._list(
            access_token,
            "/v1/project/priorities",
            {},
        )

    async def close(self) -> None:
        await self._issuer.close()
        if self._owns_client:
            await self._client.aclose()


GatewayFactory = Callable[[str], PingCodeBugSchemaGateway]
CacheKey = tuple[str, str, str, str, str]


class PingCodeBugSchemaCache:
    """Small process-local cache containing only sanitized, non-secret metadata."""

    def __init__(self, max_entries: int = 32) -> None:
        self.max_entries = max(1, max_entries)
        self._values: OrderedDict[CacheKey, PingCodeBugSchemaResultV2] = OrderedDict()

    def get(self, key: CacheKey) -> PingCodeBugSchemaResultV2 | None:
        value = self._values.get(key)
        if value is None:
            return None
        self._values.move_to_end(key)
        return value.model_copy(
            update={
                "cache_hit": True,
                "pingcode_read_operations": 0,
            }
        )

    def put(self, key: CacheKey, value: PingCodeBugSchemaResultV2) -> None:
        self._values[key] = value
        self._values.move_to_end(key)
        while len(self._values) > self.max_entries:
            self._values.popitem(last=False)


_DEFAULT_CACHE = PingCodeBugSchemaCache()


def _schema_error(code: str, message: str, recovery: str) -> PingCodeBugSchemaError:
    return PingCodeBugSchemaError(code, message, recovery=recovery)


def _safe_id(value: object, *, kind: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 255
        or any(character.isspace() or not character.isprintable() for character in value)
    ):
        raise ValueError(f"PingCode returned an invalid {kind} ID")
    return value


def _safe_label(
    value: object,
    *,
    kind: str,
    max_length: int = 255,
    forbidden_values: tuple[str, ...] = (),
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"PingCode returned an invalid {kind} label")
    printable = " ".join(value.split())
    for forbidden in forbidden_values:
        if forbidden:
            printable = printable.replace(forbidden, "[REDACTED]")
    redacted = redact_text(printable).strip()
    if not redacted:
        raise ValueError(f"PingCode returned an invalid {kind} label")
    return redacted[:max_length]


def _unique_ids(values: tuple[_Identified, ...], *, kind: str) -> None:
    identifiers = [value.id for value in values]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError(f"PingCode returned duplicate {kind} IDs")


def _select_bug_type(
    values: tuple[dict[str, Any], ...],
    configured_type_id: str | None,
    forbidden_values: tuple[str, ...] = (),
) -> PingCodeBugTypeV2:
    candidates: list[PingCodeBugTypeV2] = []
    for value in values:
        group = value.get("group")
        if not isinstance(group, str) or group.casefold() != "bug":
            continue
        candidates.append(
            PingCodeBugTypeV2(
                id=_safe_id(value.get("id"), kind="Bug work-item type"),
                name=_safe_label(
                    value.get("name"),
                    kind="Bug work-item type",
                    forbidden_values=forbidden_values,
                ),
            )
        )
    try:
        _unique_ids(tuple(candidates), kind="Bug work-item type")
    except ValueError as exc:
        raise _schema_error(
            "BUG_SCHEMA_AMBIGUOUS",
            "PingCode returned duplicate Bug work-item type IDs",
            "repair the remote Bug type configuration and refresh discovery",
        ) from exc
    if configured_type_id is not None:
        selected = [item for item in candidates if item.id == configured_type_id]
        if len(selected) == 1:
            return selected[0]
        raise _schema_error(
            "BUG_SCHEMA_AMBIGUOUS",
            "the configured Bug work-item type is not exposed as a Bug in this project",
            "repair bug_work_item_type_id using a verified project Bug type ID",
        )
    if len(candidates) != 1:
        raise _schema_error(
            "BUG_SCHEMA_AMBIGUOUS",
            "the configured project does not expose exactly one unambiguous Bug type",
            "configure one verified bug_work_item_type_id and refresh discovery",
        )
    return candidates[0]


def _states(
    values: tuple[dict[str, Any], ...],
    forbidden_values: tuple[str, ...] = (),
) -> tuple[PingCodeBugInitialStateV2, ...]:
    result: list[PingCodeBugInitialStateV2] = []
    for value in values:
        state_type = value.get("type")
        if not isinstance(state_type, str) or state_type.casefold() != "pending":
            continue
        result.append(
            PingCodeBugInitialStateV2(
                id=_safe_id(value.get("id"), kind="initial Bug state"),
                name=_safe_label(
                    value.get("name"),
                    kind="initial Bug state",
                    forbidden_values=forbidden_values,
                ),
            )
        )
    states = tuple(result)
    _unique_ids(states, kind="initial Bug state")
    if not states:
        raise _schema_error(
            "BUG_SCHEMA_AMBIGUOUS",
            "PingCode did not expose an initial pending state for the selected Bug type",
            "verify the project's Bug workflow and refresh discovery",
        )
    return states


def _properties(
    values: tuple[dict[str, Any], ...],
    forbidden_values: tuple[str, ...] = (),
) -> tuple[tuple[PingCodeBugPropertyV2, ...], tuple[PingCodeBugRequiredFieldV2, ...]]:
    properties: list[PingCodeBugPropertyV2] = []
    required_fields: list[PingCodeBugRequiredFieldV2] = []
    required_metadata_available = False
    for value in values:
        identifier = _safe_id(value.get("id"), kind="Bug property")
        name = _safe_label(
            value.get("name"),
            kind="Bug property",
            forbidden_values=forbidden_values,
        )
        property_type = _safe_label(
            value.get("type"),
            kind="Bug property type",
            forbidden_values=forbidden_values,
        )
        options = value.get("options")
        parsed_options: list[PingCodeBugPropertyOptionV2] = []
        if options is not None and (not isinstance(options, list) or len(options) > 5000):
            raise ValueError("PingCode returned invalid Bug property options")
        for option in options or []:
            if not isinstance(option, dict):
                raise ValueError("PingCode returned invalid Bug property options")
            parsed_options.append(
                PingCodeBugPropertyOptionV2(
                    id=_safe_id(option.get("_id", option.get("id")), kind="Bug option"),
                    text=_safe_label(
                        option.get("text"),
                        kind="Bug option",
                        forbidden_values=forbidden_values,
                    ),
                )
            )
        option_tuple = tuple(parsed_options)
        _unique_ids(option_tuple, kind="Bug option")
        properties.append(
            PingCodeBugPropertyV2(
                id=identifier,
                name=name,
                type=property_type,
                options=option_tuple,
                option_count=len(option_tuple),
            )
        )
        missing = object()
        required_value: object = missing
        if "required" in value:
            required_value = value["required"]
            required_metadata_available = True
        elif "is_required" in value:
            required_value = value["is_required"]
            required_metadata_available = True
        if required_value is not missing and not isinstance(required_value, bool):
            raise ValueError("PingCode returned invalid Bug required-field metadata")
        if required_value is True:
            required_fields.append(
                PingCodeBugRequiredFieldV2(
                    id=identifier,
                    name=name,
                    type=property_type,
                )
            )
    property_tuple = tuple(properties)
    required_tuple = tuple(required_fields)
    _unique_ids(property_tuple, kind="Bug property")
    _unique_ids(required_tuple, kind="required Bug property")
    if not required_metadata_available:
        return property_tuple, ()
    return property_tuple, required_tuple


def _priorities(
    values: tuple[dict[str, Any], ...],
    forbidden_values: tuple[str, ...] = (),
) -> tuple[PingCodeBugPriorityV2, ...]:
    priorities = tuple(
        PingCodeBugPriorityV2(
            id=_safe_id(value.get("id"), kind="Bug priority"),
            name=_safe_label(
                value.get("name"),
                kind="Bug priority",
                forbidden_values=forbidden_values,
            ),
        )
        for value in values
    )
    _unique_ids(priorities, kind="Bug priority")
    return priorities


def _has_required_metadata(values: tuple[dict[str, Any], ...]) -> bool:
    return any("required" in item or "is_required" in item for item in values)


def _mapped_error(exc: PingCodeError) -> str:
    if exc.code in {QaErrorCode.AUTH_REQUIRED, QaErrorCode.AUTH_EXPIRED}:
        return "AUTH_REQUIRED"
    if exc.code is QaErrorCode.PERMISSION_DENIED:
        return "PERMISSION_DENIED"
    return "REMOTE_ERROR"


def _cache_key(context: RuntimeContext, config: PingCodeLocalConfigV2) -> CacheKey:
    return (
        str(context.workspace_root.resolve()),
        config.base_url,
        config.project_id,
        config.bug_work_item_type_id or "",
        config.credential_alias,
    )


class PingCodeBugSchemaServiceV2:
    def __init__(
        self,
        context: RuntimeContext,
        credential_store: CredentialStore,
        *,
        gateway_factory: GatewayFactory = HttpPingCodeBugSchemaGateway,
        cache: PingCodeBugSchemaCache = _DEFAULT_CACHE,
    ) -> None:
        self.context = context
        self.credential_store = credential_store
        self.gateway_factory = gateway_factory
        self.cache = cache

    async def discover(self, *, refresh: bool = False) -> PingCodeBugSchemaResultV2:
        try:
            config = pingcode_local_config(self.context)
        except ConfigV2Error as exc:
            raise _schema_error(
                "REMOTE_ERROR",
                "the PingCode Bug discovery configuration is unavailable",
                "initialize or repair the selected workspace config v2",
            ) from exc

        key = _cache_key(self.context, config)
        if not refresh:
            cached = self.cache.get(key)
            if cached is not None:
                return cached

        if not self.credential_store.available():
            raise _schema_error(
                "AUTH_REQUIRED",
                "the configured OS Keychain is unavailable",
                "unlock or configure the OS Keychain and retry",
            )
        try:
            credentials = self.credential_store.load_credentials(config.credential_alias)
        except TokenStoreError as exc:
            raise _schema_error(
                "AUTH_REQUIRED",
                "the configured credential entry could not be read safely",
                "replace the exact configured credential alias in the OS Keychain",
            ) from exc
        if credentials is None:
            raise _schema_error(
                "AUTH_REQUIRED",
                "the configured PingCode credential alias has no stored credentials",
                "store Client Credentials under the exact configured alias",
            )

        try:
            gateway = self.gateway_factory(config.base_url)
        except (TypeError, ValueError) as exc:
            raise _schema_error(
                "REMOTE_ERROR",
                "the configured PingCode endpoint cannot be used safely",
                "configure a valid HTTPS PingCode API base URL without credentials",
            ) from exc
        try:
            access_token = await gateway.issue_access_token(credentials)
            forbidden_values = (
                credentials.client_secret.get_secret_value(),
                access_token.access_token.get_secret_value(),
            )
            type_values = await gateway.list_work_item_types(
                access_token.access_token,
                config.project_id,
            )
            bug_type = _select_bug_type(
                type_values,
                config.bug_work_item_type_id,
                forbidden_values,
            )
            state_values = await gateway.list_work_item_states(
                access_token.access_token,
                config.project_id,
                bug_type.id,
            )
            property_values = await gateway.list_work_item_properties(
                access_token.access_token,
                config.project_id,
                bug_type.id,
            )
            initial_states = _states(state_values, forbidden_values)
            properties, required_fields = _properties(property_values, forbidden_values)
            priority_diagnostic: PingCodeBugSchemaDiagnosticV2 | None = None
            try:
                priority_values = await gateway.list_work_item_priorities(
                    access_token.access_token,
                )
                priorities = _priorities(priority_values, forbidden_values)
            except (PingCodeError, TypeError, ValueError, ValidationError):
                priorities = ()
                priority_diagnostic = PingCodeBugSchemaDiagnosticV2(
                    code="PRIORITIES_UNAVAILABLE",
                    message=(
                        "PingCode priority metadata is unavailable; Bug creation may continue "
                        "without priority_id"
                    ),
                    recoverable=True,
                    recovery=(
                        "grant read access to work-item priorities and refresh discovery to "
                        "populate the priority column"
                    ),
                )
        except PingCodeBugSchemaError:
            raise
        except TokenIssueError as exc:
            code = "AUTH_REQUIRED" if exc.invalid_credentials else "REMOTE_ERROR"
            raise _schema_error(
                code,
                "PingCode Client Credentials authentication failed"
                if exc.invalid_credentials
                else "the PingCode authentication service could not be verified",
                "replace the configured Client Credentials and retry"
                if exc.invalid_credentials
                else "retry read-only Bug schema discovery after PingCode recovers",
            ) from exc
        except PingCodeError as exc:
            code = _mapped_error(exc)
            messages = {
                "AUTH_REQUIRED": "PingCode rejected or expired the enterprise token",
                "PERMISSION_DENIED": (
                    "the enterprise application cannot read the configured Bug schema"
                ),
                "REMOTE_ERROR": "PingCode Bug schema discovery failed",
            }
            recoveries = {
                "AUTH_REQUIRED": "replace the configured Client Credentials and retry",
                "PERMISSION_DENIED": (
                    "grant the application read access to the configured project's Bug schema"
                ),
                "REMOTE_ERROR": "retry read-only Bug schema discovery after PingCode recovers",
            }
            raise _schema_error(code, messages[code], recoveries[code]) from exc
        except (TypeError, ValueError, ValidationError) as exc:
            raise _schema_error(
                "REMOTE_ERROR",
                "PingCode returned an invalid Bug schema response",
                "retry after verifying the PingCode API contract",
            ) from exc
        finally:
            await gateway.close()

        required_metadata_available = _has_required_metadata(property_values)
        diagnostic_items: list[PingCodeBugSchemaDiagnosticV2] = []
        if priority_diagnostic is not None:
            diagnostic_items.append(priority_diagnostic)
        confidence: Literal[
            "live_readonly",
            "live_readonly_required_fields_unavailable",
        ] = "live_readonly"
        if not required_metadata_available:
            confidence = "live_readonly_required_fields_unavailable"
            diagnostic_items.append(
                PingCodeBugSchemaDiagnosticV2(
                    code="REQUIRED_FIELDS_UNAVAILABLE",
                    message=(
                        "PingCode property metadata did not expose required-field flags; "
                        "an empty required_fields list does not mean that no fields are required"
                    ),
                    recoverable=False,
                    recovery=(
                        "use only the documented create contract and resolved live fields; "
                        "report any server-side required-field rejection without guessing"
                    ),
                )
            )
        diagnostics = tuple(diagnostic_items)
        result = PingCodeBugSchemaResultV2(
            project_id=config.project_id,
            bug_type=bug_type,
            initial_states=initial_states,
            required_fields=required_fields,
            confidence=confidence,
            properties=properties,
            priorities=priorities,
            diagnostics=diagnostics,
            pingcode_read_operations=5,
        )
        self.cache.put(key, result)
        return result
