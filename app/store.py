"""Data loading, normalization, in-memory state, reset, and action logging."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent


def _clean_name(raw: str) -> str:
    collapsed = " ".join(raw.split())
    if collapsed.islower():
        return collapsed.title()
    return collapsed


def _parse_iso_datetime(raw: str, tz: ZoneInfo) -> datetime:
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _parse_flexible_date(raw: str) -> date:
    s = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return date.fromisoformat(s)
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", s)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return date(year, month, day)
    raise ValueError(f"Unsupported date format: {raw!r}")


class DataStore:
    """Thread-safe in-memory dataset backed by immutable JSON files and actions_log.jsonl."""

    def __init__(
        self,
        data_dir: Path | None = None,
        actions_log_path: Path | None = None,
    ) -> None:
        self.data_dir = Path(
            data_dir or os.environ.get("ALCOVIA_DATA_DIR") or (BASE_DIR / "data")
        )
        self.actions_log_path = Path(
            actions_log_path
            or os.environ.get("ALCOVIA_ACTIONS_LOG")
            or (BASE_DIR / "actions_log.jsonl")
        )
        self.lock = threading.RLock()
        self.now: datetime
        self.tz: ZoneInfo
        self.students: dict[str, dict[str, Any]] = {}
        self.parents: dict[str, dict[str, Any]] = {}
        self.coaches: dict[str, dict[str, Any]] = {}
        self.roadmaps: dict[str, dict[str, Any]] = {}
        self.sessions: list[dict[str, Any]] = []
        self.sessions_by_id: dict[str, dict[str, Any]] = {}
        self.progress_logs: list[dict[str, Any]] = []
        self.active_faqs: list[dict[str, Any]] = []
        self.reschedule_counts: dict[tuple[str, str], int] = {}
        self.task_seq = 0
        self.feedback_seq = 0
        self.reset()

    def _read_json(self, filename: str) -> Any:
        return json.loads((self.data_dir / filename).read_text(encoding="utf-8"))

    def reset(self) -> None:
        """Reload the original dataset and clear actions_log.jsonl."""
        with self.lock:
            meta = self._read_json("meta.json")
            self.tz = ZoneInfo(meta.get("timezone", "Asia/Kolkata"))
            self.now = _parse_iso_datetime(meta["now"], self.tz)

            self.students = {}
            for raw in self._read_json("students.json"):
                s = copy.deepcopy(raw)
                sid = s["student_id"].strip().upper()
                s["student_id"] = sid
                s["coach_id"] = s["coach_id"].strip().upper()
                s["parent_ids"] = [p.strip().upper() for p in s.get("parent_ids", [])]
                s["name"] = _clean_name(s["name"])
                self.students[sid] = s

            self.parents = {}
            for raw in self._read_json("parents.json"):
                p = copy.deepcopy(raw)
                pid = p["parent_id"].strip().upper()
                p["parent_id"] = pid
                p["name"] = _clean_name(p["name"])
                p["student_ids"] = [sid.strip().upper() for sid in p.get("student_ids", [])]
                self.parents[pid] = p

            self.coaches = {}
            for raw in self._read_json("coaches.json"):
                c = copy.deepcopy(raw)
                cid = c["coach_id"].strip().upper()
                c["coach_id"] = cid
                c["name"] = _clean_name(c["name"])
                c["student_ids"] = [sid.strip().upper() for sid in c.get("student_ids", [])]
                self.coaches[cid] = c

            # Progress logs: normalize student_id casing and DD/MM/YYYY dates.
            self.progress_logs = []
            for raw in self._read_json("progress_logs.json"):
                parsed_date = _parse_flexible_date(raw["date"])
                entry = {
                    "log_id": raw["log_id"].strip().upper(),
                    "student_id": raw["student_id"].strip().upper(),
                    "date": parsed_date.isoformat(),
                    "date_obj": parsed_date,
                    "text": raw["text"].strip(),
                    "logged_by": raw.get("logged_by", "").strip().upper(),
                }
                self.progress_logs.append(entry)

            # Roadmaps: reconcile stale "done" milestones contradicted by newer progress logs.
            self.roadmaps = {}
            for raw in self._read_json("roadmaps.json"):
                rm = copy.deepcopy(raw)
                sid = rm["student_id"].strip().upper()
                rm["student_id"] = sid
                updated_date = _parse_flexible_date(rm["updated_at"])
                newer_logs = [
                    lg
                    for lg in self.progress_logs
                    if lg["student_id"] == sid and lg["date_obj"] > updated_date
                ]
                warnings: list[str] = []
                for goal in rm.get("goals", []):
                    for milestone in goal.get("milestones", []):
                        if milestone.get("status") != "done":
                            continue
                        title_lc = milestone["title"].strip().lower()
                        for lg in newer_logs:
                            text_lc = lg["text"].lower()
                            if title_lc in text_lc and any(
                                marker in text_lc
                                for marker in ("pending", "not submitted", "incomplete")
                            ):
                                milestone["status"] = "in_progress"
                                milestone["note"] = (
                                    f"Roadmap snapshot ({rm['updated_at']}) marked this done, "
                                    f"but coach log {lg['log_id']} ({lg['date']}) reports it is "
                                    f"still pending / not submitted yet."
                                )
                                warnings.append(
                                    f"Milestone {milestone['milestone_id']} "
                                    f"('{milestone['title']}') was reconciled to 'in_progress' "
                                    f"based on newer progress log {lg['log_id']} ({lg['date']})."
                                )
                                break
                if warnings:
                    rm["warnings"] = warnings
                self.roadmaps[sid] = rm

            # Sessions: deduplicate by session_id, normalize timestamps to IST, fix stale past status.
            self.sessions = []
            self.sessions_by_id = {}
            for raw in self._read_json("sessions.json"):
                sess_id = raw["session_id"].strip().upper()
                if sess_id in self.sessions_by_id:
                    continue
                start_dt = _parse_iso_datetime(raw["start"], self.tz)
                summary_raw = raw.get("summary_for_family")
                summary = summary_raw.strip() if isinstance(summary_raw, str) else None
                if summary == "":
                    summary = None

                status = raw["status"].strip().lower()
                if start_dt < self.now and status == "scheduled" and summary is not None:
                    status = "completed"

                sess = {
                    "session_id": sess_id,
                    "student_id": raw["student_id"].strip().upper(),
                    "mentor_id": raw["mentor_id"].strip().upper(),
                    "mentor_name": _clean_name(raw["mentor_name"]),
                    "type": raw["type"],
                    "start_dt": start_dt,
                    "start": start_dt.isoformat(),
                    "duration_min": int(raw["duration_min"]),
                    "status": status,
                    "summary": summary,
                }
                self.sessions.append(sess)
                self.sessions_by_id[sess_id] = sess

            # FAQs: keep latest updated_at when identical questions exist.
            latest_by_question: dict[str, dict[str, Any]] = {}
            for raw in self._read_json("faqs.json"):
                q_norm = " ".join(raw["question"].strip().lower().split())
                faq = copy.deepcopy(raw)
                faq["updated_at_date"] = _parse_flexible_date(raw["updated_at"])
                existing = latest_by_question.get(q_norm)
                if existing is None or faq["updated_at_date"] > existing["updated_at_date"]:
                    latest_by_question[q_norm] = faq
            self.active_faqs = sorted(
                latest_by_question.values(), key=lambda f: f["faq_id"]
            )

            self.reschedule_counts = {}
            self.task_seq = 0
            self.feedback_seq = 0

            self.actions_log_path.parent.mkdir(parents=True, exist_ok=True)
            self.actions_log_path.write_text("", encoding="utf-8")

    def next_task_id(self) -> str:
        """Generate a unique coach escalation task ID."""
        with self.lock:
            self.task_seq += 1
            return f"T-{self.task_seq:04d}"

    def next_feedback_id(self) -> str:
        """Generate a unique feedback entry ID."""
        with self.lock:
            self.feedback_seq += 1
            return f"FB-{self.feedback_seq:04d}"

    def record_action(
        self,
        tool: str,
        caller_id: str,
        role: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        """Append a successful action tool call to actions_log.jsonl."""
        entry = {
            "timestamp": self.now.isoformat(),
            "tool": tool,
            "caller_id": caller_id,
            "role": role,
            "args": args,
            "result": result,
        }
        with self.lock:
            self.actions_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.actions_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
