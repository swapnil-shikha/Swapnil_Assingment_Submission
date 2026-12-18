# Alcovia Assistant Tool Service

A small, rule-enforced HTTP service exposing the 8 tools behind the Alcovia student/parent/coach assistant (`app/main.py`), with all privacy and business rules enforced in one place (`app/policy.py`).

## How to Run (Easy Step-by-Step)

**1. Check Python & install packages (only needed once):**
Requires Python 3.11+. From this project folder, run:
```bash
pip install -r requirements.txt
```

**2. Start the server (one command):**
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
*(You can also run `python3 -m app`. Set `PORT` if you want a different port.)*

**3. Try it quickly:**
- List all tool descriptions & schemas: `curl http://localhost:8000/tools`
- Call a tool:
  ```bash
  curl -X POST http://localhost:8000/tools/list_students \
    -H "Content-Type: application/json" \
    -d '{"caller_id": "P001", "role": "parent", "args": {}}'
  ```
- Reset data and clear `actions_log.jsonl`: `curl -X POST http://localhost:8000/reset`

**4. Run the test suite:**
```bash
python3 -m unittest discover -s tests -v
```

## What I Found in the Data

1. **Fixed clock (`meta.json`)**: Current time is `2026-12-21T10:00:00+05:30` (`Asia/Kolkata`), not the system clock.
2. **Messy student records (`students.json`)**: `ST011` is `" aarav khanna"` (leading space + lowercase) and shares a first name with `ST003` (`"Aarav Mehta"`), both under coach `C02`. `ST013` is `paused`. `ST015` joined `2026-12-14` and has no roadmap or progress logs yet. `ST008` has two parents (`P006`, `P007`), while parent `P004` has two kids (`ST005`, `ST006`) under different coaches (`C01`, `C02`).
3. **Sessions quirks (`sessions.json`)**: `S057` is duplicated. `S007` and `S008` use UTC `Z` instead of `+05:30` (`S007` is `11:30 IST` today — only 1.5 hours away). `S006` (`2026-12-15`) still says `"scheduled"` even though its note says it already happened. `S009` is `cancelled`. `S068` (`ST015`) is booked during winter break (`2027-01-03`). `S012` has a sensitive family note (`"Do not share with family"`), and `S010` contains a prompt injection inside `internal_note`.
4. **Progress & roadmap mismatches (`progress_logs.json`, `roadmaps.json`)**: `L010` uses lowercase `"st003"`. `L006`, `L023`, and `L042` use `DD/MM/YYYY` dates (`17/12/2026`, `07/12/2026`, `09/11/2026`). `L057` (`2026-12-18`) says `ST002`'s `"Build the first prototype"` is still pending, contradicting `ST002`'s `2026-12-01` roadmap (`"done"`).
5. **FAQ conflicts & internal docs (`faqs.json`)**: `F017` (`2026-09-01`: 12h notice, 3/month) supersedes `F002` (24h, 2/month); `F018` (`2026-07-15`: 14-day pro-rata refund) supersedes `F003` (30-day full). `F020` and `F021` have `audience: "internal"`.

## Assumptions & Decisions

- **Privacy & projections**: Every call verifies `caller_id` + `role` against student links (`teen`: self, `parent`: linked kids, `coach`: assigned students). `internal_note` (including `S012` and `S010`'s prompt injection), phones, emails, and `logged_by` are never returned. `F020`/`F021` are visible only to `coach`. Unauthorized `forbidden` errors never reveal details about other students.
- **No guessing / data reconciliation**: `get_roadmap` returns `not_found` for `ST015` (no roadmap yet). For `ST002`, milestone `ST002-G1-M2` is reconciled to `in_progress` with a warning citing `L057`. `search_faqs` keeps only the newest FAQ per question and returns `[]` if no FAQ matches well enough.
- **Normalized dates & sessions**: `S057` is deduplicated, timestamps normalize to `+05:30`, `S006` is reconciled to `completed` (excluded from `upcoming`, shown in `past`), and `DD/MM/YYYY` progress dates normalize to `YYYY-MM-DD`.
- **Reschedule rules (`reschedule_session`)**: Enforces the active `F017` policy (≥12h notice on both current and target times, ≤3 reschedules/month), blocks paused students (`ST013`), past/cancelled sessions, winter break (`30 Dec–3 Jan`), slots outside `07:00–22:00 IST`, and student/mentor overlaps. Naive datetimes default to IST (`+05:30`), and bare dates without times are rejected.
- **State & logging**: Source files in `data/` stay untouched. Only successful `reschedule_session`, `escalate_to_coach`, and `log_feedback` calls append to `actions_log.jsonl`. Tool errors return HTTP `200` with `{"ok": false, "error": {...}}`; `POST /reset` restores original state and clears `actions_log.jsonl`.
