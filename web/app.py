import os
import json
import time
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from flask import Flask, render_template, request, redirect, url_for, flash
from datetime import datetime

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
        completed_rows = []
        pending_data = []
        for i, t in enumerate(tasks):
            status = t.get("Status", "").strip()
            if status == "Completed":
                completed_rows.append(i + 2)
            else:
                pending_data.append(t)
        for r in sorted(completed_rows, reverse=True):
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

def get_workbook():
    now = time.time()
    if _wb_cache["wb"] and _wb_cache["expires"] > now:
        return _wb_cache["wb"]
    client = get_client()
    wb = client.open("My Assistant")
    try:
        wb.worksheet("SystemConfig")
    except:
        s = wb.add_worksheet("SystemConfig", rows=1, cols=1)
        s.update("A1", [["0"]])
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

    return render_template("index.html", pending_count=len(pending_tasks),
                           upcoming=upcoming, prayer_done=prayer_done,
                           goal_count=goal_count, exams=exams, habits=habits,
                           weekday_label=weekday_label, today_idx=today_idx + 1,
                           reminders=rem_all)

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

@app.route("/tasks/keep-old")
def tasks_keep_old():
    wb = get_workbook()
    cfg = wb.worksheet("SystemConfig")
    raw = (cfg.acell("C1").value or "").strip()
    if raw:
        try:
            pending = json.loads(raw)
            daily = wb.worksheet("DailyTasks")
            for t in pending:
                daily.append_row(["Pending", t.get("Time", ""), t.get("Task", "")])
            cfg.update_acell("C1", "")
            _ping(wb)
            _clear_cache("DailyTasks")
            flash(f"Kept {len(pending)} task(s) from yesterday!", "success")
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
                        for item in items:
                            daily.append_row(["Pending", item.get("time", ""), item.get("task", "")])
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
                prompt = (
                    f"Today is {today}.\nHere is the current proposed daily schedule:\n{json.dumps(current)}\n\n"
                    f"Upcoming reminders: {rem_list}\n\n"
                    f"Exams: {exams_list}\nToday's habits not yet done: {habits_today}\n\n"
                    f"The user wants these changes to the schedule: {modify_input}\n\n"
                    f"Apply the changes and return the COMPLETE updated schedule, keeping the exact same JSON format and time strings (HH:MM or HH:MM-HH:MM).\n"
                    f"Use the exams and habits context if the changes reference them.\n"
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
            prompt = (
                f"Today is {today}.\nThe user's input: {user_input}\n\n"
                f"Pending tasks: {tasks_list}\nUpcoming reminders: {rem_list}\n\n"
                f"Exams: {exams_list}\nToday's habits not yet done: {habits_today}\n\n"
                f"Build a daily schedule assigning tasks/reminders to specific time blocks.\n"
                f"Class Timings(Mon-Fri): 09:00-16:15, dont schedule anything 30 minutes before or after. If there is any tasks ~5 minutes, add it during breaks between classes.\n"
                f"Better to schedule around the prayer times. Add 15-20 minute break for prayers\n"
                f"Go through the pending reminders one by one and include each as a 'reminder' type item in the schedule, then the user will decide which ones to keep.\n"
                f"Also look at the exams: if any exam is today or within the next few days, add a focused study/revise block for that subject as a 'study' item.\n"
                f"Also include a short time block for each of today's not-yet-done habits as 'task' items, keeping them small (15-30 min).\n"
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
                    for day_entry in plan:
                        day_name = day_entry.get("day", "").strip()
                        for item in day_entry.get("schedule", []):
                            task_text = item.get("task", "")
                            if day_name:
                                task_text = f"[{day_name}] {task_text}"
                            daily.append_row(["Pending", item.get("time", ""), task_text])
                            added += 1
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
            prompt = (
                f"Today is {today}.\nThe user's input: {user_input}\n\n"
                f"Pending tasks: {tasks_list}\nUpcoming reminders: {rem_list}\n\n"
                f"Exams: {exams_list}\nWeekly habits tracker (✅=done, ❌=not done): {habits_week}\n\n"
                f"Build a WEEKLY schedule (Mon-Sun) assigning tasks/reminders to specific time blocks.\n"
                f"Spread exams and reminders across the appropriate days: put a focused study/revise block for each exam on the days leading up to it.\n"
                f"Schedule each habit on the days it is not yet done.\n"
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

if __name__ == "__main__":
    app.run(debug=True, port=5000)
