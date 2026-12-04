"""One reader of the fan service's status for the whole panel.

The tray, the Overview, the curve locks, the calibration tab and the USB card each used to read and
validate /run/rog-fand/status.json themselves (the locks twice per mouse move while dragging a
curve point). Now one object reads it every 2 s and everything else uses what it found.
"""
from PySide6.QtCore import QObject, QTimer, Signal

import rogcore as core

POLL_MS = 2000


class ServiceWatcher(QObject):
    """Holds the latest (state, sample, reason) and emits `changed` after every read.
    `sample` is only set while the status is fresh; `reason` says why it is Stale or Unreadable."""
    changed = Signal(str, object, object)

    def __init__(self, parent=None, interval_ms=POLL_MS):
        super().__init__(parent)
        self.state, self.sample, self.reason = "", None, None
        self.timer = QTimer(self)
        self.timer.setInterval(interval_ms)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        self.poll()

    def poll(self):
        """Read the status now (also for callers that just changed something and cannot wait 2 s)."""
        self.take(*core.fan_service_detail())
        return self.state, self.sample

    def take(self, state, sample, reason=None):
        self.state, self.sample, self.reason = state, sample, reason
        self.changed.emit(state, sample, reason)

    def stop(self):
        self.timer.stop()
