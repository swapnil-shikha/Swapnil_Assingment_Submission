"""Tool catalog and JSON Schemas exposed via GET /tools for LLM tool selection."""

from __future__ import annotations

from typing import Any

ERROR_CODES_GUIDE: dict[str, str] = {
    "forbidden": (
        "The authenticated caller (caller_id + role) is not allowed to view or act on "
        "this student or session. Do not retry with different parameters and do not guess "
        "or disclose information about other students."
    ),
    "not_found": (
        "The requested student_id, session_id, or resource (for example, a newly joined "
        "student's roadmap that has not been created yet) does not exist in the dataset. "
        "Report that the record is not available rather than inventing an answer."
    ),
    "invalid_request": (
        "Missing/malformed arguments or a business-rule violation (for example: invalid "
        "date format, rescheduling a past/cancelled session or paused student, <12 hours "
        "notice, winter break 30 Dec–3 Jan, >3 reschedules in a month, or a mentor/student "
        "scheduling conflict). Explain the exact rule from error.message to the user."
    ),
    "needs_clarification": (
        "The caller has access to multiple students (e.g., a parent with two children or "
        "a coach with multiple students sharing a first name) and the target student is "
        "ambiguous. Call list_students first or ask the user which student they mean."
    ),
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_students",
        "description": (
            "List the students that the authenticated caller is permitted to view and act for "
            "(themselves for a teen, their linked children for a parent, or their assigned "
            "students for a coach). Call this FIRST whenever you need a student_id or when "
            "a caller refers to a student by first name (multiple students may share a name). "
            "Optionally filter authorized students by partial or full name (case-insensitive). "
            "Errors: 'invalid_request' if name is not a string; 'forbidden' if caller_id/role "
            "is invalid."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": (
                        "Optional partial or full student name filter (case-insensitive, "
                        "whitespace-trimmed), e.g. 'Aarav' or 'Kabir Sethi'."
                    ),
                }
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_roadmap",
        "description": (
            "Fetch a student's personal roadmap of goals and milestones (with status: "
            "'done', 'in_progress', or 'not_started', plus due dates). Use when asked about "
            "goals, milestones, or what work remains. If any newer coach progress log "
            "contradicts an older roadmap snapshot, the reconciled status and warning are "
            "included. Newly joined students may not have a roadmap yet. "
            "Errors: 'forbidden' if caller cannot access student_id; 'not_found' if the "
            "student does not exist or has no roadmap yet; 'needs_clarification' if a "
            "multi-student caller omits student_id; 'invalid_request' if student_id is invalid."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Target student ID, e.g. 'ST001'. Obtain from list_students if unknown.",
                }
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_sessions",
        "description": (
            "List mentor sessions for a student, ordered earliest first in IST (+05:30). "
            "Use status='upcoming' for future scheduled sessions, status='past' for sessions "
            "before the current time, or omit status to see all sessions (including cancelled "
            "ones). Returns only family-safe summaries (internal coach/mentor notes are never "
            "exposed). Call this before reschedule_session to find the session_id and verify "
            "whether it is still scheduled and eligible. "
            "Errors: 'forbidden' if unauthorized; 'not_found' if student does not exist; "
            "'invalid_request' if status is not 'upcoming' or 'past'; 'needs_clarification' if "
            "a multi-student caller omits student_id."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Target student ID, e.g. 'ST001'.",
                },
                "status": {
                    "type": "string",
                    "enum": ["upcoming", "past"],
                    "description": (
                        "Optional filter: 'upcoming' (scheduled sessions at or after now), "
                        "'past' (non-cancelled sessions before now), or omit for all sessions."
                    ),
                },
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_progress",
        "description": (
            "Retrieve dated progress log entries written by the student's coach, sorted "
            "earliest first with normalized YYYY-MM-DD dates. Optionally filter by an "
            "inclusive date range using 'from' and 'to'. Returns an empty list if the student "
            "has no progress entries in that range. "
            "Errors: 'forbidden' if unauthorized; 'not_found' if student does not exist; "
            "'invalid_request' if 'from'/'to' are not valid YYYY-MM-DD dates or from > to; "
            "'needs_clarification' if a multi-student caller omits student_id."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Target student ID, e.g. 'ST012'.",
                },
                "from": {
                    "type": "string",
                    "format": "date",
                    "description": "Optional inclusive start date in YYYY-MM-DD format, e.g. '2026-11-01'.",
                },
                "to": {
                    "type": "string",
                    "format": "date",
                    "description": "Optional inclusive end date in YYYY-MM-DD format, e.g. '2026-12-21'.",
                },
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_faqs",
        "description": (
            "Search Alcovia program FAQs (policies, session length, rescheduling rules, "
            "refunds, workshops, winter break, payments, privacy). Automatically enforces "
            "audience privacy (internal staff FAQs are hidden from teens and parents) and "
            "returns the latest policy when older FAQs were superseded. Returns an empty "
            "results list if no FAQ matches—never guess an answer when results are empty. "
            "Errors: 'invalid_request' if query is empty; 'forbidden' if caller_id/role is invalid."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language question or keywords to search FAQs, e.g. 'how long is a mentor session'.",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reschedule_session",
        "description": (
            "Reschedule an upcoming scheduled mentor session to a new date and time. "
            "Call list_sessions first to obtain session_id and confirm status. Enforces all "
            "programme rules: (1) student must be active (not paused), (2) session must be "
            "scheduled and in the future (not past or cancelled), (3) at least 12 hours' "
            "notice before both the current session and the new time, (4) no sessions during "
            "winter break (30 Dec to 3 Jan inclusive), (5) sessions must run between 07:00 "
            "and 22:00 IST, (6) at most 3 reschedules per student per month, and (7) no "
            "overlap with existing sessions for the same student or mentor. Successful calls "
            "update session state and append to actions_log.jsonl. "
            "Errors: 'forbidden' if unauthorized for the session's student; 'not_found' if "
            "session_id does not exist; 'invalid_request' if any scheduling rule or datetime "
            "format is violated."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "ID of the scheduled session to move, e.g. 'S005'.",
                },
                "new_datetime": {
                    "type": "string",
                    "format": "date-time",
                    "description": (
                        "Target start timestamp in ISO-8601 format (IST +05:30 recommended), "
                        "e.g. '2026-12-28T17:30:00+05:30'. Must include both date and time."
                    ),
                },
            },
            "required": ["session_id", "new_datetime"],
            "additionalProperties": False,
        },
    },
    {
        "name": "escalate_to_coach",
        "description": (
            "Create an actionable follow-up task for the student's assigned coach and log it "
            "to actions_log.jsonl. Use for requests that require human coach action or review "
            "(for example: mentor change, programme pause, refund/billing issue, sensitive "
            "concern, or scheduling help when self-service rescheduling is blocked). The "
            "task is automatically routed to the student's assigned coach. "
            "Errors: 'forbidden' if unauthorized for student_id; 'not_found' if student "
            "does not exist; 'invalid_request' if reason or summary is empty; "
            "'needs_clarification' if a multi-student caller omits student_id."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Target student ID, e.g. 'ST009'.",
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "Short category/reason slug or label, e.g. 'mentor_change', "
                        "'pause_request', 'refund_request', 'scheduling', 'wellbeing', or 'other'."
                    ),
                },
                "summary": {
                    "type": "string",
                    "description": "Clear, concise summary of what happened and what the coach needs to do.",
                },
            },
            "required": ["student_id", "reason", "summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "log_feedback",
        "description": (
            "Record feedback, praise, or a complaint about a workshop, session, mentor, or "
            "programme experience for an authorized student, appending it to actions_log.jsonl. "
            "Use when a student or parent wants to share qualitative feedback rather than "
            "requesting an immediate coach intervention (for urgent/actionable requests, use "
            "escalate_to_coach instead). "
            "Errors: 'forbidden' if unauthorized for student_id; 'not_found' if student "
            "does not exist; 'invalid_request' if text is empty; 'needs_clarification' if a "
            "multi-student caller omits student_id."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Target student ID, e.g. 'ST010'.",
                },
                "text": {
                    "type": "string",
                    "description": "The feedback or complaint text to record.",
                },
            },
            "required": ["student_id", "text"],
            "additionalProperties": False,
        },
    },
]
