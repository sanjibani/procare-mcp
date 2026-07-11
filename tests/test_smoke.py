"""Smoke tests for procare_mcp — no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, headers, params) and the parsed response.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from procare_mcp import (
    ProcareAPIError,
    ProcareAuthError,
    ProcareClient,
    ProcareConnectionError,
    ProcareNotFoundError,
    ProcareRateLimitError,
)
from procare_mcp import server as _procare_mcp_server
from procare_mcp.audit import audit_tool_call
from procare_mcp.server import _format_error, _json

BASE_URL = "https://mycenter.procareconnect.com"


# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCARE_BASE_URL", BASE_URL)
    monkeypatch.setenv("PROCARE_CLIENT_ID", "test-id")
    monkeypatch.setenv("PROCARE_CLIENT_SECRET", "test-secret")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ProcareClient]:
    _env(monkeypatch)
    c = ProcareClient()
    try:
        yield c
    finally:
        await c.aclose()


def _oauth_route(
    respx_mock: respx.MockRouter,
    *,
    access_token: str = "fake-token",
    expires_in: int = 7200,
) -> respx.Route:
    """Set up a respx route for the OAuth handshake."""
    return respx_mock.post(f"{BASE_URL}/api/v1/authorize").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": access_token,
                "token_type": "bearer",
                "expires_in": expires_in,
            },
        )
    )


# --- Client construction --------------------------------------------------


def test_client_missing_credentials_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROCARE_CLIENT_ID", raising=False)
    monkeypatch.delenv("PROCARE_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("PROCARE_BASE_URL", BASE_URL)
    with pytest.raises(ProcareAuthError) as exc_info:
        ProcareClient()
    assert "credentials missing" in str(exc_info.value).lower()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = ProcareClient()
    assert c._client_id == "test-id"
    assert c._client_secret == "test-secret"
    assert c._base_url == BASE_URL


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: ProcareClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- OAuth handshake ------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_oauth_handshake_sends_form_encoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    oauth_route = respx.post(f"{BASE_URL}/api/v1/authorize").mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "tok", "token_type": "bearer", "expires_in": 7200},
        )
    )
    list_route = respx.get(f"{BASE_URL}/api/v1/schools").mock(
        return_value=httpx.Response(200, json=[{"id": "s1", "name": "School 1"}])
    )
    c = ProcareClient()
    try:
        await c.list_schools()
    finally:
        await c.aclose()

    # First call should have been the OAuth handshake (form-encoded).
    assert oauth_route.called
    handshake_request = oauth_route.calls[0].request
    body = handshake_request.content.decode()
    assert "grant_type=client_credentials" in body
    assert "client_id=test-id" in body
    assert "client_secret=test-secret" in body
    content_type = handshake_request.headers.get("content-type", "")
    assert "application/x-www-form-urlencoded" in content_type

    # Second call should have carried the bearer token.
    assert list_route.called
    list_request = list_route.calls[0].request
    assert list_request.headers.get("authorization") == "Bearer tok"


@pytest.mark.asyncio
@respx.mock
async def test_oauth_handshake_failure_raises_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    respx.post(f"{BASE_URL}/api/v1/authorize").mock(
        return_value=httpx.Response(401, text="bad client")
    )
    c = ProcareClient()
    try:
        with pytest.raises(ProcareAuthError) as exc_info:
            await c.list_schools()
        assert "PROCARE_CLIENT_ID" in str(exc_info.value) or "oauth" in str(exc_info.value).lower()
    finally:
        await c.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_oauth_response_missing_access_token_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    respx.post(f"{BASE_URL}/api/v1/authorize").mock(
        return_value=httpx.Response(200, json={"expires_in": 7200})
    )
    c = ProcareClient()
    try:
        with pytest.raises(ProcareAuthError) as exc_info:
            await c.list_schools()
        assert "access_token" in str(exc_info.value)
    finally:
        await c.aclose()


# --- 401 triggers token refresh + retry -----------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_401_on_call_triggers_token_refresh_and_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    _oauth_route(respx, access_token="new-tok")
    # First list_schools call returns 401 (stale token), second returns 200.
    list_route = respx.get(f"{BASE_URL}/api/v1/schools").mock(
        side_effect=[
            httpx.Response(401, text="token revoked"),
            httpx.Response(200, json=[{"id": "s1"}]),
        ]
    )
    c = ProcareClient()
    try:
        schools = await c.list_schools()
    finally:
        await c.aclose()
    assert schools == [{"id": "s1"}]
    assert list_route.call_count == 2
    # Second request should carry the new token.
    assert list_route.calls[1].request.headers.get("authorization") == "Bearer new-tok"


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: ProcareClient) -> None:
    _oauth_route(respx)
    respx.get(f"{BASE_URL}/api/v1/schools/9999").mock(
        return_value=httpx.Response(404, json={"message": "no such school"})
    )
    with pytest.raises(ProcareNotFoundError) as exc_info:
        await client.get_school("9999")
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: ProcareClient) -> None:
    _oauth_route(respx)
    respx.get(f"{BASE_URL}/api/v1/schools").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(ProcareRateLimitError) as exc_info:
        await client.list_schools()
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: ProcareClient) -> None:
    _oauth_route(respx)
    respx.get(f"{BASE_URL}/api/v1/schools").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(ProcareAPIError) as exc_info:
        await client.list_schools()
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: ProcareClient) -> None:
    _oauth_route(respx)
    respx.get(f"{BASE_URL}/api/v1/schools").mock(side_effect=httpx.ConnectError("DNS failure"))
    with pytest.raises(ProcareConnectionError):
        await client.list_schools()


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: ProcareClient) -> None:
    _oauth_route(respx)
    route = respx.get(f"{BASE_URL}/api/v1/schools").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(ProcareRateLimitError):
        await client.list_schools()
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: ProcareClient) -> None:
    _oauth_route(respx)
    route = respx.get(f"{BASE_URL}/api/v1/schools").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json=[{"id": "s1"}]),
        ]
    )
    client._max_retries = 3
    result = await client.list_schools()
    assert result == [{"id": "s1"}]
    assert route.call_count == 3


# --- Resource method coverage ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_schools_extracts_array(client: ProcareClient) -> None:
    _oauth_route(respx)
    respx.get(f"{BASE_URL}/api/v1/schools").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "s1", "name": "Downtown"},
                {"id": "s2", "name": "Westside"},
            ],
        )
    )
    schools = await client.list_schools()
    assert schools == [
        {"id": "s1", "name": "Downtown"},
        {"id": "s2", "name": "Westside"},
    ]


@pytest.mark.asyncio
@respx.mock
async def test_list_children_passes_school_id_filter(client: ProcareClient) -> None:
    _oauth_route(respx)
    route = respx.get(f"{BASE_URL}/api/v1/children").mock(
        return_value=httpx.Response(200, json=[{"id": "k1"}])
    )
    await client.list_children(school_id="abc", limit=10, offset=5)
    sent_url = route.calls[0].request.url
    assert "school_id=abc" in str(sent_url)
    assert "limit=10" in str(sent_url)
    assert "offset=5" in str(sent_url)


@pytest.mark.asyncio
@respx.mock
async def test_list_attendance_passes_date_window(client: ProcareClient) -> None:
    _oauth_route(respx)
    route = respx.get(f"{BASE_URL}/api/v1/attendance").mock(
        return_value=httpx.Response(200, json=[{"id": "a1"}])
    )
    await client.list_attendance(
        school_id="s1",
        child_id="k1",
        date_from="2026-07-01",
        date_to="2026-07-31",
    )
    sent_url = str(route.calls[0].request.url)
    assert "school_id=s1" in sent_url
    assert "child_id=k1" in sent_url
    assert "date_from=2026-07-01" in sent_url
    assert "date_to=2026-07-31" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_list_payments_extracts_dict_envelope(
    client: ProcareClient,
) -> None:
    _oauth_route(respx)
    respx.get(f"{BASE_URL}/api/v1/payments").mock(
        return_value=httpx.Response(200, json={"payments": [{"id": "p1", "amount_cents": 12500}]})
    )
    payments = await client.list_payments(family_id="f1")
    assert payments == [{"id": "p1", "amount_cents": 12500}]


# --- Property-based test for JSON serialization ---------------------------


@given(st.dictionaries(st.text(min_size=1), st.integers() | st.text() | st.booleans(), max_size=10))
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_vars() -> None:
    msg = _format_error(ProcareAuthError("bad"))
    assert "PROCARE_CLIENT_ID" in msg
    assert "PROCARE_BASE_URL" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(ProcareNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(ProcareRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(ProcareConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = ProcareAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content - agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_health_check_tool_error_sets_iserror_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FastMCP must wrap the raised exception -> sets isError=true over the wire."""
    _env(monkeypatch)

    # OAuth handshake succeeds, then the schools call returns 401.
    respx.post(f"{BASE_URL}/api/v1/authorize").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "tok",
                "token_type": "bearer",
                "expires_in": 7200,
            },
        )
    )
    respx.get(f"{BASE_URL}/api/v1/schools").mock(return_value=httpx.Response(401, text=""))

    with pytest.raises(ToolError):
        await _procare_mcp_server.mcp.call_tool("health_check", {})


# --- Audit logger --------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "password": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["password"] == "***REDACTED***"


def test_audit_redacts_client_secret_in_args(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with audit_tool_call(
        "handshake",
        {"grant_type": "client_credentials", "client_secret": "very-secret"},
    ) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["client_secret"] == "***REDACTED***"
