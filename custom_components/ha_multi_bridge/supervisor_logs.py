"""Bounded, redacted Supervisor and add-on journal log access."""

from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from homeassistant.core import HomeAssistant
from homeassistant.helpers.hassio import is_hassio

from .const import (
    DEFAULT_LOG_LINES,
    MAX_LOG_BYTES,
    MAX_LOG_LINE_BYTES,
    MAX_LOG_LINES,
    MIN_LOG_LINES,
    REDACTED_MARKER,
    SUPERVISOR_CORE_SERVICES,
    SUPERVISOR_LOG_TIMEOUT_SECONDS,
)

if TYPE_CHECKING:
    from aiohasupervisor.models.host import LogsOptions
    from aiohasupervisor.models.plugins import Plugin

ADDON_SLUG_RE = re.compile(r"^[a-z0-9_-]{1,128}$", re.ASCII)

_PEM_BEGIN_RE = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?)-----",
    re.IGNORECASE,
)
_PEM_END_RE = re.compile(
    r"-----END ([A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?)-----",
    re.IGNORECASE,
)
_COOKIE_HEADER_RE = re.compile(
    r"\b((?:Set-)?Cookie\s*:\s*)(\S[^\r\n]*)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\b(Bearer[\t ]+)([A-Za-z0-9._~+/=-]+)", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"\b(Authorization\s*:\s*(?:Basic|Token|ApiKey)[\t ]+)(\S+)",
    re.IGNORECASE,
)
# Mirrors `contains_auth_scheme_secret` in src/redact.blood: a bare "Basic" token counts as a
# credential only if it is at least 8 token bytes long and has a credential shape (a digit,
# one of `=+/_:`, or an uppercase letter after the first byte). Prose such as "Basic Lights"
# or "Sonoff Basic Controller" survives; "Basic dXNlcjpwYXNz" is redacted.
_BASIC_AUTH_RE = re.compile(
    r"\b(Basic[\t ]+)([A-Za-z0-9+/=_.:-]{8,})",
    re.IGNORECASE,
)
_BASIC_CRED_SHAPE_RE = re.compile(r"[0-9=+/_:]|.[A-Z]", re.ASCII)
# "Digest" counts only when followed by RFC 7616 parameters, so "Daily Digest Sensor" survives.
_DIGEST_AUTH_RE = re.compile(
    r"\b(Digest[\t ]+)(?=[^\r\n]*\b(?:username|realm|response|nonce)=)(\S[^\r\n]*)",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_KNOWN_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(?:ghp_|gho_|github_pat_|sk-|xoxb-|xoxp-|AIza|AKIA|ASIA)"
    r"[A-Za-z0-9_-]{4,}"
)
_WEBHOOK_RE = re.compile(r"(/api/webhook/)([A-Za-z0-9._~%-]+)", re.IGNORECASE)
_INGRESS_RE = re.compile(r"(/api/hassio_ingress/)([A-Za-z0-9._~%-]+)", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^\s/\"']+)(@[^\s/\"']+)")
_KV_SECRET_RE = re.compile(
    r"\b("
    r"password|passwd|passphrase|"
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token|"
    r"client[_-]?secret|private[_-]?key|auth[_-]?sig|token|secret"
    r")\b"
    r"""(["']?\s*[=:]\s*)"""
    r"""("[^"]*"|'[^']*'|[^\s,&;\]\)\}]+)""",
    re.IGNORECASE,
)


class AsyncClosableLineIterator(Protocol):
    """Async iterator yielding log lines that supports async closing."""

    def __aiter__(self) -> AsyncClosableLineIterator: ...

    async def __anext__(self) -> str: ...

    async def aclose(self) -> None: ...


class _LogsEndpointProtocol(Protocol):
    async def logs(
        self,
        options: LogsOptions | None = None,
        *,
        follow: bool = False,
        read_timeout: float | None = None,
    ) -> AsyncClosableLineIterator: ...


class _PluginsEndpointProtocol(Protocol):
    async def logs(
        self,
        plugin: Plugin,
        options: LogsOptions | None = None,
        *,
        follow: bool = False,
    ) -> AsyncClosableLineIterator: ...


class _AddonsEndpointProtocol(Protocol):
    async def addon_logs(
        self,
        addon: str,
        options: LogsOptions | None = None,
        *,
        follow: bool = False,
        read_timeout: float | None = None,
    ) -> AsyncClosableLineIterator: ...


class SupervisorLogsClientProtocol(Protocol):
    """Subset of aiohasupervisor.SupervisorClient used for journal logs."""

    @property
    def homeassistant(self) -> _LogsEndpointProtocol: ...

    @property
    def supervisor(self) -> _LogsEndpointProtocol: ...

    @property
    def host(self) -> _LogsEndpointProtocol: ...

    @property
    def plugins(self) -> _PluginsEndpointProtocol: ...

    @property
    def addons(self) -> _AddonsEndpointProtocol: ...


class SupervisorLogsError(Exception):
    """Structured error raised during Supervisor journal log retrieval."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class SupervisorLogsResult:
    """Bounded, redacted result returned by ha_multi_bridge/supervisor_logs."""

    service: str
    lines: list[str]
    truncated: bool
    redacted_count: int


def is_supervisor_available(hass: HomeAssistant) -> bool:
    """Return True if the hassio integration is loaded on this Home Assistant instance."""
    return is_hassio(hass)


def validate_service_name(service: str) -> str:
    """Validate service against core Supervisor services or strict add-on slug regex."""
    if not isinstance(service, str) or not service:
        raise SupervisorLogsError("invalid_service", "Service name must be a non-empty string")
    if service in SUPERVISOR_CORE_SERVICES:
        return service
    if ADDON_SLUG_RE.fullmatch(service):
        return service
    raise SupervisorLogsError(
        "invalid_service",
        f"Service {service!r} is not an allowed Supervisor service or valid add-on slug",
    )


class LogRedactor:
    """Stateful line-by-line log redactor supporting multi-line PEM/PGP private key blocks."""

    def __init__(self) -> None:
        self._pem_end_marker: str | None = None
        self.redacted_count = 0

    def redact_line(self, line: str) -> str:
        """Redact secrets from a single log line while tracking PEM/PGP block boundaries."""
        if len(line) > MAX_LOG_LINE_BYTES or len(line.encode("utf-8")) > MAX_LOG_LINE_BYTES:
            line = _truncate_utf8(line, MAX_LOG_LINE_BYTES)
        lower = line.lower()

        if self._pem_end_marker is not None:
            if self._pem_end_marker in lower:
                self._pem_end_marker = None
            self.redacted_count += 1
            return REDACTED_MARKER

        pem_match = _PEM_BEGIN_RE.search(line)
        if pem_match is not None:
            end_marker = f"-----end {pem_match.group(1).lower()}-----"
            if end_marker not in lower[pem_match.end() :]:
                self._pem_end_marker = end_marker
            self.redacted_count += 1
            return REDACTED_MARKER

        if _PEM_END_RE.search(line) is not None:
            self.redacted_count += 1
            return REDACTED_MARKER

        redacted = line
        redacted = self._sub_keep_prefix(_COOKIE_HEADER_RE, redacted)
        redacted = self._sub_keep_prefix(_BEARER_RE, redacted)
        redacted = self._sub_keep_prefix(_AUTH_HEADER_RE, redacted)
        redacted = self._sub_basic_auth(redacted)
        redacted = self._sub_keep_prefix(_DIGEST_AUTH_RE, redacted)
        redacted = self._sub_full(_JWT_RE, redacted)
        redacted = self._sub_full(_KNOWN_TOKEN_RE, redacted)
        redacted = self._sub_keep_prefix(_WEBHOOK_RE, redacted)
        redacted = self._sub_keep_prefix(_INGRESS_RE, redacted)
        redacted = self._sub_url_userinfo(redacted)
        redacted = self._sub_kv_secret(redacted)
        return redacted

    def _sub_full(self, pattern: re.Pattern[str], text: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            if match.group(0) == REDACTED_MARKER:
                return match.group(0)
            self.redacted_count += 1
            return REDACTED_MARKER

        return pattern.sub(_repl, text)

    def _sub_keep_prefix(self, pattern: re.Pattern[str], text: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            if match.group(2) == REDACTED_MARKER:
                return match.group(0)
            self.redacted_count += 1
            return f"{match.group(1)}{REDACTED_MARKER}"

        return pattern.sub(_repl, text)

    def _sub_basic_auth(self, text: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            token = match.group(2)
            if _BASIC_CRED_SHAPE_RE.search(token) is None:
                return match.group(0)
            self.redacted_count += 1
            return f"{match.group(1)}{REDACTED_MARKER}"

        return _BASIC_AUTH_RE.sub(_repl, text)

    def _sub_url_userinfo(self, text: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            if match.group(2) == REDACTED_MARKER:
                return match.group(0)
            self.redacted_count += 1
            return f"{match.group(1)}{REDACTED_MARKER}{match.group(3)}"

        return _URL_USERINFO_RE.sub(_repl, text)

    def _sub_kv_secret(self, text: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            raw_val = match.group(3)
            unquoted = raw_val.strip("\"'")
            if unquoted == REDACTED_MARKER:
                return match.group(0)
            self.redacted_count += 1
            return f"{match.group(1)}{match.group(2)}{REDACTED_MARKER}"

        return _KV_SECRET_RE.sub(_repl, text)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate a string to at most max_bytes UTF-8 bytes without splitting code points."""
    if len(text) > max_bytes:
        text = text[:max_bytes]
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


async def _open_supervisor_log_stream(
    client: SupervisorLogsClientProtocol,
    service: str,
    *,
    lines: int,
    timeout_seconds: float,
) -> AsyncClosableLineIterator:
    """Open a non-following aiohasupervisor log line iterator for an allowlisted service."""
    try:
        from aiohasupervisor.models.host import LogsOptions
        from aiohasupervisor.models.plugins import Plugin
    except ImportError as err:
        raise SupervisorLogsError(
            "supervisor_unavailable",
            "aiohasupervisor is not installed on this Home Assistant instance",
        ) from err

    options = LogsOptions(lines=lines, no_colors=True)

    if service == "core":
        return await client.homeassistant.logs(
            options=options,
            follow=False,
            read_timeout=timeout_seconds,
        )
    if service == "supervisor":
        return await client.supervisor.logs(
            options=options,
            follow=False,
            read_timeout=timeout_seconds,
        )
    if service == "host":
        return await client.host.logs(
            options=options,
            follow=False,
            read_timeout=timeout_seconds,
        )
    if service in {"dns", "audio", "multicast", "observer"}:
        plugin = Plugin(service)
        return await client.plugins.logs(
            plugin,
            options=options,
            follow=False,
        )

    return await client.addons.addon_logs(
        service,
        options=options,
        follow=False,
        read_timeout=timeout_seconds,
    )


def _resolve_supervisor_client(hass: HomeAssistant) -> SupervisorLogsClientProtocol:
    """Resolve HA Core's SupervisorClient or raise supervisor_unavailable."""
    if not is_supervisor_available(hass):
        raise SupervisorLogsError(
            "supervisor_unavailable",
            "Home Assistant Supervisor is not available on this installation",
        )
    try:
        from homeassistant.components.hassio import get_supervisor_client

        return get_supervisor_client(hass)
    except Exception as err:
        safe_err = LogRedactor().redact_line(str(err))
        raise SupervisorLogsError(
            "supervisor_unavailable",
            f"Supervisor client is unavailable: {safe_err}",
        ) from err


async def async_fetch_supervisor_logs(
    hass: HomeAssistant,
    service: str,
    *,
    lines: int = DEFAULT_LOG_LINES,
    max_bytes: int = MAX_LOG_BYTES,
    timeout_seconds: float = SUPERVISOR_LOG_TIMEOUT_SECONDS,
    client: SupervisorLogsClientProtocol | None = None,
) -> SupervisorLogsResult:
    """Fetch bounded, redacted plain-text journal logs from Supervisor."""
    validated_service = validate_service_name(service)

    if isinstance(lines, bool) or not isinstance(lines, int) or lines < MIN_LOG_LINES:
        raise SupervisorLogsError(
            "invalid_lines",
            f"'lines' must be an integer between {MIN_LOG_LINES} and {MAX_LOG_LINES}",
        )
    effective_lines = min(lines, MAX_LOG_LINES)
    effective_max_bytes = max(1, min(max_bytes, MAX_LOG_BYTES))

    supervisor_client = client if client is not None else _resolve_supervisor_client(hass)

    collected: list[str] = []
    total_bytes = 0
    truncated = False
    redactor = LogRedactor()

    try:
        async with asyncio.timeout(timeout_seconds):
            stream = await _open_supervisor_log_stream(
                supervisor_client,
                validated_service,
                lines=effective_lines,
                timeout_seconds=timeout_seconds,
            )
            async with contextlib.aclosing(stream):
                async for raw_line in stream:
                    clean_line = str(raw_line).rstrip("\r\n")
                    if len(collected) >= effective_lines:
                        truncated = True
                        break

                    if (
                        len(clean_line) > MAX_LOG_LINE_BYTES
                        or len(clean_line.encode("utf-8")) > MAX_LOG_LINE_BYTES
                    ):
                        clean_line = _truncate_utf8(clean_line, MAX_LOG_LINE_BYTES)
                        truncated = True

                    redacted_line = redactor.redact_line(clean_line)
                    separator_bytes = 1 if collected else 0
                    line_bytes = len(redacted_line.encode("utf-8"))

                    if total_bytes + separator_bytes + line_bytes > effective_max_bytes:
                        if not collected:
                            collected.append(_truncate_utf8(redacted_line, effective_max_bytes))
                            total_bytes = effective_max_bytes
                        truncated = True
                        break

                    collected.append(redacted_line)
                    total_bytes += separator_bytes + line_bytes
    except SupervisorLogsError:
        raise
    except TimeoutError as err:
        raise SupervisorLogsError(
            "timeout",
            f"Timed out after {timeout_seconds:.1f}s reading Supervisor logs for "
            f"{validated_service!r}",
        ) from err
    except Exception as err:
        err_name = type(err).__name__
        if err_name == "SupervisorNotFoundError":
            raise SupervisorLogsError(
                "not_found",
                f"Supervisor log target {validated_service!r} was not found",
            ) from err
        if err_name == "SupervisorTimeoutError":
            raise SupervisorLogsError(
                "timeout",
                f"Timed out reading Supervisor logs for {validated_service!r}",
            ) from err
        safe_err = LogRedactor().redact_line(str(err))
        raise SupervisorLogsError(
            "supervisor_error",
            f"Failed to read Supervisor logs for {validated_service!r}: {safe_err}",
        ) from err

    return SupervisorLogsResult(
        service=validated_service,
        lines=collected,
        truncated=truncated,
        redacted_count=redactor.redacted_count,
    )
