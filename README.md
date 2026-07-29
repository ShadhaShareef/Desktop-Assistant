# My Assistant 💻✨

A floating desktop avatar assistant built with **Python** and **PyQt6**. It tracks your daily schedule from Google Sheets, displays animated GIF alerts, and processes natural language commands directly through the Gemini API using lightweight HTTP calls.

Designed specifically to beat the "hyper-focus trap"—keeping you accountable to your deadlines and reminding you to hydrate when you are deep in the zone.

---

## 🌟 Features

- **Floating Avatar:** A frameless, translucent, always-on-top UI window with smooth GIF animations.
- **Idle Mode:** Gracefully shrinks down to a minimal 44×44 pixel circular wand icon to save screen real estate. Click it to summon the full assistant.
- **Zero-Lag Alerts:** Offloads background checks to a worker thread pool (`QThreadPool`) so your interface never freezes. Handles water breaks, real-time prayer notifications, and daily task triggers.
- **Context-Aware Chat:** Use the overlay text box to chat or drop raw text commands. Gemini processes the intent into structured execution states.
- **Instant Sheet Actions:** Dynamically updates your schedule—add tasks, log long-term goals, or flip items from `Pending` ➡️ `Completed` in real-time.
- **Audio Cues:** Built-in spatial sound triggers for notification alerts, summons, and sheet task confirmations.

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
4. Drop this file directly into your project root directory and rename it exactly to **`credentials.json`**.
5. Create a new Google Sheet named exactly **"My Assistant"** and set up three specific tabs/worksheets with these header rows:
   - `DailyTasks` — columns: `Status`, `Time (HH:MM)`, `Task`
   - `Reminders` — columns: `Due Date`, `Status`, `Type`, `Item`
   - `Goals` — columns: `Goal Description`
6. Open your `credentials.json` file, copy the `"client_email"` address string, and share your Google Sheet with that email address as an **Editor**.

### 6. Set Your Gemini API Key
Create a file named **`.env`** in your project root directory and add your credentials:
```env
GEMINI_API_KEY=your_actual_gemini_api_key_here
```

### 7. (Optional) Sound Effects
Place your custom `.wav` audio files directly in the root directory. Missing assets will be skipped silently without breaking thread execution:

| File Name | Trigger Event |
| :--- | :--- |
| `waking.wav` | App initialization / Summoning the assistant interface |
| `notification.wav` | Scheduled tasks, incoming deadlines, or prayer timings |
| `drinking.wav` | Recurrent hydration reminders |
| `done.wav` | Dispatched UI button confirmations or successful Send actions |
| `success.wav` | Clean payload write confirmation to Google Sheets |

---

## 🎮 Usage

* **Idle:** The avatar appears as a small 44×44 wand button at the bottom-right of your screen.
* **Summon:** Click the wand button or right-click the system tray icon ➡️ *Show Assistant*.
* **Chat:** Type a command like *"Add buy milk to my tasks at 6pm"* or *"What's my schedule today?"* and press Send.
* **Dismiss:** Click the wand inside the panel to manually return it to its idle state, or let the built-in state machine auto-hide it after a brief window of inactivity.
* **Exit:** Right-click either the floating button or system tray icon and select **Exit**.

---

## 📝 Sheet Commands (Via Chat)

The Gemini engine parses your raw intent into automated actions. Try phrases like:
- `"Add task: buy groceries at 5pm"`
- `"Remind me to call mom tomorrow"`
- `"Set a goal: learn piano"`
- `"What's my schedule today?"`

---

## 🌐 Web Companion App

A Flask web UI is available in `web/` that provides the same Google Sheets dashboard in your browser, deployable to Vercel.

### Pages
- **Dashboard** (`/`) — overview of pending tasks, upcoming reminders, prayer progress, exams countdown, habits
- **Tasks** (`/tasks`) — manage daily tasks, auto-cleans completed tasks each day, prompts to keep/discard leftover pending tasks
- **Prayers** (`/prayers`) — track daily salah, auto-resets each morning
- **Reminders** (`/reminders`) — view and toggle reminders
- **Goals** (`/goals`) — add/delete long-term goals
- **Habits** (`/habits`) — weekly habit tracker
- **Exams** (`/exams`) — exam countdown tracker
- **Chat** (`/chat`) — Gemini-powered assistant
- **Schedule / Weekly** — AI-generated daily/weekly planners

### Deploy to Vercel
```bash
cd web
vercel --prod
```
Set environment variables in the Vercel dashboard:
- `GOOGLE_CREDS` — full JSON string of your service account key
- `GEMINI_API_KEY` — your Gemini API key (for chat/schedule features)

The web app shares the same `"My Assistant"` Google Sheet as the desktop app. Both can be used side-by-side.

---

## 🛠️ Troubleshooting

- **"Sheets linking error":** Double-check that your sheet title matches `"My Assistant"` exactly, your tab names match the specifications, and the service account email is listed as an active editor.
- **"Gemini error":** Verify your `GEMINI_API_KEY` in `.env` is accurate and that your system has an active internet connection to contact the endpoints.
- **No Sound:** Ensure the `.wav` files match the naming conventions in the Sound Effects table exactly and are in the root directory.
- **Avatars Not Animating:** Verify your active `.gif` frames are present in your primary project directory.

---

## 🔒 Security

- `credentials.json` and `.env` are listed in `.gitignore` and will never be committed to source control.
- No raw API keys or private tokens are hardcoded into the codebase.
