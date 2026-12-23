import os
import hmac
import json
import re
import time
import uuid
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from flask import Flask, render_template, request, redirect, url_for, flash
from datetime import datetime, timedelta

try:
    from dotenv import load_dotenv
    load_dotenv()
except:
    pass

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", os.urandom(24).hex())

@app.before_request
def _require_basic_auth():
    expected = os.environ.get("APP_PASSWORD")
    if not expected:
        return "Assistant is locked: APP_PASSWORD is not configured.", 503
    auth = request.authorization
    if auth and hmac.compare_digest(str(auth.password or ""), expected):
        return None
    return (
        "Authentication required",
        401,
        {"WWW-Authenticate": 'Basic realm="My Assistant", charset="UTF-8"'},
    )

SCOPE = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# --- In-memory cache to avoid hitting Google Sheets API on every request ---
_records_cache = {}
_RECORDS_TTL = 15  # seconds

_wb_cache = {"wb": None, "expires": 0}
_WB_TTL = 25  # seconds

def _get_cached_records(ws):
    key = ws.title
    now = time.time()
    entry = _records_cache.get(key)
    if entry and entry["expires"] > now:
        return entry["data"]
    data = ws.get_all_records()
    _records_cache[key] = {"data": data, "expires": now + _RECORDS_TTL}
    return data

def _clear_cache(sheet_name=None):
    if sheet_name:
        _records_cache.pop(sheet_name, None)
    else:
        _records_cache.clear()

_last_checked_date = None

def _maybe_daily_reset(wb):
    global _last_checked_date
    today = datetime.now().strftime("%Y-%m-%d")
    if _last_checked_date == today:
        return
    try:
        _check_daily_reset(wb)
        _last_checked_date = today
    except:
        pass

def _check_daily_reset(wb):
    cfg = wb.worksheet("SystemConfig")
    last_date = (cfg.acell("B1").value or "").strip()
    today = datetime.now().strftime("%Y-%m-%d")
    if last_date == today:
        return

    try:
        salah = wb.worksheet("Salah")
        prayers = _get_cached_records(salah)
        if prayers:
            salah.update(range_name="C2:C", values=[[""]] * len(prayers))
            _clear_cache("Salah")
    except:
        pass

    try:
        daily = wb.worksheet("DailyTasks")
        tasks = _get_cached_records(daily)
        all_rows = []
        pending_data = []
        for i, t in enumerate(tasks):
            status = t.get("Status", "").strip()
            if status == "Completed":
                all_rows.append(i + 2)
            else:
                pending_data.append(t)
                all_rows.append(i + 2)
        for r in sorted(all_rows, reverse=True):
            daily.delete_rows(r)
        if pending_data:
            cfg.update_acell("C1", json.dumps(pending_data))
        else:
            cfg.update_acell("C1", "")
        _clear_cache("DailyTasks")
    except:
        pass

    cfg.update_acell("B1", today)
    _ping(wb)

@app.context_processor
def inject_now():
    return {"now": datetime.now(), "datetime": datetime}

def get_client():
    creds_json = os.environ.get("GOOGLE_CREDS")
    if creds_json:
        creds_dict = json.loads(creds_json)
        creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, SCOPE)
    else:
        creds = ServiceAccountCredentials.from_json_keyfile_name(os.path.join(BASE_DIR, "credentials.json"), SCOPE)
    return gspread.authorize(creds)

def _ensure_system_config(wb):
    try:
        cfg = wb.worksheet("SystemConfig")
    except:
        cfg = wb.add_worksheet("SystemConfig", rows=3, cols=6)
        cfg.update("A1", [["0"]])
        return
    # Older versions created SystemConfig as a 1x1 grid; resize so the cells we
    # use (A1..F1) are inside the grid.
    if cfg.row_count < 3 or cfg.col_count < 6:
        cfg.resize(max(cfg.row_count, 3), max(cfg.col_count, 6))

def get_workbook():
    now = time.time()
    if _wb_cache["wb"] and _wb_cache["expires"] > now:
        return _wb_cache["wb"]
    client = get_client()
    wb = client.open("My Assistant")
    _ensure_system_config(wb)
    _ensure_prep_tabs(wb)
    _wb_cache["wb"] = wb
    _wb_cache["expires"] = now + _WB_TTL
    return wb

def get_sheet(name):
    wb = get_workbook()
    try:
        return wb.worksheet(name)
    except:
        return None

def _ping(wb):
    try:
        wb.worksheet("SystemConfig").update("A1", [[str(int(time.time()))]])
    except:
        pass

def gemini_chat(prompt):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return "Gemini API key not configured."
    import requests
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"response_mime_type": "application/json"}
    }
    try:
        res = requests.post(url, json=payload, timeout=15)
        raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        return raw
    except Exception as e:
        return f"Error: {e}"

def _extract_json(raw):
    if not raw:
        return None
    raw = raw.strip()
    try:
        return json.loads(raw)
    except:
        pass
    if "```" in raw:
        for part in raw.split("```"):
            candidate = part.strip()
            start = candidate.find("{")
            end = candidate.rfind("}")
            if start != -1 and end > start:
                try:
                    return json.loads(candidate[start:end + 1])
                except:
                    pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except:
            pass
    return None

def _context_exams():
    exams_sheet = get_sheet("Exams")
    if not exams_sheet:
        return "none"
    today = datetime.now().date()
    parts = []
    for r in _get_cached_records(exams_sheet):
        subject = r.get("Subject", "").strip()
        d = r.get("Date", "").strip()
        if not subject:
            continue
        if d:
            try:
                remaining = (datetime.strptime(d, "%Y-%m-%d").date() - today).days
                if remaining < 0:
                    parts.append(f"{subject} (past, was on {d})")
                elif remaining == 0:
                    parts.append(f"{subject} (TODAY)")
                elif remaining == 1:
                    parts.append(f"{subject} (tomorrow)")
                else:
                    parts.append(f"{subject} (in {remaining} days, {d})")
            except:
                parts.append(f"{subject} (on {d})")
        else:
            parts.append(f"{subject} (date not set)")
    return "; ".join(parts) if parts else "none"

def _context_habits(days_ahead=0):
    habits_sheet = get_sheet("Habits")
    if not habits_sheet:
        return "none"
    rows = _get_cached_records(habits_sheet)
    if not rows:
        return "none"
    if days_ahead is None:
        parts = []
        for r in rows:
            h = r.get("Habit", "").strip()
            if not h:
                continue
            days = " ".join(f"{WEEKDAYS[i]}:{'done' if r.get(WEEKDAYS[i], '❌') == '✅' else 'not done'}" for i in range(7))
            parts.append(f"{h} -> {days}")
        return "; ".join(parts) if parts else "none"
    col = WEEKDAYS[(datetime.now().weekday() + days_ahead) % 7]
    todo = [r.get("Habit", "").strip() for r in rows if r.get("Habit", "").strip() and r.get(col, "❌") != "✅"]
    return "; ".join(todo) if todo else "none"

# ---------- Prep / Study Roadmap ----------
STATUS_FLOW = ["Not Started", "In Progress", "Revision", "Done"]

PREP_ROADMAP = [
    ("Phase 1 · Foundations", "Programming & DSA", "C basics: variables, control flow, functions"),
    ("Phase 1 · Foundations", "Programming & DSA", "Pointers and pointer arithmetic"),
    ("Phase 1 · Foundations", "Programming & DSA", "Arrays and strings"),
    ("Phase 1 · Foundations", "Programming & DSA", "Memory model: stack/heap, malloc, structs"),
    ("Phase 1 · Foundations", "Programming & DSA", "Recursion"),
    ("Phase 1 · Foundations", "Programming & DSA", "Linked lists"),
    ("Phase 1 · Foundations", "Programming & DSA", "Stacks and queues"),
    ("Phase 1 · Foundations", "Programming & DSA", "Trees and BSTs"),
    ("Phase 1 · Foundations", "Programming & DSA", "Heaps"),
    ("Phase 1 · Foundations", "Programming & DSA", "Hashing"),
    ("Phase 1 · Foundations", "Programming & DSA", "Graph representation and traversal"),
    ("Phase 1 · Foundations", "Engineering Math", "Propositional and first-order logic"),
    ("Phase 1 · Foundations", "Engineering Math", "Sets, relations, functions"),
    ("Phase 1 · Foundations", "Engineering Math", "Combinatorics and counting"),
    ("Phase 1 · Foundations", "Engineering Math", "Matrices and determinants"),
    ("Phase 1 · Foundations", "Engineering Math", "Linear algebra: vector spaces, eigen"),
    ("Phase 1 · Foundations", "Engineering Math", "Calculus: limits, derivatives, integrals"),
    ("Phase 1 · Foundations", "Engineering Math", "Probability"),
    ("Phase 1 · Foundations", "Engineering Math", "Statistics basics"),
    ("Phase 1 · Foundations", "Engineering Math", "Graph theory basics"),
    ("Phase 1 · Foundations", "Aptitude", "Quantitative: numbers, percentages, ratios"),
    ("Phase 1 · Foundations", "Aptitude", "Time-work and speed-distance"),
    ("Phase 1 · Foundations", "Aptitude", "Permutations, combinations, probability"),
    ("Phase 1 · Foundations", "Aptitude", "Logical reasoning: series, syllogisms, puzzles"),
    ("Phase 1 · Foundations", "Aptitude", "Verbal: grammar and comprehension"),
    ("Phase 2 · Core CS", "Digital Logic", "Number systems and Boolean algebra"),
    ("Phase 2 · Core CS", "Digital Logic", "K-maps and minimization"),
    ("Phase 2 · Core CS", "Digital Logic", "Combinational circuits"),
    ("Phase 2 · Core CS", "Digital Logic", "Sequential circuits and flip-flops"),
    ("Phase 2 · Core CS", "Digital Logic", "Counters, registers, memory"),
    ("Phase 2 · Core CS", "Computer Organization", "Instruction formats and addressing modes"),
    ("Phase 2 · Core CS", "Computer Organization", "ALU and data path"),
    ("Phase 2 · Core CS", "Computer Organization", "Pipelining and hazards"),
    ("Phase 2 · Core CS", "Computer Organization", "Memory hierarchy and cache"),
    ("Phase 2 · Core CS", "Computer Organization", "Virtual memory basics"),
    ("Phase 2 · Core CS", "Computer Organization", "I/O, interrupts, DMA"),
    ("Phase 2 · Core CS", "Operating Systems", "Processes and threads"),
    ("Phase 2 · Core CS", "Operating Systems", "CPU scheduling"),
    ("Phase 2 · Core CS", "Operating Systems", "Process synchronization"),
    ("Phase 2 · Core CS", "Operating Systems", "Deadlocks"),
    ("Phase 2 · Core CS", "Operating Systems", "Memory management and paging"),
    ("Phase 2 · Core CS", "Operating Systems", "Virtual memory and page replacement"),
    ("Phase 2 · Core CS", "Operating Systems", "File systems"),
    ("Phase 2 · Core CS", "Operating Systems", "Disk scheduling"),
    ("Phase 2 · Core CS", "Databases", "ER model"),
    ("Phase 2 · Core CS", "Databases", "Relational model and algebra"),
    ("Phase 2 · Core CS", "Databases", "SQL"),
    ("Phase 2 · Core CS", "Databases", "Normalization and functional dependencies"),
    ("Phase 2 · Core CS", "Databases", "Indexing and B+ trees"),
    ("Phase 2 · Core CS", "Databases", "Transactions and ACID"),
    ("Phase 2 · Core CS", "Databases", "Concurrency control and recovery"),
    ("Phase 2 · Core CS", "Computer Networks", "Layered models: OSI and TCP-IP"),
    ("Phase 2 · Core CS", "Computer Networks", "Data link and MAC"),
    ("Phase 2 · Core CS", "Computer Networks", "IP addressing and subnetting"),
    ("Phase 2 · Core CS", "Computer Networks", "Routing algorithms"),
    ("Phase 2 · Core CS", "Computer Networks", "TCP/UDP and congestion control"),
    ("Phase 2 · Core CS", "Computer Networks", "Application layer: HTTP, DNS, SMTP"),
    ("Phase 3 · Theory + Algorithms", "Theory of Computation", "DFA/NFA and regular languages"),
    ("Phase 3 · Theory + Algorithms", "Theory of Computation", "Regular expressions and pumping lemma"),
    ("Phase 3 · Theory + Algorithms", "Theory of Computation", "Context-free grammars"),
    ("Phase 3 · Theory + Algorithms", "Theory of Computation", "Pushdown automata"),
    ("Phase 3 · Theory + Algorithms", "Theory of Computation", "Turing machines"),
    ("Phase 3 · Theory + Algorithms", "Theory of Computation", "Decidability and complexity"),
    ("Phase 3 · Theory + Algorithms", "Compiler Design", "Compilation phases and lexing"),
    ("Phase 3 · Theory + Algorithms", "Compiler Design", "Parsing: top-down and bottom-up"),
    ("Phase 3 · Theory + Algorithms", "Compiler Design", "Syntax-directed translation"),
    ("Phase 3 · Theory + Algorithms", "Compiler Design", "Symbol tables and type checking"),
    ("Phase 3 · Theory + Algorithms", "Compiler Design", "Intermediate code and code generation"),
    ("Phase 3 · Theory + Algorithms", "Compiler Design", "Code optimization basics"),
    ("Phase 3 · Theory + Algorithms", "Algorithms", "Asymptotic analysis"),
    ("Phase 3 · Theory + Algorithms", "Algorithms", "Sorting and searching"),
    ("Phase 3 · Theory + Algorithms", "Algorithms", "Divide and conquer"),
    ("Phase 3 · Theory + Algorithms", "Algorithms", "Greedy algorithms"),
    ("Phase 3 · Theory + Algorithms", "Algorithms", "Dynamic programming"),
    ("Phase 3 · Theory + Algorithms", "Algorithms", "Graph algorithms: BFS/DFS, MST, shortest paths"),
    ("Phase 3 · Theory + Algorithms", "Algorithms", "NP-completeness basics"),
    ("Phase 4 · Placement Push", "Placement Prep", "GATE PYQs and full mock tests"),
    ("Phase 4 · Placement Push", "Placement Prep", "LeetCode/GFG problem practice"),
    ("Phase 4 · Placement Push", "Placement Prep", "Resume building"),
    ("Phase 4 · Placement Push", "Placement Prep", "Mock technical interviews"),
    ("Phase 4 · Placement Push", "Placement Prep", "HR and behavioral interviews"),
    ("Phase 4 · Placement Push", "Placement Prep", "Aptitude speed drills"),
    ("Phase 4 · Placement Push", "Communication", "Structured speaking: STAR and P.R.E.P methods"),
    ("Phase 4 · Placement Push", "Communication", "Active listening and concise answers"),
    ("Phase 4 · Placement Push", "Communication", "Self-introduction and 'tell me about yourself'"),
    ("Phase 4 · Placement Push", "Communication", "Online/phone interview etiquette"),
    ("Phase 4 · Placement Push", "Interview Skills", "Technical question approach (reason out loud)"),
    ("Phase 4 · Placement Push", "Interview Skills", "Behavioral questions (STAR method)"),
    ("Phase 4 · Placement Push", "Interview Skills", "HR questions: strengths, weaknesses, gaps, salary"),
    ("Phase 4 · Placement Push", "Interview Skills", "Questions to ask the interviewer"),
    ("Phase 4 · Placement Push", "Interview Skills", "Mock interviews (technical + HR)"),
    ("Phase 4 · Placement Push", "Group Discussion", "GD roles: initiator, contributor, summarizer"),
    ("Phase 4 · Placement Push", "Group Discussion", "Building arguments with data and examples"),
    ("Phase 4 · Placement Push", "Group Discussion", "Current affairs and general knowledge practice"),
    ("Phase 4 · Placement Push", "Group Discussion", "Mock group discussions"),
    ("Phase 4 · Placement Push", "Interview Deep-Dive", "OS deep-dive: process/thread, deadlock, virtual memory"),
    ("Phase 4 · Placement Push", "Interview Deep-Dive", "DBMS deep-dive: normalization, indexes, transactions"),
    ("Phase 4 · Placement Push", "Interview Deep-Dive", "Networks deep-dive: TCP/UDP, DNS, HTTP/HTTPS"),
    ("Phase 4 · Placement Push", "Interview Deep-Dive", "OOP/C deep-dive: memory, pointers, OOP principles"),
    ("Phase 4 · Placement Push", "Interview Deep-Dive", "DSA deep-dive: complexity, edge cases, optimization"),
    ("Phase 4 · Placement Push", "Interview Deep-Dive", "SQL practice: joins, aggregates, window functions"),
    ("Phase 4 · Placement Push", "Interview Deep-Dive", "System design basics: scalability, databases, caching"),
    ("Phase 4 · Placement Push", "GD: Technology", "AI vs human intelligence"),
    ("Phase 4 · Placement Push", "GD: Technology", "Will AI replace software engineers?"),
    ("Phase 4 · Placement Push", "GD: Technology", "Social media: regulate or self-govern?"),
    ("Phase 4 · Placement Push", "GD: Technology", "Is India ready for autonomous vehicles?"),
    ("Phase 4 · Placement Push", "GD: Technology", "5G/6G impact on India's economy"),
    ("Phase 4 · Placement Push", "GD: Technology", "Cryptocurrency: regulate or ban?"),
    ("Phase 4 · Placement Push", "GD: Technology", "Digital privacy in the age of personalization"),
    ("Phase 4 · Placement Push", "GD: Technology", "Internet of Things and the smart home"),
    ("Phase 4 · Placement Push", "GD: Technology", "Metaverse: hype or the future?"),
    ("Phase 4 · Placement Push", "GD: Technology", "Should coding be mandatory for all engineers?"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Is India's startup ecosystem overvalued?"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Has UPI made India truly cashless?"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Manufacturing vs services: India's priority"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Gig economy: exploitation or empowerment?"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Work from home vs office: the future of work"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Globalisation: growth or cultural erosion?"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Make in India: challenges and opportunities"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Freelancing vs full-time job security"),
    ("Phase 4 · Placement Push", "GD: Business & Economy", "Skill vs degree: what matters more?"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Social media: informing or dividing youth?"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Mental health awareness in India"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Gender equality in the workplace"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Reservation: helps or hurts India's progress?"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Uniform Civil Code: the debate"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Youth unemployment: causes and solutions"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Digital divide: internet access for all?"),
    ("Phase 4 · Placement Push", "GD: Social Issues", "Is technology making us less social?"),
    ("Phase 4 · Placement Push", "GD: Education", "Are colleges producing industry-ready graduates?"),
    ("Phase 4 · Placement Push", "GD: Education", "Online vs offline learning: has EdTech delivered?"),
    ("Phase 4 · Placement Push", "GD: Education", "Engineering ethics as a mandatory subject"),
    ("Phase 4 · Placement Push", "GD: Education", "Higher studies (MTech/MS) vs job: worth it?"),
    ("Phase 4 · Placement Push", "GD: Education", "Open-book exams: pros and cons"),
    ("Phase 4 · Placement Push", "GD: Education", "Soft skills vs technical skills in hiring"),
    ("Phase 4 · Placement Push", "GD: Environment & Sustainability", "Climate change: India's role and responsibility"),
    ("Phase 4 · Placement Push", "GD: Environment & Sustainability", "Electric vehicles vs hydrogen fuel cells"),
    ("Phase 4 · Placement Push", "GD: Environment & Sustainability", "Nuclear energy: solution or risk?"),
    ("Phase 4 · Placement Push", "GD: Environment & Sustainability", "Smart cities: progress or privacy nightmare?"),
    ("Phase 4 · Placement Push", "GD: Environment & Sustainability", "Air pollution: causes, effects, solutions"),
    ("Phase 4 · Placement Push", "GD: Environment & Sustainability", "Green energy transition and green jobs"),
    ("Phase 4 · Placement Push", "GD: Environment & Sustainability", "Sustainability vs economic growth"),
    ("Phase 4 · Placement Push", "GD: Current Affairs & Governance", "India's semiconductor push: realistic?"),
    ("Phase 4 · Placement Push", "GD: Current Affairs & Governance", "Space exploration vs basic infrastructure"),
    ("Phase 4 · Placement Push", "GD: Current Affairs & Governance", "Digital India: successes and challenges"),
    ("Phase 4 · Placement Push", "GD: Current Affairs & Governance", "Data localisation and digital sovereignty"),
    ("Phase 4 · Placement Push", "GD: Current Affairs & Governance", "Cashless society and the digital divide"),
    ("Phase 4 · Placement Push", "GD: Current Affairs & Governance", "Doing business in India: ease vs reality"),
    ("Phase 4 · Placement Push", "GD: Abstract Topics", "Is luck more important than hard work?"),
    ("Phase 4 · Placement Push", "GD: Abstract Topics", "Hard work vs smart work"),
    ("Phase 4 · Placement Push", "GD: Abstract Topics", "Money or happiness: what drives you?"),
    ("Phase 4 · Placement Push", "GD: Abstract Topics", "Is the pen mightier than the keyboard?"),
    ("Phase 4 · Placement Push", "GD: Abstract Topics", "Do deadlines destroy creativity?"),
    ("Phase 4 · Placement Push", "GD: Abstract Topics", "Failure: a stepping stone or a setback?"),
    ("Phase 4 · Placement Push", "GD: Abstract Topics", "Is the glass half full or half empty?"),
    ("Phase 4 · Placement Push", "GD: Career & Work", "Impact vs income: what to chase in your career?"),
    ("Phase 4 · Placement Push", "GD: Career & Work", "Startups vs established companies for learning"),
    ("Phase 4 · Placement Push", "GD: Career & Work", "GitHub vs GPA: what should companies judge?"),
    ("Phase 4 · Placement Push", "GD: Career & Work", "Leader or follower: which is more valuable?"),
    ("Phase 4 · Placement Push", "GD: Career & Work", "Work-life balance in the tech industry"),
    ("Phase 4 · Placement Push", "GD: Career & Work", "Passion as a career strategy"),
]

PREP_SEED_VERSION = 3

def _ensure_prep_tabs(wb):
    try:
        roadmap = wb.worksheet("Roadmap")
    except:
        roadmap = wb.add_worksheet("Roadmap", rows=len(PREP_ROADMAP) + 2, cols=6)
        roadmap.append_row(["Phase", "Subject", "Topic", "Status", "Due Date", "Notes"])
    try:
        wb.worksheet("PracticeLog")
    except:
        s = wb.add_worksheet("PracticeLog", rows=10, cols=7)
        s.append_row(["Date", "Subject", "Problems Solved", "Study Hours", "Mock Score", "Mock Total", "Notes"])
    try:
        wb.worksheet("PrepPlan")
    except:
        s = wb.add_worksheet("PrepPlan", rows=120, cols=10)
        s.append_row(["Day", "Date", "Subject", "Topic", "Kind", "Minutes", "Status", "Level", "Score", "Notes"])
    try:
        wb.worksheet("PrepResources")
    except:
        s = wb.add_worksheet("PrepResources", rows=30, cols=5)
        s.append_row(["Subject", "Topic", "Type", "Title", "URL"])

    # Versioned additive seeding: on a new seed version, append any topics from
    # the current syllabus that are missing (e.g. newly added subjects), without
    # touching existing rows or wiping progress. Batched to stay under the
    # Sheets API write quota (60 writes/min per user).
    cfg = wb.worksheet("SystemConfig")
    try:
        seeded_ver = int((cfg.acell("E1").value or "0").strip() or "0")
    except:
        seeded_ver = 0
    if seeded_ver < PREP_SEED_VERSION:
        all_values = roadmap.get_all_values()
        existing = {r[2].strip() for r in all_values[1:] if len(r) >= 3}
        to_add = [row for row in PREP_ROADMAP if row[2] not in existing]
        if to_add:
            roadmap.append_rows(
                [[phase, subject, topic, "Not Started", "", ""] for phase, subject, topic in to_add],
                value_input_option="USER_ENTERED",
            )
        cfg.update_acell("E1", str(PREP_SEED_VERSION))

def _prep_summary():
    roadmap = get_sheet("Roadmap")
    practice = get_sheet("PracticeLog")
    plan_ws = get_sheet("PrepPlan")
    res_ws = get_sheet("PrepResources")
    rows = _get_cached_records(roadmap) if roadmap else []
    prac = _get_cached_records(practice) if practice else []
    plan_rows = _get_cached_records(plan_ws) if plan_ws else []
    user_resources_raw = _get_cached_records(res_ws) if res_ws else []
    user_resources = []
    for i, r in enumerate(user_resources_raw):
        rr = dict(r)
        rr["_row"] = i
        user_resources.append(rr)

    subjects = {}
    order = []
    for row_idx, r in enumerate(rows):
        subj = r.get("Subject", "").strip()
        if not subj:
            continue
        r = dict(r)
        r["_row"] = row_idx
        r["_weight"] = GATE_WEIGHTS.get(subj, 0)
        if subj not in subjects:
            subjects[subj] = {"name": subj, "total": 0, "done": 0, "inprogress": 0, "topics": [], "weight": GATE_WEIGHTS.get(subj, 0)}
            order.append(subj)
        st = r.get("Status", "Not Started").strip()
        subjects[subj]["total"] += 1
        subjects[subj]["topics"].append(r)
        if st == "Done":
            subjects[subj]["done"] += 1
        elif st in ("In Progress", "Revision"):
            subjects[subj]["inprogress"] += 1

    total = sum(s["total"] for s in subjects.values())
    done = sum(s["done"] for s in subjects.values())
    overall = round(100 * done / total) if total else 0

    today = datetime.now().date()
    recommended = []
    seen = set()
    def _add(r):
        key = (r.get("Subject", ""), r.get("Topic", ""))
        if key not in seen and len(recommended) < 12:
            seen.add(key)
            recommended.append(r)

    # In-progress/revision first
    for row_idx, r in enumerate(rows):
        if r.get("Status", "").strip() in ("In Progress", "Revision"):
            rr = dict(r, _row=row_idx)
            rr["_weight"] = GATE_WEIGHTS.get(rr.get("Subject", "").strip(), 0)
            _add(rr)
    # Due soon
    for row_idx, r in enumerate(rows):
        d = r.get("Due Date", "").strip()
        if d and r.get("Status", "").strip() != "Done":
            try:
                rem = (datetime.strptime(d, "%Y-%m-%d").date() - today).days
                if 0 <= rem <= 7:
                    rr = dict(r, _row=row_idx)
                    rr["_weight"] = GATE_WEIGHTS.get(rr.get("Subject", "").strip(), 0)
                    _add(rr)
            except:
                pass
    # GATE-weighted not-started topics first, then others
    not_started = []
    for global_idx, r in enumerate(rows):
        if r.get("Status", "").strip() == "Not Started":
            rr = dict(r, _row=global_idx)
            rr["_weight"] = GATE_WEIGHTS.get(rr.get("Subject", "").strip(), 0)
            not_started.append(rr)
    def _roi_key(x):
        subj = x.get("Subject", "")
        roi = 0 if subj in MAX_ROI_SUBJECTS else 1
        fnd = FOUNDATION_FIRST.index(subj) if subj in FOUNDATION_FIRST else 99
        return (roi, fnd, -x.get("_weight", 0), x.get("Topic", ""))
    not_started.sort(key=_roi_key)
    for rr in not_started:
        _add(rr)

    dates = set()
    for p in prac:
        d = p.get("Date", "").strip()
        if d:
            try:
                dates.add(datetime.strptime(d, "%Y-%m-%d").date())
            except:
                pass
    streak = 0
    cursor = today if today in dates else today - timedelta(days=1)
    while cursor in dates:
        streak += 1
        cursor -= timedelta(days=1)

    total_problems = 0
    total_hours = 0.0
    latest_mock = None
    recent_practice = []
    for p_idx, p in enumerate(prac):
        p = dict(p)
        p["_row"] = p_idx
        try:
            total_problems += int(p.get("Problems Solved", 0) or 0)
        except:
            pass
        try:
            total_hours += float(p.get("Study Hours", 0) or 0)
        except:
            pass
        if p.get("Mock Score", ""):
            latest_mock = p
        recent_practice.append(p)
    recent_practice.reverse()

    # Plan parsing
    plan = []
    for i, p in enumerate(plan_rows):
        pr = dict(p)
        pr["_row"] = i
        plan.append(pr)
    today_str = today.strftime("%Y-%m-%d")
    today_plan = [p for p in plan if str(p.get("Date", "")).strip() == today_str]
    revision_cues = []
    for p in plan:
        try:
            d = datetime.strptime(str(p.get("Date", "")).strip(), "%Y-%m-%d").date()
        except:
            continue
        for lag in (1, 7, 21):
            rd = d + timedelta(days=lag)
            if rd == today and p.get("Subject") in MAX_ROI_SUBJECTS:
                revision_cues.append({"subject": p.get("Subject", ""), "topic": p.get("Topic", ""), "lag": lag, "day": p.get("Day", "")})
    next_pending = next((p for p in plan if str(p.get("Status", "")).strip().lower() not in ("done", "completed", "skipped")), None)

    # Determine current topic for diagnostic: prefer next_pending, else top recommended
    current = None
    if next_pending:
        current = {"subject": next_pending.get("Subject", ""), "topic": next_pending.get("Topic", ""), "row": None, "from_plan": True, "plan_row": next_pending.get("_row")}
        # find roadmap row
        for rr in rows:
            if rr.get("Subject", "").strip() == current["subject"] and rr.get("Topic", "").strip() == current["topic"]:
                # find its index
                pass
        for idx, rr in enumerate(rows):
            if rr.get("Subject", "").strip() == current["subject"] and rr.get("Topic", "").strip() == current["topic"]:
                current["row"] = idx
                break
    if not current and recommended:
        r0 = recommended[0]
        current = {"subject": r0.get("Subject", ""), "topic": r0.get("Topic", ""), "row": r0.get("_row"), "from_plan": False, "plan_row": None}

    current_resources = None
    current_questions = []
    if current and current.get("subject") and current.get("topic"):
        current_resources = _topic_resources(current["subject"], current["topic"], user_resources)
        current_questions = _diagnostic_questions_for(current["subject"], current["topic"])

    subjects_sorted = [subjects[s] for s in order]
    for s in subjects_sorted:
        s["gate"] = s["name"] in GATE_WEIGHTS
        s["weight"] = GATE_WEIGHTS.get(s["name"], 0)
        s["roi"] = s["name"] in MAX_ROI_SUBJECTS
    subjects_sorted.sort(key=lambda s: (0 if s["roi"] else 1, FOUNDATION_FIRST.index(s["name"]) if s["name"] in FOUNDATION_FIRST else 99, s["name"]))

    return {"rows": rows, "subjects": subjects_sorted, "total": total, "done": done,
            "overall": overall, "recommended": recommended[:12], "streak": streak,
            "total_problems": total_problems, "total_hours": round(total_hours, 1), "latest_mock": latest_mock,
            "recent_practice": recent_practice[:10],
            "plan": plan, "today_plan": today_plan, "next_pending": next_pending, "revision_cues": revision_cues,
            "current": current, "current_resources": current_resources, "current_questions": current_questions,
            "user_resources": user_resources, "free_test_papers": FREE_TEST_PAPERS,
            "general_resources": GENERAL_GATE_RESOURCES,
            "gate_weights": GATE_WEIGHTS, "today": today_str}

def _context_prep():
    summary = _prep_summary()
    if not summary["recommended"]:
        return "none"
    parts = [f"{r.get('Subject','')}: {r.get('Topic','')} ({r.get('Status','').strip()})" for r in summary["recommended"]]
    return "; ".join(parts)


GATE_WEIGHTS = {
    "Engineering Math": 13,
    "Digital Logic": 6,
    "Computer Organization": 8,
    "Programming & DSA": 15,
    "Algorithms": 7,
    "Theory of Computation": 9,
    "Compiler Design": 4,
    "Operating Systems": 9,
    "Databases": 7,
    "Computer Networks": 8,
    "Aptitude": 15,
}

MAX_ROI_SUBJECTS = {
    "Aptitude",
    "Engineering Math",
    "Programming & DSA",
    "Operating Systems",
    "Databases",
    "Computer Networks",
    "Algorithms",
    "Theory of Computation",
    "Computer Organization",
    "Digital Logic",
}

FOUNDATION_FIRST = [
    "Programming & DSA",
    "Engineering Math",
    "Aptitude",
    "Operating Systems",
    "Databases",
    "Computer Networks",
    "Digital Logic",
    "Computer Organization",
    "Theory of Computation",
    "Algorithms",
]

GATE_SUBJECT_RESOURCES = {
    "Engineering Math": {
        "videos": [
            {"title": "GATE Engineering Mathematics - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiFjZP4z1_3Kr3m3J5wu5Q8V"},
            {"title": "Discrete Mathematics - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRhqJPDXcvYlLfXPh37L89g3"},
        ],
        "notes": [
            {"title": "GeeksforGeeks GATE Maths Notes", "url": "https://www.geeksforgeeks.org/gate-cs-notes-gq/"},
            {"title": "GateOverflow Engineering Maths", "url": "https://gateoverflow.in/tag/engineering-mathematics"},
        ],
        "tests": [
            {"title": "GATE Overflow PYQ - Engg Maths", "url": "https://gateoverflow.in/questions/mathematics"},
            {"title": "Official GATE Previous Papers", "url": "https://gate2026.iitg.ac.in/download.html"},
        ],
    },
    "Digital Logic": {
        "videos": [
            {"title": "Digital Logic - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiGmXg4NoX6R31AsC5LeCPHe"},
            {"title": "Digital Electronics - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRjMH3mWf6kwqiTbT798eAOm"},
        ],
        "notes": [
            {"title": "GeeksforGeeks Digital Logic Notes", "url": "https://www.geeksforgeeks.org/digital-logic-logic-gates-gq/"},
            {"title": "GateOverflow Digital Logic", "url": "https://gateoverflow.in/tag/digital-logic"},
        ],
        "tests": [
            {"title": "GATE PYQs - Digital Logic (GO)", "url": "https://gateoverflow.in/questions/digital-logic"},
            {"title": "GeeksforGeeks DL Quiz", "url": "https://www.geeksforgeeks.org/digital-logic-gq/"},
        ],
    },
    "Computer Organization": {
        "videos": [
            {"title": "COA - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiHMonh3G6QNKq53C6oNXGrX"},
            {"title": "Computer Organization - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRgLLlzdgiTUKULKJPYc0A4q"},
        ],
        "notes": [
            {"title": "GeeksforGeeks COA Notes", "url": "https://www.geeksforgeeks.org/computer-organization-and-architecture-tutorials/"},
            {"title": "GateOverflow COA", "url": "https://gateoverflow.in/tag/co-and-architecture"},
        ],
        "tests": [
            {"title": "GATE PYQs - COA (GO)", "url": "https://gateoverflow.in/questions/co-and-architecture"},
            {"title": "GeeksforGeeks COA Quiz", "url": "https://www.geeksforgeeks.org/computer-organization-and-architecture-gq/"},
        ],
    },
    "Programming & DSA": {
        "videos": [
            {"title": "C Programming - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRggZZgYpPMUxdY1CYkZtARR"},
            {"title": "Data Structures - Jenny's Lectures", "url": "https://www.youtube.com/playlist?list=PLdo5W4Nhv31bbKJzrsKfMpo_grxuLl8LU"},
        ],
        "notes": [
            {"title": "GeeksforGeeks DSA Tutorial", "url": "https://www.geeksforgeeks.org/learn-data-structures-and-algorithms-dsa-tutorial/"},
            {"title": "GateOverflow Programming & DS", "url": "https://gateoverflow.in/tag/programming-in-c"},
        ],
        "tests": [
            {"title": "GATE PYQs - Programming/DS (GO)", "url": "https://gateoverflow.in/questions/programming-in-c"},
            {"title": "GeeksforGeeks DS Quiz", "url": "https://www.geeksforgeeks.org/data-structure-gq/"},
        ],
    },
    "Algorithms": {
        "videos": [
            {"title": "Algorithms - Abdul Bari", "url": "https://www.youtube.com/playlist?list=PLDN4rrl48XKpZkf03iYFl-O29szjTrs_O"},
            {"title": "Algorithms - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiHcmS4i14bI0VrMbZTUvlTa"},
        ],
        "notes": [
            {"title": "GeeksforGeeks Algorithms", "url": "https://www.geeksforgeeks.org/fundamentals-of-algorithms/"},
            {"title": "GateOverflow Algorithms", "url": "https://gateoverflow.in/tag/algorithms"},
        ],
        "tests": [
            {"title": "GATE PYQs - Algorithms (GO)", "url": "https://gateoverflow.in/questions/algorithms"},
            {"title": "GeeksforGeeks Algo Quiz", "url": "https://www.geeksforgeeks.org/algorithms-gq/"},
        ],
    },
    "Theory of Computation": {
        "videos": [
            {"title": "TOC - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiFM9Lj5G9G_76adtyb4ef7i"},
            {"title": "TOC - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRgp46KUv4ZY69yXmpwKOIev"},
        ],
        "notes": [
            {"title": "GeeksforGeeks TOC Notes", "url": "https://www.geeksforgeeks.org/theory-of-computation-automata-tutorials/"},
            {"title": "GateOverflow TOC", "url": "https://gateoverflow.in/tag/theory-of-computation"},
        ],
        "tests": [
            {"title": "GATE PYQs - TOC (GO)", "url": "https://gateoverflow.in/questions/theory-of-computation"},
            {"title": "GeeksforGeeks TOC Quiz", "url": "https://www.geeksforgeeks.org/theory-of-computation-gq/"},
        ],
    },
    "Compiler Design": {
        "videos": [
            {"title": "Compiler Design - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiEKtKSIHYusizkESC42diyc"},
            {"title": "Compiler Design - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRjT3oJxFXRgjPNzeS-LFY-q"},
        ],
        "notes": [
            {"title": "GeeksforGeeks Compiler Design", "url": "https://www.geeksforgeeks.org/compiler-design-tutorials/"},
            {"title": "GateOverflow Compiler Design", "url": "https://gateoverflow.in/tag/compiler-design"},
        ],
        "tests": [
            {"title": "GATE PYQs - Compiler Design (GO)", "url": "https://gateoverflow.in/questions/compiler-design"},
            {"title": "GeeksforGeeks Compiler Quiz", "url": "https://www.geeksforgeeks.org/compiler-design-gq/"},
        ],
    },
    "Operating Systems": {
        "videos": [
            {"title": "OS - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiGz9donHRrE9I3Mwn6XdP8p"},
            {"title": "OS - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRiVhbXDGLXDk_OQAeuVcp2O"},
        ],
        "notes": [
            {"title": "GeeksforGeeks OS Notes", "url": "https://www.geeksforgeeks.org/operating-systems/"},
            {"title": "GateOverflow OS", "url": "https://gateoverflow.in/tag/operating-system"},
        ],
        "tests": [
            {"title": "GATE PYQs - OS (GO)", "url": "https://gateoverflow.in/questions/operating-system"},
            {"title": "GeeksforGeeks OS Quiz", "url": "https://www.geeksforgeeks.org/operating-systems-gq/"},
        ],
    },
    "Databases": {
        "videos": [
            {"title": "DBMS - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiFAN6I8CuViBuCdJgiOkT2Y"},
            {"title": "DBMS - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRi_CUQ-FXxgzKQ1dwr_ZJWZ"},
        ],
        "notes": [
            {"title": "GeeksforGeeks DBMS Notes", "url": "https://www.geeksforgeeks.org/dbms/"},
            {"title": "GateOverflow Databases", "url": "https://gateoverflow.in/tag/databases"},
        ],
        "tests": [
            {"title": "GATE PYQs - DBMS (GO)", "url": "https://gateoverflow.in/questions/databases"},
            {"title": "GeeksforGeeks DBMS Quiz", "url": "https://www.geeksforgeeks.org/dbms-gq/"},
        ],
    },
    "Computer Networks": {
        "videos": [
            {"title": "Computer Networks - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiGFBD2-2joCpWOLUrDLvVV_"},
            {"title": "Computer Networks - Neso Academy", "url": "https://www.youtube.com/playlist?list=PLBlnK6fEyqRgMCUAG0XRw78UA8qnv6jEx"},
        ],
        "notes": [
            {"title": "GeeksforGeeks CN Notes", "url": "https://www.geeksforgeeks.org/computer-network-tutorials/"},
            {"title": "GateOverflow CN", "url": "https://gateoverflow.in/tag/computer-networks"},
        ],
        "tests": [
            {"title": "GATE PYQs - CN (GO)", "url": "https://gateoverflow.in/questions/computer-networks"},
            {"title": "GeeksforGeeks CN Quiz", "url": "https://www.geeksforgeeks.org/computer-networks-gq/"},
        ],
    },
    "Aptitude": {
        "videos": [
            {"title": "GATE Aptitude - Gate Smashers", "url": "https://www.youtube.com/playlist?list=PLxCzCOWd7aiGmXg4NoX6R31AsC5LeCPHe"},
            {"title": "Aptitude - Feel Free to Learn", "url": "https://www.youtube.com/playlist?list=PLpyc33gOcbVA4qXMoQ5vmhefTruk5t9lt"},
        ],
        "notes": [
            {"title": "GeeksforGeeks Aptitude", "url": "https://www.geeksforgeeks.org/aptitude-questions-and-answers/"},
            {"title": "IndiaBix Aptitude (free)", "url": "https://www.indiabix.com/"},
        ],
        "tests": [
            {"title": "GATE PYQs - General Aptitude (GO)", "url": "https://gateoverflow.in/questions/general-aptitude"},
            {"title": "IndiaBix Practice Tests", "url": "https://www.indiabix.com/online-test/aptitude-test/"},
        ],
    },
}

FREE_TEST_PAPERS = [
    {"title": "Official GATE Previous Year Papers (IIT)", "url": "https://gate2026.iitg.ac.in/download.html", "note": "Official papers + answer keys"},
    {"title": "GateOverflow Previous Year Questions", "url": "https://gateoverflow.in/questions", "note": "Topic-wise PYQs with community answers"},
    {"title": "GeeksforGeeks GATE CS PYQs", "url": "https://www.geeksforgeeks.org/gate-cs-previous-year-question-papers/", "note": "Year-wise papers with solutions"},
    {"title": "GATE CSE Topic-wise Tests (GeeksforGeeks)", "url": "https://www.geeksforgeeks.org/gate-cs-notes-gq/", "note": "Free subject/topic quizzes"},
    {"title": "NPTEL GATE Portal (Mock Tests)", "url": "https://gate.nptel.ac.in/", "note": "Free mock tests by IITs/NPTEL"},
]

GENERAL_GATE_RESOURCES = [
    {"title": "GATE & CSE Resources - Gate Notes (GitHub)", "url": "https://github.com/baquer/GATE-and-CSE-Resources-for-Students/tree/master/Gate_Notes", "note": "Community-collected GATE notes/PDFs by subject"},
    {"title": "GATE CSE Resource Tracker (Google Sheet)", "url": "https://docs.google.com/spreadsheets/d/1As59CVH3AVzfKhK0t_Aw3rmF6RY9i2E-e0q2r349LwA/edit?gid=634347005#gid=634347005", "note": "Structured topic/resource sheet"},
]


def _is_gate_topic(subject, topic):
    gd_prefixes = ("GD:", "Interview", "Communication", "Group Discussion", "Placement Prep")
    if subject in ("Communication", "Group Discussion", "Interview Skills", "Interview Deep-Dive", "Placement Prep"):
        return False
    if subject.startswith("GD"):
        return False
    return subject in GATE_WEIGHTS or subject in ("Programming & DSA", "Engineering Math", "Aptitude", "Algorithms", "Databases")


def _topic_resources(subject, topic, user_resources=None):
    base = GATE_SUBJECT_RESOURCES.get(subject, {"videos": [], "notes": [], "tests": []})
    merged = {
        "videos": list(base.get("videos", [])),
        "notes": list(base.get("notes", [])),
        "tests": list(base.get("tests", [])),
        "custom": [],
    }
    topic_l = (topic or "").lower()
    for r in (user_resources or []):
        if (r.get("Subject", "").strip().lower() == (subject or "").lower()
                and (not r.get("Topic", "").strip() or r.get("Topic", "").strip().lower() == topic_l)):
            merged["custom"].append(r)
    return merged


def _diagnostic_questions_for(subject, topic):
    bank = {
        ("Programming & DSA", "arrays and strings"): [
            "Can you explain how arrays are laid out in memory and compute an element address?",
            "Can you implement two-pointer or sliding-window techniques without hints?",
            "Can you analyze time/space complexity of your string/array solution?",
        ],
        ("Operating Systems", "deadlocks"): [
            "Can you state the 4 necessary conditions for deadlock?",
            "Can you detect a deadlock using a resource allocation graph or Banker's algorithm?",
            "Can you explain prevention vs avoidance vs detection/recovery?",
        ],
        ("Databases", "normalization and functional dependencies"): [
            "Can you compute closure of an attribute set?",
            "Can you decompose a relation into 3NF/BCNF and check lossless join?",
            "Can you identify candidate keys from a set of FDs?",
        ],
    }
    key = (subject, (topic or "").strip().lower())
    if key in bank:
        return bank[key]
    return [
        f"Can you define the core concepts of '{topic}' clearly?",
        f"Can you solve a basic GATE-level problem on '{topic}' without notes?",
        f"Can you explain common pitfalls and edge cases for '{topic}'?",
    ]


_DIAGNOSTICS = {}
_DIAGNOSTIC_TTL = 3600

DIAGNOSTIC_PLANS = {
    "beginner": {
        "minutes": 30,
        "label": "Foundation repair",
        "kind": "Learn + PYQs",
        "retest": "after 2 days",
        "summary": "Watch one concept video, rewrite formulas/definitions, then solve 5 basic PYQs.",
        "steps": [
            "10 min: watch/read the core concept only",
            "10 min: write formulas, definitions and one worked example",
            "10 min: solve basic PYQs with hints allowed",
            "Recheck the same topic after 2 days",
        ],
    },
    "intermediate": {
        "minutes": 35,
        "label": "PYQ strengthening",
        "kind": "PYQs + Revise",
        "retest": "after 4 days",
        "summary": "Quick concept recap, then solve 8 mixed PYQs and review every error.",
        "steps": [
            "5 min: recall formulas/definitions without notes",
            "20 min: solve 8 mixed PYQs without hints",
            "10 min: classify errors (concept / calculation / misread)",
            "Recheck the same topic after 4 days",
        ],
    },
    "strong": {
        "minutes": 25,
        "label": "Timed PYQ polish",
        "kind": "Timed PYQs",
        "retest": "after 7 days",
        "summary": "Skip long theory. Do timed PYQs, analyse traps, then keep it in spaced revision.",
        "steps": [
            "15 min: solve 6 PYQs under time",
            "10 min: review only wrong/guessed questions",
            "Add this topic to D+7 revision",
            "Move to the next high-ROI topic",
        ],
    },
}


def _get_diagnostic(token):
    token = (token or "").strip()
    if not token:
        return None
    rec = _DIAGNOSTICS.get(token)
    if not rec:
        return None
    if rec.get("expires", 0) < time.time():
        _DIAGNOSTICS.pop(token, None)
        return None
    return rec


def _diagnostic_prompt(subject, topic):
    return (
        f"Create a short GATE CSE diagnostic quiz for the single topic: '{topic}' in '{subject}'.\n"
        f"Generate exactly 4 multiple-choice questions, original but GATE-style.\n"
        f"Coverage must be: (1) core concept/definition, (2) basic numerical or application, "
        f"(3) common pitfall/edge case, (4) higher-order GATE-style twist.\n"
        f"Each question must be answerable from standard GATE CSE preparation material.\n"
        f"Make options plausible and concise. Exactly 4 options per question. Exactly one correct option.\n"
        f"Use answer_index as a zero-based integer: 0 for first option, 1 for second, 2 for third, 3 for fourth.\n"
        f"Before finalizing each answer, mentally verify it. Explanation must include brief reasoning.\n"
        f"Respond ONLY with valid JSON, no markdown, no backticks:\n"
        f"{{\"questions\":[{{\"question\":\"...\",\"options\":[\"...\",\"...\",\"...\",\"...\"],\"answer_index\":0,\"explanation\":\"...\"}}]}}"
    )


def _sanitize_diagnostic(raw, subject, topic):
    parsed = _extract_json(raw)
    if not isinstance(parsed, dict):
        return []
    questions = parsed.get("questions") or parsed.get("items") or []
    if not isinstance(questions, list):
        return []
    cleaned = []
    for item in questions:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or item.get("q") or "").strip()
        options = item.get("options") or item.get("choices") or []
        if isinstance(options, dict):
            options = [options.get(k, "") for k in ("A", "B", "C", "D", "a", "b", "c", "d") if options.get(k)]
        if not isinstance(options, list):
            continue
        options = [str(o).strip() for o in options if str(o).strip()]
        if not question or len(options) < 3:
            continue
        answer = item.get("answer_index", item.get("correct_index", item.get("answer")))
        if isinstance(answer, str):
            a = answer.strip().upper()
            if a in ("A", "B", "C", "D"):
                answer = ord(a) - ord("A")
            elif a.isdigit():
                answer = int(a)
        try:
            answer = int(answer)
        except:
            continue
        if answer < 0 or answer >= len(options):
            continue
        explanation = str(item.get("explanation") or item.get("why") or "").strip()
        cleaned.append({
            "question": question,
            "options": options[:4],
            "answer_index": answer,
            "explanation": explanation or "Review this concept in the linked notes/PYQs.",
        })
        if len(cleaned) == 4:
            break
    return cleaned


def _verify_diagnostic(questions, subject, topic):
    if not questions:
        return []
    prompt = (
        f"You are a strict GATE CSE answer verifier for subject '{subject}', topic '{topic}'.\n"
        f"For each question below, independently solve it and determine the single correct option.\n"
        f"Do NOT trust the provided answer. Keep the same questions and options; only correct the answer/explanation.\n"
        f"For code/recurrence/numeric questions, compute step by step before deciding.\n"
        f"Return answer_index as a zero-based integer for the given options array.\n"
        f"Also return answer_text containing the exact option text you selected.\n"
        f"The answer_index MUST point to answer_text. If ambiguous or no option is correct, set answer_index to -1.\n"
        f"Respond ONLY with valid JSON, no markdown, no backticks:\n"
        f"{{\"verified\":[{{\"answer_index\":0,\"answer_text\":\"...\",\"explanation\":\"brief reason\"}}]}}\n\n"
        f"Questions:\n{json.dumps(questions, ensure_ascii=False)}"
    )
    raw = gemini_chat(prompt)
    parsed = _extract_json(raw)
    if not isinstance(parsed, dict):
        return questions
    verified = parsed.get("verified") or parsed.get("questions") or parsed.get("answers") or []
    if not isinstance(verified, list):
        return questions
    out = []
    for i, q in enumerate(questions):
        v = verified[i] if i < len(verified) and isinstance(verified[i], dict) else {}
        answer = v.get("answer_index", v.get("correct_index", v.get("answer")))
        answer_text = str(v.get("answer_text") or v.get("correct_option") or "").strip()
        if isinstance(answer, str):
            a = answer.strip().upper()
            if a in ("A", "B", "C", "D"):
                answer = ord(a) - ord("A")
            elif a.lstrip("-").isdigit():
                answer = int(a)
        try:
            answer = int(answer)
        except:
            answer = -1
        options = q.get("options", [])
        if answer_text:
            norm = answer_text.strip().lower()
            matches = [idx for idx, opt in enumerate(options) if str(opt).strip().lower() == norm]
            if len(matches) == 1:
                answer = matches[0]
        explanation = str(v.get("explanation") or v.get("why") or q.get("explanation") or "").strip()
        if answer < 0 or answer >= len(options):
            continue
        fixed = dict(q)
        fixed["answer_index"] = answer
        fixed["explanation"] = explanation or q.get("explanation", "")
        out.append(fixed)
    return out if len(out) == len(questions) else (out or questions)


def _level_and_plan(score, total):
    level, _ = _level_from_score(score, total)
    return level, DIAGNOSTIC_PLANS[level]


def _apply_diagnostic(subject, topic, score, total, level, source, notes=""):
    wb = get_workbook()
    roadmap = wb.worksheet("Roadmap")
    plan_ws = wb.worksheet("PrepPlan")
    plan = DIAGNOSTIC_PLANS[level]
    score_text = f"{score}/{total}"
    tag = f"[Level:{level} score:{score_text}]"

    records = _get_cached_records(roadmap)
    for idx, r in enumerate(records):
        if r.get("Subject", "").strip() == subject and r.get("Topic", "").strip() == topic:
            note_val = re.sub(r"\[Level:[^\]]*\]", "", str(r.get("Notes", "") or "")).strip()
            note_val = f"{note_val} {tag} {plan['summary']}".strip()[:500]
            roadmap.update_acell(f"D{idx + 2}", "In Progress")
            roadmap.update_acell(f"F{idx + 2}", note_val)
            break

    plan_records = _get_cached_records(plan_ws)
    for idx, p in enumerate(plan_records):
        if p.get("Subject", "").strip() == subject and p.get("Topic", "").strip() == topic:
            plan_ws.update_acell(f"E{idx + 2}", plan["kind"])
            plan_ws.update_acell(f"F{idx + 2}", str(plan["minutes"]))
            plan_ws.update_acell(f"H{idx + 2}", level)
            plan_ws.update_acell(f"I{idx + 2}", score_text)
            plan_ws.update_acell(f"J{idx + 2}", plan["summary"][:500])

    try:
        prac = wb.worksheet("PracticeLog")
        prac.append_row([
            datetime.now().strftime("%Y-%m-%d"),
            subject,
            0,
            0,
            "",
            "",
            f"{source} diagnostic: {topic} {score_text} ({level}). {notes}".strip()[:500],
        ])
        _clear_cache("PracticeLog")
    except:
        pass

    _ping(wb)
    _clear_cache("Roadmap")
    _clear_cache("PrepPlan")


# ---------- Dashboard ----------
@app.route("/")
def index():
    wb = get_workbook()
    _maybe_daily_reset(wb)
    daily = wb.worksheet("DailyTasks")
    reminders = wb.worksheet("Reminders")
    goals = wb.worksheet("Goals")
    salah = wb.worksheet("Salah")

    tasks = _get_cached_records(daily)
    pending_tasks = [t for t in tasks if t.get("Status", "").strip() != "Completed"]

    rem_all = _get_cached_records(reminders)
    upcoming = []
    for r in rem_all:
        if r.get("Status", "").strip().lower() != "completed":
            due = r.get("Due Date", "").strip()
            upcoming.append((r, due))
    upcoming.sort(key=lambda x: x[1])
    upcoming = upcoming[:3]

    goals_recs = _get_cached_records(goals)
    goal_count = len(goals_recs)

    prayers = _get_cached_records(salah)
    prayer_done = sum(1 for p in prayers if p.get("Status", "").strip() == "Done")

    exams_sheet = get_sheet("Exams")
    exams = []
    if exams_sheet:
        for e in _get_cached_records(exams_sheet):
            d = e.get("Date", "")
            try:
                e["_remaining"] = (datetime.strptime(d, "%Y-%m-%d") - datetime.now()).days
            except:
                e["_remaining"] = None
            exams.append(e)

    habits_sheet = get_sheet("Habits")
    habits = []
    if habits_sheet:
        habits = _get_cached_records(habits_sheet)

    today_idx = datetime.now().weekday()  # Mon=0
    weekday_label = WEEKDAYS[today_idx]

    prep_summary = _prep_summary()

    return render_template("index.html", pending_count=len(pending_tasks),
                           upcoming=upcoming, prayer_done=prayer_done,
                           goal_count=goal_count, exams=exams, habits=habits,
                           weekday_label=weekday_label, today_idx=today_idx + 1,
                           reminders=rem_all, prep=prep_summary)

# ---------- Tasks ----------
@app.route("/tasks", methods=["GET", "POST"])
def tasks():
    wb = get_workbook()
    _maybe_daily_reset(wb)
    daily = wb.worksheet("DailyTasks")
    if request.method == "POST":
        task = request.form.get("task", "").strip()
        time = request.form.get("time", "12:00").strip()
        if task:
            daily.append_row(["Pending", time, task])
            _ping(wb)
            _clear_cache("DailyTasks")
            flash("Task added!", "success")
        return redirect(url_for("tasks"))
    tasks = _get_cached_records(daily)
    old_pending = []
    try:
        raw = wb.worksheet("SystemConfig").acell("C1").value or ""
        if raw:
            old_pending = json.loads(raw)
    except:
        pass
    return render_template("tasks.html", tasks=tasks, old_pending=old_pending)

@app.route("/tasks/toggle/<int:row>")
def tasks_toggle(row):
    wb = get_workbook()
    daily = wb.worksheet("DailyTasks")
    records = _get_cached_records(daily)
    if 0 <= row < len(records):
        current = records[row].get("Status", "").strip()
        new_status = "Completed" if current != "Completed" else "Pending"
        daily.update_acell(f"A{row + 2}", new_status)
        _ping(wb)
        _clear_cache("DailyTasks")
        flash("Task updated!", "success")
    return redirect(url_for("tasks"))

@app.route("/tasks/delete/<int:row>")
def tasks_delete(row):
    wb = get_workbook()
    daily = wb.worksheet("DailyTasks")
    records = _get_cached_records(daily)
    if 0 <= row < len(records):
        daily.delete_rows(row + 2)
        _ping(wb)
        _clear_cache("DailyTasks")
        flash("Task deleted!", "success")
    return redirect(url_for("tasks"))

@app.route("/tasks/keep-old")
def tasks_keep_old():
    wb = get_workbook()
    cfg = wb.worksheet("SystemConfig")
    raw = (cfg.acell("C1").value or "").strip()
    if raw:
        try:
            pending = json.loads(raw)
            daily = wb.worksheet("DailyTasks")
            existing = _get_cached_records(daily)
            existing_keys = {
                (r.get("Time (HH:MM)", "").strip().lower(), r.get("Task", "").strip().lower())
                for r in existing
            }
            new_rows = []
            kept = 0
            for t in pending:
                key = (t.get("Time (HH:MM)", "").strip().lower(), t.get("Task", "").strip().lower())
                if key in existing_keys:
                    continue
                new_rows.append(["Pending", t.get("Time (HH:MM)", ""), t.get("Task", "")])
                existing_keys.add(key)
                kept += 1
            if new_rows:
                daily.append_rows(new_rows, value_input_option="USER_ENTERED")
            cfg.update_acell("C1", "")
            _ping(wb)
            _clear_cache("DailyTasks")
            flash(f"Kept {kept} task(s) from yesterday!", "success")
        except:
            flash("Could not restore tasks.", "danger")
    return redirect(url_for("tasks"))

@app.route("/tasks/remove-old")
def tasks_remove_old():
    wb = get_workbook()
    cfg = wb.worksheet("SystemConfig")
    raw = (cfg.acell("C1").value or "").strip()
    if raw:
        try:
            pending = json.loads(raw)
            cfg.update_acell("C1", "")
            _ping(wb)
            flash(f"Discarded {len(pending)} task(s) from yesterday.", "info")
        except:
            pass
    return redirect(url_for("tasks"))

# ---------- Reminders ----------
@app.route("/reminders", methods=["GET", "POST"])
def reminders():
    wb = get_workbook()
    rem = wb.worksheet("Reminders")
    if request.method == "POST":
        item = request.form.get("item", "").strip()
        typ = request.form.get("type", "General").strip()
        due = request.form.get("due_date", "").strip()
        next_url = request.form.get("next", "").strip()
        if item and due:
            rem.append_row([due, "pending", typ, item])
            _ping(wb)
            _clear_cache("Reminders")
            flash("Reminder added!", "success")
        if next_url:
            return redirect(next_url)
        return redirect(url_for("reminders"))
    rems = _get_cached_records(rem)
    return render_template("reminders.html", reminders=rems)

@app.route("/reminders/toggle/<int:row>")
def reminders_toggle(row):
    wb = get_workbook()
    rem = wb.worksheet("Reminders")
    records = _get_cached_records(rem)
    if 0 <= row < len(records):
        current = records[row].get("Status", "").strip().lower()
        new_status = "completed" if current != "completed" else "pending"
        rem.update_acell(f"B{row + 2}", new_status)
        _ping(wb)
        _clear_cache("Reminders")
        flash("Reminder updated!", "success")
    return redirect(url_for("reminders"))

# ---------- Prayers ----------
@app.route("/prayers")
def prayers():
    wb = get_workbook()
    _maybe_daily_reset(wb)
    salah = wb.worksheet("Salah")
    prayers = _get_cached_records(salah)
    return render_template("prayers.html", prayers=prayers)

@app.route("/prayers/done/<int:row>")
def prayers_done(row):
    wb = get_workbook()
    salah = wb.worksheet("Salah")
    records = _get_cached_records(salah)
    if 0 <= row < len(records):
        salah.update_acell(f"C{row + 2}", "Done")
        _ping(wb)
        _clear_cache("Salah")
        flash("Prayer marked as done!", "success")
    return redirect(url_for("prayers"))

# ---------- Goals ----------
@app.route("/goals", methods=["GET", "POST"])
def goals():
    wb = get_workbook()
    goals_s = wb.worksheet("Goals")
    if request.method == "POST":
        goal = request.form.get("goal", "").strip()
        if goal:
            goals_s.append_row([goal])
            _ping(wb)
            _clear_cache("Goals")
            flash("Goal added!", "success")
        return redirect(url_for("goals"))
    goals_list = _get_cached_records(goals_s)
    return render_template("goals.html", goals=goals_list)

@app.route("/goals/delete/<int:row>")
def goals_delete(row):
    wb = get_workbook()
    goals_s = wb.worksheet("Goals")
    records = _get_cached_records(goals_s)
    if 0 <= row < len(records):
        goals_s.delete_rows(row + 2)
        _ping(wb)
        _clear_cache("Goals")
        flash("Goal deleted!", "success")
    return redirect(url_for("goals"))

# ---------- Chat ----------
@app.route("/chat", methods=["GET", "POST"])
def chat():
    reply = None
    if request.method == "POST":
        user_text = request.form.get("message", "").strip()
        if user_text:
            wb = get_workbook()
            daily = wb.worksheet("DailyTasks")
            rem = wb.worksheet("Reminders")
            goals_s = wb.worksheet("Goals")

            tasks_prompt = "; ".join([f"{r.get('Task','')} ({r.get('Status','')})" for r in _get_cached_records(daily)])
            rem_prompt = "; ".join([f"{r.get('Item','')} ({r.get('Status','')})" for r in _get_cached_records(rem)])

            today = datetime.now().strftime("%Y-%m-%d %A")
            prompt = (
                f"My Assistant sheets:\n"
                f"- DailyTasks: columns Status (Pending/Completed), Time (HH:MM), Task\n"
                f"- Reminders: columns Due Date (YYYY-MM-DD), Status (pending/completed), Type, Item\n"
                f"- Goals: columns Goal Description\n\n"
                f"Today is {today}.\nCurrent tasks: {tasks_prompt}\nCurrent reminders: {rem_prompt}\n"
                f"The user said: \"{user_text}\"\n\n"
                f"Respond ONLY with valid JSON. No markdown, no backticks.\n"
                f"For general chat: {{\"action\": \"chat\", \"reply\": \"...\"}}\n"
                f"To add a daily task: {{\"action\": \"add_task\", \"data\": {{\"task\": \"...\", \"time\": \"HH:MM\"}}, \"reply\": \"...\"}}\n"
                f"To add a reminder: {{\"action\": \"add_reminder\", \"data\": {{\"item\": \"...\", \"type\": \"...\", \"due_date\": \"YYYY-MM-DD\"}}, \"reply\": \"...\"}}\n"
                f"To add a goal: {{\"action\": \"add_goal\", \"data\": {{\"goal\": \"...\"}}, \"reply\": \"...\"}}\n"
                f"Keep replies under 25 words."
            )
            raw = gemini_chat(prompt)
            try:
                parsed = _extract_json(raw)
                if parsed is None:
                    raise ValueError("no json")
                action = parsed.get("action", "chat")
                data = parsed.get("data", {})
                reply_text = parsed.get("reply", "Done!")

                if action == "add_task":
                    daily.append_row(["Pending", data.get("time", "12:00"), data.get("task", "")])
                    _ping(wb)
                    _clear_cache("DailyTasks")
                    reply = f"✅ Task added: {data.get('task', '')}"
                elif action == "add_reminder":
                    rem.append_row([data.get("due_date", ""), "pending", data.get("type", "General"), data.get("item", "")])
                    _ping(wb)
                    _clear_cache("Reminders")
                    reply = f"✅ Reminder added: {data.get('item', '')}"
                elif action == "add_goal":
                    goals_s.append_row([data.get("goal", "")])
                    _ping(wb)
                    _clear_cache("Goals")
                    reply = f"✅ Goal added: {data.get('goal', '')}"
                else:
                    reply = reply_text
            except:
                reply = raw
    return render_template("chat.html", reply=reply)

# ---------- Schedule Planner ----------
@app.route("/schedule", methods=["GET", "POST"])
def schedule():
    schedule_data = None
    if request.method == "POST":
        user_input = request.form.get("user_input", "").strip()
        if "approve" in request.form:
            schedule_json = request.form.get("schedule_json", "")
            if schedule_json:
                try:
                    items = json.loads(schedule_json)
                    selected = [int(i) for i in request.form.getlist("selected")]
                    if selected:
                        items = [items[i] for i in selected if 0 <= i < len(items)]
                    if items:
                        wb = get_workbook()
                        daily = wb.worksheet("DailyTasks")
                        new_rows = [["Pending", item.get("time", ""), item.get("task", "")] for item in items]
                        daily.append_rows(new_rows, value_input_option="USER_ENTERED")
                        _ping(wb)
                        _clear_cache("DailyTasks")
                        flash(f"Schedule approved! {len(items)} item(s) added.", "success")
                    else:
                        flash("No items selected. Nothing was added.", "info")
                except:
                    flash("Could not save schedule.", "danger")
            return redirect(url_for("schedule"))
        if "modify" in request.form:
            schedule_json = request.form.get("schedule_json", "")
            modify_input = request.form.get("modify_input", "").strip()
            try:
                current = json.loads(schedule_json) if schedule_json else []
            except:
                current = []
            if modify_input and current:
                try:
                    rem = get_workbook().worksheet("Reminders")
                    rem_list = "; ".join([f"{r.get('Item','')} due {r.get('Due Date','')}" for r in _get_cached_records(rem) if r.get('Status','').strip().lower() != 'completed'])
                except:
                    rem_list = ""
                today = datetime.now().strftime("%Y-%m-%d %A")
                exams_list = _context_exams()
                habits_today = _context_habits(days_ahead=0)
                prep_topics = _context_prep()
                prompt = (
                    f"Today is {today}.\nHere is the current proposed daily schedule:\n{json.dumps(current)}\n\n"
                    f"Upcoming reminders: {rem_list}\n\n"
                    f"Exams: {exams_list}\nToday's habits not yet done: {habits_today}\n\n"
                    f"Prep topics to focus: {prep_topics}\n\n"
                    f"The user wants these changes to the schedule: {modify_input}\n\n"
                    f"Apply the changes and return the COMPLETE updated schedule, keeping the exact same JSON format and time strings (HH:MM or HH:MM-HH:MM).\n"
                    f"Use the exams, habits, and prep topics context if the changes reference them.\n"
                    f"Respond ONLY with valid JSON. No markdown, no backticks.\n"
                    f"{{\"schedule\": [{{\"time\": \"09:00-10:30\", \"task\": \"...\", \"type\": \"class/study/task/reminder\"}}, ...], \"notes\": \"...\"}}"
                )
                raw = gemini_chat(prompt)
                parsed = _extract_json(raw)
                if parsed and parsed.get("schedule"):
                    schedule_data = parsed.get("schedule", [])
                    flash("Schedule updated with your changes!", "success")
                else:
                    schedule_data = current
                    flash("Could not apply changes. Keeping the previous schedule.", "danger")
            else:
                schedule_data = current
            return render_template("schedule.html", schedule=schedule_data)
        if user_input:
            wb = get_workbook()
            daily = wb.worksheet("DailyTasks")
            rem = wb.worksheet("Reminders")
            tasks_list = "; ".join([f"{r.get('Task','')} ({r.get('Status','')})" for r in _get_cached_records(daily)])
            rem_list = "; ".join([f"{r.get('Item','')} due {r.get('Due Date','')}" for r in _get_cached_records(rem) if r.get('Status','').strip().lower() != 'completed'])
            today = datetime.now().strftime("%Y-%m-%d %A")
            exams_list = _context_exams()
            habits_today = _context_habits(days_ahead=0)
            prep_topics = _context_prep()
            prompt = (
                f"Today is {today}.\nThe user's input: {user_input}\n\n"
                f"Pending tasks: {tasks_list}\nUpcoming reminders: {rem_list}\n\n"
                f"Exams: {exams_list}\nToday's habits not yet done: {habits_today}\n\n"
                f"Prep topics to focus: {prep_topics}\n\n"
                f"Build a daily schedule assigning tasks/reminders to specific time blocks.\n"
                f"Class Timings(Mon-Fri): 09:00-16:15, dont schedule anything 30 minutes before or after. If there is any tasks ~5 minutes, add it during breaks between classes.\n"
                f"Better to schedule around the prayer times. Add 15-20 minute break for prayers\n"
                f"Go through the pending reminders one by one and include each as a 'reminder' type item in the schedule, then the user will decide which ones to keep.\n"
                f"Also look at the exams: if any exam is today or within the next few days, add a focused study/revise block for that subject as a 'study' item.\n"
                f"Also include a short time block for each of today's not-yet-done habits as 'task' items, keeping them small (15-30 min).\n"
                f"Also include a 45-60 minute 'study' block for the first 1-2 prep topics listed under 'Prep topics' (these update themselves as you progress).\n"
                f"Respond ONLY with valid JSON. No markdown, no backticks.\n"
                f"{{\"schedule\": [{{\"time\": \"09:00-10:30\", \"task\": \"...\", \"type\": \"class/study/task/reminder\"}}, ...], \"notes\": \"...\"}}"
            )
            raw = gemini_chat(prompt)
            try:
                parsed = _extract_json(raw)
                if parsed is None:
                    raise ValueError("no json")
                schedule_data = parsed.get("schedule", [])
            except:
                flash("Could not parse schedule from Gemini. Try rephrasing.", "danger")
    return render_template("schedule.html", schedule=schedule_data)

# ---------- Weekly Schedule ----------
@app.route("/weekly", methods=["GET", "POST"])
def weekly():
    weekly_data = None
    if request.method == "POST":
        if "approve" in request.form:
            weekly_json = request.form.get("weekly_json", "")
            if weekly_json:
                try:
                    plan = json.loads(weekly_json)
                    wb = get_workbook()
                    daily = wb.worksheet("DailyTasks")
                    added = 0
                    new_rows = []
                    for day_entry in plan:
                        day_name = day_entry.get("day", "").strip()
                        for item in day_entry.get("schedule", []):
                            task_text = item.get("task", "")
                            if day_name:
                                task_text = f"[{day_name}] {task_text}"
                            new_rows.append(["Pending", item.get("time", ""), task_text])
                            added += 1
                    if new_rows:
                        daily.append_rows(new_rows, value_input_option="USER_ENTERED")
                    _ping(wb)
                    _clear_cache("DailyTasks")
                    flash(f"Weekly plan saved! {added} task(s) added.", "success")
                except:
                    flash("Could not save weekly plan.", "danger")
            return redirect(url_for("weekly"))
        user_input = request.form.get("user_input", "").strip()
        if user_input:
            wb = get_workbook()
            daily = wb.worksheet("DailyTasks")
            rem = wb.worksheet("Reminders")
            tasks_list = "; ".join([f"{r.get('Task','')} ({r.get('Status','')})" for r in _get_cached_records(daily)])
            rem_list = "; ".join([f"{r.get('Item','')} due {r.get('Due Date','')}" for r in _get_cached_records(rem) if r.get('Status','').strip().lower() != 'completed'])
            today = datetime.now().strftime("%Y-%m-%d %A")
            exams_list = _context_exams()
            habits_week = _context_habits(days_ahead=None)
            prep_topics = _context_prep()
            prompt = (
                f"Today is {today}.\nThe user's input: {user_input}\n\n"
                f"Pending tasks: {tasks_list}\nUpcoming reminders: {rem_list}\n\n"
                f"Exams: {exams_list}\nWeekly habits tracker (✅=done, ❌=not done): {habits_week}\n\n"
                f"Prep topics to focus: {prep_topics}\n\n"
                f"Build a WEEKLY schedule (Mon-Sun) assigning tasks/reminders to specific time blocks.\n"
                f"Spread exams and reminders across the appropriate days: put a focused study/revise block for each exam on the days leading up to it.\n"
                f"Schedule each habit on the days it is not yet done.\n"
                f"Also spread the prep topics over the week: give each of the first 4-5 prep topics a 45-60 minute 'study' block on different days (these update themselves as you progress).\n"
                f"Respond ONLY with valid JSON. No markdown, no backticks.\n"
                f"{{\"weekly\": [{{\"day\": \"Monday\", \"schedule\": [{{\"time\": \"09:00-10:30\", \"task\": \"...\", \"type\": \"class/study/task/reminder\"}}, ...]}}, ...], \"notes\": \"...\"}}"
            )
            raw = gemini_chat(prompt)
            try:
                parsed = _extract_json(raw)
                if parsed is None:
                    raise ValueError("no json")
                weekly_data = parsed.get("weekly", [])
            except:
                flash("Could not parse weekly schedule from Gemini.", "danger")
    return render_template("weekly.html", weekly=weekly_data)

# ---------- Habits ----------
@app.route("/habits")
def habits():
    habits_s = get_sheet("Habits")
    if not habits_s:
        return render_template("habits.html", habits=[], weekday_label=WEEKDAYS[datetime.now().weekday()], today_idx=datetime.now().weekday() + 1)
    habits_list = _get_cached_records(habits_s)
    weekday_label = WEEKDAYS[datetime.now().weekday()]
    today_idx = datetime.now().weekday() + 1  # 1-indexed for column
    return render_template("habits.html", habits=habits_list, weekday_label=weekday_label, today_idx=today_idx)

@app.route("/habits/add", methods=["POST"])
def habits_add():
    habit = request.form.get("habit", "").strip()
    if habit:
        wb = get_workbook()
        habits_s = wb.worksheet("Habits")
        if habits_s:
            row = ["❌"] * 7
            row.insert(0, habit)
            habits_s.append_row(row)
            _ping(wb)
            _clear_cache("Habits")
            flash("Habit added!", "success")
    return redirect(url_for("habits"))

@app.route("/habits/toggle/<int:row>/<int:day>")
def habits_toggle(row, day):
    wb = get_workbook()
    habits_s = wb.worksheet("Habits")
    if habits_s:
        records = _get_cached_records(habits_s)
        if 0 <= row < len(records):
            col_letter = chr(ord("B") + day)
            current = records[row].get(WEEKDAYS[day], "❌")
            new_val = "✅" if current != "✅" else "❌"
            habits_s.update_acell(f"{col_letter}{row + 2}", new_val)
            _ping(wb)
            _clear_cache("Habits")
    return redirect(url_for("habits"))

# ---------- Exams ----------
@app.route("/exams", methods=["GET", "POST"])
def exams():
    wb = get_workbook()
    try:
        exams_s = wb.worksheet("Exams")
    except:
        exams_s = None
    if request.method == "POST":
        subject = request.form.get("subject", "").strip()
        date = request.form.get("date", "").strip()
        notes = request.form.get("notes", "").strip()
        if subject and date:
            if not exams_s:
                exams_s = wb.add_worksheet("Exams", rows=10, cols=3)
                exams_s.append_row(["Subject", "Date", "Notes"])
            exams_s.append_row([subject, date, notes])
            _ping(wb)
            _clear_cache("Exams")
            flash("Exam added!", "success")
        return redirect(url_for("exams"))
    exams_list = []
    if exams_s:
        for e in _get_cached_records(exams_s):
            d = e.get("Date", "")
            try:
                e["_remaining"] = (datetime.strptime(d, "%Y-%m-%d") - datetime.now()).days
            except:
                e["_remaining"] = None
            exams_list.append(e)
    return render_template("exams.html", exams=exams_list)

@app.route("/exams/delete/<int:row>")
def exams_delete(row):
    wb = get_workbook()
    try:
        exams_s = wb.worksheet("Exams")
    except:
        return redirect(url_for("exams"))
    records = _get_cached_records(exams_s)
    if 0 <= row < len(records):
        exams_s.delete_rows(row + 2)
        _ping(wb)
        _clear_cache("Exams")
        flash("Exam deleted!", "success")
    return redirect(url_for("exams"))

# ---------- Prep / Roadmap ----------
@app.route("/prep", methods=["GET", "POST"])
def prep():
    wb = get_workbook()
    _maybe_daily_reset(wb)
    _ensure_prep_tabs(wb)
    roadmap = wb.worksheet("Roadmap")
    practice = wb.worksheet("PracticeLog")
    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "add_topic":
            subject = request.form.get("subject", "").strip()
            topic = request.form.get("topic", "").strip()
            phase = request.form.get("phase", "").strip() or "Phase 1 A� Foundations"
            due = request.form.get("due_date", "").strip()
            notes = request.form.get("notes", "").strip()
            if subject and topic:
                roadmap.append_row([phase, subject, topic, "Not Started", due, notes])
                _ping(wb)
                _clear_cache("Roadmap")
                flash(f"Topic added: {topic}", "success")
        elif action == "add_practice":
            subject = request.form.get("subject", "").strip() or "General"
            problems = request.form.get("problems", "0").strip() or "0"
            hours = request.form.get("hours", "0").strip() or "0"
            mock_score = request.form.get("mock_score", "").strip()
            mock_total = request.form.get("mock_total", "").strip()
            notes = request.form.get("notes", "").strip()
            practice.append_row([datetime.now().strftime("%Y-%m-%d"), subject, problems, hours, mock_score, mock_total, notes])
            _ping(wb)
            _clear_cache("PracticeLog")
            flash("Practice logged!", "success")
        return redirect(url_for("prep"))
    summary = _prep_summary()
    focus_subject = request.args.get("subject", "").strip()
    focus_topic = request.args.get("topic", "").strip()
    focus_level = request.args.get("level", "").strip()
    focus_minutes = request.args.get("minutes", "").strip()
    quiz_token = request.args.get("quiz", "").strip()
    diagnostic = _get_diagnostic(quiz_token)
    summary["quiz"] = None
    summary["diagnostic_result"] = None
    if diagnostic:
        if not focus_subject or not focus_topic:
            focus_subject = diagnostic.get("subject", "")
            focus_topic = diagnostic.get("topic", "")
        if diagnostic.get("subject") == focus_subject and diagnostic.get("topic") == focus_topic:
            summary["quiz"] = diagnostic
            summary["diagnostic_result"] = diagnostic.get("result")
            if diagnostic.get("result"):
                focus_level = diagnostic["result"].get("level", "")
                focus_minutes = str(diagnostic["result"].get("minutes", ""))
    if focus_subject and focus_topic:
        summary["current"] = {"subject": focus_subject, "topic": focus_topic, "row": None, "from_plan": False, "plan_row": None}
        for idx, rr in enumerate(summary["rows"]):
            if rr.get("Subject", "").strip() == focus_subject and rr.get("Topic", "").strip() == focus_topic:
                summary["current"]["row"] = idx
                break
        summary["current_resources"] = _topic_resources(focus_subject, focus_topic, summary.get("user_resources"))
        summary["current_questions"] = _diagnostic_questions_for(focus_subject, focus_topic)
    summary["focus_level"] = focus_level
    summary["focus_minutes"] = focus_minutes
    return render_template("prep.html", prep=summary)

@app.route("/prep/topic/<int:row>/advance")
def prep_topic_advance(row):
    wb = get_workbook()
    roadmap = wb.worksheet("Roadmap")
    records = _get_cached_records(roadmap)
    if 0 <= row < len(records):
        current = records[row].get("Status", "Not Started").strip()
        nxt = STATUS_FLOW[(STATUS_FLOW.index(current) + 1) % len(STATUS_FLOW)] if current in STATUS_FLOW else "In Progress"
        roadmap.update_acell(f"D{row + 2}", nxt)
        _ping(wb)
        _clear_cache("Roadmap")
        flash(f"Topic marked: {nxt}", "success")
    return redirect(url_for("prep"))

@app.route("/prep/topic/<int:row>/notes", methods=["POST"])
def prep_topic_notes(row):
    wb = get_workbook()
    roadmap = wb.worksheet("Roadmap")
    records = _get_cached_records(roadmap)
    if 0 <= row < len(records):
        notes = request.form.get("notes", "").strip()
        roadmap.update_acell(f"F{row + 2}", notes)
        _ping(wb)
        _clear_cache("Roadmap")
        flash("Notes saved!", "success")
    return redirect(url_for("prep"))

@app.route("/prep/topic/<int:row>/delete")
def prep_topic_delete(row):
    wb = get_workbook()
    roadmap = wb.worksheet("Roadmap")
    records = _get_cached_records(roadmap)
    if 0 <= row < len(records):
        roadmap.delete_rows(row + 2)
        _ping(wb)
        _clear_cache("Roadmap")
        flash("Topic removed.", "info")
    return redirect(url_for("prep"))

@app.route("/prep/topic/<int:row>/today")
def prep_topic_today(row):
    wb = get_workbook()
    roadmap = wb.worksheet("Roadmap")
    records = _get_cached_records(roadmap)
    if 0 <= row < len(records):
        t = records[row]
        daily = wb.worksheet("DailyTasks")
        task_text = f"Study: {t.get('Topic', '')} ({t.get('Subject', '')})"
        daily.append_row(["Pending", "18:00", task_text])
        _ping(wb)
        _clear_cache("DailyTasks")
        flash("Added to today's tasks!", "success")
    return redirect(url_for("prep"))

@app.route("/prep/practice/<int:row>/delete")
def prep_practice_delete(row):
    wb = get_workbook()
    practice = wb.worksheet("PracticeLog")
    records = _get_cached_records(practice)
    if 0 <= row < len(records):
        practice.delete_rows(row + 2)
        _ping(wb)
        _clear_cache("PracticeLog")
        flash("Practice entry removed.", "info")
    return redirect(url_for("prep"))


def _level_from_score(score, total):
    try:
        pct = (float(score) / float(total)) * 100 if float(total) > 0 else 0
    except:
        pct = 0
    if pct < 40:
        return "beginner", 45
    if pct < 75:
        return "intermediate", 35
    return "strong", 25


@app.route("/prep/diagnose", methods=["POST"])
def prep_diagnose():
    wb = get_workbook()
    roadmap = wb.worksheet("Roadmap")
    subject = request.form.get("subject", "").strip()
    topic = request.form.get("topic", "").strip()
    score = request.form.get("score", "0").strip() or "0"
    total = request.form.get("total", "3").strip() or "3"
    confidence = request.form.get("confidence", "low").strip()
    notes = request.form.get("notes", "").strip()
    minutes_pref = request.form.get("minutes", "30").strip() or "30"
    level, suggested = _level_from_score(score, total)
    if confidence == "high" and level == "beginner":
        level = "intermediate"
    if confidence == "low" and level == "strong":
        level = "intermediate"
    minutes = suggested
    try:
        minutes_pref_int = max(20, min(90, int(minutes_pref)))
        if minutes_pref_int >= minutes:
            minutes = minutes_pref_int
    except:
        pass
    _apply_diagnostic(subject, topic, score, total, level, "Self-check", notes)
    minutes = DIAGNOSTIC_PLANS[level]["minutes"]
    flash(f"Level set to {level} for {topic}. Topic plan adjusted to {minutes} min/day.", "success")
    return redirect(url_for("prep", subject=subject, topic=topic, level=level, minutes=minutes))


@app.route("/prep/diagnostic/start", methods=["POST"])
def prep_diagnostic_start():
    subject = request.form.get("subject", "").strip()
    topic = request.form.get("topic", "").strip()
    if not subject or not topic:
        flash("Choose a topic first.", "danger")
        return redirect(url_for("prep"))
    raw = gemini_chat(_diagnostic_prompt(subject, topic))
    questions = _sanitize_diagnostic(raw, subject, topic)
    questions = _verify_diagnostic(questions, subject, topic)
    if len(questions) < 3:
        flash("Could not generate enough verified GATE questions. Try again.", "danger")
        return redirect(url_for("prep", subject=subject, topic=topic))
    token = uuid.uuid4().hex
    _DIAGNOSTICS[token] = {
        "token": token,
        "subject": subject,
        "topic": topic,
        "questions": questions,
        "expires": time.time() + _DIAGNOSTIC_TTL,
        "result": None,
    }
    return redirect(url_for("prep", quiz=token, subject=subject, topic=topic))


@app.route("/prep/diagnostic/submit", methods=["POST"])
def prep_diagnostic_submit():
    token = request.form.get("token", "").strip()
    diagnostic = _get_diagnostic(token)
    if not diagnostic or diagnostic.get("result"):
        flash("Diagnostic expired or already submitted. Start a new one.", "warning")
        return redirect(url_for("prep", subject=diagnostic.get("subject", ""), topic=diagnostic.get("topic", "")) if diagnostic else url_for("prep"))
    questions = diagnostic["questions"]
    results = []
    score = 0
    for i, q in enumerate(questions):
        raw_answer = request.form.get(f"q_{i}", "").strip()
        selected = None
        if raw_answer.isdigit():
            selected = int(raw_answer)
        correct = int(q["answer_index"])
        is_correct = selected == correct
        if is_correct:
            score += 1
        results.append({
            "question": q["question"],
            "options": q["options"],
            "selected": selected,
            "correct": correct,
            "correct_option": q["options"][correct] if 0 <= correct < len(q["options"]) else "",
            "is_correct": is_correct,
            "explanation": q.get("explanation", ""),
        })
    total = len(questions)
    level, plan = _level_and_plan(score, total)
    _apply_diagnostic(diagnostic["subject"], diagnostic["topic"], score, total, level, "AI diagnostic", "")
    diagnostic["result"] = {
        "score": score,
        "total": total,
        "level": level,
        "minutes": plan["minutes"],
        "label": plan["label"],
        "summary": plan["summary"],
        "steps": plan["steps"],
        "retest": plan["retest"],
        "results": results,
    }
    diagnostic["expires"] = time.time() + _DIAGNOSTIC_TTL
    flash(f"Scored {score}/{total}. Level: {level}. Topic plan updated.", "success")
    return redirect(url_for("prep", quiz=token, subject=diagnostic["subject"], topic=diagnostic["topic"], level=level, minutes=plan["minutes"]))


@app.route("/prep/diagnostic/cancel/<token>")
def prep_diagnostic_cancel(token):
    diagnostic = _get_diagnostic(token)
    _DIAGNOSTICS.pop(token, None)
    if diagnostic:
        return redirect(url_for("prep", subject=diagnostic.get("subject", ""), topic=diagnostic.get("topic", "")))
    return redirect(url_for("prep"))


@app.route("/prep/diagnostic/ask", methods=["POST"])
def prep_diagnostic_ask():
    token = request.form.get("token", "").strip()
    q_index = request.form.get("q_index", "").strip()
    doubt = request.form.get("doubt", "").strip()
    diagnostic = _get_diagnostic(token)
    if not diagnostic or not diagnostic.get("result"):
        flash("Diagnostic expired. Start a new one.", "warning")
        return redirect(url_for("prep"))
    try:
        q_index = int(q_index)
    except:
        return redirect(url_for("prep", quiz=token, subject=diagnostic.get("subject"), topic=diagnostic.get("topic")))
    results = diagnostic["result"].get("results", [])
    if q_index < 0 or q_index >= len(results) or not doubt:
        return redirect(url_for("prep", quiz=token, subject=diagnostic.get("subject"), topic=diagnostic.get("topic")))
    item = results[q_index]
    prompt = (
        f"You are a strict GATE CSE tutor. Verify the answer carefully.\n"
        f"Subject: {diagnostic.get('subject')}\nTopic: {diagnostic.get('topic')}\n\n"
        f"Question: {item.get('question')}\n"
        f"Options: {json.dumps(item.get('options', []), ensure_ascii=False)}\n"
        f"Student selected: {item.get('options', [])[item['selected']] if isinstance(item.get('selected'), int) and 0 <= item.get('selected') < len(item.get('options', [])) else 'No answer'}\n"
        f"Marked correct answer: {item.get('correct_option')}\n"
        f"Explanation given: {item.get('explanation')}\n"
        f"Student's doubt: {doubt}\n\n"
        f"Solve/verify step by step. If the marked answer is wrong, clearly state the correct option and why. "
        f"If it is correct, explain clearly why the student's doubt/confusion happens.\n"
        f"Respond ONLY with valid JSON: {{\"reply\": \"...\"}}"
    )
    raw = gemini_chat(prompt)
    parsed = _extract_json(raw)
    reply = ""
    if isinstance(parsed, dict):
        reply = str(parsed.get("reply") or parsed.get("answer") or parsed.get("response") or "").strip()
    if not reply:
        reply = (raw or "").strip()
        if reply.startswith("{") or reply.startswith("Error:"):
            if reply.startswith("Error:"):
                pass
            else:
                reply = "Could not verify right now. Please try again."
    item["doubt"] = doubt
    item["doubt_answer"] = reply[:2500]
    diagnostic["expires"] = time.time() + _DIAGNOSTIC_TTL
    return redirect(url_for("prep", quiz=token, subject=diagnostic.get("subject"), topic=diagnostic.get("topic")))


@app.route("/prep/generate-plan", methods=["POST"])
def prep_generate_plan():
    wb = get_workbook()
    _ensure_prep_tabs(wb)
    plan_ws = wb.worksheet("PrepPlan")
    roadmap = wb.worksheet("Roadmap")
    records = _get_cached_records(roadmap)
    user_resources = _get_cached_records(wb.worksheet("PrepResources"))

    start_minutes = request.form.get("start_minutes", "30").strip() or "30"
    try:
        start_minutes = max(20, min(90, int(start_minutes)))
    except:
        start_minutes = 30
    days = 45
    ordered = []
    for idx, r in enumerate(records):
        st = r.get("Status", "").strip()
        if st == "Done":
            continue
        subj = r.get("Subject", "").strip()
        topic = r.get("Topic", "").strip()
        if not subj or not topic:
            continue
        weight = GATE_WEIGHTS.get(subj, 0)
        if subj not in MAX_ROI_SUBJECTS:
            continue
        ordered.append({"row": idx, "subject": subj, "topic": topic, "status": st, "weight": weight})
    def _key(x):
        st = x["status"]
        pri = 0 if st in ("In Progress", "Revision") else 1
        roi = 0 if x["subject"] in MAX_ROI_SUBJECTS else 1
        fnd = FOUNDATION_FIRST.index(x["subject"]) if x["subject"] in FOUNDATION_FIRST else 99
        return (pri, roi, fnd, -x["weight"], x["topic"])
    ordered.sort(key=_key)

    # clear existing plan (keep header)
    try:
        plan_ws.clear()
        plan_ws.append_row(["Day", "Date", "Subject", "Topic", "Kind", "Minutes", "Status", "Level", "Score", "Notes"])
    except:
        pass

    # generate 45-day plan, 1 main topic per day, starting at start_minutes
    plan_rows = []
    today = datetime.now().date()
    minutes = start_minutes
    topic_idx = 0
    for day in range(1, days + 1):
        date_str = (today + timedelta(days=day - 1)).strftime("%Y-%m-%d")
        if not ordered:
            break
        item = ordered[topic_idx % len(ordered)]
        level = "beginner"
        note = ""
        for r in records:
            if r.get("Subject", "").strip() == item["subject"] and r.get("Topic", "").strip() == item["topic"]:
                note = r.get("Notes", "")
                break
        m = None
        try:
            import re as _re
            m = _re.search(r"\[Level:(beginner|intermediate|strong)", note or "")
        except:
            m = None
        if m:
            level = m.group(1)
        day_minutes = minutes
        if level == "beginner":
            day_minutes = min(minutes, 35)
        elif level == "intermediate":
            day_minutes = min(max(minutes, 30), 45)
        else:
            day_minutes = min(max(minutes, 25), 35)

        if day % 7 == 0 and minutes < 60:
            minutes = min(60, minutes + 5)

        foundation_topics = {
            ("Programming & DSA", "C basics: variables, control flow, functions"),
            ("Programming & DSA", "Arrays and strings"),
            ("Programming & DSA", "Recursion"),
            ("Programming & DSA", "Linked lists"),
            ("Programming & DSA", "Stacks and queues"),
            ("Engineering Math", "Propositional and first-order logic"),
            ("Engineering Math", "Sets, relations, functions"),
            ("Engineering Math", "Combinatorics and counting"),
            ("Engineering Math", "Matrices and determinants"),
            ("Engineering Math", "Probability"),
            ("Aptitude", "Quantitative: numbers, percentages, ratios"),
            ("Aptitude", "Time-work and speed-distance"),
            ("Aptitude", "Permutations, combinations, probability"),
            ("Aptitude", "Logical reasoning: series, syllogisms, puzzles"),
        }
        key = (item["subject"], item["topic"])
        phase = "Foundation" if key in foundation_topics else "Core / PYQ"
        if day % 7 == 1:
            kind = "Diagnostic + Foundation" if phase == "Foundation" else "Diagnostic + PYQ"
        elif day % 7 == 0:
            kind = "Revision + Quiz"
        else:
            kind = "Learn + PYQs"
        notes = f"{phase} · 60-70% PYQs/problems"
        plan_rows.append([day, date_str, item["subject"], item["topic"], kind, day_minutes, "Pending", level, "", notes])

        advance = 1
        if level == "beginner" and (day % 2 == 1) and phase == "Foundation":
            advance = 0
        if kind == "Revision + Quiz":
            advance = 1
        topic_idx += advance
        if topic_idx >= len(ordered):
            weak = [i for i, x in enumerate(ordered) if x["status"] in ("In Progress", "Revision") or x["weight"] >= 8]
            topic_idx = weak[0] if weak else 0

    if plan_rows:
        plan_ws.append_rows(plan_rows, value_input_option="USER_ENTERED")
    _clear_cache("PrepPlan")
    flash(f"45-day plan generated ({len(plan_rows)} days). Starts at {start_minutes} min/day.", "success")
    return redirect(url_for("prep"))


@app.route("/prep/plan/<int:row>/done")
def prep_plan_done(row):
    wb = get_workbook()
    plan_ws = wb.worksheet("PrepPlan")
    records = _get_cached_records(plan_ws)
    if 0 <= row < len(records):
        plan_ws.update_acell(f"G{row + 2}", "Done")
        _clear_cache("PrepPlan")
        # also nudge roadmap status
        subject = records[row].get("Subject", "").strip()
        topic = records[row].get("Topic", "").strip()
        roadmap = wb.worksheet("Roadmap")
        rrecs = _get_cached_records(roadmap)
        for idx, r in enumerate(rrecs):
            if r.get("Subject", "").strip() == subject and r.get("Topic", "").strip() == topic:
                cur = r.get("Status", "").strip()
                if cur in ("Not Started", ""):
                    roadmap.update_acell(f"D{idx + 2}", "In Progress")
                    _clear_cache("Roadmap")
                break
        flash("Plan day marked done.", "success")
    return redirect(url_for("prep"))


@app.route("/prep/plan/<int:row>/skip")
def prep_plan_skip(row):
    wb = get_workbook()
    plan_ws = wb.worksheet("PrepPlan")
    records = _get_cached_records(plan_ws)
    if 0 <= row < len(records):
        plan_ws.update_acell(f"G{row + 2}", "Skipped")
        _clear_cache("PrepPlan")
        flash("Plan day skipped (you can regenerate later).", "info")
    return redirect(url_for("prep"))


@app.route("/prep/resource/add", methods=["POST"])
def prep_resource_add():
    wb = get_workbook()
    _ensure_prep_tabs(wb)
    res = wb.worksheet("PrepResources")
    subject = request.form.get("subject", "").strip()
    topic = request.form.get("topic", "").strip()
    rtype = request.form.get("type", "note").strip() or "note"
    title = request.form.get("title", "").strip()
    url = request.form.get("url", "").strip()
    if subject and title and url:
        res.append_row([subject, topic, rtype, title, url])
        _clear_cache("PrepResources")
        flash("Resource added.", "success")
    else:
        flash("Subject, title and URL are required.", "danger")
    return redirect(url_for("prep"))


@app.route("/prep/resource/<int:row>/delete")
def prep_resource_delete(row):
    wb = get_workbook()
    res = wb.worksheet("PrepResources")
    records = _get_cached_records(res)
    if 0 <= row < len(records):
        res.delete_rows(row + 2)
        _clear_cache("PrepResources")
        flash("Resource removed.", "info")
    return redirect(url_for("prep"))

if __name__ == "__main__":
    app.run(host="0.0.0.0", debug=True, use_reloader=False, port=5000)
