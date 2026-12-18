#!/usr/bin/env python3
"""Rules of the panel that need no window: the curve editor's model, reading the service status,
curve locks, custom presets, the learned-airflow text, the borrowed fan mode and the command runner.
Offscreen and self-contained: every path points into a temporary directory, every command is a
small shell stand-in, nothing touches the fans, the fan service or a password dialog."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
OUT = tempfile.mkdtemp(prefix="rog-panel-logic-")
os.environ["XDG_CONFIG_HOME"] = os.path.join(OUT, "config")
os.environ["XDG_STATE_HOME"] = os.path.join(OUT, "state")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rogcore as core  # noqa: E402
import commands  # noqa: E402
import fan_auto  # noqa: E402
import mode_loan  # noqa: E402
from calibration_card import describe, table_key  # noqa: E402
from curve_editor import CurveModel  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

core.PRESET_FILE = os.path.join(OUT, "custom-presets.json")
core.FAND_RUN = Path(OUT) / "run"
core.FAND_UNIT = Path(OUT) / "rog-fand.service"
core.FAND_ETC = Path(OUT) / "etc"
mode_loan.LOAN_FILE = Path(OUT) / "state" / "mode-loan.json"
commands.CAPTURE_DIR = OUT
app = QApplication.instance() or QApplication([])

CURVE = [[40, 20], [58, 50], [62, 68], [66, 100], [70, 131], [72, 204], [80, 204], [88, 255]]


def stored(**changes):
    fans = {f: {"enabled": True, "points": [list(p) for p in CURVE]} for f in core.FANS}
    out = {p: {f: {"enabled": True, "points": [list(x) for x in fans[f]["points"]]} for f in core.FANS}
           for p in core.PROFILES}
    for key, points in changes.items():
        profile, fan = key.split("_")
        out[profile][fan]["points"] = [list(x) for x in points]
    return out


def sample(**changes):
    s = dict(version=1, t=datetime.now(timezone.utc).isoformat(), elapsed_s=100.0, dry_run=False, mode="auto",
             applied=True, invalid_mode=False, degraded=False, controlled=True,
             profiles=["performance", "balanced", "quiet"],
             sensors=dict(profile="performance", cpu_rpm=4000, gpu_rpm=4200, mid_rpm=5000, cpu_w=40, gpu_w=120,
                          board_c=70),
             floors=dict(cpu=0, gpu=0, mid=0), heat_w=160, smoothed_gpu_w=118, unavailable=[],
             learning=dict(cell="110|65", gpu_band=[110, 140], board_band=[65, 75], level=0, bad=None,
                           added=[0, 0, 0], clean_s=0, held=False, next_down_s=None, in_cell_s=40,
                           estimate=0, proven=None, stream_h=0, evidence_drops=0, inherited=0, target_h=8,
                           confidence=0.9, edges=dict(gpu_w=[25, 50, 110, 140], board_c=[55, 65, 75]), cells={}),
             usb=dict(audio_active=False, error=None, devices=[]), events=[])
    s.update(changes)
    return s


def pump(seconds, until=lambda: False):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        app.processEvents()
        time.sleep(0.01)
    return until()


class Watch:
    """Stands in for ServiceWatcher: the state is whatever the test sets."""
    def __init__(self, state="Running", s=None):
        self.state, self.sample, self.reason = state, s, None

    def poll(self):
        return self.state, self.sample


class CurveModelTest(unittest.TestCase):
    def model(self, profile="performance"):
        m = CurveModel()
        m.stored = stored()
        m.load(profile)
        return m

    def test_untouched_fan_follows_the_saved_curve(self):
        """rog-fand rewrites the saved Performance curve: that is not an edit by the user."""
        m = self.model()
        raised = [[t, max(p, 153)] for t, p in CURVE]
        self.assertEqual(m.set_stored(stored(performance_mid=raised)), {"mid"})
        self.assertEqual(m.send_pts("mid"), raised)
        self.assertFalse(m.any_dirty())

    def test_edited_fan_keeps_its_edit_and_only_that_is_dirty(self):
        m = self.model()
        m.set_point("cpu", 3, 66, 45)
        self.assertTrue(m.is_dirty("cpu"))
        raised = [[t, max(p, 153)] for t, p in CURVE]
        reloaded = m.set_stored(stored(performance_cpu=raised, performance_gpu=raised))
        self.assertEqual(reloaded, {"gpu"})
        self.assertEqual(m.ed["cpu"][3][:2], [66, 45])
        self.assertTrue(m.is_dirty("cpu"))
        self.assertFalse(m.is_dirty("gpu") or m.is_dirty("mid"))

    def test_a_point_moved_and_moved_back_is_no_edit(self):
        m = self.model()
        m.set_point("cpu", 3, 67, 39)
        m.set_point("cpu", 3, 66, 39)       # 39 % is what saved pwm 100 shows
        self.assertFalse(m.is_dirty("cpu"))
        raised = [[t, max(p, 153)] for t, p in CURVE]
        self.assertEqual(m.set_stored(stored(performance_cpu=raised)), {"cpu"})

    def test_same_saved_curve_reloads_nothing(self):
        m = self.model()
        m.set_point("gpu", 1, 59, 20)
        self.assertEqual(m.set_stored(stored()), set())
        self.assertTrue(m.is_dirty("gpu"))

    def test_applied_fans_follow_the_saved_curve_again(self):
        m = self.model()
        m.set_point("cpu", 3, 66, 45)
        sent = m.send_pts("cpu")
        m.applied(["cpu"])
        self.assertFalse(m.is_dirty("cpu"))
        self.assertEqual(m.set_stored(stored(performance_cpu=sent)), {"cpu"})
        self.assertEqual(m.send_pts("cpu"), sent)

    def test_preset_load_counts_as_an_edit(self):
        m = self.model("balanced")
        m.load_curves({f: [(t, min(255, p + 10)) for t, p in CURVE] for f in core.FANS})
        self.assertTrue(all(m.is_dirty(f) for f in core.FANS))
        self.assertEqual(m.set_stored(stored(balanced_cpu=[[t, 255] for t, _ in CURVE])), set())

    def test_unchanged_points_send_their_exact_pwm(self):
        m = self.model()
        m.set_point("cpu", 0, 41, m.ed["cpu"][0][1])      # temperature only
        self.assertEqual([p for _, p in m.send_pts("cpu")], [p for _, p in CURVE])

    def test_percent_and_pwm_agree_with_the_point_before(self):
        """Saved 131 shows 51 %. The next point typed as 51 % is 130 by arithmetic, which the
        validator refuses ("pwm must not decrease"); it is sent as 131."""
        m = self.model()
        self.assertEqual(m.ed["cpu"][4][1], 51)
        m.set_point("cpu", 5, 72, 51)
        sent = m.send_pts("cpu")
        self.assertEqual([sent[4][1], sent[5][1]], [131, 131])
        core.validate_points(sent)

    def test_percent_and_pwm_agree_with_the_point_after(self):
        m = CurveModel()
        low = [[40, 20], [58, 50], [62, 68], [66, 100], [70, 129], [72, 204], [80, 204], [88, 255]]
        m.stored = stored(performance_cpu=low)
        m.load("performance")
        self.assertEqual(m.ed["cpu"][4][1], 51)           # 129 shows 51 % too
        m.set_point("cpu", 3, 66, 51)                     # would be 130, above the 129 that follows
        sent = m.send_pts("cpu")
        self.assertEqual([sent[3][1], sent[4][1]], [129, 129])
        core.validate_points(sent)

    def test_every_percent_curve_the_editor_allows_is_valid(self):
        m = self.model()
        for i in range(8):
            m.set_point("mid", i, 30 + 10 * i, 51 if i < 7 else 100)
        core.validate_points(m.send_pts("mid"))

    def test_profile_switch_loads_and_clears_edits(self):
        m = self.model()
        m.set_point("cpu", 3, 66, 45)
        m.load("quiet")
        self.assertEqual(m.profile, "quiet")
        self.assertFalse(m.any_dirty())


class PresetTest(unittest.TestCase):
    def test_malformed_custom_presets_are_skipped(self):
        good = {f: CURVE for f in core.FANS}
        Path(core.PRESET_FILE).write_text(json.dumps({
            "good": good,
            "short": dict(good, cpu=CURVE[:5]),
            "no mid": {"cpu": CURVE, "gpu": CURVE},
            "falling": dict(good, gpu=[[t, 255 - p] for t, p in CURVE]),
            "text": "not curves",
            "bad name!": good,
        }))
        self.assertEqual(list(core.load_custom_presets()), ["good"])
        self.assertEqual(core.load_custom_presets()["good"]["mid"], CURVE)
        Path(core.PRESET_FILE).write_text("[1, 2")
        self.assertEqual(core.load_custom_presets(), {})
        Path(core.PRESET_FILE).write_text("[1, 2]")
        self.assertEqual(core.load_custom_presets(), {})
        os.unlink(core.PRESET_FILE)
        self.assertEqual(core.load_custom_presets(), {})


class StatusReadingTest(unittest.TestCase):
    def setUp(self):
        core.FAND_RUN.mkdir(parents=True, exist_ok=True)
        core.FAND_UNIT.touch()

    def publish(self, text):
        (core.FAND_RUN / "status.json").write_text(text)

    def test_a_long_table_and_wide_gpu_bands_read_fine(self):
        """The service takes any number of table rows and GPU band edges up to 1000 W. Reading must
        not apply the panel's own limit for tables it writes."""
        table = [dict(min_gpu_w=10 * i, floors=[i, i, i]) for i in range(17)]
        learning = dict(sample()["learning"], edges=dict(gpu_w=[25, 50, 110, 500], board_c=[55, 65, 75]))
        self.publish(json.dumps(sample(table=table, learning=learning)))
        state, s, reason = core.fan_service_detail()
        self.assertEqual((state, reason), ("Running", None))
        self.assertEqual(len(core.current_table(s)[0]), 17)
        with self.assertRaises(ValueError):
            core.check_model(table)                       # what the panel writes stays capped
        self.assertEqual(len(core.check_model(table[:16])), 16)

    def test_out_of_range_values_are_still_refused_with_the_reason(self):
        for edges in (dict(gpu_w=[25, 1001]), dict(board_c=[10, 65]), dict(gpu_w=list(range(1, 10))),
                      dict(gpu_w=[25, "50"])):
            learning = dict(sample()["learning"], edges=edges)
            self.publish(json.dumps(sample(learning=learning)))
            state, s, reason = core.fan_service_detail()
            self.assertEqual((state, s), ("Unreadable", None), edges)
            self.assertIn("band edge", reason)
        self.publish(json.dumps(sample(table=[dict(min_gpu_w=5, floors=[0, 0, 0])])))
        self.assertIn("start at 0 W", core.fan_service_detail()[2])

    def test_reasons_for_unreadable_and_stale(self):
        self.publish("{")
        self.assertEqual(core.fan_service_detail(), ("Unreadable", None, "status.json is not valid JSON"))
        broken = sample()
        del broken["floors"]
        self.publish(json.dumps(broken))
        self.assertEqual(core.fan_service_detail(), ("Unreadable", None, "status.json has no floors field"))
        self.publish(json.dumps(sample(version=2)))
        self.assertEqual(core.fan_service_detail()[2], "Unsupported service status version")
        old = datetime.fromtimestamp(time.time() - 60, timezone.utc).isoformat()
        self.publish(json.dumps(sample(t=old)))
        state, s, reason = core.fan_service_detail()
        self.assertEqual((state, s), ("Stale", None))
        self.assertRegex(reason, r"the last sample is (59|60|61) s old")
        self.assertEqual(core.fan_service(), ("Stale", None))
        os.unlink(core.FAND_RUN / "status.json")
        self.assertEqual(core.fan_service_detail(), ("Stopped", None, None))

    def test_new_optional_fields_are_accepted_or_ignored(self):
        self.publish(json.dumps(sample(pending_restore=["balanced"], usb_totals=dict(packets=1, skipped=0),
                                       something_new={"a": 1})))
        state, s, _ = core.fan_service_detail()
        self.assertEqual(state, "Running")
        self.assertEqual(core.pending_restore(s), ["balanced"])
        self.assertEqual(core.pending_restore(sample()), [])
        self.assertEqual(core.pending_restore(sample(pending_restore="balanced")), [])
        self.assertEqual(core.pending_restore(sample(pending_restore=["quiet", 3])), ["quiet"])
        self.publish(json.dumps(sample(pending_restore="odd")))       # a wrong shape never hides the status
        self.assertEqual(core.fan_service_detail()[0], "Running")


class LockTest(unittest.TestCase):
    def control(self, text):
        directory = core.FAND_RUN / "control"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "mode").write_text(text)

    def test_pending_restore_locks_the_profile(self):
        s = sample(pending_restore=["balanced"])
        reason = core.curve_lock("balanced", "Running", s)
        self.assertEqual(reason, "Switch to Balanced once so the fan service can hand its curves back, then apply.")
        self.assertIsNone(core.curve_lock("quiet", "Running", s))
        self.assertIsNone(core.curve_lock("balanced", "Running", sample()))      # a service without the field
        # A receipt outlives a config change: locked even if the profile is no longer protected.
        self.assertIsNotNone(core.curve_lock("balanced", "Running", dict(s, profiles=["performance"])))
        active = dict(s, sensors=dict(s["sensors"], profile="balanced"))
        self.assertIn("handing the Balanced curves back", core.curve_lock("balanced", "Running", active))
        raising = dict(active, floors=dict(cpu=0, gpu=20, mid=40))
        self.assertIn("raising the Balanced curve", core.curve_lock("balanced", "Running", raising))

    def test_off_unlocks_performance_once_acknowledged(self):
        self.control("auto\n")
        self.assertIn("manages the Performance curve", core.curve_lock("performance", "Running", sample()))
        off = sample(mode="off")
        self.assertIsNotNone(core.curve_lock("performance", "Running", off))      # asked elsewhere, file says auto
        self.control("off\n")
        self.assertIsNone(core.curve_lock("performance", "Running", off))
        self.assertIsNone(core.manual_fan_problem(state="Running", s=off))
        self.assertIsNotNone(core.curve_lock("performance", "Running", dict(off, applied=False)))
        self.assertIsNotNone(core.curve_lock("performance", "Running", dict(off, invalid_mode=True)))
        self.assertIn("calibration run owns", core.curve_lock("performance", "Running", dict(off, manual_control=True)))
        self.control("auto\n")

    def test_stale_and_unreadable_say_what_is_wrong_not_what_is_impossible(self):
        for state in ("Stale", "Unreadable"):
            problem = core.manual_fan_problem(state=state, s=None)
            self.assertNotIn("Set the fan service to Off", problem)
            self.assertEqual(core.curve_lock("performance", state, None), problem)
            self.assertIsNone(core.curve_lock("balanced", state, None))
        self.assertIn("stopped updating", core.manual_fan_problem(state="Stale"))
        self.assertIn("cannot read", core.manual_fan_problem(state="Unreadable"))
        self.assertIn("Set the fan service to Off", core.manual_fan_problem(state="Running", s=sample()))
        for state in ("Stopped", "Not installed", "Dry run"):
            self.assertIsNone(core.manual_fan_problem(state=state))
            self.assertIsNone(core.curve_lock("performance", state, None))


class ActionTest(unittest.TestCase):
    def test_root_commands_use_absolute_programs_and_an_argument_for_the_cap(self):
        with patch.object(core, "INSTALLED", False):
            argv, _, note = core.build_action("cpu-cap", {"cap": 70})
            self.assertEqual(argv, ["pkexec", "/usr/bin/bash", core.SETUP, "install", "70"])
            self.assertIn("from this checkout", note)
            self.assertEqual(core.build_action("cpu-undo", {})[0], ["pkexec", "/usr/bin/bash", core.SETUP, "undo"])
            self.assertEqual(core.build_action("usb-drop-check", {})[0][:3], ["pkexec", "/usr/bin/bash", core.USB_DROP])
            self.assertEqual(core.build_action("usb-timing", {})[0],
                             ["pkexec", "/usr/bin/python3", "-IB", core.USB_TIMING, "--seconds", "30"])

    def test_the_installed_panel_runs_only_root_owned_scripts(self):
        with patch.object(core, "INSTALLED", True):
            with patch.object(core, "root_owned", return_value=False):
                for name, body in (("cpu-cap", {"cap": 70}), ("cpu-undo", {}), ("usb-drop-check", {}),
                                   ("usb-timing", {})):
                    with self.assertRaisesRegex(ValueError, "not a root-owned file"):
                        core.build_action(name, body)
                self.assertFalse(commands.plan("cpu-undo", {}, True)["ok"])
            with patch.object(core, "root_owned", return_value=True):
                note = core.build_action("cpu-undo", {})[2]
                self.assertNotIn("checkout", note)

    def test_dismissed_password_dialog(self):
        self.assertTrue(commands.Result(126, "", root=True).dismissed)
        self.assertTrue(commands.Result(127, "Error executing command as another user: Not authorized", root=True).dismissed)
        self.assertFalse(commands.Result(126, "", root=False).dismissed)
        self.assertFalse(commands.Result(127, "bash: no such file", root=True).dismissed)
        self.assertFalse(commands.Result(1, "", root=True).dismissed)

    def test_actions_run_as_child_processes_in_order(self):
        done = []
        step = {"run": [["/bin/sh", "-c", "echo one"], ["/bin/sh", "-c", "echo two"]], "timeout": 5, "note": "noted"}
        with patch.object(commands, "plan", return_value=step), patch.object(core, "action_refusal", return_value=None):
            run = commands.ActionRun([("fan-curve", {}, "cpu -> quiet")], False)
            run.finished.connect(done.append)
            run.start()
            self.assertTrue(pump(5, lambda: done))
        self.assertTrue(done[0]["ok"])
        self.assertEqual(done[0]["text"], "cpu -> quiet:\none\ntwo\n\nnoted")

    def test_a_failing_or_refused_command_stops_the_run(self):
        done = []
        fail = {"run": [["/bin/sh", "-c", "echo no >&2; exit 4"], ["/bin/sh", "-c", "echo never"]], "timeout": 5,
                "note": None}
        with patch.object(commands, "plan", return_value=fail), patch.object(core, "action_refusal", return_value=None):
            run = commands.ActionRun([("jellyfin", {}, None), ("jellyfin", {}, None)], False)
            run.finished.connect(done.append)
            run.start()
            self.assertTrue(pump(5, lambda: done))
        self.assertEqual((done[0]["ok"], done[0]["text"], len(done[0]["results"])), (False, "no", 1))
        done.clear()
        with patch.object(commands, "plan", return_value=fail), \
                patch.object(core, "action_refusal", return_value="internal sound device busy"):
            run = commands.ActionRun([("stall-test", {}, None)], False)
            run.finished.connect(done.append)
            run.start()
            self.assertTrue(pump(5, lambda: done))
        self.assertEqual((done[0]["ok"], done[0]["text"]), (False, "internal sound device busy"))

    def test_quitting_stops_commands_instead_of_waiting_for_them(self):
        """A user-level command ends at once; a root helper gets a short wait and is then left."""
        got = []
        user = commands.run(["/bin/sh", "-c", "sleep 30"], got.append, timeout_s=60)
        root = commands.run(["/bin/sh", "-c", "trap '' TERM; sleep 30"], got.append, root=True)
        pump(0.5)
        started = time.monotonic()
        left = commands.stop_all(wait_ms=600)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((left, got), (1, []))
        self.assertFalse(user.running())
        self.assertFalse(commands.live)
        for c in commands.abandoned:              # the stand-in is ours, so it can be ended here
            c.proc.kill()
            c.proc.waitForFinished(2000)
        commands.abandoned.clear()
        self.assertFalse(root.running())

    def test_timeout_is_reported_once(self):
        got = []
        commands.run(["/bin/sh", "-c", "sleep 30"], got.append, timeout_s=0.2)
        self.assertTrue(pump(5, lambda: got))
        pump(0.3)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].timed_out)

    def test_child_gets_the_parent_death_signal(self):
        argv = commands.with_parent(["/bin/sh", "-c", "grep -c . /dev/null; exit 0"])
        self.assertEqual(argv[4], str(os.getpid()))
        self.assertIn("prctl(1, signal.SIGTERM)", argv[3])
        got = []
        commands.run(commands.with_parent(["/bin/sh", "-c", "echo ran"]), got.append)
        self.assertTrue(pump(5, lambda: got))
        self.assertEqual((got[0].code, got[0].output), (0, "ran"))


class LearnedTextTest(unittest.TestCase):
    def text(self, **changes):
        return fan_auto.learned_text(sample(learning=dict(sample()["learning"], **changes))).splitlines()

    def test_no_evidence_does_not_read_as_safe(self):
        self.assertEqual(self.text(), ["Now: 110–140 W · 65–75 °C  +0/0/0", "No evidence here yet", "Nothing added here"])
        self.assertEqual(self.text(estimate=15, level=15, added=[5, 5, 5], next_down_s=600)[1],
                         "Assumed +15, untested here")
        self.assertEqual(self.text(precool=30)[-1], "Board warming · temporarily adding +30 points")

    def test_evidence_reads_as_before(self):
        self.assertEqual(self.text(stream_h=5.4)[1], "Estimated floor ~+0 (90% not proven yet) · 0 drops in 5.4 h")
        self.assertEqual(self.text(stream_h=0, evidence_drops=1.0)[1], "Estimated floor ~+0 (90% not proven yet) · 1 drop in 0 h")

    def test_an_inherited_level_is_named_as_such(self):
        """The cell's own hours and drops did not set the level, so they are not its reason."""
        lines = self.text(level=120, added=[45, 40, 35], estimate=120, inherited=120, stream_h=5.4)
        self.assertEqual(lines, ["Now: 110–140 W · 65–75 °C  +45/40/35",
                                 "+120 taken from a cooler situation · here: 0 drops in 5.4 h"])
        self.assertEqual(self.text(level=120, added=[45, 40, 35], estimate=120, inherited=120)[1],
                         "+120 taken from a cooler situation · no evidence here yet")
        own = self.text(level=150, added=[50, 50, 50], estimate=150, inherited=120, stream_h=9, evidence_drops=2,
                        next_down_s=1200, held=True)
        self.assertEqual(own[1], "Estimated floor ~+150 (90% not proven yet) · 2 drops in 9 h")


class CalibrationLineTest(unittest.TestCase):
    def test_an_all_clean_table_is_called_unproven(self):
        rows = [dict(min_gpu_w=0, floors=[0, 0, 0])]
        state = dict(preset="quick", written=datetime(2026, 11, 20, 12, tzinfo=timezone.utc), rows=1, table=rows)
        self.assertEqual(describe(state), "Calibrated with a quick auto-tune on 20 Nov 2026.")
        self.assertEqual(describe(state, unproven=True), "Calibrated with a quick auto-tune on 20 Nov 2026, but no "
                         "step ever dropped: unproven for daily use.")
        self.assertEqual(table_key(rows), table_key(json.loads(json.dumps(rows))))
        self.assertNotEqual(table_key(rows), table_key([dict(min_gpu_w=0, floors=[0, 0, 50])]))
        self.assertIsNone(table_key(None))
        core.FAND_ETC.mkdir(exist_ok=True)
        (core.FAND_ETC / "model.json").write_text(json.dumps(dict(table=rows, preset="quick")))
        self.assertEqual(table_key(core.calibration_state()["table"]), table_key(rows))


class ModeLoanTest(unittest.TestCase):
    def setUp(self):
        self.control = core.FAND_RUN / "control"
        self.control.mkdir(parents=True, exist_ok=True)
        (self.control / "mode").write_text("auto\n")
        mode_loan.LOAN_FILE.unlink(missing_ok=True)
        self.requests = []

    def mode_file(self):
        return (self.control / "mode").read_text()

    def loan(self, watch, leftover=None):
        if leftover:
            mode_loan.write_loan(leftover)
        loan = mode_loan.ModeLoan(watch, dry_run=False)
        loan.retry.stop()            # the test calls step() itself
        self.addCleanup(loan.shutdown)
        return loan

    def test_the_mode_is_on_disk_before_off_is_requested(self):
        watch = Watch("Running", sample(mode="preset:heavy"))
        loan = self.loan(watch)
        seen = []
        with patch.object(core, "request_fan_mode", side_effect=lambda m, **k: seen.append((m, mode_loan.read_loan()))):
            loan.borrow("preset:heavy")
        self.assertEqual(seen, [("off", "preset:heavy")])
        self.assertTrue(loan.held())

    def test_nothing_is_owed_when_off_cannot_be_requested(self):
        loan = self.loan(Watch("Running", sample()))
        with patch.object(core, "request_fan_mode", side_effect=ValueError("no fresh sample")):
            with self.assertRaises(ValueError):
                loan.borrow("auto")
        self.assertIsNone(mode_loan.read_loan())
        self.assertFalse(loan.held() or loan.returning)

    def test_give_back_is_confirmed_by_the_service(self):
        watch = Watch("Running", sample(mode="auto", t="t0"))
        loan = self.loan(watch)
        with patch.object(core, "fan_service", return_value=("Running", watch.sample)):
            loan.borrow("auto")
            self.assertEqual(self.mode_file(), "off\n")
            watch.sample = sample(mode="off", t="t1")
            self.assertIsNone(loan.give_back())
        self.assertEqual(self.mode_file(), "auto\n")
        self.assertEqual((loan.returning, mode_loan.read_loan()), ("auto", "auto"))     # not confirmed yet
        loan.step()
        self.assertEqual(mode_loan.read_loan(), "auto")          # the same sample confirms nothing
        watch.sample = sample(mode="auto", t="t2")
        loan.step()
        self.assertEqual((loan.returning, mode_loan.read_loan()), (None, None))

    def test_give_back_while_stale_still_writes_the_mode_and_keeps_the_note(self):
        """The status is not fresh for a moment when a run ends: the mode must go back anyway."""
        watch = Watch("Running", sample(mode="auto", t="t0"))
        loan = self.loan(watch)
        with patch.object(core, "fan_service", return_value=("Running", watch.sample)):
            loan.borrow("auto")
        watch.state, watch.sample = "Stale", None
        with patch.object(core, "fan_service", return_value=("Stale", None)):
            self.assertIsNone(loan.give_back())
            self.assertEqual(self.mode_file(), "auto\n")
            loan.step()
        self.assertEqual((loan.returning, mode_loan.read_loan()), ("auto", "auto"))
        watch.state, watch.sample = "Running", sample(mode="auto", t="t5")
        loan.step()
        self.assertIsNone(mode_loan.read_loan())

    def test_a_request_that_cannot_be_written_is_retried(self):
        watch = Watch("Running", sample(mode="off", t="t1"))
        loan = self.loan(watch)
        loan.mode = "preset:max"
        mode_loan.write_loan("preset:max")
        with patch.object(core, "request_fan_mode", side_effect=OSError("read-only")):
            self.assertEqual(loan.give_back(), "read-only")
        self.assertEqual((loan.returning, loan.requested, mode_loan.read_loan()), ("preset:max", None, "preset:max"))
        with patch.object(core, "fan_service", return_value=("Running", watch.sample)):
            loan.step()
        self.assertEqual(self.mode_file(), "preset:max\n")
        self.assertIsNone(loan.problem)

    def test_a_service_that_stays_off_is_asked_again(self):
        watch = Watch("Running", sample(mode="off", t="t1"))
        loan = self.loan(watch)
        loan.mode = "auto"
        with patch.object(core, "request_fan_mode", side_effect=lambda m, **k: self.requests.append(m)):
            loan.give_back()
            watch.sample = sample(mode="off", t="t2")
            loan.step()
            self.assertEqual(self.requests, ["auto"])
            with patch.object(mode_loan, "REPEAT_S", 0):
                loan.step()
        self.assertEqual(self.requests, ["auto", "auto"])

    def test_a_note_left_by_a_killed_panel_is_honoured_at_start(self):
        watch = Watch("Stale", None)
        loan = self.loan(watch, leftover="preset:light")
        self.assertEqual(loan.returning, "preset:light")
        with patch.object(core, "request_fan_mode", side_effect=lambda m, **k: self.requests.append(m)):
            loan.step()
            self.assertEqual(self.requests, [])               # no fresh status: not written blindly
            watch.state, watch.sample = "Running", sample(mode="off", t="t1", manual_control=True)
            loan.step()
            self.assertEqual(self.requests, [])               # a run still owns the fans
            watch.sample = sample(mode="off", t="t2")
            loan.step()
            self.assertEqual(self.requests, ["preset:light"])
            watch.sample = sample(mode="preset:light", t="t3")
            loan.step()
        self.assertEqual((loan.returning, mode_loan.read_loan()), (None, None))

    def test_a_note_is_dropped_when_the_service_is_not_in_off(self):
        """After a restart the service is back in Automatic, or the user chose a mode since."""
        watch = Watch("Running", sample(mode="preset:heavy", t="t1"))
        loan = self.loan(watch, leftover="auto")
        with patch.object(core, "request_fan_mode", side_effect=lambda m, **k: self.requests.append(m)):
            loan.step()
        self.assertEqual((self.requests, loan.returning, mode_loan.read_loan()), ([], None, None))

    def test_a_mode_chosen_by_hand_wins(self):
        watch = Watch("Running", sample(mode="off", t="t1"))
        loan = self.loan(watch, leftover="auto")
        loan.user_request()
        self.assertEqual((loan.returning, mode_loan.read_loan()), (None, None))

    def test_dry_run_and_bad_notes(self):
        mode_loan.write_loan("auto")
        self.assertIsNone(mode_loan.ModeLoan(Watch(), dry_run=True).returning)
        for text in ('{"mode": "off"}', '{"mode": "turbo"}', "[]", "{"):
            mode_loan.LOAN_FILE.write_text(text)
            self.assertIsNone(mode_loan.read_loan(), text)

    def test_waiting_for_off_times_out_and_gives_back(self):
        watch = Watch("Running", sample(mode="auto", t="t0"))
        loan = self.loan(watch)
        calls = []
        with patch.object(core, "request_fan_mode", side_effect=lambda m, **k: self.requests.append(m)), \
                patch.object(core, "manual_fan_problem", return_value="Set Off first"):
            loan.borrow("auto")
            loan.wait_for_off(lambda: calls.append("ready"), lambda: calls.append("failed"), seconds=0.2)
            self.assertTrue(loan.waiting and loan.held())
            self.assertTrue(pump(5, lambda: calls))
        self.assertEqual((calls, self.requests, loan.waiting), (["failed"], ["off", "auto"], False))

    def test_quitting_during_the_wait_gives_back_at_once(self):
        watch = Watch("Running", sample(mode="auto", t="t0"))
        loan = self.loan(watch)
        calls = []
        with patch.object(core, "request_fan_mode", side_effect=lambda m, **k: self.requests.append(m)), \
                patch.object(core, "manual_fan_problem", return_value="Set Off first"):
            loan.borrow("auto")
            loan.wait_for_off(lambda: calls.append("ready"), lambda: calls.append("failed"))
            loan.shutdown()
            pump(0.7)
        self.assertEqual((calls, self.requests, loan.waiting, loan.mode), ([], ["off", "auto"], False, None))


if __name__ == "__main__":
    import atexit
    import shutil
    atexit.register(shutil.rmtree, OUT, True)
    unittest.main()
