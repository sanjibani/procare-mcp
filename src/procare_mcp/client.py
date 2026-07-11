"""Async HTTP client for Procare.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **OAuth 2 ``client_credentials`` flow** with proactive refresh, asyncio lock
  to serialize refresh across concurrent requests.
- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.

Procare API quirk: the public base URL is per-tenant
(``https://<subdomain>.procareconnect.com``). The base URL is configurable
via the ``PROCARE_BASE_URL`` env var. The OAuth endpoint and the rest of
the API share the same base.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from typing import Any, cast
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    ProcareAPIError,
    ProcareAuthError,
    ProcareConnectionError,
    ProcareError,
    ProcareNotFoundError,
    ProcareRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://api.procareconnect.com"
DEFAULT_TIMEOUT = 30.0
API_PATH_PREFIX = "/api/v1"

# Connection pool sizing — httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# Procare returns access_token with expires_in=7200 (2h). Refresh proactively
# 5 min before expiry to avoid a 401 storm on the first request after rotation.
OAUTH_EXPIRY_BUFFER_S = 300
# In tests we never want the proactive refresh path to fire — set a large
# threshold by stubbing ``time.monotonic`` or the ``_expires_at`` attribute.


# --- HTTP status -> exception dispatch -------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.


from collections.abc import Callable  # noqa: E402  (placed here for top-down readability)


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"Procare resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"Procare rejected the request (HTTP {r.status_code}). "
        "Check PROCARE_CLIENT_ID and PROCARE_CLIENT_SECRET, and that your "
        "subdomain is correct (PROCARE_BASE_URL)."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "Procare rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"Procare server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[ProcareError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, ProcareNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), ProcareAuthError, _msg_auth),
    (lambda c: c == 429, ProcareRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, ProcareAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class ProcareClient:
    """Async client for the Procare Connect REST API.

    Authenticates via OAuth 2 ``client_credentials`` and caches the access
    token in-memory until ~5 min before expiry, then refreshes proactively.
    All tool methods acquire a fresh token through ``_ensure_fresh_token`` so
    callers never see a 401 from token expiry.

    Usage::

        async with ProcareClient() as client:
            schools = await client.list_schools()

    Auth is resolved from env (or constructor args)::

        PROCARE_BASE_URL=https://mycenter.procareconnect.com
        PROCARE_CLIENT_ID=...
        PROCARE_CLIENT_SECRET=...
    """

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        base_url = base_url or os.environ.get("PROCARE_BASE_URL") or DEFAULT_BASE_URL
        client_id = client_id or os.environ.get("PROCARE_CLIENT_ID")
        client_secret = client_secret or os.environ.get("PROCARE_CLIENT_SECRET")

        if not client_id or not client_secret:
            raise ProcareAuthError(
                "Procare credentials missing. Set PROCARE_CLIENT_ID and "
                "PROCARE_CLIENT_SECRET (obtain from your Procare account "
                "admin or partner team)."
            )

        self._client_id: str = client_id
        self._client_secret: str = client_secret
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # OAuth state — populated on first request via _ensure_fresh_token.
        self._access_token: str | None = None
        self._expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"procare_mcp/{__version__}",
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> ProcareClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- OAuth token management ----------------------------------------------

    async def _ensure_fresh_token(self) -> str:
        """Return a bearer token, refreshing proactively.

        Concurrent-safe: a single refresh wins, others wait on the lock and
        pick up the freshly-minted token.
        """
        # Fast path: token still valid past the buffer window.
        if self._is_token_fresh():
            assert self._access_token is not None
            return self._access_token

        async with self._token_lock:
            # Re-check under the lock - another coroutine may have just refreshed.
            if self._is_token_fresh():
                assert self._access_token is not None
                return self._access_token
            await self._fetch_token()
            assert self._access_token is not None
            return self._access_token

    def _is_token_fresh(self) -> bool:
        """True if we have a token that's still valid past the safety buffer."""
        return (
            self._access_token is not None
            and time.monotonic() < self._expires_at - OAUTH_EXPIRY_BUFFER_S
        )

    async def _fetch_token(self) -> None:
        """POST /api/v1/authorize (client_credentials) and store the token."""
        # Form-encoded body per OAuth2 spec (RFC 6749 4.4).
        body = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        log.info("oauth.token.fetch.start")
        try:
            response = await self._client.post(
                f"{API_PATH_PREFIX}/authorize",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as exc:
            raise ProcareConnectionError(
                f"Network failure talking to Procare /authorize: {exc}",
            ) from exc

        if response.status_code != 200:
            # Surface 401/403/5xx as typed exceptions; include the raw body for debugging.
            try:
                self._raise_for_status(response)
            except ProcareError as exc:
                exc_str = str(exc)
                raise ProcareAuthError(
                    f"Procare rejected the OAuth handshake ({exc_str}). "
                    "Verify PROCARE_CLIENT_ID / PROCARE_CLIENT_SECRET and "
                    "that your Procare account has API access enabled."
                ) from exc
            # _raise_for_status always raises on non-2xx, so this is unreachable.
            # The assert keeps mypy strict-mode happy.
            raise AssertionError("unreachable: _raise_for_status did not raise")

        try:
            payload = response.json()
        except ValueError as exc:
            raise ProcareAuthError(
                f"Procare /authorize returned non-JSON body: {response.text[:200]!r}"
            ) from exc

        token = payload.get("access_token")
        expires_in = payload.get("expires_in", 3600)
        if not token:
            raise ProcareAuthError(f"Procare /authorize response missing access_token: {payload!r}")

        self._access_token = str(token)
        # expires_in is a seconds count from now (RFC 6749).
        self._expires_at = time.monotonic() + float(expires_in)
        log.info(
            "oauth.token.fetch.success",
            expires_in=expires_in,
            expires_at=round(self._expires_at, 0),
        )

    # --- Request execution ----------------------------------------------------

    def _build_url(
        self,
        path: str,
        params: dict[str, Any] | None,
    ) -> str:
        """Compose full URL with regular params."""
        if not params:
            return f"{API_PATH_PREFIX}{path}"
        # Drop None values; urlencode handles the rest.
        clean = {k: str(v) for k, v in params.items() if v is not None}
        query = urlencode(clean, doseq=True)
        return f"{API_PATH_PREFIX}{path}?{query}" if query else f"{API_PATH_PREFIX}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors.

        Automatically refreshes the OAuth token if it's missing or near
        expiry. On 401 it re-mints a token once and retries the request.
        """
        url_path = self._build_url(path, params)
        full_url = f"{self._base_url}{url_path}"

        token = await self._ensure_fresh_token()
        last_exc: ProcareError | None = None
        did_retry_after_401 = False

        for attempt in range(self._max_retries + 1):
            headers = {"Authorization": f"Bearer {token}"}
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info("request.start", method=method, path=url_path, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.request(method, full_url, json=json, headers=headers)
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    method=method,
                    path=url_path,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise ProcareConnectionError(
                    f"Network failure calling Procare {method} {url_path}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                method=method,
                path=url_path,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            # Single 401 retry: the cached token may have been revoked server-side.
            if response.status_code == 401 and not did_retry_after_401:
                did_retry_after_401 = True
                log.warning("request.token_invalid_force_refresh")
                async with self._token_lock:
                    self._access_token = None
                    self._expires_at = 0.0
                token = await self._ensure_fresh_token()
                continue

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    method=method,
                    path=url_path,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return text

            try:
                self._raise_for_status(response)
            except ProcareRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (ProcareAPIError, ProcareAuthError, ProcareNotFoundError):
                raise
            except ProcareError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is ProcareRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise ProcareAPIError(
            f"Procare returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ========================================================================
    # Resource methods
    # ========================================================================
    #
    # One method per API endpoint, grouped by resource. All read-only for
    # the v0.1 cut — write tools (create/update) deliberately left out
    # until the upstream docs expose a stable contract.
    #
    # For list endpoints, add a thin wrapper that returns the raw list. Add
    # an iter_<resource>() async generator if/when pagination appears.

    # --- Schools --------------------------------------------------------------

    async def list_schools(self) -> list[dict[str, Any]]:
        """List all schools accessible to the enterprise account.

        Returns the raw ``schools`` array. Each school is a dict with id,
        name, address, phone, etc. (shape per Procare API).
        """
        result = await self._request("GET", "/schools")
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "schools" in result:
            return list(result["schools"])
        return []

    async def get_school(self, school_id: str) -> dict[str, Any]:
        """Fetch a single school by id."""
        return cast("dict[str, Any]", await self._request("GET", f"/schools/{school_id}"))

    # --- Children -------------------------------------------------------------

    async def list_children(
        self,
        *,
        school_id: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[dict[str, Any]]:
        """List children, optionally filtered by school.

        Args:
            school_id: restrict to a single school within the enterprise.
            limit: max records to return.
            offset: skip N records (for pagination).
        """
        result = await self._request(
            "GET",
            "/children",
            params={
                "school_id": school_id,
                "limit": limit,
                "offset": offset,
            },
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "children" in result:
            return list(result["children"])
        return []

    async def get_child(self, child_id: str) -> dict[str, Any]:
        """Fetch a single child by id."""
        return cast("dict[str, Any]", await self._request("GET", f"/children/{child_id}"))

    # --- Families -------------------------------------------------------------

    async def list_families(
        self,
        *,
        school_id: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[dict[str, Any]]:
        """List families (households), optionally filtered by school."""
        result = await self._request(
            "GET",
            "/families",
            params={
                "school_id": school_id,
                "limit": limit,
                "offset": offset,
            },
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "families" in result:
            return list(result["families"])
        return []

    async def get_family(self, family_id: str) -> dict[str, Any]:
        """Fetch a single family by id (with guardians, children, contacts)."""
        return cast("dict[str, Any]", await self._request("GET", f"/families/{family_id}"))

    # --- Attendance -----------------------------------------------------------

    async def list_attendance(
        self,
        *,
        school_id: str | None = None,
        child_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """List attendance records.

        Args:
            school_id: restrict to a single school.
            child_id: restrict to a single child.
            date_from: ISO date ``YYYY-MM-DD`` (inclusive).
            date_to: ISO date ``YYYY-MM-DD`` (inclusive).
            limit: max records.
        """
        result = await self._request(
            "GET",
            "/attendance",
            params={
                "school_id": school_id,
                "child_id": child_id,
                "date_from": date_from,
                "date_to": date_to,
                "limit": limit,
            },
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "attendance" in result:
            return list(result["attendance"])
        return []

    # --- Programs / Registrations ---------------------------------------------

    async def list_programs(
        self,
        *,
        school_id: str | None = None,
        active: bool | None = None,
    ) -> list[dict[str, Any]]:
        """List programs (camps, after-school, summer, etc.)."""
        result = await self._request(
            "GET",
            "/programs",
            params={"school_id": school_id, "active": active},
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "programs" in result:
            return list(result["programs"])
        return []

    async def get_program(self, program_id: str) -> dict[str, Any]:
        """Fetch a single program by id."""
        return cast("dict[str, Any]", await self._request("GET", f"/programs/{program_id}"))

    async def list_registrations(
        self,
        *,
        program_id: str | None = None,
        child_id: str | None = None,
        school_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """List registrations (enrollments) in programs.

        Args:
            program_id: restrict to one program.
            child_id: restrict to one child.
            school_id: restrict to one school.
            limit: max records.
        """
        result = await self._request(
            "GET",
            "/registrations",
            params={
                "program_id": program_id,
                "child_id": child_id,
                "school_id": school_id,
                "limit": limit,
            },
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "registrations" in result:
            return list(result["registrations"])
        return []

    # --- Payments -------------------------------------------------------------

    async def list_payments(
        self,
        *,
        family_id: str | None = None,
        school_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """List payments / invoices.

        Args:
            family_id: restrict to one family.
            school_id: restrict to one school.
            date_from / date_to: ISO dates for the payment window.
            limit: max records.
        """
        result = await self._request(
            "GET",
            "/payments",
            params={
                "family_id": family_id,
                "school_id": school_id,
                "date_from": date_from,
                "date_to": date_to,
                "limit": limit,
            },
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "payments" in result:
            return list(result["payments"])
        return []

    # --- Staff ----------------------------------------------------------------

    async def list_staff(
        self,
        *,
        school_id: str | None = None,
        active: bool | None = None,
    ) -> list[dict[str, Any]]:
        """List staff members, optionally filtered by school / active flag."""
        result = await self._request(
            "GET",
            "/staff",
            params={"school_id": school_id, "active": active},
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "staff" in result:
            return list(result["staff"])
        return []

    async def get_staff_member(self, staff_id: str) -> dict[str, Any]:
        """Fetch a single staff member by id."""
        return cast("dict[str, Any]", await self._request("GET", f"/staff/{staff_id}"))

    # --- Classrooms -----------------------------------------------------------

    async def list_classrooms(
        self,
        *,
        school_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List classrooms, optionally filtered by school."""
        result = await self._request(
            "GET",
            "/classrooms",
            params={"school_id": school_id},
        )
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "classrooms" in result:
            return list(result["classrooms"])
        return []

    async def get_classroom(self, classroom_id: str) -> dict[str, Any]:
        """Fetch a single classroom by id."""
        return cast("dict[str, Any]", await self._request("GET", f"/classrooms/{classroom_id}"))
