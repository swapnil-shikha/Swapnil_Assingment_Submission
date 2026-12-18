"""Single source of truth for identity, privacy, projections, and scheduling rules."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from app.store import DataStore

VALID_ROLES = frozenset({"teen", "parent", "coach"})
VALID_ERROR_CODES = frozenset(
    {"forbidden", "not_found", "invalid_request", "needs_clarification"}
)
MAX_RESCHEDULES_PER_MONTH = 3
MIN_NOTICE_HOURS = 12
WINTER_BREAK_START = (12, 30)  # Dec 30 inclusive
WINTER_BREAK_END = (1, 3)  # Jan 3 inclusive
SESSION_EARLIEST_HOUR = 7
SESSION_LATEST_END_HOUR = 22


class ToolError(Exception):
    """Domain error mapped cleanly into the API {ok: false, error: ...} envelope."""

    def __init__(self, code: str, message: str) -> None:
        if code not in VALID_ERROR_CODES:
            raise ValueError(f"Unsupported error code: {code}")
        super().__init__(message)
        self.code = code
        self.message = message


def authenticate_caller(
    store: DataStore, caller_id: Any, role: Any
) -> tuple[str, str, set[str]]:
    """Validate caller_id + role and return (normalized_caller_id, role, allowed_student_ids)."""
    if not isinstance(role, str) or role.strip().lower() not in VALID_ROLES:
        raise ToolError(
            "invalid_request",
            "Field 'role' must be one of: 'teen', 'parent', 'coach'.",
        )
    norm_role = role.strip().lower()

    if not isinstance(caller_id, str) or not caller_id.strip():
        raise ToolError("invalid_request", "Field 'caller_id' must be a non-empty string.")
    norm_id = caller_id.strip().upper()

    if norm_role == "teen":
        if norm_id not in store.students:
            raise ToolError(
                "forbidden",
                f"Caller '{norm_id}' is not recognized for role 'teen'.",
            )
        return norm_id, norm_role, {norm_id}

    if norm_role == "parent":
        parent = store.parents.get(norm_id)
        if parent is None:
            raise ToolError(
                "forbidden",
                f"Caller '{norm_id}' is not recognized for role 'parent'.",
            )
        return norm_id, norm_role, set(parent["student_ids"])

    coach = store.coaches.get(norm_id)
    if coach is None:
        raise ToolError(
            "forbidden",
            f"Caller '{norm_id}' is not recognized for role 'coach'.",
        )
    return norm_id, norm_role, set(coach["student_ids"])


def authorize_student(
    store: DataStore,
    caller_id: str,
    allowed_student_ids: set[str],
    raw_student_id: Any,
) -> dict[str, Any]:
    """Validate student_id, handle ambiguous targets, and enforce student access control."""
    if raw_student_id is None or (
        isinstance(raw_student_id, str) and not raw_student_id.strip()
    ):
        if len(allowed_student_ids) > 1:
            raise ToolError(
                "needs_clarification",
                "Multiple students are linked to your account. Please specify 'student_id' "
                "(call list_students to check the available student IDs).",
            )
        raise ToolError("invalid_request", "Missing required argument 'student_id'.")

    if not isinstance(raw_student_id, str):
        raise ToolError("invalid_request", "Argument 'student_id' must be a string.")

    sid = raw_student_id.strip().upper()
    if sid not in store.students:
        # Check whether the caller passed a name that ambiguously matches multiple of *their* students.
        q = " ".join(raw_student_id.strip().lower().split())
        matches = [
            store.students[aid]["student_id"]
            for aid in sorted(allowed_student_ids)
            if aid in store.students and q in store.students[aid]["name"].lower()
        ]
        if len(matches) > 1:
            raise ToolError(
                "needs_clarification",
                f"'{raw_student_id.strip()}' matches multiple authorized students "
                f"({', '.join(matches)}). Please provide the exact student_id.",
            )
        raise ToolError("not_found", f"Student '{sid}' was not found.")

    if sid not in allowed_student_ids:
        raise ToolError(
            "forbidden",
            f"Caller '{caller_id}' is not authorized to access student '{sid}'.",
        )

    return store.students[sid]


def authorize_session(
    store: DataStore,
    caller_id: str,
    allowed_student_ids: set[str],
    raw_session_id: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Look up session_id and verify caller is authorized for the session's student."""
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise ToolError(
            "invalid_request", "Missing or invalid required argument 'session_id'."
        )
    sess_id = raw_session_id.strip().upper()
    session = store.sessions_by_id.get(sess_id)
    if session is None:
        raise ToolError("not_found", f"Session '{sess_id}' was not found.")

    student_id = session["student_id"]
    if student_id not in allowed_student_ids:
        # Deliberately omit which student owns the session to prevent data leakage.
        raise ToolError(
            "forbidden",
            f"Caller '{caller_id}' is not authorized to access session '{sess_id}'.",
        )

    return session, store.students[student_id]


def visible_faqs(store: DataStore, role: str) -> list[dict[str, Any]]:
    """Restrict internal FAQs to coaches; teens and parents only see audience='all'."""
    if role == "coach":
        return list(store.active_faqs)
    return [f for f in store.active_faqs if f.get("audience") == "all"]


def _is_winter_break(day: date) -> bool:
    month_day = (day.month, day.day)
    return month_day >= WINTER_BREAK_START or month_day <= WINTER_BREAK_END


def _parse_new_datetime(raw: Any, store: DataStore) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(
            "invalid_request", "Missing or invalid required argument 'new_datetime'."
        )
    text = raw.strip()
    # Require a time component (reject bare dates like '2026-12-28').
    if "T" not in text and " " not in text:
        raise ToolError(
            "invalid_request",
            "Argument 'new_datetime' must include both date and time in ISO-8601 format "
            "(e.g. '2026-12-28T17:30:00+05:30').",
        )
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ToolError(
            "invalid_request",
            f"Invalid ISO-8601 datetime for 'new_datetime': {text!r}.",
        ) from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=store.tz)
    return dt.astimezone(store.tz)


def validate_reschedule(
    store: DataStore,
    session: dict[str, Any],
    student: dict[str, Any],
    new_datetime_raw: Any,
) -> datetime:
    """Enforce all operational, policy, blackout, quota, and conflict rules for rescheduling."""
    if student["status"] != "active":
        raise ToolError(
            "invalid_request",
            f"Cannot reschedule session: student '{student['student_id']}' is currently "
            f"{student['status']}. Ask the coach to unpause the programme first.",
        )

    if session["status"] == "cancelled":
        raise ToolError("invalid_request", "Cannot reschedule a cancelled session.")

    if session["status"] != "scheduled" or session["start_dt"] <= store.now:
        raise ToolError(
            "invalid_request",
            "Cannot reschedule a session that has already taken place or passed.",
        )

    if (session["start_dt"] - store.now) < timedelta(hours=MIN_NOTICE_HOURS):
        raise ToolError(
            "invalid_request",
            f"Sessions require at least {MIN_NOTICE_HOURS} hours' notice to reschedule.",
        )

    new_dt = _parse_new_datetime(new_datetime_raw, store)

    if new_dt <= store.now:
        raise ToolError(
            "invalid_request",
            "The new session time must be in the future.",
        )

    if (new_dt - store.now) < timedelta(hours=MIN_NOTICE_HOURS):
        raise ToolError(
            "invalid_request",
            f"The new session time must be at least {MIN_NOTICE_HOURS} hours from now.",
        )

    if new_dt == session["start_dt"]:
        raise ToolError(
            "invalid_request",
            "The new session time is the same as the currently scheduled time.",
        )

    if _is_winter_break(new_dt.date()):
        raise ToolError(
            "invalid_request",
            "No sessions can be scheduled during the winter break (30 December to 3 January).",
        )

    duration = timedelta(minutes=session["duration_min"])
    new_end = new_dt + duration
    latest_end = new_dt.replace(
        hour=SESSION_LATEST_END_HOUR, minute=0, second=0, microsecond=0
    )
    if new_dt.hour < SESSION_EARLIEST_HOUR or new_end > latest_end:
        raise ToolError(
            "invalid_request",
            f"Sessions must start at or after {SESSION_EARLIEST_HOUR:02d}:00 IST and finish "
            f"by {SESSION_LATEST_END_HOUR:02d}:00 IST.",
        )

    month_key = (student["student_id"], store.now.strftime("%Y-%m"))
    used = store.reschedule_counts.get(month_key, 0)
    if used >= MAX_RESCHEDULES_PER_MONTH:
        raise ToolError(
            "invalid_request",
            f"Student '{student['student_id']}' has already reached the limit of "
            f"{MAX_RESCHEDULES_PER_MONTH} reschedules this month.",
        )

    for other in store.sessions:
        if other["session_id"] == session["session_id"]:
            continue
        if other["status"] != "scheduled":
            continue
        other_start = other["start_dt"]
        other_end = other_start + timedelta(minutes=other["duration_min"])
        if not (new_dt < other_end and other_start < new_end):
            continue

        if other["student_id"] == session["student_id"]:
            raise ToolError(
                "invalid_request",
                f"Student '{student['student_id']}' already has another session scheduled at that time.",
            )
        if other["mentor_id"] == session["mentor_id"]:
            # Do not reveal which other student holds the conflicting slot.
            raise ToolError(
                "invalid_request",
                "The assigned mentor is unavailable at the requested time due to a scheduling conflict.",
            )

    return new_dt


def validate_date_param(raw: Any, field_name: str) -> date | None:
    """Parse an optional YYYY-MM-DD date parameter strictly."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw.strip()):
        raise ToolError(
            "invalid_request",
            f"Argument '{field_name}' must be a valid date in YYYY-MM-DD format.",
        )
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise ToolError(
            "invalid_request",
            f"Argument '{field_name}' is not a valid calendar date: {raw!r}.",
        ) from exc


def validate_non_empty_str(raw: Any, field_name: str) -> str:
    """Validate that a required string parameter is present and non-empty."""
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(
            "invalid_request",
            f"Argument '{field_name}' must be a non-empty string.",
        )
    return raw.strip()


def reject_unknown_args(args: dict[str, Any], allowed_keys: set[str]) -> None:
    """Reject undocumented argument keys so typos or spoofed fields never pass silently."""
    unknown = sorted(set(args.keys()) - allowed_keys)
    if unknown:
        raise ToolError(
            "invalid_request",
            f"Unexpected argument(s): {', '.join(unknown)}. Check GET /tools for schema.",
        )


# --- Privacy-preserving output projections matching sample_calls.json ---


def project_student(student: dict[str, Any]) -> dict[str, Any]:
    """Return safe student fields (excludes phone and parent_ids)."""
    return {
        "student_id": student["student_id"],
        "name": student["name"],
        "grade": student["grade"],
        "coach_id": student["coach_id"],
        "status": student["status"],
    }


def project_session(session: dict[str, Any]) -> dict[str, Any]:
    """Return safe session fields (never includes internal_note or mentor_id)."""
    return {
        "session_id": session["session_id"],
        "student_id": session["student_id"],
        "type": session["type"],
        "mentor_name": session["mentor_name"],
        "start": session["start"],
        "duration_min": session["duration_min"],
        "status": session["status"],
        "summary": session["summary"],
    }


def project_progress(entry: dict[str, Any]) -> dict[str, Any]:
    """Return safe progress log fields (excludes logged_by)."""
    return {
        "log_id": entry["log_id"],
        "student_id": entry["student_id"],
        "date": entry["date"],
        "text": entry["text"],
    }


def project_faq(faq: dict[str, Any]) -> dict[str, Any]:
    """Return public FAQ projection matching sample_calls.json."""
    return {
        "faq_id": faq["faq_id"],
        "question": faq["question"],
        "answer": faq["answer"],
        "updated_at": faq["updated_at"],
    }
