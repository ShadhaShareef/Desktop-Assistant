import sys
import os
import requests
import json
import threading
import queue
from datetime import datetime, timedelta
from PyQt6.QtCore import Qt, QTimer, QPropertyAnimation, QEasingCurve, QObject, QRunnable, QThreadPool, QUrl, pyqtSignal
from PyQt6.QtWidgets import QApplication, QLabel, QMainWindow, QVBoxLayout, QHBoxLayout, QWidget, QSizePolicy, QGraphicsDropShadowEffect, QPushButton, QFrame, QLineEdit, QSystemTrayIcon, QMenu
from PyQt6.QtGui import QMovie, QFont, QColor, QIcon, QPixmap, QRegion
from PyQt6.QtMultimedia import QSoundEffect
from PyQt6.QtNetwork import QLocalSocket, QLocalServer
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from dotenv import load_dotenv

load_dotenv()

# --- CONFIGURATION ---
CITY = "Kollam"
COUNTRY = "India"
WATER_INTERVAL_MINUTES = 60
BEDTIME_WARN_TIME = "22:00"   # "wind down" nudge
BEDTIME_FINAL_TIME = "22:15"  # "go now" hard nudge

class WorkerSignals(QObject):
    finished = pyqtSignal(str, str, object)
    error = pyqtSignal(str)

class NetworkWorker(QRunnable):
    def __init__(self, task_type, *args, **kwargs):
        super().__init__()
        self.task_type = task_type
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()

    def run(self):
        try:
            if self.task_type == "init_sheets":
                self.run_init_sheets()
            elif self.task_type == "fetch_prayers":
                self.run_fetch_prayers()
            elif self.task_type == "boot_check":
                self.run_boot_check()
            elif self.task_type == "daily_task_check":
                self.run_daily_task_check()
            elif self.task_type == "gemini_chat":
                self.run_gemini_chat()
            elif self.task_type == "gemini_action":
                self.run_gemini_action()
            elif self.task_type == "init_salah":
                self.run_init_salah()
        except Exception as e:
            self.signals.error.emit(str(e))

    def run_init_sheets(self):
        scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
        creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
        client = gspread.authorize(creds)
        workbook = client.open("My Assistant")
        self.signals.finished.emit("sheets_ready", "", workbook)

    def run_fetch_prayers(self):
        url = f"https://api.aladhan.com/v1/timingsByCity?city={CITY}&country={COUNTRY}&method=2"
        res = requests.get(url, timeout=10).json()
        if res["code"] == 200:
            self.signals.finished.emit("prayers_ready", "", res["data"]["timings"])

    def run_boot_check(self):
        reminders_sheet = self.kwargs.get("reminders_sheet")
        now = datetime.now()
        if reminders_sheet and now.hour >= 17:
            records = reminders_sheet.get_all_records()
            tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")
            for row in records:
                if str(row["Due Date"]).strip() == tomorrow_str and row["Status"].strip().lower() == "pending":
                    text = f"Evening check! You have a {row['Type']} due tomorrow: {row['Item']}"
                    self.signals.finished.emit("assets/realise.gif", text, {"item": row["Item"], "type": row["Type"]})
                    return
        self.signals.finished.emit("assets/out.gif", "", None)

    def run_daily_task_check(self):
        daily_sheet = self.kwargs.get("daily_sheet")
        current_time_str = self.kwargs.get("current_time_str")
        if daily_sheet:
            daily_tasks = daily_sheet.get_all_records()
            for idx, row in enumerate(daily_tasks, start=2):
                if row["Status"].strip().lower() == "pending" and row["Time (HH:MM)"] == current_time_str:
                    text = f"Time to work on: {row['Task']}"
                    daily_sheet.update(range_name=f"A{idx}", values=[["Completed"]])
                    self.signals.finished.emit("assets/realise.gif", text, {"task_name": row["Task"], "row_idx": idx})
                    return
        self.signals.finished.emit("", "", None)

    def run_gemini_chat(self):
        user_text = self.kwargs.get("user_text")
        api_key = self.kwargs.get("api_key")
        prompt = self.kwargs.get("prompt")
        
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        res = requests.post(url, json=payload, timeout=15)
        raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = json.loads(raw)
        self.signals.finished.emit("gemini_result", "", parsed)


class AdvancedAssistant(QMainWindow):
    salah_ready_signal = pyqtSignal()
    gemini_reply_signal = pyqtSignal(str, bool)

    def __init__(self):
        super().__init__()
        self.thread_pool = QThreadPool.globalInstance()
        self.workbook = None
        self.prayer_times = {}
        
        self.init_sounds()
        self.init_ui()
        self.setup_backend_async()
        self.salah_ready_signal.connect(self._on_salah_ready)
        self.gemini_reply_signal.connect(self._on_gemini_reply)
        self._pending_prayer_check = None
        self._prayers_asked_today = set()
        self._check_date = datetime.now().date()
        self._last_snapshot = {}
        self._notified_changes = set()

        # Start quietly in the mini orb (tray button) mode - no wake-up greeting.
        # Reminders and scheduled alerts still pop up through the core loop.
        self._enter_orb_mode()

    def init_sounds(self):
        self.sounds = {}
        self.sound_effects = {}
        for name in ["waking", "notification", "drinking", "done", "success"]:
            path = f"assets/{name}.wav"
            if os.path.exists(path):
                self.sounds[name] = os.path.abspath(path)
                sound = QSoundEffect(self)
                sound.setSource(QUrl.fromLocalFile(self.sounds[name]))
                sound.setVolume(0.8)
                self.sound_effects[name] = sound

    def play_sound(self, name):
        if name not in self.sounds:
            return
        if sys.platform == "win32":
            import winsound
            try:
                # Native Windows playback: plays immediately and reliably,
                # unlike QSoundEffect which can defer/drop audio.
                winsound.PlaySound(self.sounds[name], winsound.SND_FILENAME | winsound.SND_ASYNC)
                return
            except:
                pass
        if name in self.sound_effects:
            self.sound_effects[name].play()
        
    def init_ui(self):
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        
        self.central_widget = QWidget(self)
        self.setCentralWidget(self.central_widget)
        self.main_layout = QVBoxLayout(self.central_widget)
        self.main_layout.setContentsMargins(15, 10, 15, 10)
        self.main_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.main_layout.setSpacing(10)
        
        self.bubble_label = QLabel(self)
        bubble_font = self.bubble_label.font()
        bubble_font.setPointSize(12)
        bubble_font.setWeight(QFont.Weight.Medium)
        self.bubble_label.setFont(bubble_font)
        self.bubble_label.setStyleSheet("""
            background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #fff8f0, stop:1 #f5e6d3);
            border: 1.5px solid #c9956b;
            border-radius: 14px;
            padding: 12px 16px;
            color: #3d2b1f;
        """)
        self.bubble_label.setWordWrap(True)
        self.bubble_label.setMaximumWidth(280)
        self.bubble_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.MinimumExpanding)
        self.bubble_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.bubble_label.hide()
        self.main_layout.addWidget(self.bubble_label, alignment=Qt.AlignmentFlag.AlignCenter)

        bubble_shadow = QGraphicsDropShadowEffect()
        bubble_shadow.setBlurRadius(18)
        bubble_shadow.setXOffset(0)
        bubble_shadow.setYOffset(4)
        bubble_shadow.setColor(QColor(0, 0, 0, 50))
        self.bubble_label.setGraphicsEffect(bubble_shadow)

        self.btn_frame = QFrame(self)
        self.btn_frame.setStyleSheet("background: transparent; border: none;")
        btn_layout = QHBoxLayout(self.btn_frame)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(8)

        btn_font = QFont()
        btn_font.setPointSize(10)
        btn_style = """
            QPushButton { background-color: #d4a574; color: #3d2b1f; border: none; border-radius: 10px; padding: 6px 14px; font-size: 10px; font-weight: 600; }
            QPushButton:hover { background-color: #c9956b; }
            QPushButton:pressed { background-color: #b8845a; }
        """

        self.btn_left = QPushButton(self.btn_frame)
        self.btn_left.setFont(btn_font)
        self.btn_left.setStyleSheet(btn_style)
        self.btn_left.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_left.clicked.connect(self.on_btn_left)
        btn_layout.addWidget(self.btn_left)

        self.btn_right = QPushButton(self.btn_frame)
        self.btn_right.setFont(btn_font)
        self.btn_right.setStyleSheet(btn_style)
        self.btn_right.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_right.clicked.connect(self.on_btn_right)
        btn_layout.addWidget(self.btn_right)

        self.btn_frame.hide()
        self.main_layout.addWidget(self.btn_frame, alignment=Qt.AlignmentFlag.AlignCenter)

        self.minimize_btn = QPushButton("—", self)
        self.minimize_btn.setFixedSize(28, 28)
        self.minimize_btn.setToolTip("Minimize to orb")
        self.minimize_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.minimize_btn.setStyleSheet("""
            QPushButton { background-color: rgba(212, 165, 116, 0.9); color: #3d2b1f; border: none; border-radius: 14px; font-size: 16px; font-weight: 700; }
            QPushButton:hover { background-color: #c9956b; }
            QPushButton:pressed { background-color: #b8845a; }
        """)
        self.minimize_btn.clicked.connect(self.minimize_to_orb)
        self.minimize_btn.hide()

        self.header_row = QWidget(self)
        header_layout = QHBoxLayout(self.header_row)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.addStretch()
        header_layout.addWidget(self.minimize_btn)
        self.main_layout.addWidget(self.header_row)

        input_style = """
            QLineEdit { background-color: #fff8f0; border: 1.5px solid #c9956b; border-radius: 12px; padding: 8px 12px; font-size: 11px; color: #3d2b1f; }
            QLineEdit:focus { border-color: #d4a574; }
        """
        self.input_box = QLineEdit(self)
        self.input_box.setStyleSheet(input_style)
        self.input_box.setPlaceholderText("Type something...")
        self.input_box.setMaximumWidth(280)
        self.input_box.returnPressed.connect(self.on_input_send)
        self.input_box.textChanged.connect(self._on_typing)
        self.input_box.hide()
        self.main_layout.addWidget(self.input_box, alignment=Qt.AlignmentFlag.AlignCenter)

        self.send_btn = QPushButton("Send", self)
        self.send_btn.setFont(btn_font)
        self.send_btn.setStyleSheet(btn_style)
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.clicked.connect(self.on_input_send)
        self.send_btn.hide()
        self.main_layout.addWidget(self.send_btn, alignment=Qt.AlignmentFlag.AlignCenter)

        self.avatar_label = QLabel(self)
        self.avatar_label.setFixedSize(200, 240)
        self.avatar_label.setScaledContents(True)
        self.avatar_label.setStyleSheet("background: transparent; border: none;")
        self.main_layout.addWidget(self.avatar_label, alignment=Qt.AlignmentFlag.AlignCenter)

        avatar_shadow = QGraphicsDropShadowEffect()
        avatar_shadow.setBlurRadius(25)
        avatar_shadow.setXOffset(0)
        avatar_shadow.setYOffset(5)
        avatar_shadow.setColor(QColor(0, 0, 0, 60))
        self.avatar_label.setGraphicsEffect(avatar_shadow)
        
        screen_geometry = QApplication.primaryScreen().geometry()
        x = screen_geometry.width() - 320
        y = screen_geometry.height() - 620
        self.setGeometry(x, y, 300, 600)

    def setup_backend_async(self):
        # Fire the first hydration nudge shortly after login instead of making
        # the user wait a full WATER_INTERVAL_MINUTES for it.
        self.last_water_time = datetime.now() - timedelta(minutes=WATER_INTERVAL_MINUTES)
        self.current_alert_type = None
        self.current_alert_data = {}
        self.last_typing_time = datetime.now()
        self.snooze_count = {}
        self.pending_prayers = set()
        self.boot_done = False
        self.bedtime_warn_fired_on = None
        self.bedtime_final_fired_on = None

        self.master_timer = QTimer(self)
        self.master_timer.timeout.connect(self.core_loop)
        
        self.reset_timer = QTimer(self)
        self.reset_timer.setSingleShot(True)
        self.reset_timer.timeout.connect(self.reset_to_idle)

        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self.fade_out)

        self.snooze_timer = QTimer(self)
        self.snooze_timer.setSingleShot(True)
        self.snooze_timer.timeout.connect(self.on_snooze_fire)

        self.tray_icon = QSystemTrayIcon(QIcon("assets/in.gif"), self)
        self.tray_icon.setToolTip("My Assistant")
        tray_menu = QMenu()
        show_action = tray_menu.addAction("Show Assistant")
        show_action.triggered.connect(self.summon_assistant)
        tray_menu.addAction("Exit").triggered.connect(self.close_app)
        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.show()

        # Chain async boots
        sheet_worker = NetworkWorker("init_sheets")
        sheet_worker.signals.finished.connect(self.handle_async_init)
        sheet_worker.signals.error.connect(lambda e: print(f"Sheets error: {e}"))
        self.thread_pool.start(sheet_worker)

        prayer_worker = NetworkWorker("fetch_prayers")
        prayer_worker.signals.finished.connect(self.handle_async_init)
        self.thread_pool.start(prayer_worker)

    def handle_async_init(self, task_type, text, data):
        if task_type == "sheets_ready":
            self.workbook = data
            self.reminders_sheet = self.workbook.worksheet("Reminders")
            self.daily_sheet = self.workbook.worksheet("DailyTasks")
            self.goals_sheet = self.workbook.worksheet("Goals")
            self._ensure_sheet_tabs()

            # Run boot checks once sheets link up securely
            worker = NetworkWorker("boot_check", reminders_sheet=self.reminders_sheet)
            worker.signals.finished.connect(self.handle_boot_reminder_result)
            self.thread_pool.start(worker)

        elif task_type == "prayers_ready":
            self.prayer_times = data

        if self.workbook and self.prayer_times and not getattr(self, 'salah_init_started', False):
            self.salah_init_started = True
            threading.Thread(target=self.init_salah_sheet, daemon=True).start()

        if not self.master_timer.isActive():
            self.master_timer.start(30000)

    def _ensure_sheet_tabs(self):
        try:
            self.workbook.worksheet("Habits")
        except:
            s = self.workbook.add_worksheet("Habits", rows=10, cols=8)
            s.append_row(["Habit", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])
        try:
            self.workbook.worksheet("Exams")
        except:
            s = self.workbook.add_worksheet("Exams", rows=10, cols=3)
            s.append_row(["Subject", "Date", "Notes"])

    def init_salah_sheet(self):
        try:
            sheet = self.workbook.worksheet("Salah")
            try:
                total_rows = len(sheet.get_all_values())
                if total_rows > 1:
                    sheet.delete_rows(2, total_rows)
            except:
                pass
        except:
            sheet = self.workbook.add_worksheet("Salah", rows=10, cols=3)
            sheet.append_row(["Prayer", "Time", "Status"])

        try:
            for prayer in ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]:
                prayer_time = self.prayer_times.get(prayer, "")
                sheet.append_row([prayer, prayer_time, "Pending"])
        except:
            return

        self.salah_sheet = sheet
        self.salah_ready_signal.emit()

    def _on_salah_ready(self):
        QTimer.singleShot(200, self.check_missed_prayers)

    def _on_gemini_reply(self, reply, added):
        if added:
            QTimer.singleShot(200, lambda: self.play_sound("success"))
        self.set_state("assets/asking.gif", reply, alert_type="summon")
        self.reset_timer.start(30000)

    def _check_web_updates(self):
        if not self.workbook:
            return
        try:
            sheets = {
                "DailyTasks": self.workbook.worksheet("DailyTasks"),
                "Reminders": self.workbook.worksheet("Reminders"),
                "Goals": self.workbook.worksheet("Goals"),
            }
            changes = []
            for name, sheet in sheets.items():
                rows = sheet.get_all_values()
                h = hash(str(rows))
                prev = self._last_snapshot.get(name)
                if prev is not None and h != prev:
                    diff_key = f"{name}_{h}"
                    if diff_key not in self._notified_changes:
                        self._notified_changes.add(diff_key)
                        changes.append(name)
                self._last_snapshot[name] = h
            if changes:
                summary = ", ".join(changes)
                self.set_state("assets/realise.gif", f"📱 Web update: {summary} changed", alert_type="reminder")
                self.reset_timer.start(25000)
        except:
            pass

    def check_missed_prayers(self):
        today = datetime.now().date()
        if today != self._check_date:
            self._prayers_asked_today.clear()
            self._check_date = today
        if not hasattr(self, 'salah_sheet'):
            return
        current_time_str = datetime.now().strftime("%H:%M")
        try:
            records = self.salah_sheet.get_all_records()
        except:
            return

        prayer_order = ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]
        current_prayer = None
        for prayer in prayer_order:
            for idx, row in enumerate(records, start=2):
                if row.get("Prayer", "").strip() == prayer:
                    time_str = row.get("Time", "").strip()
                    status = row.get("Status", "").strip()
                    if time_str <= current_time_str and status != "Done":
                        current_prayer = (prayer, time_str, idx)
                    break

        if current_prayer is None:
            return

        prayer_name, _, current_idx = current_prayer
        if prayer_name in self._prayers_asked_today:
            return
        status = None
        for row in records:
            if row.get("Prayer", "").strip() == prayer_name:
                status = row.get("Status", "").strip()
                break

        for idx, row in enumerate(records, start=2):
            p = row.get("Prayer", "").strip()
            if p in prayer_order and prayer_order.index(p) < prayer_order.index(prayer_name):
                try:
                    self.salah_sheet.update(range_name=f"C{idx}", values=[["Done"]])
                except:
                    pass

        if status != "Done":
            if self.current_alert_type is not None:
                self._pending_prayer_check = (prayer_name, current_idx)
                return
            try:
                self.salah_sheet.update(range_name=f"C{current_idx}", values=[["Not Done"]])
            except:
                pass
            self._prayers_asked_today.add(prayer_name)
            self.set_state("assets/asking.gif", f"Did you pray {prayer_name}?", alert_type="prayer_check", alert_data={"prayer": prayer_name, "row_idx": current_idx})
            self.reset_timer.start(30000)
        else:
            if self.current_alert_type is None:
                self._show_pending_boot()

    def _show_pending_boot(self):
        if self.current_alert_type is not None:
            return
        if hasattr(self, '_pending_boot') and self._pending_boot:
            gif, text, data = self._pending_boot
            del self._pending_boot
            if text:
                self.set_state(gif, text, alert_type="reminder", alert_data=data)
                self.reset_timer.start(25000)

    def _show_next_pending(self):
        if self._pending_prayer_check:
            prayer_name, current_idx = self._pending_prayer_check
            self._pending_prayer_check = None
            try:
                self.salah_sheet.update(range_name=f"C{current_idx}", values=[["Not Done"]])
            except:
                pass
            self._prayers_asked_today.add(prayer_name)
            self.set_state("assets/asking.gif", f"Did you pray {prayer_name}?", alert_type="prayer_check", alert_data={"prayer": prayer_name, "row_idx": current_idx})
            self.reset_timer.start(30000)
            return True
        if hasattr(self, '_pending_snooze') and self._pending_snooze:
            self.snooze_data = self._pending_snooze
            del self._pending_snooze
            self._show_snooze_data()
            return True
        self._show_pending_boot()
        return False

    def handle_boot_reminder_result(self, gif, text, data=None):
        if self.current_alert_type is not None:
            self._pending_boot = (gif, text, data)
            return
        if text:
            self.set_state(gif, text, alert_type="reminder", alert_data=data)
            self.reset_timer.start(25000)

    def set_state(self, filename, speech_text=None, alert_type=None, alert_data=None):
        self.clearMask() # Critical: Remove boundary filters from miniature orb mode
        self.central_widget.setStyleSheet("")
        
        if hasattr(self, 'hide_timer'): self.hide_timer.stop()
        if hasattr(self, 'snooze_timer'): self.snooze_timer.stop()
        self.btn_frame.hide()
        self.minimize_btn.show()

        if filename and os.path.exists(filename):
            self.movie = QMovie(filename)
            self.movie.setCacheMode(QMovie.CacheMode.CacheAll)
            
            def render_smooth_frame():
                current_pixmap = self.movie.currentPixmap()
                if not current_pixmap.isNull():
                    smooth_pixmap = current_pixmap.scaled(
                        self.avatar_label.size(),
                        Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation
                    )
                    self.avatar_label.setPixmap(smooth_pixmap)

            self.avatar_label.setFixedSize(200, 240)
            self.avatar_label.setScaledContents(True)
            self.movie.frameChanged.connect(render_smooth_frame)
            self.movie.start()
        elif filename:
            self.avatar_label.setText("[Asset Missing]")

        if speech_text:
            self.main_layout.setContentsMargins(15, 10, 15, 10)
            self.main_layout.setSpacing(10)
            if alert_type != "summon":
                self.input_box.hide()
                self.send_btn.hide()
            self.bubble_label.setText(speech_text)
            self.bubble_label.show()
            
            max_w = self.bubble_label.maximumWidth()
            self.bubble_label.setFixedWidth(max_w)
            self.bubble_label.adjustSize()
            hint = self.bubble_label.sizeHint()
            
            self.bubble_label.setMinimumWidth(0)
            self.bubble_label.setMaximumWidth(max_w)
            self.bubble_label.setMinimumHeight(hint.height())

            self.current_alert_type = alert_type
            self.current_alert_data = alert_data or {}
            if alert_type:
                self._show_buttons(alert_type, alert_data)
            if alert_type and alert_type != "summon":
                if alert_type == "water":
                    QTimer.singleShot(200, lambda: self.play_sound("drinking"))
                else:
                    QTimer.singleShot(200, lambda: self.play_sound("notification"))

            screen = QApplication.primaryScreen().geometry()
            win_w = max(hint.width() + 40, 300)
            win_h = self.main_layout.totalSizeHint().height() + 20
            self.setGeometry(screen.width() - win_w - 20, screen.height() - win_h - 40, win_w, win_h)
        else:
            self.bubble_label.hide()
            self.minimize_btn.hide()
            self.current_alert_type = None
            self.current_alert_data = {}

    def _show_buttons(self, alert_type, alert_data=None):
        sk = self._snooze_key(alert_type, alert_data)
        is_final = self.snooze_count.get(sk, 0) >= 2

        if alert_type == "water":
            self.btn_left.setText("⚠️ Drank" if is_final else "✅ Drank")
            self.btn_left.show()
            self.btn_right.setText("⏰ 10 min")
            self.btn_right.setVisible(not is_final)
            self.btn_frame.show()
        elif alert_type == "prayer":
            if is_final:
                self.btn_left.setText("✅ Yes, I prayed")
                self.btn_left.show()
                self.btn_right.hide()
            else:
                self.btn_left.hide()
                self.btn_right.setText("⏰ 10 min")
                self.btn_right.show()
            self.btn_frame.show()
        elif alert_type == "prayer_check":
            self.btn_left.setText("✅ Yes, I prayed")
            self.btn_left.show()
            self.btn_right.setText("⏰ 15 min")
            self.btn_right.setVisible(not is_final)
            self.btn_frame.show()
        elif alert_type in ("task", "reminder"):
            self.btn_left.setText("⚠️ Do it now" if is_final else "✅ Done")
            self.btn_left.show()
            self.btn_right.setText("⏰ 10 min")
            self.btn_right.setVisible(not is_final)
            self.btn_frame.show()
        elif alert_type == "bedtime":
            stage_final = (alert_data or {}).get("stage") == "final"
            self.btn_left.setText("🌙 Going now" if stage_final else "🌙 Got it")
            self.btn_left.show()
            self.btn_right.setText("⏰ 10 min")
            self.btn_right.setVisible(not stage_final)
            self.btn_frame.show()

    def _snooze_key(self, alert_type, alert_data=None):
        ad = alert_data or {}
        if alert_type == "prayer": return f"prayer:{ad.get('prayer', '')}"
        if alert_type in ("task", "reminder", "prayer_check"):
            return f"{alert_type}:{ad.get('prayer') or ad.get('task_name') or ad.get('item', '')}"
        return alert_type or ""

    def on_btn_left(self):
        at = self.current_alert_type
        sk = self._snooze_key(at, self.current_alert_data)
        self.snooze_count.pop(sk, None)
        if at == "water":
            self.last_water_time = datetime.now()
            msg = "💧 Hydration logged!"
        elif at == "prayer_check":
            row_idx = self.current_alert_data.get("row_idx")
            if row_idx and hasattr(self, 'salah_sheet'):
                threading.Thread(target=self._mark_prayer_done, args=(row_idx,), daemon=True).start()
            self.pending_prayers.discard(self.current_alert_data.get("prayer", ""))
            QTimer.singleShot(800, self.check_missed_prayers)
            msg = "✅ Prayed! 🕌"
        elif at in ("task", "reminder") and self.workbook:
            threading.Thread(target=self._async_sheet_update, args=(at, self.current_alert_data), daemon=True).start()
            msg = "✅ Done!"
        elif at == "bedtime":
            msg = "🌙 Sleep well!"
        else:
            msg = None

        self.reset_timer.stop()
        self.hide_timer.stop()
        self.snooze_timer.stop()
        self.set_state("assets/out.gif", msg)
        self.hide_timer.start(2500)
        QTimer.singleShot(200, lambda: self.play_sound("done"))
        QTimer.singleShot(2600, self._show_next_pending)

    def _async_sheet_update(self, alert_type, alert_data):
        try:
            sheet = self.daily_sheet if alert_type == "task" else self.reminders_sheet
            if alert_type == "task":
                tasks = sheet.get_all_records()
                for idx, row in enumerate(tasks, start=2):
                    if row["Task"] == alert_data.get("task_name", ""):
                        sheet.update(range_name=f"A{idx}", values=[["Completed"]])
                        break
            else:
                records = sheet.get_all_records()
                for idx, row in enumerate(records, start=2):
                    if row["Item"] == alert_data.get("item", ""):
                        sheet.update(range_name=f"B{idx}", values=[["Completed"]])
                        break
        except Exception as e:
            print(f"Async update exception: {e}")

    def _mark_prayer_done(self, row_idx):
        try:
            if hasattr(self, 'salah_sheet'):
                self.salah_sheet.update(range_name=f"C{row_idx}", values=[["Done"]])
        except Exception as e:
            print(f"Prayer update error: {e}")

    def on_btn_right(self):
        at = self.current_alert_type
        sk = self._snooze_key(at, self.current_alert_data)
        count = self.snooze_count.get(sk, 0) + 1
        self.snooze_count[sk] = count
        is_final = count >= 2
        snooze_ms = 600000

        if at == "prayer":
            prayer_name = self.current_alert_data.get("prayer", "")
            self.pending_prayers.add(prayer_name)
            text = f"{prayer_name} time passed! Please pray now." if is_final else f"Did you pray {prayer_name}?"
            self.snooze_data = ("prayer_check", text, "assets/asking.gif", {"prayer": prayer_name, "final_warning": is_final})
        elif at == "prayer_check":
            prayer_name = self.current_alert_data.get("prayer", "")
            row_idx = self.current_alert_data.get("row_idx")
            self.pending_prayers.add(prayer_name)
            snooze_ms = 900000 if not is_final else 600000
            text = f"Please pray {prayer_name} now!" if is_final else f"Did you pray {prayer_name}?"
            self.snooze_data = ("prayer_check", text, "assets/asking.gif", {"prayer": prayer_name, "row_idx": row_idx, "final_warning": is_final})
        elif at == "water":
            text = "You still need to hydrate! Drink water now." if is_final else "Time to hydrate! Grab a glass of water."
            self.snooze_data = ("water", text, "assets/water.gif", {"final_warning": is_final})
        elif at == "task":
            task_name = self.current_alert_data.get("task_name", "")
            text = f"Task overdue! Do it now: {task_name}" if is_final else f"Time to work on: {task_name}"
            self.snooze_data = ("task", text, "assets/realise.gif", {"task_name": task_name, "final_warning": is_final})
        elif at == "reminder":
            item = self.current_alert_data.get("item", "")
            typ = self.current_alert_data.get("type", "")
            text = f"Overdue! Complete now: {item}" if is_final else f"You have a {typ} due tomorrow: {item}"
            self.snooze_data = ("reminder", text, "assets/realise.gif", {"item": item, "type": typ, "final_warning": is_final})
        elif at == "bedtime":
            self.snooze_data = ("bedtime", "It's 10 PM — start wrapping up for the night.", "assets/realise.gif", {"stage": "warn"})

        self.snooze_timer.start(snooze_ms)
        self.reset_timer.stop()
        self.hide_timer.stop()
        self.set_state("assets/out.gif")
        self.hide_timer.start(2500)
        QTimer.singleShot(2600, self._show_next_pending)

    def on_snooze_fire(self):
        if not hasattr(self, 'snooze_data') or not self.snooze_data:
            return
        if self.current_alert_type is not None:
            self._pending_snooze = self.snooze_data
            return
        self._show_snooze_data()

    def _show_snooze_data(self):
        if not hasattr(self, 'snooze_data') or not self.snooze_data:
            return
        at, text, gif, data = self.snooze_data
        is_final = data.get("final_warning", False) if data else False
        self.set_state(gif, text, alert_type=at, alert_data=data)
        if is_final:
            self.reset_timer.start(30000)
            self.snooze_timer.start(600000)
        else:
            self.reset_timer.start(20000)

    def fade_out(self):
        if hasattr(self, 'anim'): self.anim.stop()
        self.anim = QPropertyAnimation(self, b"windowOpacity")
        self.anim.setDuration(400)
        self.anim.setStartValue(1.0)
        self.anim.setEndValue(0.0)
        self.anim.setEasingCurve(QEasingCurve.Type.InCubic)
        self.anim.finished.connect(self._after_fade_out)
        self.anim.start()

    def _enter_orb_mode(self):
        self.bubble_label.hide()
        self.btn_frame.hide()
        self.input_box.hide()
        self.send_btn.hide()
        self.minimize_btn.hide()

        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)
        self.central_widget.setStyleSheet("background-color: rgba(204, 153, 102, 220); border: 1.5px solid #4d3319; border-radius: 22px;")

        self.avatar_label.setFixedSize(44, 44)
        self.avatar_label.setText("🪄")
        self.avatar_label.setStyleSheet("font-size: 22px; background: transparent; border: none;")
        self.avatar_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar_label.setGraphicsEffect(None)

        size = 44
        screen = QApplication.primaryScreen().geometry()
        self.setGeometry(screen.width() - size - 20, screen.height() - 130, size, size)

        region = QRegion(0, 0, size, size, QRegion.RegionType.Ellipse)
        self.setMask(region)
        self.setWindowOpacity(1.0)

    def _after_fade_out(self):
        self._enter_orb_mode()
        self.show()

    def summon_assistant(self):
        self.snooze_timer.stop()
        self.reset_timer.stop()
        self.hide_timer.stop()
        
        self.clearMask()
        self.main_layout.setContentsMargins(15, 10, 15, 10)
        self.avatar_label.setFixedSize(180, 180)        
        avatar_shadow = QGraphicsDropShadowEffect()
        avatar_shadow.setBlurRadius(25)
        avatar_shadow.setXOffset(0)
        avatar_shadow.setYOffset(5)
        avatar_shadow.setColor(QColor(0, 0, 0, 60))
        self.avatar_label.setGraphicsEffect(avatar_shadow)
        
        self.input_box.show()
        self.send_btn.show()
        self.input_box.setFocus()
        self.last_typing_time = datetime.now()

        self.set_state("assets/asking.gif", "Hi! What would you like? I can add tasks, reminders, goals, or just chat.", alert_type="summon")
        QTimer.singleShot(200, lambda: self.play_sound("waking"))
        self.reset_timer.start(30000)

    def minimize_to_orb(self):
        self.snooze_timer.stop()
        self.reset_timer.stop()
        self.hide_timer.stop()
        self._enter_orb_mode()
        self.show()

    def _on_typing(self):
        self.last_typing_time = datetime.now()

    def on_input_send(self):
        text = self.input_box.text().strip()
        if not text: return

        self.input_box.clear()
        self.set_state("assets/asking.gif", "Let me think about that...", alert_type="summon")
        QTimer.singleShot(200, lambda: self.play_sound("done"))
        self.reset_timer.start(15000)
        
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            self.set_state("assets/asking.gif", "I need a Gemini API key to run queries!", alert_type="summon")
            return

        schema = (
            "My Assistant sheets:\n"
            "- DailyTasks: columns Status (Pending/Completed), Time (HH:MM), Task\n"
            "- Reminders: columns Due Date (YYYY-MM-DD), Status (pending/completed), Type, Item\n"
            "- Goals: columns Goal Description\n\n"
        )
        today = datetime.now().strftime("%Y-%m-%d %A")
        prompt = (
            f"{schema}Today is {today}.\nThe user said: \"{text}\"\n\n"
            "Respond ONLY with valid JSON. No markdown, no backticks.\n"
            "For general chat: {\"action\": \"chat\", \"reply\": \"...\"}\n"
            "To add a daily task: {\"action\": \"add_task\", \"data\": {\"task\": \"...\", \"time\": \"HH:MM\"}, \"reply\": \"...\"}\n"
            "To add a reminder: {\"action\": \"add_reminder\", \"data\": {\"item\": \"...\", \"type\": \"...\", \"due_date\": \"YYYY-MM-DD\"}, \"reply\": \"...\"}\n"
            "To add a goal: {\"action\": \"add_goal\", \"data\": {\"goal\": \"...\"}, \"reply\": \"...\"}\n"
            "Keep replies under 25 words."
        )

        worker = NetworkWorker("gemini_chat", user_text=text, api_key=api_key, prompt=prompt)
        worker.signals.finished.connect(self.handle_gemini_result)
        worker.signals.error.connect(self.handle_gemini_error)
        self.thread_pool.start(worker)

    def handle_gemini_result(self, task_type, text, parsed_json):
        if task_type == "gemini_result":
            threading.Thread(target=self._execute_gemini_action_async, args=(parsed_json,), daemon=True).start()

    def handle_gemini_error(self, error_msg):
        self.set_state("assets/asking.gif", "Sorry, I couldn't reach my brain. Try again!", alert_type="summon")

    def _execute_gemini_action_async(self, parsed):
        action = parsed.get("action", "chat")
        reply = parsed.get("reply", "Done!")
        data = parsed.get("data", {})
        added = False

        if action == "add_task" and self.workbook:
            try:
                self.daily_sheet.append_row(["Pending", data.get("time", "12:00"), data.get("task", "")])
                reply = f"✅ Task added: {data.get('task', '')}"
                added = True
            except Exception as e: reply = f"Couldn't drop task: {e}"
        elif action == "add_reminder" and self.workbook:
            try:
                self.reminders_sheet.append_row([data.get("due_date", ""), "pending", data.get("type", "General"), data.get("item", "")])
                reply = f"✅ Reminder added: {data.get('item', '')}"
                added = True
            except Exception as e: reply = f"Couldn't drop reminder: {e}"
        elif action == "add_goal" and self.workbook:
            try:
                self.goals_sheet.append_row([data.get('goal', '')])
                reply = f"✅ Goal added: {data.get('goal', '')}"
                added = True
            except Exception as e: reply = f"Couldn't drop goal: {e}"

        # Bounce back to main thread via signal
        self.gemini_reply_signal.emit(reply, added)

    def close_app(self):
        if hasattr(self, 'tray_icon'): self.tray_icon.hide()
        QApplication.quit()

    def reset_to_idle(self):
        if self.current_alert_type == "summon" and self.input_box.isVisible():
            elapsed = (datetime.now() - self.last_typing_time).total_seconds()
            if elapsed < 30:
                self.reset_timer.start(30000)
                return
        if self._show_next_pending():
            return
        self.set_state("assets/out.gif")
        self.hide_timer.start(2500)

    def core_loop(self):
        now = datetime.now()
        current_time_str = now.strftime("%H:%M")
        today = now.date()

        if self.current_alert_type is not None:
            return

        self.check_missed_prayers()
        if self.current_alert_type is not None:
            return

        self._check_web_updates()
        if self.current_alert_type is not None:
            return

        if current_time_str == BEDTIME_FINAL_TIME and self.bedtime_final_fired_on != today:
            self.bedtime_final_fired_on = today
            self.set_state("assets/realise.gif", "It's 10:15. Go to sleep now.", alert_type="bedtime", alert_data={"stage": "final"})
            self.reset_timer.start(30000)
            return

        if current_time_str == BEDTIME_WARN_TIME and self.bedtime_warn_fired_on != today:
            self.bedtime_warn_fired_on = today
            self.set_state("assets/realise.gif", "It's 10 PM — start wrapping up for the night.", alert_type="bedtime", alert_data={"stage": "warn"})
            self.reset_timer.start(30000)
            return

        if now >= self.last_water_time + timedelta(minutes=WATER_INTERVAL_MINUTES):
            self.set_state("assets/water.gif", "Time to hydrate! Grab a glass of water.", alert_type="water")
            self.last_water_time = now
            self.reset_timer.start(15000)
            return

        for prayer, time_str in self.prayer_times.items():
            if prayer in ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"] and current_time_str == time_str:
                self.set_state("assets/asking.gif", f"It's time for the {prayer} prayer.", alert_type="prayer", alert_data={"prayer": prayer})
                self.reset_timer.start(30000)
                return

        if self.workbook:
            worker = NetworkWorker("daily_task_check", daily_sheet=self.daily_sheet, current_time_str=current_time_str)
            worker.signals.finished.connect(self.handle_daily_task_result)
            self.thread_pool.start(worker)

    def handle_daily_task_result(self, gif, text, data=None):
        if text:
            self.set_state(gif, text, alert_type="task", alert_data=data)
            self.reset_timer.start(20000)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            menu = QMenu(self)
            menu.addAction("Show Assistant", self.summon_assistant)
            menu.addSeparator()
            menu.addAction("Exit", self.close_app)
            menu.exec(event.globalPosition().toPoint())
            return
        if event.button() == Qt.MouseButton.LeftButton:
            if self.current_alert_type is None and not self.bubble_label.isVisible():
                self.summon_assistant()
            else:
                self.drag_position = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.MouseButton.LeftButton and hasattr(self, 'drag_position') and self.drag_position:
            self.move(event.globalPosition().toPoint() - self.drag_position)
            event.accept()

if __name__ == "__main__":
    instance_name = "my_desktop_assistant_unique_id"
    socket = QLocalSocket()
    socket.connectToServer(instance_name)
    if socket.waitForConnected(500):
        print("Assistant is already running. Exiting duplicate instance.")
        sys.exit(0)
    socket.disconnectFromServer()
    local_server = QLocalServer()
    local_server.listen(instance_name)

    app = QApplication(sys.argv)
    assistant = AdvancedAssistant()
    assistant.show()
    sys.exit(app.exec())