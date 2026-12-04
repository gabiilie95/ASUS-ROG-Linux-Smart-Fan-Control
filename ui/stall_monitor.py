"""The Monitor tab's live stall monitor: plays silence on the internal sound device with aplay and
charts the extra interrupts per second (chipset stalls) with the board temperature.

While it runs the internal speakers cannot play other sound, so aplay must never outlive the panel:
it is started so that it gets SIGTERM if the panel dies (commands.with_parent).
"""
import collections
import subprocess
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

import commands
import rogcore as core
from fan_auto import note_label

WINDOW_S = 300
RATE_LINE = QColor("#1f78d1")
TEMP_LINE = QColor("#e08a00")


class MonitorChart(QWidget):
    """Rolling chart: stalls/s (left axis) and board sensor temperature (right axis)."""
    PL, PR, PT, PB = 44, 48, 10, 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.samples = []      # list of (age-ordered) (stalls, board_c or None)
        self.setMinimumSize(500, 150)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_samples(self, samples):
        self.samples = list(samples)
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pal = self.palette()
        r = QRectF(self.PL, self.PT, max(1, self.width() - self.PL - self.PR), max(1, self.height() - self.PT - self.PB))
        p.fillRect(r, pal.base())
        grid = QColor(pal.mid().color())
        small = QFont(self.font())
        small.setPointSizeF(max(7.0, small.pointSizeF() * 0.85))
        p.setFont(small)
        smax = max([s for s, _ in self.samples] + [1.0])
        temps = [t for _, t in self.samples if t is not None]
        tlo, thi = (min(temps) - 2, max(temps) + 2) if temps else (60.0, 90.0)
        if thi - tlo < 10:
            thi = tlo + 10
        for k in range(5):
            y = r.top() + r.height() * k / 4
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.setPen(pal.windowText().color())
            p.drawText(QRectF(0, y - 8, self.PL - 5, 16), Qt.AlignRight | Qt.AlignVCenter, "%.1f" % (smax * (1 - k / 4)))
            p.setPen(TEMP_LINE)
            p.drawText(QRectF(r.right() + 5, y - 8, self.PR - 5, 16), Qt.AlignLeft | Qt.AlignVCenter, "%.0f" % (thi - (thi - tlo) * k / 4))
        p.setPen(pal.windowText().color())
        for m in range(0, 6):
            x = r.left() + r.width() * m / 5
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            p.setPen(pal.windowText().color())
            lab = "now" if m == 5 else "-%d min" % (5 - m)
            p.drawText(QRectF(x - 25, r.bottom() + 2, 50, 14), Qt.AlignCenter, lab)
        p.drawText(QRectF(0, r.bottom() + 18, self.PL + 80, 14), Qt.AlignLeft, "stalls/s (left axis)")
        p.setPen(TEMP_LINE)
        p.drawText(QRectF(r.right() - 200, r.bottom() + 18, 200 + self.PR, 14), Qt.AlignRight, "board sensor C (right axis)")
        p.setPen(QPen(grid, 1))
        p.drawRect(r)
        n = len(self.samples)
        if n:
            def x_of(i):
                return r.right() - (n - 1 - i) * r.width() / WINDOW_S
            line = QPolygonF([QPointF(x_of(i), r.bottom() - s / smax * r.height()) for i, (s, _) in enumerate(self.samples)])
            tl = QPolygonF([QPointF(x_of(i), r.bottom() - (t - tlo) / (thi - tlo) * r.height())
                            for i, (_, t) in enumerate(self.samples) if t is not None])
            p.setPen(QPen(TEMP_LINE, 2))
            p.drawPolyline(tl)
            p.setPen(QPen(RATE_LINE, 2))
            p.drawPolyline(line)
        p.end()


class StallMonitor(QGroupBox):
    """The card and the aplay child behind it. The tray starts and stops it through start(),
    stop() and running(), and reads last_rate() and status() for its tooltip and notices."""
    report = Signal(str)       # for the window's "Last result" box

    def __init__(self, dry_run=False, blocked=lambda: None):
        super().__init__("Live stall monitor")
        self.dry_run = dry_run
        self.blocked = blocked         # () -> why the stall counter is taken (a calibration), or None
        self.proc = None
        self.rate = core.StallRate()
        self.samples = collections.deque(maxlen=WINDOW_S)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("<b>Chipset stalls per second (same events that drop USB audio packets; 0 = clean)</b>"))
        row = QHBoxLayout()
        self.button = QPushButton("Start monitor")
        self.button.setCheckable(True)
        self.button.clicked.connect(lambda checked: self.start() if checked else self.stop("Stopped."))
        row.addWidget(self.button)
        self.now = QLabel("Now: n/a")
        f = self.now.font()
        f.setBold(True)
        self.now.setFont(f)
        row.addWidget(self.now)
        self.stats = QLabel("Peak (5 min): n/a    Average (5 min): n/a")
        row.addWidget(self.stats)
        row.addStretch(1)
        lay.addLayout(row)
        self.msg = QLabel("Stopped.")
        lay.addWidget(self.msg)
        lay.addWidget(note_label("While the monitor runs it plays inaudible silence on the internal sound device, so the internal speakers cannot play other sound. It is not started automatically."))
        self.chart = MonitorChart()
        lay.addWidget(self.chart, 1)

    def running(self):
        return self.proc is not None

    def status(self):
        return self.msg.text()

    def last_rate(self):
        return self.samples[-1][0] if self.samples else None

    def refuse(self, text, report=None):
        self.button.setChecked(False)
        self.msg.setText(text)
        if report:
            self.report.emit(report)

    def start(self):
        if self.proc is not None:
            return
        reason = self.blocked()
        if reason:
            self.refuse(reason)
        elif core.sound_device_busy():
            self.refuse("internal sound device busy", "Error: internal sound device busy")
        elif self.dry_run:
            self.refuse("Dry run: aplay not started.", "dry run, not executed:\n" + " ".join(core.MONITOR_APLAY))
        else:
            try:
                self.proc = subprocess.Popen(commands.with_parent(core.MONITOR_APLAY), stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=core.ROOT)
            except OSError as e:
                self.refuse("Could not start aplay: %s" % e)
                return
            self.rate = core.StallRate()
            self.samples.clear()
            self.button.setChecked(True)   # also when started from the tray
            self.button.setText("Stop monitor")
            self.msg.setText("Running (aplay pid %d)." % self.proc.pid)
            self.timer.start()
            self.tick()

    def stop(self, msg="Stopped."):
        self.timer.stop()
        p, self.proc = self.proc, None
        if p is not None:
            try:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(2)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait(2)
            except OSError:
                pass
        self.button.setChecked(False)
        self.button.setText("Start monitor")
        self.msg.setText(msg)

    def kill(self):
        """Last resort at interpreter exit."""
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()

    def tick(self):
        if self.proc is not None and self.proc.poll() is not None:
            text = "aplay exited on its own (code %s); monitor stopped." % self.proc.returncode
            self.stop(text)
            self.report.emit(text)
            return
        self.feed(core.read_irq_total(), time.monotonic(), core.read_temps().get("board_c"))

    def feed(self, total, now, board=None):
        """Feed one IRQ total (callable from tests with synthetic counts). Returns stalls/s or None."""
        rate = self.rate.feed(total, now)
        if rate is None:
            return None
        self.samples.append((rate, board))
        vals = [s for s, _ in self.samples]
        self.now.setText("Now: %.2f stalls/s" % rate)
        self.stats.setText("Peak (5 min): %.2f    Average (5 min): %.2f" % (max(vals), sum(vals) / len(vals)))
        self.chart.set_samples(self.samples)
        return rate
