"""How the panel runs its helper commands: one QProcess per command, never a worker thread.

A thread blocked in subprocess.run() cannot be stopped, so quitting used to leave the process alive
(no window, no tray) until a password dialog or a 3-minute script ended. A QProcess can be asked to
stop. Commands run through pkexec are special in two ways, handled here once:
- exit codes 126 and 127 mean the password dialog was dismissed or refused;
- once the password is given the helper runs as root and cannot be stopped by the panel. Its output
  goes to a file, not a pipe, so it finishes unharmed if the panel quits first.
"""
import os
import sys
import tempfile
import time

from PySide6.QtCore import QObject, QProcess, QTimer, Signal

import rogcore as core

DISMISSED_CODES = (126, 127)      # pkexec: dialog dismissed, or not authorised
QUIT_WAIT_MS = 3000               # how long quitting waits for commands to end
CAPTURE_DIR = os.environ.get("XDG_RUNTIME_DIR") or None    # where a root helper's output file goes
live = set()                      # commands that have not ended
abandoned = []                    # root helpers still working when the panel quit


def with_parent(argv):
    """argv that runs `argv` so that it gets SIGTERM if this panel dies (PR_SET_PDEATHSIG), for
    children that hold something: aplay blocks the speakers, a calibration holds the fans."""
    shim = ("import ctypes, os, signal, sys\n"
            "ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM)\n"
            "if os.getppid() != int(sys.argv[1]):\n"       # the panel died before the line above
            "    sys.exit(1)\n"
            "os.execvp(sys.argv[2], sys.argv[2:])\n")
    return [sys.executable, "-I", "-c", shim, str(os.getpid()), *argv]


class Result:
    """How a command ended. `code` is None when it did not start, crashed or timed out."""

    def __init__(self, code, output, root=False, started=True, timed_out=False):
        self.code, self.output, self.root = code, output, root
        self.started, self.timed_out = started, timed_out

    @property
    def ok(self):
        return self.code == 0

    @property
    def dismissed(self):
        """The password dialog was closed or the password refused: nothing ran."""
        return (self.root and self.code in DISMISSED_CODES
                and (not self.output or "Request dismissed" in self.output or "Not authorized" in self.output))

    def problem(self, limit=400):
        """A short text for a failed command."""
        if self.timed_out:
            return "timed out"
        if not self.started:
            return self.output or "could not start"
        return self.output[-limit:] or ("exit code %d" % self.code if self.code is not None else "stopped")


class Command(QObject):
    """One helper command. `finished` carries its Result exactly once, unless the panel quits first."""
    finished = Signal(object)

    def __init__(self, argv, parent=None, timeout_s=None, root=None):
        super().__init__(parent)
        self.argv = list(argv)
        self.root = os.path.basename(self.argv[0]) == "pkexec" if root is None else root
        self.result = None
        self.silent = False
        self.capture = None
        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.setWorkingDirectory(core.ROOT)
        self.proc.setStandardInputFile(QProcess.nullDevice())
        if self.root:
            fd, self.capture = tempfile.mkstemp(prefix="rog-panel-", suffix=".out", dir=CAPTURE_DIR)
            os.close(fd)
            self.proc.setStandardOutputFile(self.capture)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(self._error)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._timeout)
        self.timeout_s = timeout_s

    def start(self):
        live.add(self)
        if self.timeout_s:
            self.timer.start(int(self.timeout_s * 1000))
        self.proc.start(self.argv[0], self.argv[1:])
        return self

    def running(self):
        return self.proc.state() != QProcess.NotRunning

    def _output(self):
        if self.capture is None:
            return bytes(self.proc.readAll()).decode(errors="replace").strip()
        try:
            with open(self.capture, "rb") as f:
                return f.read().decode(errors="replace").strip()
        except OSError:
            return ""

    def _report(self, result):
        if self.result is None:
            self.result = result
            self.timer.stop()
            if not self.silent:
                self.finished.emit(result)

    def _end(self):
        live.discard(self)
        if self.capture is not None:
            try:
                os.unlink(self.capture)
            except OSError:
                pass
            self.capture = None
        self.deleteLater()

    def _finished(self, code, status):
        self._report(Result(code if status == QProcess.NormalExit else None, self._output(), self.root))
        self._end()

    def _error(self, error):
        if error == QProcess.FailedToStart:
            self._report(Result(None, self.proc.errorString(), self.root, started=False))
            self._end()

    def _timeout(self):
        """Report the timeout now. A root helper cannot be stopped, so it may still be finishing."""
        self.proc.terminate()
        QTimer.singleShot(2000, self.proc.kill)
        self._report(Result(None, self._output(), self.root, timed_out=True))


def run(argv, done, parent=None, timeout_s=None, root=None):
    """Start `argv` and call done(Result) when it ends. `root` True says it is a pkexec command
    (otherwise that is read from argv)."""
    command = Command(argv, parent, timeout_s, root)
    command.finished.connect(done)
    return command.start()


def stop_all(wait_ms=QUIT_WAIT_MS):
    """Quitting: end every command without reporting. A command still waiting at the password
    dialog, or running as the user, stops; a root helper that has started its work cannot be
    stopped, gets the rest of `wait_ms` and is then left to finish. Returns how many were left."""
    commands = list(live)
    for c in commands:
        c.silent = True
        c.timer.stop()
        c.proc.terminate()
    deadline = time.monotonic() + wait_ms / 1000
    for c in commands:
        left = max(1, int((deadline - time.monotonic()) * 1000))
        if not c.proc.waitForFinished(left if c.root else min(left, 2000)) and not c.root:
            c.proc.kill()
            c.proc.waitForFinished(1000)
        if c.running():
            c.capture = None          # the helper still writes to it
            abandoned.append(c)
        live.discard(c)
    return len(abandoned)


# ---- whitelisted actions (rogcore.build_action) ---------------------------------------------------
def format_result(j):
    m = ""
    if j.get("error"):
        m += "Error: %s\n" % j["error"]
    if j.get("stalls_per_s") is not None:
        m += "Stalls per second: %s\n" % j["stalls_per_s"]
    if j.get("output"):
        m += j["output"] + "\n"
    if j.get("note"):
        m += "\n" + j["note"]
    if not m:
        m = "Done." if j.get("ok") else "Failed%s." % (" (exit code %s)" % j["returncode"] if j.get("returncode") is not None else "")
    return m


def plan(name, body, dry_run):
    """Validate one action. Returns its result when nothing is left to run (refused, a preset
    saved or deleted, or a dry run that only describes the command), else {"run": [argv, ...],
    "timeout": seconds, "note": text or None}."""
    if name in ("save-preset", "delete-preset"):
        try:
            return core.preset_action(name, body)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": "could not write presets: %s" % e}
    try:
        argv, timeout, note = core.build_action(name, body)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    commands = argv if argv and isinstance(argv[0], list) else [argv]
    if dry_run:
        res = {"ok": True, "dry_run": True, "command": argv,
               "output": "dry run, not executed:\n" + "\n".join(" ".join(a) for a in commands)}
        if note:
            res["note"] = note
        return res
    return {"run": commands, "timeout": timeout, "note": note}


class ActionRun(QObject):
    """Runs (name, body, label) jobs one after another and stops at the first failure.
    `finished` carries {"ok", "text", "results": [one result per job that ran]}."""
    finished = Signal(object)

    def __init__(self, jobs, dry_run, parent=None):
        super().__init__(parent)
        self.jobs, self.dry_run = list(jobs), dry_run
        self.text, self.results = "", []
        self.index = -1
        self.pending, self.outputs = [], []

    def start(self):
        QTimer.singleShot(0, self._next_job)     # results always arrive after start() returns
        return self

    def _done(self, ok):
        self.finished.emit({"ok": ok, "text": self.text.rstrip("\n"), "results": self.results})
        self.deleteLater()

    def _job_result(self, res):
        name, _body, label = self.jobs[self.index]
        if self.note and "note" not in res:
            res["note"] = self.note
        self.results.append(res)
        self.text += (label + ":\n" if label else "") + format_result(res) + "\n"
        if res.get("ok") is False or res.get("error"):
            self._done(False)
        else:
            self._next_job()

    def _next_job(self):
        self.index += 1
        if self.index >= len(self.jobs):
            self._done(True)
            return
        name, body, _label = self.jobs[self.index]
        self.note = None
        try:
            step = plan(name, body, self.dry_run)
        except Exception as e:       # a reader or validator must never leave the panel "busy"
            step = {"ok": False, "error": "Action failed: %s" % e}
        if "run" not in step:
            self._job_result(step)
            return
        self.note, self.timeout = step["note"], step["timeout"]
        self.pending, self.outputs = list(step["run"]), []
        self._next_command()

    def _next_command(self):
        name = self.jobs[self.index][0]
        argv = self.pending.pop(0)
        refusal = core.action_refusal(name, argv)
        if refusal:
            self._job_result({"ok": False, "output": refusal})
            return
        run(argv, self._command_done, self, self.timeout)

    def _command_done(self, r):
        name = self.jobs[self.index][0]
        if r.timed_out:
            res = {"ok": False, "output": "timed out after %d s" % self.timeout}
        elif not r.started:
            res = {"ok": False, "output": r.output}
        elif r.dismissed:
            res = {"ok": False, "returncode": r.code, "output": "Nothing changed: the password dialog was dismissed."}
        else:
            res = core.action_result(name, r.code, r.output)
        self.outputs.append(res.get("output", ""))
        if res["ok"] and self.pending:
            self._next_command()
            return
        core._cache.clear()
        if len(self.outputs) > 1 or not res["ok"]:
            res["output"] = "\n".join(o for o in self.outputs if o)
        if res["ok"] and not res["output"] and name == "fan-curve":
            res["output"] = "Applied."
        self._job_result(res)
