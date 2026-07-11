"""procare_mcp MCP server.

Exposes the Procare Connect REST API as MCP tools so Claude / Cursor / any
MCP client can read children, families, attendance, programs, registrations,
payments, staff, and classrooms from a childcare center's Procare account.

Quick start::

    pip install -e .
    export PROCARE_BASE_URL=https://<your-subdomain>.procareconnect.com
    export PROCARE_CLIENT_ID=...
    export PROCARE_CLIENT_SECRET=...
    procare_mcp
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import ProcareClient
from .exceptions import (
    ProcareAPIError,
    ProcareAuthError,
    ProcareConnectionError,
    ProcareError,
    ProcareNotFoundError,
    ProcareRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any Procare error as a human-readable MCP tool response.

    Note: in practice the server uses bare ``raise`` inside each tool so
    FastMCP sets ``isError=true`` on the wire. This helper is still useful
    for tests and for the rare case where a tool chooses to surface an
    error-shaped payload instead of raising (e.g. partial-success searches).
    """
    if isinstance(e, ProcareAuthError):
        return (
            "Authentication failed against Procare. Check "
            "PROCARE_CLIENT_ID, PROCARE_CLIENT_SECRET, and PROCARE_BASE_URL. "
            f"Details: {e}"
        )
    if isinstance(e, ProcareNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, ProcareRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"Procare rate limit hit.{wait} Slow down."
    if isinstance(e, ProcareConnectionError):
        return f"Network failure talking to Procare: {e}"
    if isinstance(e, ProcareAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"Procare API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, ProcareError):
        return f"Procare error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


INSTRUCTIONS = (
    "Tools for Procare — the leading child care management platform used by "
    "30,000+ daycare centers, preschools, and before/after-school programs. "
    "Read schools, families, children, attendance, programs, registrations, "
    "payments, staff, and classrooms. "
    "Auth: OAuth 2 client_credentials against the tenant-specific base URL "
    "(PROCARE_BASE_URL). Tokens last 2h and are refreshed proactively. "
    "If a tool returns ProcareAuthError, check PROCARE_BASE_URL points to "
    "your center's subdomain (e.g. https://mycenter.procareconnect.com) "
    "and that PROCARE_CLIENT_ID / PROCARE_CLIENT_SECRET are valid."
)


mcp = FastMCP("procare_mcp", instructions=INSTRUCTIONS)


def _client() -> ProcareClient:
    return ProcareClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work. Calls list_schools (the cheapest read).

    If this fails with ProcareAuthError, check PROCARE_BASE_URL (must be your
    tenant subdomain, e.g. https://mycenter.procareconnect.com) and that
    PROCARE_CLIENT_ID / PROCARE_CLIENT_SECRET are correct.

    Example: call with no arguments to run a smoke test.
    """
    with audit_tool_call("health_check", {}) as audit:
        try:
            schools = await _client().list_schools()
        except ProcareError:
            # Re-raise so FastMCP sets isError=true on the wire response.
            # Returning the error string (OLD pattern) makes the agent
            # retry indefinitely because it can't tell the tool failed.
            raise
        out = _json({"status": "ok", "school_count": len(schools)})
        audit.set_result(out)
        return out


# --- Schools ---------------------------------------------------------------


@mcp.tool()
async def list_schools() -> str:
    """List all schools/locations accessible to the enterprise account.

    Use when: "what schools are on our Procare account?" or "what
    center IDs do I have access to?" before calling per-school tools.

    Example: returns ``[{"id": "...", "name": "...", ...}, ...]``.
    """
    with audit_tool_call("list_schools", {}) as audit:
        try:
            schools = await _client().list_schools()
        except ProcareError:
            raise
        out = _json(schools)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_school(school_id: str) -> str:
    """Fetch a single school by id (name, address, phone, hours, etc.).

    Use when: "what's the address of school 1234?" or "what are the hours
    for our downtown location?"

    Example: school_id="abc-123" returns ``{"id": "abc-123", "name": "..."}``.
    """
    with audit_tool_call("get_school", {"school_id": school_id}) as audit:
        try:
            school = await _client().get_school(school_id)
        except ProcareError:
            raise
        out = _json(school)
        audit.set_result(out)
        return out


# --- Children --------------------------------------------------------------


@mcp.tool()
async def list_children(
    school_id: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """List children enrolled, optionally filtered by school.

    Use when: "show me all children at school 1234" or "list the next 50
    children across all schools." Combine with ``offset`` for pagination.

    Args:
        school_id: restrict to one school within the enterprise account.
        limit: max records to return (server-side cap applies).
        offset: skip N records for pagination.

    Example: list_children(school_id="abc-123", limit=20) returns
    ``[{"id": "...", "first_name": "...", "last_name": "...", ...}, ...]``.
    """
    with audit_tool_call(
        "list_children",
        {"school_id": school_id, "limit": limit, "offset": offset},
    ) as audit:
        try:
            children = await _client().list_children(
                school_id=school_id, limit=limit, offset=offset
            )
        except ProcareError:
            raise
        out = _json(children)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_child(child_id: str) -> str:
    """Fetch a single child by id (full record: allergies, schedule, etc.).

    Use when: "what are the allergies for child X?" or "show me the
    enrollment record for this child."

    Example: child_id="kid-789" returns ``{"id": "kid-789", "first_name":
    "...", "allergies": [...], "schedule": {...}, ...}``.
    """
    with audit_tool_call("get_child", {"child_id": child_id}) as audit:
        try:
            child = await _client().get_child(child_id)
        except ProcareError:
            raise
        out = _json(child)
        audit.set_result(out)
        return out


# --- Families --------------------------------------------------------------


@mcp.tool()
async def list_families(
    school_id: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """List families (households), optionally filtered by school.

    Use when: "show me all families at school 1234" or "how many active
    households are on our books?"

    Args:
        school_id: restrict to one school.
        limit: max records.
        offset: skip N records for pagination.
    """
    with audit_tool_call(
        "list_families",
        {"school_id": school_id, "limit": limit, "offset": offset},
    ) as audit:
        try:
            families = await _client().list_families(
                school_id=school_id, limit=limit, offset=offset
            )
        except ProcareError:
            raise
        out = _json(families)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_family(family_id: str) -> str:
    """Fetch a single family by id (guardians, children, contacts, balance).

    Use when: "what's the balance on family 555?" or "show me the guardians
    + emergency contacts for this household."

    Example: family_id="fam-555" returns ``{"id": "fam-555", "guardians":
    [...], "children": [...], "balance_cents": ...}``.
    """
    with audit_tool_call("get_family", {"family_id": family_id}) as audit:
        try:
            family = await _client().get_family(family_id)
        except ProcareError:
            raise
        out = _json(family)
        audit.set_result(out)
        return out


# --- Attendance ------------------------------------------------------------


@mcp.tool()
async def list_attendance(
    school_id: str | None = None,
    child_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int | None = None,
) -> str:
    """List attendance records, filterable by school / child / date range.

    Use when: "who was absent on Monday at school 1234?" or "give me the
    full attendance log for child X over the last 30 days."

    Args:
        school_id: restrict to one school.
        child_id: restrict to one child.
        date_from: ISO date ``YYYY-MM-DD`` (inclusive).
        date_to: ISO date ``YYYY-MM-DD`` (inclusive).
        limit: max records.
    """
    with audit_tool_call(
        "list_attendance",
        {
            "school_id": school_id,
            "child_id": child_id,
            "date_from": date_from,
            "date_to": date_to,
            "limit": limit,
        },
    ) as audit:
        try:
            attendance = await _client().list_attendance(
                school_id=school_id,
                child_id=child_id,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
            )
        except ProcareError:
            raise
        out = _json(attendance)
        audit.set_result(out)
        return out


# --- Programs / Registrations ---------------------------------------------


@mcp.tool()
async def list_programs(
    school_id: str | None = None,
    active: bool | None = None,
) -> str:
    """List programs (camps, preschool, after-school, summer).

    Use when: "what programs do we currently offer?" or "show me the
    active summer programs at school 1234."

    Args:
        school_id: restrict to one school.
        active: filter by active flag (True / False / None = all).
    """
    with audit_tool_call("list_programs", {"school_id": school_id, "active": active}) as audit:
        try:
            programs = await _client().list_programs(school_id=school_id, active=active)
        except ProcareError:
            raise
        out = _json(programs)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_program(program_id: str) -> str:
    """Fetch a single program by id (description, schedule, capacity, fee).

    Use when: "what's the capacity and weekly fee for program 7777?"
    """
    with audit_tool_call("get_program", {"program_id": program_id}) as audit:
        try:
            program = await _client().get_program(program_id)
        except ProcareError:
            raise
        out = _json(program)
        audit.set_result(out)
        return out


@mcp.tool()
async def list_registrations(
    program_id: str | None = None,
    child_id: str | None = None,
    school_id: str | None = None,
    limit: int | None = None,
) -> str:
    """List registrations (enrollments), filterable by program / child / school.

    Use when: "who's enrolled in program 7777?" or "what programs is child
    X currently in?" or "how many active registrations does school 1234
    have?"

    Args:
        program_id: restrict to one program.
        child_id: restrict to one child.
        school_id: restrict to one school.
        limit: max records.
    """
    with audit_tool_call(
        "list_registrations",
        {
            "program_id": program_id,
            "child_id": child_id,
            "school_id": school_id,
            "limit": limit,
        },
    ) as audit:
        try:
            regs = await _client().list_registrations(
                program_id=program_id,
                child_id=child_id,
                school_id=school_id,
                limit=limit,
            )
        except ProcareError:
            raise
        out = _json(regs)
        audit.set_result(out)
        return out


# --- Payments --------------------------------------------------------------


@mcp.tool()
async def list_payments(
    family_id: str | None = None,
    school_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int | None = None,
) -> str:
    """List payments / invoices, filterable by family / school / date range.

    Use when: "show me all payments for family 555 in October" or
    "what was our total revenue at school 1234 last month?"

    Args:
        family_id: restrict to one family.
        school_id: restrict to one school.
        date_from: ISO date ``YYYY-MM-DD`` (inclusive).
        date_to: ISO date ``YYYY-MM-DD`` (inclusive).
        limit: max records.
    """
    with audit_tool_call(
        "list_payments",
        {
            "family_id": family_id,
            "school_id": school_id,
            "date_from": date_from,
            "date_to": date_to,
            "limit": limit,
        },
    ) as audit:
        try:
            payments = await _client().list_payments(
                family_id=family_id,
                school_id=school_id,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
            )
        except ProcareError:
            raise
        out = _json(payments)
        audit.set_result(out)
        return out


# --- Staff -----------------------------------------------------------------


@mcp.tool()
async def list_staff(
    school_id: str | None = None,
    active: bool | None = None,
) -> str:
    """List staff members, optionally filtered by school / active flag.

    Use when: "who are the active teachers at school 1234?" or "show me
    all staff across all our schools."
    """
    with audit_tool_call("list_staff", {"school_id": school_id, "active": active}) as audit:
        try:
            staff = await _client().list_staff(school_id=school_id, active=active)
        except ProcareError:
            raise
        out = _json(staff)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_staff_member(staff_id: str) -> str:
    """Fetch a single staff member by id (name, role, classrooms, schedule).

    Use when: "what's the role and classroom assignment for staff 222?"
    """
    with audit_tool_call("get_staff_member", {"staff_id": staff_id}) as audit:
        try:
            staff = await _client().get_staff_member(staff_id)
        except ProcareError:
            raise
        out = _json(staff)
        audit.set_result(out)
        return out


# --- Classrooms ------------------------------------------------------------


@mcp.tool()
async def list_classrooms(school_id: str | None = None) -> str:
    """List classrooms, optionally filtered by school.

    Use when: "what classrooms do we have at school 1234?"
    """
    with audit_tool_call("list_classrooms", {"school_id": school_id}) as audit:
        try:
            rooms = await _client().list_classrooms(school_id=school_id)
        except ProcareError:
            raise
        out = _json(rooms)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_classroom(classroom_id: str) -> str:
    """Fetch a single classroom by id (capacity, age range, lead teacher).

    Use when: "what's the capacity and age range for classroom 33?"
    """
    with audit_tool_call("get_classroom", {"classroom_id": classroom_id}) as audit:
        try:
            room = await _client().get_classroom(classroom_id)
        except ProcareError:
            raise
        out = _json(room)
        audit.set_result(out)
        return out


# --- Entrypoint ------------------------------------------------------------


def main() -> None:
    try:
        mcp.run()
    except ProcareAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
