"""Unit tests for bounded, redacted Supervisor journal logs."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from aiohasupervisor.exceptions import (
    SupervisorError,
    SupervisorNotFoundError,
    SupervisorTimeoutError,
)
from aiohasupervisor.models.host import LogsOptions
from aiohasupervisor.models.plugins import Plugin

from custom_components.ha_multi_bridge.const import (
    MAX_LOG_BYTES,
    MAX_LOG_LINE_BYTES,
    MAX_LOG_LINES,
)
from custom_components.ha_multi_bridge.supervisor_logs import (
    AsyncClosableLineIterator,
    LogRedactor,
    SupervisorLogsError,
    async_fetch_supervisor_logs,
    validate_service_name,
)

from .conftest import FakeHass


class FakeLineStream:
    """Async closable line iterator tracking whether aclose() was called."""

    def __init__(self, lines: list[str], *, delay: float = 0.0) -> None:
        self._lines = lines
        self._index = 0
        self._delay = delay
        self.closed = False

    def __aiter__(self) -> AsyncClosableLineIterator:
        return self

    async def __anext__(self) -> str:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if self._index >= len(self._lines):
            raise StopAsyncIteration
        item = self._lines[self._index]
        self._index += 1
        return item

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class RecordedCall:
    """Recorded call made against the fake Supervisor client."""

    endpoint: str
    target: Any
    options: LogsOptions | None
    follow: bool
    read_timeout: float | None = None


class FakeEndpoint:
    """Fake homeassistant/supervisor/host endpoint."""

    def __init__(
        self,
        name: str,
        stream_factory: Any,
        calls: list[RecordedCall],
    ) -> None:
        self._name = name
        self._stream_factory = stream_factory
        self._calls = calls

    async def logs(
        self,
        options: LogsOptions | None = None,
        *,
        follow: bool = False,
        read_timeout: float | None = None,
    ) -> AsyncClosableLineIterator:
        self._calls.append(
            RecordedCall(
                endpoint=self._name,
                target=None,
                options=options,
                follow=follow,
                read_timeout=read_timeout,
            )
        )
        stream: AsyncClosableLineIterator = self._stream_factory()
        return stream


class FakePluginsEndpoint:
    """Fake plugins endpoint."""

    def __init__(self, stream_factory: Any, calls: list[RecordedCall]) -> None:
        self._stream_factory = stream_factory
        self._calls = calls

    async def logs(
        self,
        plugin: Plugin,
        options: LogsOptions | None = None,
        *,
        follow: bool = False,
    ) -> AsyncClosableLineIterator:
        self._calls.append(
            RecordedCall(
                endpoint="plugins",
                target=plugin,
                options=options,
                follow=follow,
            )
        )
        stream: AsyncClosableLineIterator = self._stream_factory()
        return stream


class FakeAddonsEndpoint:
    """Fake addons endpoint."""

    def __init__(self, stream_factory: Any, calls: list[RecordedCall]) -> None:
        self._stream_factory = stream_factory
        self._calls = calls

    async def addon_logs(
        self,
        addon: str,
        options: LogsOptions | None = None,
        *,
        follow: bool = False,
        read_timeout: float | None = None,
    ) -> AsyncClosableLineIterator:
        self._calls.append(
            RecordedCall(
                endpoint="addons",
                target=addon,
                options=options,
                follow=follow,
                read_timeout=read_timeout,
            )
        )
        stream: AsyncClosableLineIterator = self._stream_factory()
        return stream


@dataclass
class FakeSupervisorClient:
    """Structural match for SupervisorLogsClientProtocol."""

    stream_factory: Any
    calls: list[RecordedCall] = field(default_factory=list)

    @property
    def homeassistant(self) -> FakeEndpoint:
        return FakeEndpoint("homeassistant", self.stream_factory, self.calls)

    @property
    def supervisor(self) -> FakeEndpoint:
        return FakeEndpoint("supervisor", self.stream_factory, self.calls)

    @property
    def host(self) -> FakeEndpoint:
        return FakeEndpoint("host", self.stream_factory, self.calls)

    @property
    def plugins(self) -> FakePluginsEndpoint:
        return FakePluginsEndpoint(self.stream_factory, self.calls)

    @property
    def addons(self) -> FakeAddonsEndpoint:
        return FakeAddonsEndpoint(self.stream_factory, self.calls)


@pytest.mark.parametrize(
    "valid_service",
    [
        "core",
        "supervisor",
        "host",
        "dns",
        "audio",
        "multicast",
        "observer",
        "core_mosquitto",
        "a0d7b954_ssh",
        "my-addon",
        "a0d7b954_tailscale-beta",
        "local_zigbee2mqtt-edge",
        "addon123",
    ],
)
def test_validate_service_name_accepts_allowlisted_targets(valid_service: str) -> None:
    """Core Supervisor services and valid lowercase add-on slugs are accepted."""
    assert validate_service_name(valid_service) == valid_service


@pytest.mark.parametrize(
    "bad_service",
    [
        "",
        "Core",
        "../host",
        "addons/core_mosquitto",
        "my.addon",
        "bad slug",
        "core;id",
        "a" * 129,
    ],
)
def test_validate_service_name_rejects_invalid_targets(bad_service: str) -> None:
    """Invalid service names and path injection attempts are rejected."""
    with pytest.raises(SupervisorLogsError) as exc_info:
        validate_service_name(bad_service)
    assert exc_info.value.code == "invalid_service"


@pytest.mark.parametrize(
    ("service", "expected_endpoint", "expected_target"),
    [
        ("core", "homeassistant", None),
        ("supervisor", "supervisor", None),
        ("host", "host", None),
        ("dns", "plugins", Plugin.DNS),
        ("audio", "plugins", Plugin.AUDIO),
        ("multicast", "plugins", Plugin.MULTICAST),
        ("observer", "plugins", Plugin.OBSERVER),
        ("core_mosquitto", "addons", "core_mosquitto"),
    ],
)
async def test_service_routing_sets_follow_false_and_closes_stream(
    config_dir: Any,
    service: str,
    expected_endpoint: str,
    expected_target: Any,
) -> None:
    """Every service routes cleanly with follow=False and closes the stream."""
    stream = FakeLineStream(["line 1\n", "line 2\r\n"])
    client = FakeSupervisorClient(stream_factory=lambda: stream)
    hass = FakeHass(config_dir, hassio_loaded=True)

    res = await async_fetch_supervisor_logs(hass.as_hass(), service, lines=25, client=client)

    assert res.service == service
    assert res.lines == ["line 1", "line 2"]
    assert res.truncated is False
    assert res.redacted_count == 0
    assert stream.closed is True

    assert len(client.calls) == 1
    call = client.calls[0]
    assert call.endpoint == expected_endpoint
    assert call.target == expected_target
    assert call.follow is False
    assert call.options == LogsOptions(lines=25, no_colors=True)


async def test_lines_cap_and_max_bytes_cap_close_iterator_cleanly(config_dir: Any) -> None:
    """Line cap, byte cap, and 500-line upper bound truncate cleanly and always call aclose()."""
    hass = FakeHass(config_dir, hassio_loaded=True)

    # Stream ignores requested lines and yields 1000 lines; cap at 500 even if caller asks for 999.
    big_stream = FakeLineStream([f"entry-{i}" for i in range(1000)])
    client = FakeSupervisorClient(stream_factory=lambda: big_stream)
    res = await async_fetch_supervisor_logs(hass.as_hass(), "core", lines=999, client=client)
    assert len(res.lines) == MAX_LOG_LINES
    assert res.truncated is True
    assert big_stream.closed is True
    assert client.calls[0].options == LogsOptions(lines=MAX_LOG_LINES, no_colors=True)

    # Byte cap enforcement (48_000 hard ceiling and smaller custom budget).
    assert MAX_LOG_BYTES == 48_000
    wide_stream = FakeLineStream(["x" * 1000 for _ in range(100)])
    client_bytes = FakeSupervisorClient(stream_factory=lambda: wide_stream)
    res_bytes = await async_fetch_supervisor_logs(
        hass.as_hass(), "core", lines=500, client=client_bytes
    )
    total_bytes = len("\n".join(res_bytes.lines).encode("utf-8"))
    assert total_bytes <= MAX_LOG_BYTES
    assert res_bytes.truncated is True
    assert wide_stream.closed is True

    # Single oversized line is UTF-8 safely truncated without raising.
    single_huge = FakeLineStream(["é" * 500])
    client_single = FakeSupervisorClient(stream_factory=lambda: single_huge)
    res_single = await async_fetch_supervisor_logs(
        hass.as_hass(), "core", lines=10, max_bytes=101, client=client_single
    )
    assert len(res_single.lines) == 1
    assert len(res_single.lines[0].encode("utf-8")) <= 101
    assert res_single.truncated is True
    assert single_huge.closed is True

    # Oversized raw line (> MAX_LOG_LINE_BYTES) is truncated before regex redaction.
    oversized_stream = FakeLineStream(
        ["Authorization: Bearer CANARY_HUGE_LINE_TOK " + ("A" * 20_000)]
    )
    client_oversized = FakeSupervisorClient(stream_factory=lambda: oversized_stream)
    res_oversized = await async_fetch_supervisor_logs(
        hass.as_hass(), "core", lines=10, client=client_oversized
    )
    assert len(res_oversized.lines) == 1
    assert len(res_oversized.lines[0].encode("utf-8")) <= MAX_LOG_LINE_BYTES
    assert "CANARY_HUGE_LINE_TOK" not in res_oversized.lines[0]
    assert "Bearer [REDACTED]" in res_oversized.lines[0]
    assert res_oversized.redacted_count >= 1
    assert res_oversized.truncated is True
    assert oversized_stream.closed is True


async def test_timeout_closes_stream_and_raises_structured_error(config_dir: Any) -> None:
    """Slow log streams time out cleanly and still invoke aclose() via contextlib.aclosing."""
    slow_stream = FakeLineStream(["line 1", "line 2"], delay=0.2)
    client = FakeSupervisorClient(stream_factory=lambda: slow_stream)
    hass = FakeHass(config_dir, hassio_loaded=True)

    with pytest.raises(SupervisorLogsError) as exc_info:
        await async_fetch_supervisor_logs(
            hass.as_hass(),
            "core",
            lines=10,
            timeout_seconds=0.05,
            client=client,
        )
    assert exc_info.value.code == "timeout"
    assert slow_stream.closed is True


async def test_core_without_supervisor_degrades_gracefully(
    config_dir: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HA Core/Container without hassio or aiohasupervisor returns supervisor_unavailable."""
    hass = FakeHass(config_dir, hassio_loaded=False)

    with pytest.raises(SupervisorLogsError) as exc_info:
        await async_fetch_supervisor_logs(hass.as_hass(), "core", lines=50)
    assert exc_info.value.code == "supervisor_unavailable"

    # Even if a client is somehow passed on a Core install lacking aiohasupervisor, fail cleanly.
    monkeypatch.setitem(__import__("sys").modules, "aiohasupervisor.models.host", None)
    stream = FakeLineStream(["never"])
    client = FakeSupervisorClient(stream_factory=lambda: stream)
    with pytest.raises(SupervisorLogsError) as exc_info2:
        await async_fetch_supervisor_logs(hass.as_hass(), "core", lines=10, client=client)
    assert exc_info2.value.code == "supervisor_unavailable"


async def test_supervisor_errors_map_to_structured_codes(config_dir: Any) -> None:
    """SupervisorNotFoundError, SupervisorTimeoutError, and SupervisorError map cleanly."""
    hass = FakeHass(config_dir, hassio_loaded=True)

    for err_obj, expected_code in (
        (SupervisorNotFoundError("unknown addon"), "not_found"),
        (SupervisorTimeoutError("slow"), "timeout"),
        (SupervisorError("generic"), "supervisor_error"),
    ):
        def _raise(exc: Exception = err_obj) -> Any:
            raise exc

        client = FakeSupervisorClient(stream_factory=_raise)
        with pytest.raises(SupervisorLogsError) as exc_info:
            await async_fetch_supervisor_logs(
                hass.as_hass(), "core_mosquitto", lines=10, client=client
            )
        assert exc_info.value.code == expected_code


def test_log_redactor_strips_all_secret_classes_and_preserves_safe_text() -> None:
    """Redactor strips Bearer tokens, JWTs, credentials, webhooks, and PEM blocks."""
    jwt_canary = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyMSJ9.c2lnbmF0dXJlX3ZhbHVl"
    raw_lines = [
        "2026-12-31 INFO Home Assistant started cleanly",
        "2026-12-31 DEBUG Authorization: Bearer CANARY_BEARER_TOKEN_123",
        f"2026-12-31 DEBUG token_jwt={jwt_canary} done",
        "2026-12-31 ERROR auth fail password=CANARY_PASS api_key=CANARY_API_KEY token=CANARY_TOK",
        "2026-12-31 INFO POST https://ha.example/api/webhook/CANARY_WEBHOOK_99 200",
        "2026-12-31 INFO postgres://ha_user:CANARY_DB_PW@db.local/homeassistant",
        "-----BEGIN RSA PRIVATE KEY-----",
        "CANARY_PEM_BODY_LINE_1",
        "CANARY_PEM_BODY_LINE_2",
        "-----END RSA PRIVATE KEY-----",
        "2026-12-31 INFO Recovered after key dump",
    ]

    redactor = LogRedactor()
    out = [redactor.redact_line(line) for line in raw_lines]
    joined = "\n".join(out)

    for canary in (
        "CANARY_BEARER_TOKEN_123",
        jwt_canary,
        "CANARY_PASS",
        "CANARY_API_KEY",
        "CANARY_TOK",
        "CANARY_WEBHOOK_99",
        "CANARY_DB_PW",
        "CANARY_PEM_BODY_LINE_1",
        "CANARY_PEM_BODY_LINE_2",
    ):
        assert canary not in joined

    assert out[0] == "2026-12-31 INFO Home Assistant started cleanly"
    assert out[-1] == "2026-12-31 INFO Recovered after key dump"
    assert "Bearer [REDACTED]" in out[1]
    assert "/api/webhook/[REDACTED]" in out[4]
    assert "postgres://ha_user:[REDACTED]@db.local/homeassistant" in out[5]
    assert out[6:10] == ["[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]"]
    assert redactor.redacted_count >= 10


def test_log_redactor_strips_pgp_blocks_cookies_basic_digest_and_known_tokens() -> None:
    """Redactor strips PGP blocks, Cookie/Basic/Digest auth, and known token prefixes."""
    raw_lines = [
        "2026-12-31 INFO Timezone Europe/London task-runner ready",
        "2026-12-31 DEBUG Cookie: session=CANARY_COOKIE_A; csrf=CANARY_COOKIE_B",
        "2026-12-31 DEBUG Set-Cookie: sid=CANARY_SET_COOKIE; Path=/; HttpOnly",
        "2026-12-31 DEBUG standalone Basic CANARY_BASIC_B64 done",
        '2026-12-31 DEBUG Digest username="admin", realm="ha", response="CANARY_DIGEST_RESP"',
        "2026-12-31 DEBUG gh=ghp_CANARY_GHP_1234 gho=gho_CANARY_GHO_5678",
        "2026-12-31 DEBUG pat=github_pat_CANARY_PAT_9999 oai=sk-proj-CANARY_SK_KEY",
        "2026-12-31 DEBUG slack=xoxb-12345-CANARY-BOT user=xoxp-67890-CANARY-USR",
        (
            "2026-12-31 DEBUG google=AIzaSyCANARY_GOOGLE_KEY "
            "aws=AKIAIOSFODNN7CANARY1 sts=ASIAIOSFODNN7CANARY2"
        ),
        "-----BEGIN PGP PRIVATE KEY BLOCK-----",
        "Version: GnuPG v2",
        "CANARY_PGP_SECRET_BODY",
        "-----END PGP PRIVATE KEY BLOCK-----",
        "2026-12-31 INFO Recovered after PGP dump",
    ]

    redactor = LogRedactor()
    out = [redactor.redact_line(line) for line in raw_lines]
    joined = "\n".join(out)

    for canary in (
        "CANARY_COOKIE_A",
        "CANARY_COOKIE_B",
        "CANARY_SET_COOKIE",
        "CANARY_BASIC_B64",
        "CANARY_DIGEST_RESP",
        "ghp_CANARY_GHP_1234",
        "gho_CANARY_GHO_5678",
        "github_pat_CANARY_PAT_9999",
        "sk-proj-CANARY_SK_KEY",
        "xoxb-12345-CANARY-BOT",
        "xoxp-67890-CANARY-USR",
        "AIzaSyCANARY_GOOGLE_KEY",
        "AKIAIOSFODNN7CANARY1",
        "ASIAIOSFODNN7CANARY2",
        "CANARY_PGP_SECRET_BODY",
    ):
        assert canary not in joined

    assert out[0] == "2026-12-31 INFO Timezone Europe/London task-runner ready"
    assert out[1] == "2026-12-31 DEBUG Cookie: [REDACTED]"
    assert out[2] == "2026-12-31 DEBUG Set-Cookie: [REDACTED]"
    assert out[3] == "2026-12-31 DEBUG standalone Basic [REDACTED] done"
    assert out[4] == "2026-12-31 DEBUG Digest [REDACTED]"
    assert out[9:13] == ["[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]"]
    assert out[13] == "2026-12-31 INFO Recovered after PGP dump"
    assert redactor.redacted_count >= 17


@pytest.mark.parametrize(
    "line",
    [
        "2026-12-31 INFO Turned on Basic Lights in the hallway",
        "2026-12-31 INFO Sonoff Basic Kitchen reconnected",
        "2026-12-31 INFO Sonoff Basic Controller firmware 3.4 ready",
        "2026-12-31 INFO Daily Digest Sensor updated",
        "2026-12-31 INFO Digest of overnight events sent",
    ],
)
def test_log_redactor_preserves_basic_and_digest_prose(line: str) -> None:
    """Device names like "Basic Lights" or "Daily Digest Sensor" are not auth credentials."""
    redactor = LogRedactor()
    assert redactor.redact_line(line) == line
    assert redactor.redacted_count == 0


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "2026-12-31 DEBUG upstream sent Basic dXNlcjpwYXNz to proxy",
            "2026-12-31 DEBUG upstream sent Basic [REDACTED] to proxy",
        ),
        (
            "2026-12-31 DEBUG header Basic YWRtaW46aHVudGVyMg== rejected",
            "2026-12-31 DEBUG header Basic [REDACTED] rejected",
        ),
        (
            "2026-12-31 DEBUG Authorization: Basic Lights",
            "2026-12-31 DEBUG Authorization: Basic [REDACTED]",
        ),
    ],
)
def test_log_redactor_redacts_real_basic_credentials(line: str, expected: str) -> None:
    """Base64-shaped Basic credentials are redacted, matching src/redact.blood."""
    redactor = LogRedactor()
    assert redactor.redact_line(line) == expected
    assert redactor.redacted_count == 1


async def test_json_secrets_multi_at_urls_and_error_redaction(config_dir: Any) -> None:
    """JSON-quoted keys, URLs with '@' in passwords, and upstream exception text are redacted."""
    redactor = LogRedactor()
    line1 = redactor.redact_line(
        '{"password": "CANARY_JSON_PW", "api_key": "CANARY_JSON_KEY", \'token\': \'CANARY_SQ_TOK\'}'
    )
    assert "CANARY_JSON_PW" not in line1
    assert "CANARY_JSON_KEY" not in line1
    assert "CANARY_SQ_TOK" not in line1

    line2 = redactor.redact_line("Connecting to https://admin:pa@ssCANARY@192.0.2.10:8123/api")
    assert "pa@ssCANARY" not in line2
    assert "ssCANARY" not in line2
    assert "https://admin:[REDACTED]@192.0.2.10:8123/api" in line2

    def _boom_stream() -> FakeLineStream:
        raise RuntimeError("connect failed https://user:CANARY_EXC_PW@192.0.2.10/api")

    client = FakeSupervisorClient(stream_factory=_boom_stream)
    hass = FakeHass(config_dir, hassio_loaded=True)
    with pytest.raises(SupervisorLogsError) as exc_info:
        await async_fetch_supervisor_logs(hass.as_hass(), "core", client=client)
    assert exc_info.value.code == "supervisor_error"
    assert "CANARY_EXC_PW" not in exc_info.value.message
