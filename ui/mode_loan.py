"""Borrowing the fan service's mode for a run, and always giving it back.

A calibration and the USB audio fix test set the fan service to Off and must put its mode back
afterwards. The mode to give back used to live only in memory: quitting during the wait for Off, a
killed panel, or a status that was not fresh for a moment at the end left the service in Off.

So the mode is written to a file before Off is requested and the file is removed only when the
service reports a mode other than Off again. Giving back is repeated until then, and a panel that
starts and finds the file finishes the job.

The file is in the user's state directory, not in /run/rog-fand/control: the service's uninstall
removes that directory with rmdir, which a stray file would break.
"""
import json
import os
from pathlib import Path
import tempfile
import time

from PySide6.QtCore import QObject, QTimer, Signal

import rogcore as core

LOAN_FILE = (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
             / "rog-settings-panel" / "mode-loan.json")
OFF_WAIT_S = 20        # how long to wait for the service to acknowledge Off before a run
RETRY_MS = 2000
REPEAT_S = 10          # ask again if the service still reports Off this long after a request


def read_loan(path=None):
    """The mode a run still owes the service, or None."""
    try:
        mode = json.loads(Path(path or LOAN_FILE).read_text()).get("mode")
    except (OSError, ValueError, AttributeError):
        return None
    return mode if mode in core.FAND_MODES and mode != "off" else None


def write_loan(mode, path=None):
    path = Path(path or LOAN_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".mode-loan-", delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump({"mode": mode}, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class ModeLoan(QObject):
    """One loan at a time: borrow() before a run, give_back() after it."""
    changed = Signal()

    def __init__(self, watch, dry_run=False, parent=None):
        super().__init__(parent)
        self.watch, self.dry_run = watch, dry_run
        self.mode = None           # what to give back while a run holds Off
        self.returning = None      # the mode being given back, until the service confirms it
        self.leftover = False      # `returning` comes from a file an earlier panel left behind
        self.requested = None      # (monotonic time, sample time then) of the latest give-back request
        self.problem = None        # why the latest give-back request could not be written
        self.wait = None           # (on_ready, on_failed, deadline) while waiting for Off
        self.wait_timer = QTimer(self)
        self.wait_timer.setInterval(500)
        self.wait_timer.timeout.connect(self._check_off)
        self.retry = QTimer(self)
        self.retry.setInterval(RETRY_MS)
        self.retry.timeout.connect(self.step)
        if not dry_run:
            self.returning = read_loan()
            self.leftover = self.returning is not None
            if self.returning:
                self.retry.start()
                QTimer.singleShot(0, self.step)

    @property
    def waiting(self):
        return self.wait is not None

    def held(self):
        """A run holds the mode (or is waiting for Off): the user must not change it meanwhile."""
        return self.mode is not None or self.waiting

    # -- borrow ---------------------------------------------------------------------------------
    def borrow(self, previous):
        """Remember `previous` on disk, then request Off. Raises ValueError or OSError (nothing is
        owed then)."""
        carried = self.returning     # an earlier give-back is not confirmed: that mode is still owed
        if carried:
            previous = carried
        owed = previous if previous in core.FAND_MODES and previous != "off" else None
        if owed:
            write_loan(owed)
        try:
            core.request_fan_mode("off")
        except (ValueError, OSError):
            if not carried:
                self.forget()        # the mode never changed, so nothing is owed
            raise
        self.returning = self.requested = None
        self.leftover = False
        self.retry.stop()
        self.mode = owed
        self.changed.emit()

    def wait_for_off(self, on_ready, on_failed, seconds=None):
        """Call on_ready() once the service has handed the fans over, or give the mode back and
        call on_failed() after `seconds` without that."""
        self.wait = (on_ready, on_failed, time.monotonic() + (OFF_WAIT_S if seconds is None else seconds))
        self.wait_timer.start()
        self.changed.emit()

    def _check_off(self):
        on_ready, on_failed, deadline = self.wait
        if core.manual_fan_problem() is None:
            self._end_wait()
            on_ready()
        elif time.monotonic() > deadline:
            self._end_wait()
            self.give_back()
            on_failed()

    def _end_wait(self):
        self.wait = None
        self.wait_timer.stop()
        self.changed.emit()

    def cancel_wait(self):
        """Stop waiting for Off (the panel quits): no run starts and the mode goes back."""
        if self.waiting:
            self._end_wait()
            self.give_back()

    # -- give back ------------------------------------------------------------------------------
    def give_back(self):
        """Ask for the borrowed mode again and keep asking until the service reports it. Returns
        None when the request was written, else why not yet (it is retried)."""
        mode, self.mode = self.mode, None
        if mode:
            self.returning, self.leftover, self.requested, self.problem = mode, False, None, None
            self.retry.start()
            self.step(poll=True)
        self.changed.emit()
        return self.problem if mode else None

    def forget(self):
        """Nothing is owed any more (given back, or the user chose a mode themselves)."""
        self.returning = self.requested = self.problem = None
        self.leftover = False
        self.retry.stop()
        try:
            LOAN_FILE.unlink()
        except OSError:
            pass

    def user_request(self):
        """The user picked a mode by hand: that choice wins over a mode still to be given back."""
        if self.returning:
            self.forget()

    def _request(self, need_fresh):
        try:
            core.request_fan_mode(self.returning, need_fresh=need_fresh)
        except (ValueError, OSError) as e:
            self.problem = str(e)
            return
        self.problem = None
        self.requested = (time.monotonic(), (self.watch.sample or {}).get("t"))

    def step(self, poll=False):
        """One try at giving `returning` back, from the timer and after give_back()."""
        if not self.returning:
            self.retry.stop()
            return
        state, s = self.watch.poll() if poll else (self.watch.state, self.watch.sample)
        running = state == "Running" and s is not None
        if running and s.get("manual_control"):
            return                               # a run still owns the fans; ask afterwards
        if self.requested is None:
            if self.leftover:
                # Found at start: only a service still in Off needs the mode. Any other mode was
                # chosen since (or the laptop restarted, which resets the mode to Automatic).
                if not running:
                    return
                if s["mode"] != "off":
                    self.forget()
                    return
            # A request is only a small file the service reads at its next sample, so it is written
            # even while the status is not fresh: quitting right now must not leave Off behind.
            self._request(need_fresh=running)
            return
        asked_at, sample_then = self.requested
        if running and s.get("t") != sample_then and not s.get("invalid_mode"):
            if s["mode"] != "off":
                self.forget()
                self.changed.emit()
            elif time.monotonic() - asked_at >= REPEAT_S:
                self._request(need_fresh=True)

    def shutdown(self):
        """Quitting: never leave Off behind for a run that will not happen or has ended."""
        self.cancel_wait()
        if self.mode:
            self.give_back()
        elif self.returning and self.requested is None:
            self.step()
        self.wait_timer.stop()
        self.retry.stop()
