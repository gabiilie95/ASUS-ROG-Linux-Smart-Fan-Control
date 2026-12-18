#!/usr/bin/env python3
"""The ROG G18 settings panel (PySide6): the main window and its Status tab. The other tabs live in
fan_auto (Overview), curve_editor (Fan curves), stall_monitor and usb_fix (Monitor), fan_calibration
(Calibrate) and panel_settings (Settings)."""
import argparse
import atexit
import getpass
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import commands  # noqa: E402
import rogcore as core  # noqa: E402
from curve_editor import FAN_LABELS, CurveEditor  # noqa: E402
from fan_auto import WARN_CSS, AutoTab, heading, lock_note, note_label  # noqa: E402
from fan_calibration import CalibrateTab  # noqa: E402
from fan_tray import FanTray  # noqa: E402
from mode_loan import ModeLoan  # noqa: E402
from panel_settings import PanelSettings, SettingsTab, Updater  # noqa: E402
from service_watch import ServiceWatcher  # noqa: E402
from stall_monitor import StallMonitor  # noqa: E402
from usb_fix import UsbFixCard  # noqa: E402
from calibration_card import table_key  # noqa: E402

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, Signal  # noqa: E402
from PySide6.QtGui import QColor, QIcon  # noqa: E402
from PySide6.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QMainWindow,
    QPlainTextEdit, QPushButton, QScrollArea, QHeaderView, QSpinBox, QSystemTrayIcon, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

GOOD = QColor("#2e9e4f")
FAN_ACTIONS = ("fan-curve", "fan-preset", "stall-test")      # what a calibration run must not be crossed by
PASSWORD_ACTIONS = ("cpu-cap", "cpu-undo", "usb-drop-check", "usb-timing")


def na(v):
    return "n/a" if v is None else str(v)


def fmt(v, unit, digits=0):
    return "n/a" if v is None else ("%.*f" % (digits, v)) + unit


# ---- status poll on a worker thread --------------------------------------------------------------
class Signals(QObject):
    done = Signal(object)


class StatusJob(QRunnable):
    """core.status() reads sysfs and runs nvidia-smi (each with a short timeout), so it runs on a
    pool thread; the result comes back to the GUI thread through a Qt signal."""
    def __init__(self, sig):
        super().__init__()
        self.setAutoDelete(False)   # the window keeps the job (and its signal carrier) alive until done
        self.sig = sig

    def start(self):
        QThreadPool.globalInstance().start(self)

    def run(self):
        try:
            res = core.status()
        except Exception as e:  # never let a reader crash the thread silently
            res = {"_error": str(e)}
        self.sig.done.emit(res)


# ---- main window -----------------------------------------------------------------------------
def card(title):
    g = QGroupBox(title)
    form = QVBoxLayout(g)
    return g, form


def app_icon():
    """The red ROG logo asusctl installs (loaded by name, never copied: ASUS trademark)."""
    return QIcon.fromTheme("asus_notif_red", QIcon.fromTheme("preferences-system"))


class MainWindow(QMainWindow):
    def __init__(self, dry_run=False):
        super().__init__()
        self.dry_run = dry_run
        self.setWindowTitle("ROG Settings Panel")
        self.setWindowIcon(app_icon())
        self.jobs = set()
        self.tray = None
        self.tray_allowed = False    # main() sets this when the desktop has a system tray
        self.quitting = False
        self.stopped = False
        self.refreshing = False
        self.acting = False
        self.action_buttons = []
        self.first_status = False
        self.last_status = None
        self.cap_set = False
        self.preset_buttons = {}
        self.preset_built = False
        self.usb_busy = False
        self.lock_cache = {}
        self.close_after_calibration = False

        # One reader of the fan service's status and one keeper of a borrowed fan mode, shared by
        # every tab and the tray.
        self.watch = ServiceWatcher(self)
        self.loan = ModeLoan(self.watch, dry_run, self)
        self.prefs = PanelSettings(self)
        self.auto_tab = AutoTab(dry_run, watch=self.watch)
        self.auto_tab.loan, self.auto_tab.mode_hold = self.loan, self.mode_hold
        self.auto_tab.unproven_key = self.prefs.store.value("all_clean_table", "") or None
        self.auto_tab.timer.stop()   # status timers run only while the window is shown
        self.cal_tab = CalibrateTab(dry_run, lambda: self.busy_reason() is not None, self.watch, self.loan)
        self.cal_tab.runningChanged.connect(self.calibration_changed)
        self.cal_tab.modelWritten.connect(self.model_written)
        self.usb_fix = UsbFixCard(dry_run, self.busy_reason, self.watch, self.loan)
        self.usb_fix.runningChanged.connect(self.usb_test_changed)
        self.monitor = StallMonitor(dry_run, lambda: "Calibration is using the stall counter."
                                    if self.cal_tab.process else None)
        self.editor = CurveEditor(self.lock_reason, self.curve_notes)
        self.updater = Updater(self, self.prefs)
        self.settings_tab = SettingsTab(self)
        self.prefs.changed.connect(self.pref_changed)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 10, 16, 12)
        root.setSpacing(8)
        masthead = QFrame()
        masthead.setObjectName("masthead")
        header = QHBoxLayout(masthead)
        header.setContentsMargins(16, 10, 16, 10)
        header.setSpacing(16)
        header.addWidget(heading("ROG Settings Panel"))
        header.addWidget(QLabel("Strix G18  ·  G814JZ"))
        header.addStretch()
        self.banner = QLabel("Loading…")
        header.addWidget(self.banner)
        root.addWidget(masthead)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        setup = self.auto_tab.calibration
        setup.set_suggest(self.prefs.get("calibration_setup"))
        setup.startRequested.connect(self.start_calibration)
        setup.dismissed.connect(lambda: self.prefs.set("calibration_setup", False))
        setup.openCalibrate.connect(lambda: self.tabs.setCurrentWidget(self.cal_scroll))
        self.cal_tab.proposalChanged.connect(self.auto_tab.set_proposal)
        gb, lay = card("Last result")
        self.out = QPlainTextEdit("Nothing run yet.")
        self.out.setReadOnly(True)
        self.out.setMaximumHeight(100)
        lay.addWidget(self.out)
        self.editor.applyRequested.connect(self.act_many)
        self.editor.message.connect(self.out.setPlainText)
        self.monitor.report.connect(self.out.setPlainText)
        self.tabs.addTab(self._scroll(self.auto_tab), "Overview")
        self.tabs.addTab(self._scroll(self._build_status_tab()), "Status")
        self.tabs.addTab(self.editor, "Fan curves")
        self.tabs.addTab(self._scroll(self._build_monitor_tab()), "Monitor")
        self.cal_scroll = self._scroll(self.cal_tab)
        self.tabs.addTab(self.cal_scroll, "Calibrate")
        self.settings_scroll = self._scroll(self.settings_tab)
        self.tabs.addTab(self.settings_scroll, "Settings")
        root.addWidget(gb)
        self.tabs.currentChanged.connect(
            lambda i: gb.setVisible(self.tabs.tabText(i) not in ("Overview", "Calibrate", "Settings")))
        gb.hide()
        self.setStyleSheet("""
            QFrame#masthead {background: #192e40; border-radius: 7px;}
            QFrame#masthead QLabel {color: #edf6fc;}
            QTabWidget::pane {border: 0;}
            QTabBar::tab {padding: 7px 16px; margin-right: 3px; color: palette(window-text);
                          border-bottom: 3px solid transparent;}
            QTabBar::tab:selected {border-color: #388ab9; font-weight: bold;}
            QGroupBox {background: palette(base); border: 1px solid palette(midlight);
                       border-radius: 6px; margin-top: 11px; padding: 8px 4px 3px;}
            QGroupBox::title {subcontrol-origin: margin; left: 10px; padding: 0 4px;}
            QPushButton, QComboBox, QSpinBox, QLineEdit {padding: 3px 6px;}
            QProgressBar {border: 1px solid palette(midlight); border-radius: 4px;
                          text-align: center; background: palette(alternate-base);}
            QProgressBar::chunk {background: #3684ad; border-radius: 3px;}
            QPushButton#primaryAction {min-width: 88px; padding: 5px 13px; border-radius: 4px;}
            QPushButton#primaryAction:enabled {color: white; background: #236b92; border: 0;}
            QPushButton#primaryAction:pressed {background: #195576;}
            QGroupBox#calibrationCard[prominent="true"] {border: 2px solid #388ab9;}
        """)
        self._set_banner()
        self.resize(1280, 800)
        self.watch.changed.connect(self.service_changed)
        self.loan.changed.connect(self.holds_changed)

        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.refresh)
        QTimer.singleShot(0, self.refresh)

    def showEvent(self, e):
        super().showEvent(e)
        if not self.timer.isActive():
            self.timer.start()
            self.auto_tab.timer.start()
            self.auto_tab.refresh()
            QTimer.singleShot(0, self.refresh)

    def hideEvent(self, e):
        super().hideEvent(e)
        # Hidden in the tray, only the light 2 s read of the service status keeps running.
        self.timer.stop()
        self.auto_tab.timer.stop()

    def apply_tray(self):
        """Show or remove the tray icon to match the setting (a desktop may have no tray at all)."""
        want = self.tray_allowed and self.prefs.get("tray")
        if want and self.tray is None:
            self.tray = FanTray(self)
        elif not want and self.tray is not None:
            tray, self.tray = self.tray, None
            tray.remove()
            tray.deleteLater()
            self.setWindowIcon(app_icon())   # no state colour without the tray
            if not self.isVisible() and not self.quitting:
                self.show()          # nothing else would lead back to a hidden window
        self.settings_tab.refresh()
        return self.tray

    def pref_changed(self, key, value):
        if key == "tray":
            self.apply_tray()
        elif key == "calibration_setup":
            self.auto_tab.calibration.set_suggest(value)

    def start_calibration(self, kind):
        """The Overview's setup buttons: run auto-tune from the Calibrate tab, where it can be followed."""
        self.tabs.setCurrentWidget(self.cal_scroll)
        self.cal_tab.start_autotune(kind, setup=True)

    def model_written(self, table, all_clean):
        """Remember, in the panel's own settings, whether the installed table came from a run in
        which no step ever dropped: the Overview then says it is unproven for daily use."""
        key = table_key(table) if all_clean else None
        self.prefs.store.setValue("all_clean_table", key or "")
        self.prefs.store.sync()
        self.auto_tab.unproven_key = key
        self.auto_tab.update_calibration()
        self.settings_tab.refresh()

    def show_settings(self):
        self.tabs.setCurrentWidget(self.settings_scroll)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    @staticmethod
    def _scroll(w):
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.NoFrame)
        sa.setWidget(w)
        return sa

    def _set_banner(self):
        if self.dry_run:
            self.banner.setText("DRY RUN  ·  Hardware controls preview only")
            self.banner.setStyleSheet("background:#365060;color:#f1f8fc;border-radius:4px;padding:4px 8px;")
        else:
            self.banner.setText("Live controls")
            self.banner.setStyleSheet("")

    def launch(self, make_job, on_done):
        """Run a QRunnable on the thread pool; the signal carrier lives in the GUI thread and is kept alive here."""
        sig = Signals(self)
        job = make_job(sig)
        entry = (job, sig)
        self.jobs.add(entry)

        def done(res):
            self.jobs.discard(entry)
            sig.deleteLater()
            on_done(res)
        sig.done.connect(done)
        job.start()

    def add_action_button(self, text, slot=None):
        b = QPushButton(text)
        if slot:
            b.clicked.connect(slot)
        self.action_buttons.append(b)
        return b

    # -- status tab --
    # -- status tab --
    def _build_status_tab(self):
        w = QWidget()
        g = QGridLayout(w)
        self.read_forms, self.read_boxes = {}, {}
        for idx, (key, title) in enumerate((("temps", "Temperatures"), ("fans", "Fans"), ("cpu", "CPU"), ("gpu", "GPU"))):
            box, lay = card(title)
            form = QFormLayout()
            lay.addLayout(form)
            lay.addStretch(1)
            self.read_forms[key] = form
            self.read_boxes[key] = (box, title)
            g.addWidget(box, 0, idx)

        # fan preset
        box, lay = card("Fan preset")
        self.curmatch = QLabel("")
        lay.addWidget(self.curmatch)
        self.preset_lock = lock_note()
        lay.addWidget(self.preset_lock)
        self.preset_lay = QGridLayout()
        lay.addLayout(self.preset_lay)
        lay.addStretch(1)
        g.addWidget(box, 1, 0, 1, 2)
        # jellyfin
        box, lay = card("Jellyfin software interface")
        self.jf = QLabel("")
        lay.addWidget(self.jf)
        row = QHBoxLayout()
        row.addWidget(self.add_action_button("Turn on", lambda: self.act("jellyfin", {"value": "on"})))
        row.addWidget(self.add_action_button("Turn off", lambda: self.act("jellyfin", {"value": "off"})))
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(note_label("Applies at Jellyfin's next start. Jellyfin is not restarted."))
        lay.addStretch(1)
        g.addWidget(box, 1, 2)
        # cpu cap
        box, lay = card("CPU cap")
        row = QHBoxLayout()
        self.cap = QSpinBox()
        self.cap.setRange(40, 100)
        self.cap.setValue(55)
        self.cap.setSuffix(" %")
        row.addWidget(self.cap)
        row.addWidget(self.add_action_button("Apply cap", lambda: self.act("cpu-cap", {"cap": self.cap.value()})))
        row.addWidget(self.add_action_button("Undo CPU profile", lambda: self.act("cpu-undo")))
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(note_label("Saved for every power mode and reapplied after reboot. "
                                 "Asks for your password in a system dialog (pkexec)."))
        lay.addStretch(1)
        g.addWidget(box, 1, 3)
        # stall test
        box, lay = card("Stall test")
        row = QHBoxLayout()
        row.addWidget(self.add_action_button("Run 10 s stall test", lambda: self.act("stall-test")))
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(note_label("About 12 s. Plays inaudible silence on the internal sound device."))
        lay.addStretch(1)
        g.addWidget(box, 2, 0, 1, 4)
        g.setRowStretch(3, 1)
        return w

    # -- monitor tab --
    def _build_monitor_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(self.monitor, 2)
        lay.addWidget(self.usb_fix)

        box, ul = card("USB drop check")
        row = QHBoxLayout()
        self.usb_btn = self.add_action_button("Check USB drops (10 s, asks for password)", self.on_usb_check)
        row.addWidget(self.usb_btn)
        self.timing_btn = self.add_action_button("Compare mouse and audio (30 s)", lambda: self.act_many([
            ("usb-timing", {}, "USB timing check · keep audio playing and move the USB mouse for 30 s")]))
        row.addWidget(self.timing_btn)
        row.addStretch(1)
        ul.addLayout(row)
        ul.addWidget(note_label("For the timing check, play USB audio and move the USB mouse steadily after "
                                "the password prompt. Bluetooth is excluded. Only timing statistics appear in Last result."))
        self.usb_msg = QLabel("Not run yet. Plays nothing itself: start USB audio first, then run the check.")
        self.usb_msg.setWordWrap(True)
        ul.addWidget(self.usb_msg)
        self.usb_table = QTableWidget(0, 5)
        self.usb_table.setHorizontalHeaderLabels(["Device", "Packets", "Skipped", "Percent skipped", "Drop events/s"])
        self.usb_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.usb_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.usb_table.setMaximumHeight(110)
        ul.addWidget(self.usb_table)
        ul.addWidget(note_label("Percent and counts are estimates: usbmon's text interface shows only the first 5 packets of each URB."))
        lay.addWidget(box, 1)
        return w

    # ---- who is busy ----
    def busy_reason(self, action=None):
        """Why something that needs the fans, the fan service or a password dialog must wait, or
        None. The one answer for the updater, the USB audio fix, a calibration start and quitting.
        With `action` (a whitelisted action's name) only what that action would cross counts: a
        preset can be saved during a three-hour auto-tune, a fan curve cannot be applied."""
        if action is None or action in FAN_ACTIONS:
            if self.cal_tab.busy():
                return "Wait for the calibration run to finish."
        if action is None or action in PASSWORD_ACTIONS:
            if self.cal_tab.writer:
                return "Wait until the fan table has been written."
            if self.usb_fix.running:
                return "Wait for the USB audio fix test to finish."
            if self.usb_fix.busy():
                return "Wait for the USB audio driver change to finish."
            if self.updater.proc is not None:
                return "Wait for the update to finish installing."
        if self.acting or self.usb_busy:
            return "Wait for the current panel action to finish."
        return None

    def mode_hold(self):
        """Why the fan mode must not be changed by hand now: a run set Off and gives the mode back
        itself. Changing it meanwhile would undo the run's Off (or be undone at its end)."""
        if self.cal_tab.busy():
            return "A calibration run holds the fan mode until it ends."
        if self.usb_fix.running:
            return "The USB audio fix test holds the fan mode until it ends."
        return None

    def can_quit_now(self):
        """Nothing is running that must put things back first."""
        return not (self.cal_tab.process or self.usb_fix.running)

    def on_usb_check(self):
        if self.acting or self.usb_busy:
            return
        reason = self.busy_reason("usb-drop-check")
        if reason:
            self.show_error(reason)
            return
        self.usb_busy = True
        self.set_busy(True)
        self.out.setPlainText("Running USB drop check (about 10 s). A password dialog will appear...")
        run = commands.ActionRun([("usb-drop-check", {}, None)], self.dry_run, self)
        run.finished.connect(self._usb_done)
        run.start()

    def _usb_done(self, res):
        self.usb_busy = False
        j = res["results"][0] if res["results"] else {}
        text, parsed = res["text"], None
        if not self.dry_run:
            p = core.parse_usbdrop(j.get("output", ""))
            if j.get("returncode") == 0 and (p["devices"] or p["none"]) and not p["error"]:
                parsed = p
            else:
                text = "USB drop check failed%s.\nRaw output:\n%s" % (" (%s)" % p["error"] if p["error"] else "", text)
        self.out.setPlainText(text)
        self.set_busy(False)
        if parsed is not None:
            self.show_usb(parsed)
        elif not self.dry_run:
            self.usb_msg.setText("Check failed; see Last result.")

    def show_usb(self, p):
        self.usb_table.setRowCount(0)
        if p["none"] and not p["devices"]:
            self.usb_msg.setText("No USB audio was playing during the check.")
            return
        self.usb_msg.setText("Estimates from a 10 s check.")
        for d in p["devices"]:
            r = self.usb_table.rowCount()
            self.usb_table.insertRow(r)
            vals = [d["name"], "%d" % d["packets"], "%d" % d["skipped"], "%.2f %%" % d["pct"], "%.2f" % d["events_per_s"]]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if c == 3:
                    if d["pct"] > 0:
                        it.setBackground(QColor("#b42318"))
                        it.setForeground(QColor("white"))
                    else:
                        it.setForeground(GOOD)
                self.usb_table.setItem(r, c, it)

    def calibration_changed(self, running):
        self.auto_tab.calibrating = running
        self.holds_changed()
        if not running:
            self.background_finished()

    def usb_test_changed(self, _running):
        self.holds_changed()
        self.background_finished()

    def holds_changed(self):
        """A run started or ended: the mode control, the locks and the update button follow."""
        self.lock_cache.clear()
        self.auto_tab.show_service()
        self.apply_locks()
        self.settings_tab.refresh()

    def background_finished(self):
        """Quit once a calibration run and a USB audio fix test have both put things back."""
        if self.close_after_calibration and self.can_quit_now():
            QTimer.singleShot(0, self.quit_app)

    def closeEvent(self, e):
        if self.tray is not None and self.tray.keep_running() and not self.quitting:
            e.ignore()
            self.hide()
            self.tray.hidden_notice()
            return
        # Accept when quitting, so a session logout is never refused.
        e.setAccepted(self.quit_app())

    def quit_app(self):
        """Quit now, or after a running calibration has restored the exact curve and a USB audio fix
        test has put the device back (returns False then). A run still waiting for the fan service
        to acknowledge Off is called off: the mode goes back at once and nothing starts."""
        self.quitting = True
        self.cal_tab.cancel_switch()
        if not self.can_quit_now():
            self.close_after_calibration = True
            self.cal_tab.stop()
            self.usb_fix.stop()
            return False
        self.shutdown()
        self.hide()
        QApplication.quit()
        return True

    def shutdown(self):
        """Idempotent: quitting reaches this both from quit_app() and from aboutToQuit."""
        self.auto_tab.shutdown()
        self.usb_fix.shutdown()
        self.updater.stop()
        self.monitor.stop("Stopped.")
        if not self.stopped:
            self.stopped = True
            self.loan.shutdown()        # a borrowed fan mode never stays behind
            commands.stop_all()         # no helper keeps the process alive without a window or tray
        if self.tray is not None:
            self.tray.remove()

    # ---- refresh ----
    def refresh(self):
        if self.refreshing:
            return
        self.refreshing = True
        self.launch(StatusJob, self._status_done)

    def _status_done(self, res):
        self.refreshing = False
        if res.get("_error"):
            self.banner.setText("Cannot read status: " + res["_error"])
            self.mark_stale(True)
            return
        self._set_banner()
        self.mark_stale(False)
        self.last_status = res
        self.auto_tab.set_system(res)
        self.render(res)
        self.first_status = True

    def mark_stale(self, stale):
        """A failed status poll: the readings on screen are old, so they are greyed and labelled,
        and the Overview stops showing the last CPU and GPU values as current."""
        for key, (box, title) in self.read_boxes.items():
            box.setTitle(title + "  ·  not updating" if stale else title)
            box.setEnabled(not stale)
        if stale:
            self.auto_tab.set_system({})

    def _fill(self, key, rows):
        form = self.read_forms[key]
        while form.rowCount():
            form.removeRow(0)
        for k, v, bad in rows:
            val = QLabel(str(na(v)) if not isinstance(v, str) else v)
            val.setTextInteractionFlags(Qt.TextSelectableByMouse)
            if bad:
                val.setStyleSheet(WARN_CSS)
            form.addRow(k, val)

    def render(self, s):
        t = s["temps"]
        self._fill("temps", [
            ("CPU package", fmt(t["cpu_c"], " C"), False),
            ("Board sensor (SEN3)", fmt(t["board_c"], " °C"), t["board_hot"])])
        f, c = s["fans"], s["curves"]["fans"]
        rows = [(n + " fan", fmt(f[k + "_rpm"], " rpm") + " (curve top " + fmt(c[k]["top_pct"], " %") + ")", False)
                for k, n in FAN_LABELS]
        rows.append(("Live curve matches", s["curves"]["matches_preset"] or "no preset", False))
        self._fill("fans", rows)
        u = s["cpu"]
        self._fill("cpu", [("Max / min perf", "%s %% / %s %%" % (na(u["max_perf_pct"]), na(u["min_perf_pct"])), False),
                           ("Governor", na(u["governor"]), False), ("Energy preference", na(u["epp"]), False),
                           ("tuned profile", na(u["tuned"]), False), ("Platform profile", na(u["platform_profile"]), False)])
        g = s["gpu"]
        rows = [("Temperature", fmt(g["temp_c"], " C"), False), ("Power", fmt(g["power_w"], " W", 1), False),
                ("Utilisation", fmt(g["util_pct"], " %"), False),
                ("Memory", fmt(g["mem_used_mb"], " MB") + " / " + fmt(g["mem_total_mb"], " MB") + ("  above 95 %" if g["mem_high"] else ""), g["mem_high"])]
        if not g["apps"]:
            rows.append(("Top apps", "n/a", False))
        for a in g["apps"]:
            name = a["name"].replace("\\", "/").split("/")[-1].split(" ")[0]
            rows.append(("%s (%s)" % (name, a["pid"]), "%s MB" % a["mem_mb"], False))
        self._fill("gpu", rows)
        self.jf.setText("Software interface is currently: " + na(s["jellyfin_software_ui"]))
        match = s["curves"]["matches_preset"]
        self.curmatch.setText("Live curve matches: " + match if match else "Live curve matches no preset.")
        if not self.preset_built:
            self.preset_built = True
            for k, d in s["presets"].items():
                b = self.add_action_button(k, lambda _=False, name=k: self.act("fan-preset", {"preset": name}))
                b.setToolTip(d)
                b.setProperty("presetName", k)
                self.preset_buttons[k] = b
                n = len(self.preset_buttons) - 1
                cell = QVBoxLayout()
                cell.addWidget(b)
                cell.addWidget(note_label(d))
                self.preset_lay.addLayout(cell, n // 2, n % 2)
        for k, b in self.preset_buttons.items():
            b.setText(k + "  (live)" if k == match else k)
            fnt = b.font()
            fnt.setBold(k == match)
            b.setFont(fnt)
        if not self.cap_set and isinstance(u["max_perf_pct"], int):
            self.cap.setValue(min(100, max(40, u["max_perf_pct"])))
            self.cap_set = True
        try:
            self.editor.set_status(s)
        except Exception as e:
            self.editor.edmsg.setText("Editor error: %s" % e)
        self.apply_locks()

    # ---- actions ----
    def set_busy(self, busy):
        self.acting = busy
        for b in self.action_buttons:
            b.setEnabled(not busy)
        self.editor.set_busy(busy)
        if not busy:
            self.apply_locks()
        self.settings_tab.refresh()

    def service_changed(self, *_):
        """A fresh service sample: the curve locks follow it (the only place they are recomputed
        besides a run starting or ending; dragging a curve point uses the cached answers)."""
        self.lock_cache.clear()
        self.apply_locks()

    def lock_reason(self, profile):
        if profile not in self.lock_cache:
            self.lock_cache[profile] = core.curve_lock(profile, self.watch.state, self.watch.sample,
                                                       calibrating=self.cal_tab.busy())
        return self.lock_cache[profile]

    def curve_notes(self, profile):
        """Extra warnings for the curve editor."""
        s = self.watch.sample
        if (profile == "performance" and self.watch.state == "Running" and s and s["mode"] == "off"
                and self.lock_reason(profile) is None):
            return [core.OFF_CURVE_NOTE]
        return []

    def apply_locks(self):
        """Disable applying curves the fan service or a calibration run owns, and say why."""
        perf = self.lock_reason("performance")
        for b in self.preset_buttons.values():
            b.setEnabled(not self.acting and perf is None)
        self.preset_lock.setText(perf or "")
        self.preset_lock.setVisible(perf is not None)
        self.editor.refresh_editor()      # its lock, and the note for a curve applied while the service is Off

    def act(self, name, body=None):
        self.act_many([(name, body or {}, None)])

    def act_many(self, jobs):
        if self.acting:
            return
        for name, body, _ in jobs:
            reason = self.busy_reason(name)
            if reason and name in FAN_ACTIONS:
                reason = "Finish the calibration session first."
            profile = "performance" if name == "fan-preset" else body.get("profile") if name == "fan-curve" else None
            reason = reason or (self.lock_reason(profile) if profile else None)
            if reason:
                self.show_error(reason)
                self.apply_locks()
                return
        self.set_busy(True)
        self.out.setPlainText("Running %s..." % ", ".join(j[2] or j[0] for j in jobs))
        run = commands.ActionRun(jobs, self.dry_run, self)
        run.finished.connect(lambda res: self._action_done(jobs, res))
        run.start()

    def _action_done(self, jobs, res):
        self.out.setPlainText(res["text"])
        if not self.dry_run:
            # Fans whose curve was really written follow the saved curve again.
            self.editor.applied([job[1]["fan"] for job, r in zip(jobs, res["results"])
                                 if job[0] == "fan-curve" and r.get("ok")])
        self.set_busy(False)
        self.refresh()

    def show_error(self, msg):
        self.out.setPlainText("Error: " + msg)


# ---- single instance, startup ----------------------------------------------------------------
def server_name():
    return "rog-panel-qt-" + getpass.getuser()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="show the commands instead of running them")
    ap.add_argument("--no-single-instance", action="store_true")
    ap.add_argument("--tray", action="store_true", help="start hidden in the system tray (used at login)")
    ap.add_argument("--no-tray", action="store_true", help="no tray icon; closing the window quits")
    a = ap.parse_args()
    app = QApplication(sys.argv[:1])
    app.setApplicationName("ROG Settings Panel")
    app.setDesktopFileName("rog-panel-qt")
    app.setQuitOnLastWindowClosed(False)   # quit_app() quits; the window may live in the tray
    server = None
    if not a.no_single_instance:
        sock = QLocalSocket()
        sock.connectToServer(server_name())
        if sock.waitForConnected(300):
            if a.tray:               # started at login while already running: stay out of the way
                return 0
            sock.write(b"raise\n")
            sock.waitForBytesWritten(300)
            print("ROG Settings Panel is already running; raised it.", flush=True)
            return 0
        QLocalServer.removeServer(server_name())
        server = QLocalServer()
        server.listen(server_name())
    win = MainWindow(dry_run=a.dry_run)
    atexit.register(win.monitor.kill)
    app.aboutToQuit.connect(win.shutdown)
    # At logout, close requests must quit instead of hiding to the tray.
    app.commitDataRequest.connect(lambda _manager: setattr(win, "quitting", True))
    # SIGHUP too (the terminal or session went away): unhandled, it would end the panel without
    # stopping the stall monitor or giving a borrowed fan mode back.
    for sg in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sg, lambda *_: win.quit_app())
    sigtimer = QTimer()          # lets Python run the signal handlers while Qt's loop is busy
    sigtimer.timeout.connect(lambda: None)
    sigtimer.start(300)
    if server:
        def on_conn():
            c = server.nextPendingConnection()
            if c:
                c.readyRead.connect(c.deleteLater)
            win.showNormal()
            win.raise_()
            win.activateWindow()
        server.newConnection.connect(on_conn)
    tries = [0]

    def place():
        available = not a.no_tray and QSystemTrayIcon.isSystemTrayAvailable()
        if not available and a.tray and not a.no_tray and win.prefs.get("tray") and tries[0] < 30:
            tries[0] += 1            # at login the panel can start before the tray host
            QTimer.singleShot(1000, place)
            return
        win.tray_allowed = available
        win.apply_tray()
        if win.tray is None or not a.tray:   # without a tray icon the window is the only way in
            win.show()
    place()
    code = app.exec()
    if server:
        server.close()      # a panel started right now (after an update) must not find this one "running"
    if commands.abandoned:
        # A root helper (an update, say) is still working and cannot be stopped. Leaving through
        # the interpreter would wait for it in QProcess's destructor, so leave at once; it finishes
        # on its own, writing to a file instead of a pipe to this process.
        win.prefs.store.sync()
        sys.stdout.flush()
        os._exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
