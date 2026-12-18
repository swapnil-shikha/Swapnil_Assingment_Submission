"""Implementations for all 8 Alcovia assistant tools."""

from __future__ import annotations

import copy
import re
from typing import Any, Callable

from app.policy import (
    ToolError,
    authenticate_caller,
    authorize_session,
    authorize_student,
    project_faq,
    project_progress,
    project_session,
    project_student,
    reject_unknown_args,
    validate_date_param,
    validate_non_empty_str,
    validate_reschedule,
    visible_faqs,
)
from app.store import DataStore

STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "get",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "many",
        "my",
        "of",
        "on",
        "or",
        "the",
        "there",
        "their",
        "they",
        "to",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "with",
        "you",
        "your",
    }
)

SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("break", "holiday", "holidays", "vacation", "vacations", "christmas", "december", "january"),
    ("reschedule", "move", "postpone", "shift", "rebook"),
    ("refund", "reimbursement", "money"),
    ("pause", "freeze", "hold", "suspend"),
    ("university", "universities", "college", "colleges"),
    ("sibling", "brother", "sister"),
    ("long", "duration", "minutes", "length"),
    ("payment", "pay", "upi", "card", "cards", "fee", "fees"),
    ("installment", "installments", "instalment", "instalments"),
    ("program", "programme"),
    ("privacy", "protected", "private"),
    ("retention", "renewal"),
    ("sla", "response", "acknowledge", "acknowledged"),
    ("workshop", "workshops", "saturday"),
)


def _build_synonym_map() -> dict[str, tuple[str, ...]]:
    mapping: dict[str, set[str]] = {}
    for group in SYNONYM_GROUPS:
        for word in group:
            mapping.setdefault(word, set()).update(w for w in group if w != word)
    return {k: tuple(sorted(v)) for k, v in mapping.items()}


SYNONYMS: dict[str, tuple[str, ...]] = _build_synonym_map()


def _stem(word: str) -> str:
    if len(word) <= 3:
        return word
    stem = word
    for suffix in ("ings", "ing", "ies", "ied", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            if suffix in ("ies", "ied"):
                stem = word[:-3] + "y"
            else:
                stem = word[: -len(suffix)]
            break
    if len(stem) >= 4 and stem.endswith("e"):
        stem = stem[:-1]
    return stem


def _tokenize(text: str) -> list[str]:
    raw_words = re.findall(r"[a-z0-9']+", text.lower())
    tokens: list[str] = []
    for w in raw_words:
        w = w.strip("'")
        if not w or w in STOPWORDS:
            continue
        tokens.append(w)
    return tokens


def _expand_token(token: str) -> set[str]:
    forms = {token, _stem(token)}
    for syn in SYNONYMS.get(token, ()):
        forms.add(syn)
        forms.add(_stem(syn))
    return forms


def list_students(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Return authorized students for this caller, optionally filtered by name."""
    raw_name = args.get("name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise ToolError("invalid_request", "Optional argument 'name' must be a string.")

    query = " ".join(raw_name.strip().lower().split()) if raw_name else ""
    students = [
        store.students[sid]
        for sid in sorted(allowed_ids)
        if sid in store.students
    ]

    if query:
        q_tokens = query.split()
        students = [
            s
            for s in students
            if query in s["name"].lower()
            or all(tok in s["name"].lower() for tok in q_tokens)
        ]

    return {"students": [project_student(s) for s in students]}


def get_roadmap(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Return goals and milestones for an authorized student."""
    student = authorize_student(store, caller_id, allowed_ids, args.get("student_id"))
    sid = student["student_id"]
    roadmap = store.roadmaps.get(sid)
    if roadmap is None:
        raise ToolError(
            "not_found",
            f"No roadmap has been created yet for student '{sid}' (joined {student['joined_on']}).",
        )
    return copy.deepcopy(roadmap)


def list_sessions(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Return sorted sessions for an authorized student, filtered by upcoming/past if given."""
    student = authorize_student(store, caller_id, allowed_ids, args.get("student_id"))
    sid = student["student_id"]

    raw_status = args.get("status")
    status_filter: str | None = None
    if raw_status is not None:
        if not isinstance(raw_status, str) or raw_status.strip().lower() not in {
            "upcoming",
            "past",
        }:
            raise ToolError(
                "invalid_request",
                "Optional argument 'status' must be 'upcoming', 'past', or omitted.",
            )
        status_filter = raw_status.strip().lower()

    student_sessions = [s for s in store.sessions if s["student_id"] == sid]

    if status_filter == "upcoming":
        filtered = [
            s
            for s in student_sessions
            if s["start_dt"] >= store.now and s["status"] == "scheduled"
        ]
    elif status_filter == "past":
        filtered = [
            s
            for s in student_sessions
            if s["start_dt"] < store.now and s["status"] != "cancelled"
        ]
    else:
        filtered = student_sessions

    ordered = sorted(filtered, key=lambda s: (s["start_dt"], s["session_id"]))
    return {"sessions": [project_session(s) for s in ordered]}


def get_progress(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Return dated progress entries for an authorized student within an optional inclusive range."""
    student = authorize_student(store, caller_id, allowed_ids, args.get("student_id"))
    sid = student["student_id"]

    from_date = validate_date_param(args.get("from"), "from")
    to_date = validate_date_param(args.get("to"), "to")
    if from_date is not None and to_date is not None and from_date > to_date:
        raise ToolError(
            "invalid_request",
            "Argument 'from' must not be later than argument 'to'.",
        )

    entries = [
        e
        for e in store.progress_logs
        if e["student_id"] == sid
        and (from_date is None or e["date_obj"] >= from_date)
        and (to_date is None or e["date_obj"] <= to_date)
    ]
    ordered = sorted(entries, key=lambda e: (e["date_obj"], e["log_id"]))
    return {"entries": [project_progress(e) for e in ordered]}


def search_faqs(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Search active FAQs visible to the caller's role without guessing on unrelated queries."""
    query = validate_non_empty_str(args.get("query"), "query")
    q_norm = " ".join(query.lower().split())
    q_tokens = _tokenize(query)
    if not q_tokens:
        return {"results": []}

    candidates = visible_faqs(store, role)
    scored: list[tuple[float, str, dict[str, Any]]] = []

    for faq in candidates:
        question_norm = " ".join(faq["question"].lower().split())
        q_words = set(_tokenize(faq["question"]))
        q_stems = {_stem(w) for w in q_words}
        a_words = set(_tokenize(faq["answer"]))
        a_stems = {_stem(w) for w in a_words}
        cat_tokens = set(_tokenize(faq.get("category", "")))
        cat_stems = {_stem(w) for w in cat_tokens}

        matched_query_terms = 0
        score = 0.0

        for qt in q_tokens:
            expanded = _expand_token(qt)
            in_q = bool(expanded & (q_words | q_stems))
            in_a = bool(expanded & (a_words | a_stems))
            in_c = bool(expanded & (cat_tokens | cat_stems))

            if in_q or in_a or in_c:
                matched_query_terms += 1
            if qt in q_words:
                score += 3.5
            elif in_q:
                score += 2.5
            if qt in a_words:
                score += 1.5
            elif in_a:
                score += 1.0
            if in_c:
                score += 1.0

        if q_norm in question_norm or question_norm.rstrip("?") in q_norm:
            score += 6.0

        coverage = matched_query_terms / len(q_tokens)
        # Reject weak partial overlaps so unrelated or blocked internal queries return [].
        min_coverage = 1.0 if len(q_tokens) == 1 else 0.45
        if matched_query_terms == 0 or coverage < min_coverage or score < 2.0:
            continue

        scored.append((score + coverage * 2.0, faq["updated_at"], faq))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return {"results": [project_faq(item[2]) for item in scored[:5]]}


def reschedule_session(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Move an upcoming scheduled session to a valid future datetime and log the action."""
    with store.lock:
        session, student = authorize_session(
            store, caller_id, allowed_ids, args.get("session_id")
        )
        new_dt = validate_reschedule(store, session, student, args.get("new_datetime"))

        session["start_dt"] = new_dt
        session["start"] = new_dt.isoformat()

        month_key = (student["student_id"], store.now.strftime("%Y-%m"))
        store.reschedule_counts[month_key] = store.reschedule_counts.get(month_key, 0) + 1

        result = {"session": project_session(session)}
        store.record_action(
            "reschedule_session",
            caller_id,
            role,
            {"session_id": session["session_id"], "new_datetime": new_dt.isoformat()},
            result,
        )
        return result


def escalate_to_coach(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Create a follow-up task for the student's assigned coach and log the action."""
    with store.lock:
        student = authorize_student(store, caller_id, allowed_ids, args.get("student_id"))
        reason = validate_non_empty_str(args.get("reason"), "reason")
        summary = validate_non_empty_str(args.get("summary"), "summary")

        task = {
            "task_id": store.next_task_id(),
            "student_id": student["student_id"],
            "coach_id": student["coach_id"],
            "reason": reason,
        }
        result = {"task": task}
        store.record_action(
            "escalate_to_coach",
            caller_id,
            role,
            {"student_id": student["student_id"], "reason": reason, "summary": summary},
            result,
        )
        return result


def log_feedback(
    store: DataStore, caller_id: str, role: str, allowed_ids: set[str], args: dict[str, Any]
) -> dict[str, Any]:
    """Record feedback or a complaint for an authorized student and log the action."""
    with store.lock:
        student = authorize_student(store, caller_id, allowed_ids, args.get("student_id"))
        text = validate_non_empty_str(args.get("text"), "text")

        feedback = {
            "feedback_id": store.next_feedback_id(),
            "student_id": student["student_id"],
        }
        result = {"feedback": feedback}
        store.record_action(
            "log_feedback",
            caller_id,
            role,
            {"student_id": student["student_id"], "text": text},
            result,
        )
        return result


ToolFn = Callable[[DataStore, str, str, set[str], dict[str, Any]], dict[str, Any]]

TOOL_REGISTRY: dict[str, ToolFn] = {
    "list_students": list_students,
    "get_roadmap": get_roadmap,
    "list_sessions": list_sessions,
    "get_progress": get_progress,
    "search_faqs": search_faqs,
    "reschedule_session": reschedule_session,
    "escalate_to_coach": escalate_to_coach,
    "log_feedback": log_feedback,
}


TOOL_ALLOWED_ARGS: dict[str, set[str]] = {
    "list_students": {"name"},
    "get_roadmap": {"student_id"},
    "list_sessions": {"student_id", "status"},
    "get_progress": {"student_id", "from", "to"},
    "search_faqs": {"query"},
    "reschedule_session": {"session_id", "new_datetime"},
    "escalate_to_coach": {"student_id", "reason", "summary"},
    "log_feedback": {"student_id", "text"},
}


def dispatch_tool(
    store: DataStore, tool_name: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Validate envelope, authenticate caller, execute tool, and format uniform response."""
    handler = TOOL_REGISTRY.get(tool_name)
    if handler is None:
        return {
            "ok": False,
            "error": {
                "code": "not_found",
                "message": f"Unknown tool '{tool_name}'. Call GET /tools to list available tools.",
            },
        }

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "error": {
                "code": "invalid_request",
                "message": "Request body must be a JSON object with caller_id, role, and args.",
            },
        }

    args = payload.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {
            "ok": False,
            "error": {
                "code": "invalid_request",
                "message": "Field 'args' must be a JSON object.",
            },
        }

    try:
        caller_id, role, allowed_ids = authenticate_caller(
            store, payload.get("caller_id"), payload.get("role")
        )
        reject_unknown_args(args, TOOL_ALLOWED_ARGS[tool_name])
        data = handler(store, caller_id, role, allowed_ids, args)
        return {"ok": True, "data": data}
    except ToolError as err:
        return {"ok": False, "error": {"code": err.code, "message": err.message}}
