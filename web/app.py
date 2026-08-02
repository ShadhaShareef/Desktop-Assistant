import os
import json
import time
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
    rows = _get_cached_records(roadmap) if roadmap else []
    prac = _get_cached_records(practice) if practice else []

    subjects = {}
    order = []
    for row_idx, r in enumerate(rows):
        subj = r.get("Subject", "").strip()
        if not subj:
            continue
        r = dict(r)
        r["_row"] = row_idx
        if subj not in subjects:
            subjects[subj] = {"name": subj, "total": 0, "done": 0, "inprogress": 0, "topics": []}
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

    for row_idx, r in enumerate(rows):
        if r.get("Status", "").strip() in ("In Progress", "Revision"):
            _add(dict(r, _row=row_idx))
    for row_idx, r in enumerate(rows):
        d = r.get("Due Date", "").strip()
        if d and r.get("Status", "").strip() != "Done":
            try:
                rem = (datetime.strptime(d, "%Y-%m-%d").date() - today).days
                if 0 <= rem <= 7:
                    _add(dict(r, _row=row_idx))
            except:
                pass
    phase_order = {}
    for idx, r in enumerate(rows):
        p = r.get("Phase", "").strip()
        phase_order.setdefault(p, idx)
    for global_idx, r in sorted(enumerate(rows), key=lambda x: phase_order.get(x[1].get("Phase", "").strip(), 999)):
        if r.get("Status", "").strip() == "Not Started":
            _add(dict(r, _row=global_idx))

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

    return {"rows": rows, "subjects": [subjects[s] for s in order], "total": total, "done": done,
            "overall": overall, "recommended": recommended[:12], "streak": streak,
            "total_problems": total_problems, "total_hours": round(total_hours, 1), "latest_mock": latest_mock,
            "recent_practice": recent_practice[:10]}

def _context_prep():
    summary = _prep_summary()
    if not summary["recommended"]:
        return "none"
    parts = [f"{r.get('Subject','')}: {r.get('Topic','')} ({r.get('Status','').strip()})" for r in summary["recommended"]]
    return "; ".join(parts)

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
    roadmap = wb.worksheet("Roadmap")
    practice = wb.worksheet("PracticeLog")
    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "add_topic":
            subject = request.form.get("subject", "").strip()
            topic = request.form.get("topic", "").strip()
            phase = request.form.get("phase", "").strip() or "Phase 1 · Foundations"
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

if __name__ == "__main__":
    app.run(debug=True, port=5000)
