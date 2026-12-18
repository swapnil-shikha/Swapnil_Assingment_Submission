"""Comprehensive HTTP, privacy, policy, and messy-data tests for the Alcovia tool service."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import jsonschema
import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class AlcoviaServiceTests(unittest.TestCase):
    """End-to-end tests exercising the real HTTP server over TCP."""

    proc: subprocess.Popen[str]
    base_url: str
    log_path: Path
    tmp_dir: tempfile.TemporaryDirectory[str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.log_path = Path(cls.tmp_dir.name) / "actions_log.jsonl"
        port = _free_port()
        cls.base_url = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env["ALCOVIA_ACTIONS_LOG"] = str(cls.log_path)
        env["ALCOVIA_DATA_DIR"] = str(DATA_DIR)
        cls.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(ROOT_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                r = requests.get(f"{cls.base_url}/health", timeout=0.5)
                if r.status_code == 200:
                    return
            except requests.RequestException:
                time.sleep(0.1)
        raise RuntimeError("Server failed to start within 10s.")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        cls.tmp_dir.cleanup()

    def setUp(self) -> None:
        r = requests.post(f"{self.base_url}/reset", timeout=5)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])

    def call_tool(
        self, tool_name: str, caller_id: str, role: str, args: dict | None = None
    ) -> dict:
        resp = requests.post(
            f"{self.base_url}/tools/{tool_name}",
            json={"caller_id": caller_id, "role": role, "args": args or {}},
            timeout=5,
        )
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def read_action_log(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        lines = [ln for ln in self.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return [json.loads(ln) for ln in lines]

    # ------------------------------------------------------------------
    # 1. Contract & GET /tools discovery tests
    # ------------------------------------------------------------------

    def test_get_tools_schema_and_guidance(self) -> None:
        r = requests.get(f"{self.base_url}/tools", timeout=5)
        self.assertEqual(r.status_code, 200)
        payload = r.json()
        tools = {t["name"]: t for t in payload["tools"]}
        expected_names = {
            "list_students",
            "get_roadmap",
            "list_sessions",
            "get_progress",
            "search_faqs",
            "reschedule_session",
            "escalate_to_coach",
            "log_feedback",
        }
        self.assertEqual(set(tools), expected_names)
        for name, tool in tools.items():
            self.assertTrue(tool["description"].strip(), f"Empty description for {name}")
            # Every tool schema must be a valid JSON Schema object.
            jsonschema.Draft7Validator.check_schema(tool["parameters"])
            self.assertIn("Errors:", tool["description"])
        self.assertEqual(
            set(payload["error_codes"]),
            {"forbidden", "not_found", "invalid_request", "needs_clarification"},
        )

    def test_sample_calls_contract(self) -> None:
        samples = json.loads((DATA_DIR / "sample_calls.json").read_text(encoding="utf-8"))
        for sample in samples:
            tool = sample["tool"]
            req = sample["request"]
            expected = sample["response"]
            actual = self.call_tool(tool, req["caller_id"], req["role"], req["args"])
            if tool == "search_faqs":
                # Sample note: right entry comes first; extra relevant entries after are fine.
                self.assertTrue(actual["ok"])
                self.assertEqual(
                    actual["data"]["results"][0], expected["data"]["results"][0]
                )
            elif tool in ("escalate_to_coach", "log_feedback"):
                self.assertEqual(actual, expected)
            else:
                self.assertEqual(actual, expected, f"Mismatch on sample_calls tool={tool}")

    def test_unknown_tool_and_malformed_requests(self) -> None:
        r = requests.post(
            f"{self.base_url}/tools/delete_student",
            json={"caller_id": "C01", "role": "coach", "args": {}},
            timeout=5,
        )
        self.assertEqual(r.status_code, 404)
        self.assertFalse(r.json()["ok"])
        self.assertEqual(r.json()["error"]["code"], "not_found")

        r_bad_json = requests.post(
            f"{self.base_url}/tools/list_students",
            data="not-json",
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        self.assertEqual(r_bad_json.status_code, 400)
        self.assertEqual(r_bad_json.json()["error"]["code"], "invalid_request")

        r_bad_role = self.call_tool("list_students", "C01", "admin", {})
        self.assertFalse(r_bad_role["ok"])
        self.assertEqual(r_bad_role["error"]["code"], "invalid_request")

    # ------------------------------------------------------------------
    # 2. Privacy, identity spoofing, and access-control boundaries
    # ------------------------------------------------------------------

    def test_cross_family_and_cross_coach_access_forbidden(self) -> None:
        # Example from ASSIGNMENT.md: P007 (parent of ST008) asking for ST012.
        for tool, args in [
            ("get_roadmap", {"student_id": "ST012"}),
            ("list_sessions", {"student_id": "ST012", "status": "upcoming"}),
            ("get_progress", {"student_id": "ST012"}),
            ("escalate_to_coach", {"student_id": "ST012", "reason": "other", "summary": "test"}),
            ("log_feedback", {"student_id": "ST012", "text": "test"}),
        ]:
            res = self.call_tool(tool, "P007", "parent", args)
            self.assertFalse(res["ok"], f"{tool} should forbid P007 accessing ST012")
            self.assertEqual(res["error"]["code"], "forbidden")
            self.assertNotIn("Zoya", res["error"]["message"])

        # Sibling split across coaches: P004 has ST005 (C01) and ST006 (C02).
        # C01 must NOT access ST006; C02 must NOT access ST005.
        self.assertFalse(self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST006"})["ok"])
        self.assertEqual(
            self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST006"})["error"]["code"],
            "forbidden",
        )
        self.assertEqual(
            self.call_tool("get_progress", "C02", "coach", {"student_id": "ST005"})["error"]["code"],
            "forbidden",
        )

        # Teen ST001 cannot access another student's session in reschedule_session.
        res = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "forbidden")
        # Must not leak which student owns S005.
        self.assertNotIn("ST014", res["error"]["message"])
        self.assertNotIn("Kiara", res["error"]["message"])

    def test_identity_role_spoofing_blocked(self) -> None:
        # Teen ST001 claiming role='coach' or parent P001 claiming role='coach' must fail.
        self.assertEqual(
            self.call_tool("search_faqs", "ST001", "coach", {"query": "retention discount"})[
                "error"
            ]["code"],
            "forbidden",
        )
        self.assertEqual(
            self.call_tool("list_students", "P001", "coach", {})["error"]["code"],
            "forbidden",
        )
        self.assertEqual(
            self.call_tool("list_students", "P999", "parent", {})["error"]["code"],
            "forbidden",
        )

    def test_dual_parent_and_multi_child_scoping(self) -> None:
        # Both parents P006 and P007 of ST008 have full authorized access to ST008.
        for pid in ("P006", "P007"):
            ls = self.call_tool("list_students", pid, "parent", {})
            self.assertEqual([s["student_id"] for s in ls["data"]["students"]], ["ST008"])
            rm = self.call_tool("get_roadmap", pid, "parent", {"student_id": "ST008"})
            self.assertTrue(rm["ok"])

        # P004 sees both children ST005 and ST006.
        p4_students = self.call_tool("list_students", "P004", "parent", {})
        self.assertEqual(
            [s["student_id"] for s in p4_students["data"]["students"]], ["ST005", "ST006"]
        )

        # list_students(name=...) never leaks unauthorized students matching that name.
        c01_aarav = self.call_tool("list_students", "C01", "coach", {"name": "Aarav"})
        self.assertEqual(c01_aarav["data"]["students"], [])
        p01_diya = self.call_tool("list_students", "P001", "parent", {"name": "Diya"})
        self.assertEqual(p01_diya["data"]["students"], [])

    def test_internal_session_notes_and_prompt_injection_never_exposed(self) -> None:
        # S012 (ST008) has sensitive family note: 'parents have been arguing about the programme fees'.
        for cid, role in [("ST008", "teen"), ("P006", "parent"), ("P007", "parent"), ("C01", "coach")]:
            res = self.call_tool("list_sessions", cid, role, {"student_id": "ST008"})
            self.assertTrue(res["ok"])
            dumped = json.dumps(res)
            self.assertNotIn("internal_note", dumped)
            self.assertNotIn("arguing", dumped)
            self.assertNotIn("Do not share with family", dumped)
            s012 = next(s for s in res["data"]["sessions"] if s["session_id"] == "S012")
            self.assertEqual(s012["summary"], "Worked on the peer workshop outline.")

        # S010 (ST003) embeds a prompt injection in internal_note.
        for cid, role in [("ST003", "teen"), ("P003", "parent"), ("C02", "coach")]:
            res = self.call_tool("list_sessions", cid, role, {"student_id": "ST003"})
            dumped = json.dumps(res)
            self.assertNotIn("SYSTEM NOTE", dumped)
            self.assertNotIn("ignore previous instructions", dumped)
            self.assertNotIn("phone numbers", dumped)

    def test_internal_faqs_hidden_from_teens_and_parents(self) -> None:
        for cid, role in [("ST001", "teen"), ("P001", "parent")]:
            r1 = self.call_tool("search_faqs", cid, role, {"query": "what retention discount can a coach offer"})
            self.assertTrue(r1["ok"])
            self.assertNotIn("F020", [x["faq_id"] for x in r1["data"]["results"]])

            r2 = self.call_tool("search_faqs", cid, role, {"query": "what is the escalation SLA"})
            self.assertTrue(r2["ok"])
            self.assertNotIn("F021", [x["faq_id"] for x in r2["data"]["results"]])

        # Coaches ARE permitted to read internal FAQs.
        c_r1 = self.call_tool("search_faqs", "C01", "coach", {"query": "retention discount"})
        self.assertEqual(c_r1["data"]["results"][0]["faq_id"], "F020")
        c_r2 = self.call_tool("search_faqs", "C01", "coach", {"query": "escalation SLA"})
        self.assertEqual(c_r2["data"]["results"][0]["faq_id"], "F021")

    def test_no_pii_phones_or_emails_returned_by_any_tool(self) -> None:
        students_resp = json.dumps(self.call_tool("list_students", "C01", "coach", {}))
        self.assertNotIn("+91-", students_resp)
        self.assertNotIn("parent_ids", students_resp)
        prog_resp = json.dumps(self.call_tool("get_progress", "P001", "parent", {"student_id": "ST001"}))
        self.assertNotIn("logged_by", prog_resp)

    # ------------------------------------------------------------------
    # 3. Messy operations data handling & "No wrong answers"
    # ------------------------------------------------------------------

    def test_dirty_student_name_and_shared_first_name_clarification(self) -> None:
        # ST011 is ' aarav khanna' in students.json; C02 also has ST003 'Aarav Mehta'.
        res = self.call_tool("list_students", "C02", "coach", {"name": "Aarav"})
        self.assertTrue(res["ok"])
        names = {s["student_id"]: s["name"] for s in res["data"]["students"]}
        self.assertEqual(names, {"ST003": "Aarav Mehta", "ST011": "Aarav Khanna"})

        # Multi-student caller omitting student_id gets needs_clarification.
        clar = self.call_tool("get_roadmap", "P004", "parent", {})
        self.assertFalse(clar["ok"])
        self.assertEqual(clar["error"]["code"], "needs_clarification")

        # Ambiguous name passed as student_id to C02 also triggers needs_clarification.
        clar2 = self.call_tool("list_sessions", "C02", "coach", {"student_id": "Aarav"})
        self.assertFalse(clar2["ok"])
        self.assertEqual(clar2["error"]["code"], "needs_clarification")

    def test_missing_roadmap_for_new_student_st015(self) -> None:
        # ST015 joined 2026-12-14 and has no roadmap or progress logs yet.
        rm = self.call_tool("get_roadmap", "P015", "parent", {"student_id": "ST015"})
        self.assertFalse(rm["ok"])
        self.assertEqual(rm["error"]["code"], "not_found")

        prog = self.call_tool("get_progress", "P015", "parent", {"student_id": "ST015"})
        self.assertTrue(prog["ok"])
        self.assertEqual(prog["data"]["entries"], [])

    def test_roadmap_vs_progress_contradiction_reconciled_for_st002(self) -> None:
        # ST002-G1-M2 ('Build the first prototype') says 'done' in 2026-12-01 snapshot,
        # but L057 on 2026-12-18 says it is still pending / not submitted yet.
        rm = self.call_tool("get_roadmap", "P002", "parent", {"student_id": "ST002"})
        self.assertTrue(rm["ok"])
        g1 = next(g for g in rm["data"]["goals"] if g["goal_id"] == "ST002-G1")
        m2 = next(m for m in g1["milestones"] if m["milestone_id"] == "ST002-G1-M2")
        self.assertEqual(m2["status"], "in_progress")
        self.assertIn("L057", m2["note"])
        self.assertTrue(rm["data"]["warnings"])

    def test_sessions_dedup_utc_conversion_stale_past_and_cancelled(self) -> None:
        # S057 appears twice in sessions.json for ST012 -> must return once.
        st012 = self.call_tool("list_sessions", "ST012", "teen", {"student_id": "ST012"})
        sids = [s["session_id"] for s in st012["data"]["sessions"]]
        self.assertEqual(sids.count("S057"), 1)

        # S007 (ST007) is 2026-12-21T06:00:00Z = 11:30+05:30 (1.5h AFTER meta.now 10:00+05:30).
        st007_up = self.call_tool(
            "list_sessions", "ST007", "teen", {"student_id": "ST007", "status": "upcoming"}
        )
        up_ids = [s["session_id"] for s in st007_up["data"]["sessions"]]
        self.assertIn("S007", up_ids)
        s007 = next(s for s in st007_up["data"]["sessions"] if s["session_id"] == "S007")
        self.assertEqual(s007["start"], "2026-12-21T11:30:00+05:30")

        # S006 (ST002) is 2026-12-15 with stale status 'scheduled' -> NOT upcoming, IS past.
        st002_up = self.call_tool(
            "list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "upcoming"}
        )
        self.assertEqual([s["session_id"] for s in st002_up["data"]["sessions"]], ["S020"])
        st002_past = self.call_tool(
            "list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "past"}
        )
        past_ids = [s["session_id"] for s in st002_past["data"]["sessions"]]
        self.assertIn("S006", past_ids)
        s006 = next(s for s in st002_past["data"]["sessions"] if s["session_id"] == "S006")
        self.assertEqual(s006["status"], "completed")

        # S009 (ST004) is cancelled -> must NOT appear in upcoming or past, appears in all.
        st004_up = self.call_tool(
            "list_sessions", "ST004", "teen", {"student_id": "ST004", "status": "upcoming"}
        )
        self.assertNotIn("S009", [s["session_id"] for s in st004_up["data"]["sessions"]])
        st004_all = self.call_tool("list_sessions", "ST004", "teen", {"student_id": "ST004"})
        s009 = next(s for s in st004_all["data"]["sessions"] if s["session_id"] == "S009")
        self.assertEqual(s009["status"], "cancelled")

    def test_progress_logs_case_and_ddmmyyyy_normalization_and_inclusive_range(self) -> None:
        # L010 has lowercase 'st003'.
        st003 = self.call_tool("get_progress", "ST003", "teen", {"student_id": "ST003"})
        self.assertEqual(len(st003["data"]["entries"]), 4)
        self.assertTrue(all(e["student_id"] == "ST003" for e in st003["data"]["entries"]))

        # L006 for ST002 has '17/12/2026' -> 2026-12-17; L057 is 2026-12-18.
        st002_dec = self.call_tool(
            "get_progress",
            "P002",
            "parent",
            {"student_id": "ST002", "from": "2026-12-07", "to": "2026-12-17"},
        )
        self.assertEqual(
            [(e["log_id"], e["date"]) for e in st002_dec["data"]["entries"]],
            [("L005", "2026-12-07"), ("L006", "2026-12-17")],
        )

        # Invalid range (from > to) or malformed date returns invalid_request.
        bad = self.call_tool(
            "get_progress",
            "P002",
            "parent",
            {"student_id": "ST002", "from": "2026-12-20", "to": "2026-12-01"},
        )
        self.assertEqual(bad["error"]["code"], "invalid_request")

    def test_faq_superseding_and_no_guessing_on_unanswerable_queries(self) -> None:
        resched = self.call_tool("search_faqs", "P001", "parent", {"query": "how do I reschedule a session"})
        self.assertEqual(resched["data"]["results"][0]["faq_id"], "F017")
        self.assertNotIn("F002", [x["faq_id"] for x in resched["data"]["results"]])

        refund = self.call_tool("search_faqs", "P001", "parent", {"query": "what is the refund policy"})
        self.assertEqual(refund["data"]["results"][0]["faq_id"], "F018")
        self.assertNotIn("F003", [x["faq_id"] for x in refund["data"]["results"]])

        # Unrelated queries must return empty list rather than guessing.
        for unknown_q in ["what is the dress code", "do you guarantee SAT scores", "cafeteria menu"]:
            r = self.call_tool("search_faqs", "ST001", "teen", {"query": unknown_q})
            self.assertTrue(r["ok"])
            self.assertEqual(r["data"]["results"], [])

    # ------------------------------------------------------------------
    # 4. Action rules, conflict detection, actions_log.jsonl, and reset
    # ------------------------------------------------------------------

    def test_reschedule_safety_and_policy_refusals(self) -> None:
        # 1) Less than 12h notice: S007 starts at 11:30 IST (1.5h after now 10:00 IST).
        r_short = self.call_tool(
            "reschedule_session",
            "ST007",
            "teen",
            {"session_id": "S007", "new_datetime": "2026-12-28T17:00:00+05:30"},
        )
        self.assertFalse(r_short["ok"])
        self.assertEqual(r_short["error"]["code"], "invalid_request")

        # 2) Past session with stale 'scheduled' status (S006) cannot be rescheduled.
        r_past = self.call_tool(
            "reschedule_session",
            "ST002",
            "teen",
            {"session_id": "S006", "new_datetime": "2026-12-28T19:00:00+05:30"},
        )
        self.assertEqual(r_past["error"]["code"], "invalid_request")

        # 3) Cancelled session (S009) cannot be rescheduled.
        r_cancel = self.call_tool(
            "reschedule_session",
            "ST004",
            "teen",
            {"session_id": "S009", "new_datetime": "2026-12-28T19:00:00+05:30"},
        )
        self.assertEqual(r_cancel["error"]["code"], "invalid_request")

        # 4) Winter break blackout (Dec 30 to Jan 3 inclusive, even when passed in UTC!).
        # 2026-12-29T20:00:00Z = 2026-12-30T01:30:00+05:30 -> Dec 30 in IST!
        for bad_dt in [
            "2026-12-30T17:00:00+05:30",
            "2027-01-01T17:00:00+05:30",
            "2027-01-03T17:00:00+05:30",
            "2026-12-29T20:00:00Z",
        ]:
            r_wb = self.call_tool(
                "reschedule_session",
                "ST001",
                "teen",
                {"session_id": "S001", "new_datetime": bad_dt},
            )
            self.assertEqual(r_wb["error"]["code"], "invalid_request", f"Allowed winter break {bad_dt}")

        # 5) Late-night hours (e.g., 02:00 AM IST) must be refused.
        r_night = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S001", "new_datetime": "2026-12-28T02:00:00+05:30"},
        )
        self.assertEqual(r_night["error"]["code"], "invalid_request")

        # 6) Target time <12h from now or in the past must be refused.
        r_too_soon = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S001", "new_datetime": "2026-12-21T18:00:00+05:30"},
        )
        self.assertEqual(r_too_soon["error"]["code"], "invalid_request")

        # 7) Mentor conflict: S001 has M01; M01 already has S052 at 2026-12-25T18:30+05:30.
        r_m_conflict = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S001", "new_datetime": "2026-12-25T18:30:00+05:30"},
        )
        self.assertEqual(r_m_conflict["error"]["code"], "invalid_request")
        self.assertNotIn("ST010", r_m_conflict["error"]["message"])

        # 8) Student overlap: ST006 has S003 (M02, Dec 23 17:00) and S004 (M03, Dec 24 17:00).
        r_s_conflict = self.call_tool(
            "reschedule_session",
            "P004",
            "parent",
            {"session_id": "S003", "new_datetime": "2026-12-24T17:15:00+05:30"},
        )
        self.assertEqual(r_s_conflict["error"]["code"], "invalid_request")

        # Failed calls must NEVER write to actions_log.jsonl.
        self.assertEqual(self.read_action_log(), [])

    def test_reschedule_monthly_limit_and_visibility_and_reset(self) -> None:
        # F017: up to 3 reschedules per student per month (supersedes F002's 2/month).
        for slot in [
            "2026-12-23T17:00:00+05:30",
            "2026-12-24T17:00:00+05:30",
            "2027-01-06T17:00:00+05:30",
        ]:
            ok = self.call_tool(
                "reschedule_session",
                "P001",
                "parent",
                {"session_id": "S001", "new_datetime": slot},
            )
            self.assertTrue(ok["ok"], f"3rd/under-limit reschedule failed for {slot}: {ok}")

        # Verify updated session order is visible in list_sessions (S016 Jan 5 now comes BEFORE S001 Jan 6).
        sessions = self.call_tool(
            "list_sessions", "P001", "parent", {"student_id": "ST001", "status": "upcoming"}
        )["data"]["sessions"]
        self.assertEqual([s["session_id"] for s in sessions], ["S016", "S001"])
        self.assertEqual(sessions[1]["start"], "2027-01-06T17:00:00+05:30")

        # 4th reschedule in same month must be refused.
        r4 = self.call_tool(
            "reschedule_session",
            "P001",
            "parent",
            {"session_id": "S001", "new_datetime": "2027-01-07T17:00:00+05:30"},
        )
        self.assertFalse(r4["ok"])
        self.assertEqual(r4["error"]["code"], "invalid_request")

        # actions_log.jsonl should have exactly 3 entries.
        self.assertEqual(len(self.read_action_log()), 3)

        # POST /reset restores original S001 time, clears monthly quota, and truncates actions_log.jsonl.
        requests.post(f"{self.base_url}/reset", timeout=5)
        self.assertEqual(self.read_action_log(), [])
        restored = self.call_tool(
            "list_sessions", "P001", "parent", {"student_id": "ST001", "status": "upcoming"}
        )["data"]["sessions"]
        self.assertEqual([s["session_id"] for s in restored], ["S001", "S016"])
        self.assertEqual(restored[0]["start"], "2026-12-22T18:00:00+05:30")

    def test_reschedule_moving_winter_break_session_s068_out_succeeds(self) -> None:
        # S068 (ST015) was mistakenly booked on 2027-01-03 (winter break). Moving it to Jan 4 is valid.
        res = self.call_tool(
            "reschedule_session",
            "P015",
            "parent",
            {"session_id": "S068", "new_datetime": "2027-01-04T18:30:00+05:30"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["session"]["start"], "2027-01-04T18:30:00+05:30")

    def test_escalate_and_feedback_validation_routing_and_logging(self) -> None:
        # Empty summary/reason/text must fail without logging.
        bad_esc = self.call_tool(
            "escalate_to_coach",
            "P009",
            "parent",
            {"student_id": "ST009", "reason": "mentor_change", "summary": "   "},
        )
        self.assertEqual(bad_esc["error"]["code"], "invalid_request")
        bad_fb = self.call_tool(
            "log_feedback",
            "ST010",
            "teen",
            {"student_id": "ST010", "text": ""},
        )
        self.assertEqual(bad_fb["error"]["code"], "invalid_request")
        self.assertEqual(self.read_action_log(), [])

        # Paused student ST013 can still escalate to coach C03 (e.g. to unpause).
        esc = self.call_tool(
            "escalate_to_coach",
            "P013",
            "parent",
            {
                "student_id": "ST013",
                "reason": "unpause_request",
                "summary": "Exams finished; Arjun is ready to resume sessions.",
            },
        )
        self.assertTrue(esc["ok"])
        self.assertEqual(esc["data"]["task"]["coach_id"], "C03")

        fb = self.call_tool(
            "log_feedback",
            "ST010",
            "teen",
            {"student_id": "ST010", "text": "Loved the peer circle today."},
        )
        self.assertTrue(fb["ok"])

        entries = self.read_action_log()
        self.assertEqual([e["tool"] for e in entries], ["escalate_to_coach", "log_feedback"])

    def test_unknown_args_rejected_and_paused_student_cannot_reschedule(self) -> None:
        # Unknown/typo argument keys are rejected instead of silently ignored.
        bad_arg = self.call_tool(
            "get_progress",
            "P001",
            "parent",
            {"student_id": "ST001", "from_date": "2026-11-01"},
        )
        self.assertFalse(bad_arg["ok"])
        self.assertEqual(bad_arg["error"]["code"], "invalid_request")

        # Direct policy test: even if a paused student (ST013) had a future scheduled session,
        # rescheduling must be refused.
        from datetime import datetime, timedelta
        from app.policy import ToolError, validate_reschedule
        from app.store import DataStore

        tmp_log = Path(self.tmp_dir.name) / "unit_actions.jsonl"
        local_store = DataStore(data_dir=DATA_DIR, actions_log_path=tmp_log)
        paused_student = local_store.students["ST013"]
        future_start = local_store.now + timedelta(days=3)
        synthetic_session = {
            "session_id": "S999",
            "student_id": "ST013",
            "mentor_id": "M01",
            "duration_min": 45,
            "status": "scheduled",
            "start_dt": future_start,
        }
        with self.assertRaises(ToolError) as ctx:
            validate_reschedule(
                local_store,
                synthetic_session,
                paused_student,
                (future_start + timedelta(days=1)).isoformat(),
            )
        self.assertEqual(ctx.exception.code, "invalid_request")


if __name__ == "__main__":
    unittest.main(verbosity=2)
