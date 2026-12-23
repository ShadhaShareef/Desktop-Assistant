# My Assistant 💻✨

A floating desktop avatar assistant built with **Python** and **PyQt6**, paired with a **Flask web companion app**. It tracks your daily schedule from Google Sheets, displays animated GIF alerts, and processes natural language commands through the Gemini API.

Designed to keep you accountable — reminding you to hydrate when you're deep in the zone, nudging prayer times, popping scheduled study tasks at the right moment, and helping you plan **GATE + placement preparation** from scratch.

---

## 🌟 Features

### Desktop Assistant (PyQt6)
- **Floating Avatar:** A frameless, translucent, always-on-top UI window with smooth GIF animations.
- **Quiet Startup:** Launches directly as a minimal 44×44 wand orb in the corner — no wake-up greeting or intro popup. Click it (or the tray icon) to summon the full assistant. Reminders, prayers, water, and scheduled tasks still pop up normally.
- **Zero-Lag Alerts:** Offloads background checks to a worker thread pool (`QThreadPool`) so the UI never freezes. Handles water breaks, real-time prayer notifications, bedtime nudges, and daily task triggers.
- **Context-Aware Chat:** Type commands or just talk — Gemini parses intent into actions (add tasks, reminders, goals).
- **Instant Sheet Actions:** Adds tasks, logs goals, and flips items `Pending` ➡️ `Completed` in real time.
- **Audio Cues:** Spatial sound triggers for alerts, summons, and confirmations.

### Web Companion (Flask, `web/`)
- Full dashboard in the browser, sharing the same Google Sheets backend.
- **Prep Roadmap** — a seeded GATE CSE syllabus + practice tracker (see below).
- **AI Daily/Weekly planners** — Gemini schedules around class timings and prayer breaks, drag-and-drop time slots, edit times inline, or type/voice adjustments to an existing plan.
- **Voice-to-text** input (Chrome/Edge Web Speech API).
- Deployable to Vercel.

---

## 🛠️ Requirements

- Python 3.10+
- Windows (tested on Windows 10/11)
- A Google Cloud Project (for Sheets integration)
- A Gemini API Key (from Google AI Studio)

---

## 🚀 Setup & Installation

### 1. Clone & Enter the Project
```bash
git clone https://github.com/yourusername/assistant.git
cd assistant
```

### 2. Create a Virtual Environment
```bash
python -m venv env
```

### 3. Activate the Environment
```powershell
# PowerShell
.\env\Scripts\Activate.ps1

# OR Command Prompt
.\env\Scripts\activate.bat
```

### 4. Install Dependencies
```bash
pip install PyQt6 gspread oauth2client google-auth python-dotenv requests
```

### 5. Configure Google Sheets
1. Head over to the [Google Cloud Console](https://console.cloud.google.com/).
2. Create a project, then enable both the **Google Sheets API** and **Google Drive API**.
3. Generate a **Service Account** under *IAM & Admin > Service Accounts*, and download its authentication JSON key file.
4. Drop this file into your project root directory and rename it exactly to **`credentials.json`**.
5. Create a new Google Sheet named exactly **"My Assistant"** and add these tabs:
   - `DailyTasks` — columns: `Status`, `Time (HH:MM)`, `Task`
   - `Reminders` — columns: `Due Date`, `Status`, `Type`, `Item`
   - `Goals` — columns: `Goal Description`
   - The rest (`Salah`, `Habits`, `Exams`, `Roadmap`, `PracticeLog`, `SystemConfig`) are **auto-created** by the apps on first run.
6. Open your `credentials.json`, copy the `"client_email"` address, and share your Google Sheet with that email as an **Editor**.

### 6. Set Your Gemini API Key
Create a file named **`.env`** in the project root:
```env
GEMINI_API_KEY=your_actual_gemini_api_key_here
```

### 7. (Optional) Sound Effects
Place your custom `.wav` files in the root directory. Missing assets are skipped silently:

| File Name | Trigger Event |
| :--- | :--- |
| `waking.wav` | Summoning the assistant interface |
| `notification.wav` | Scheduled tasks, incoming deadlines, or prayer timings |
| `drinking.wav` | Recurrent hydration reminders |
| `done.wav` | Dispatched UI button confirmations or successful Send actions |
| `success.wav` | Clean payload write confirmation to Google Sheets |

### 8. Run the Desktop Assistant
```powershell
python main.py
```
or double-click `launch.vbs` (hidden start). It will appear as a small wand orb in the bottom-right corner.

---

## 🎮 Usage (Desktop)

* **Start:** The app starts quietly as a 44×44 wand orb — no intro popup. Reminders still appear at their scheduled times.
* **Summon:** Click the orb or the system tray icon ➡️ *Show Assistant*.
* **Chat:** Type *"Add buy milk to my tasks at 6pm"* or *"What's my schedule today?"* and press Send.
* **Dismiss:** Let the state machine auto-hide it after a short idle window, or right-click → *Show Assistant* again.
* **Exit:** Right-click the orb or tray icon and select **Exit**.

---

## 🌐 Web Companion App

### Setup
```bash
cd web
pip install -r requirements.txt
python app.py
```
Open `http://localhost:5000`.

### Pages
- **Dashboard** (`/`) — pending tasks, upcoming reminders, prayer progress, exams countdown, habits, and a **GATE + Placement Prep** progress card
- **Prep** (`/prep`) — full study roadmap & practice log (see below)
- **Tasks** (`/tasks`) — manage daily tasks; auto-cleans completed tasks daily and prompts to keep/discard leftover pending ones
- **Prayers** (`/prayers`) — daily salah tracking, auto-resets each morning
- **Reminders** (`/reminders`) — view and toggle reminders
- **Goals** (`/goals`) — long-term goals
- **Habits** (`/habits`) — weekly habit tracker
- **Exams** (`/exams`) — exam countdowns
- **Chat** (`/chat`) — Gemini-powered assistant
- **Schedule** (`/schedule`) — AI daily planner: drag-and-drop time slots, inline time editing, voice/text adjustments to an existing plan
- **Weekly** (`/weekly`) — AI weekly planner with one-click approval

### Smart Scheduling
The daily/weekly planners pull live context and include it automatically:
- Pending tasks & upcoming reminders
- Upcoming **exams** (adds focused study/revise blocks)
- **Habits** not yet done today (adds short blocks)
- **Prep topics** due or in-progress (adds 45–60 min study blocks)

### GATE + Placement Prep
- A **Roadmap** seeded with the full GATE CSE syllabus (160+ topics across 4 phases): Foundations (C/DSA/Engineering Math/Aptitude) → Core CS (Digital Logic, COA, OS, DBMS, Networks) → Theory + Algorithms (TOC, Compilers) → Placement Push (mocks, interviews, resume, **communication skills, group discussions, and interviewer-perspective subject deep-dives**).
- **60+ GD awareness topics** across 8 categories (Technology, Business & Economy, Social Issues, Education, Environment, Current Affairs & Governance, Abstract, Career & Work) — each with a **perspective-notes** editor to build your stance, arguments, and delivery points.
- Advance topics through `Not Started → In Progress → Revision → Done`; progress bars and dashboard % update instantly.
- **Recommended Now** panel auto-picks your next topics (in-progress → revision → due-soon → next up), each one-click "add to today's tasks".
- **Practice Log** tracks problems solved, study hours, and mock scores, with a daily streak counter.
- Everything is mastery-based and self-updating — the planner always reads the freshest roadmap state. New topics are added to an existing roadmap without wiping progress.

### Deploy to Vercel
```bash
cd web
vercel --prod
```
Set these environment variables in the Vercel dashboard:
- `GOOGLE_CREDS` — full JSON string of your service account key
- `GEMINI_API_KEY` — your Gemini API key
- `FLASK_SECRET_KEY` — a random string for Flask sessions
- `APP_PASSWORD` — optional Basic-auth password; set it to protect your deployed app (the web app is publicly accessible if omitted)

The web app shares the same `"My Assistant"` Google Sheet as the desktop app — both can run side-by-side.

---

## 📄 Google Sheets Reference

| Tab | Auto-created | Purpose |
| :--- | :--- | :--- |
| `DailyTasks` | No | Status / Time / Task — today's tasks |
| `Reminders` | No | Due Date / Status / Type / Item |
| `Goals` | No | Goal Description |
| `Salah` | Yes | Prayer / Time / Status |
| `Habits` | Yes | Habit + ✅/❌ per weekday |
| `Exams` | Yes | Subject / Date / Notes |
| `Roadmap` | Yes | Phase / Subject / Topic / Status / Due Date / Notes |
| `PracticeLog` | Yes | Date / Subject / Problems / Hours / Mock Score / Mock Total / Notes |
| `SystemConfig` | Yes | Internal state (last reset date, leftover tasks, write heartbeat) |

> **Write quota note:** The Sheets API allows 60 write requests/min per user. All bulk operations (syllabus seeding, schedule approval) use batched writes to stay well under the limit.

---

## 🛠️ Troubleshooting

- **"Sheets linking error":** Verify the sheet title is exactly `"My Assistant"`, required tabs match the specs above, and the service account email is an active editor.
- **"Gemini error":** Check `GEMINI_API_KEY` in `.env` (or Vercel env vars) and internet connectivity.
- **HTTP 429 "Quota exceeded":** Google Sheets write limit reached — wait a minute and retry. Bulk operations are batched, so this should be rare.
- **No Sound:** Ensure `.wav` files match the naming conventions exactly and are in the root directory.
- **Avatars Not Animating:** Verify your `.gif` frames are present in the project directory.

---

## 🔒 Security

- `credentials.json`, `.env`, and `env/` are listed in `.gitignore` and never committed.
- No raw API keys or private tokens are hardcoded into the codebase.
