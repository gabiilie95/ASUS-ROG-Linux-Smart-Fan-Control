"""Auto-tune tests: a fake machine (clock, sensors, fans and load), never real load or fan writes."""
import argparse
import contextlib
import csv
import importlib.util
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("autotune", HERE / "autotune.py")
at = importlib.util.module_from_spec(spec)
spec.loader.exec_module(at)
spec = importlib.util.spec_from_file_location("gpuload", HERE / "gpuload.py")
gl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gl)
spec = importlib.util.spec_from_file_location("ioload", HERE / "ioload.py")
il = importlib.util.module_from_spec(spec)
spec.loader.exec_module(il)
sys.path.insert(0, str(HERE.parent / "service"))
import rog_fand as fand  # noqa: E402

COST = {f: f[0] + f[1] + 2 * f[2] for f in at.LADDER}   # noise-weighted airflow of each rung


class FakeMachine:
    """Stalls (8/s) whenever the floors' weighted airflow is below what the level needs."""

    def __init__(self, need, log=None):
        self.need = need
        self.clock = 0.0
        self.floors = self.level = None
        self.log = log if log is not None else []
        self.cancel_at = None
        self.override = lambda m: {}
        self.usb_at = set()     # clock values at which one USB drop is reported

    def now(self):
        return self.clock

    def wait(self, seconds):
        self.clock += seconds
        return self.cancel_at is not None and self.clock >= self.cancel_at

    def set_floors(self, floors):
        self.floors = tuple(floors)
        self.log.append(("floors", self.floors))

    def start_load(self, level):
        self.level = level
        self.log.append(("start", level.gpu_w))

    def stop_load(self):
        self.level = None
        self.log.append(("stop",))

    def sample(self):
        clean = self.level is None or sum(self.floors) + self.floors[2] >= self.need[self.level.gpu_w]
        s = dict(stalls_per_s=0.0 if clean else 8.0, usb_drops=int(self.clock in self.usb_at),
                 cpu_w=40.0, gpu_w=(self.level.gpu_w - 1) if self.level else 15.0, gpu_c=70, cpu_c=80,
                 board_c=75, profile="performance", ac=True, cpu_rpm=4000, gpu_rpm=4200, mid_rpm=5000)
        s.update(self.override(self))
        return s


def tuner(machine, levels="160:4,120:3,80:2,40:2", events=None, ladder=at.LADDER, **kw):
    events = events if events is not None else []
    kw.setdefault("rebalance", ())     # the ladder alone; QuieterMixTest turns the search on
    for key, value in (("warmup_s", 0), ("settle_s", 120), ("settle_max_s", 240), ("soak_s", 480),
                       ("judge_s", 120)):
        kw.setdefault(key, value)
    out = io.StringIO()
    t = at.Tuner(machine, at.parse_levels(levels), ladder,
                 lambda kind, message, **v: events.append(dict(kind=kind, message=message, **v)),
                 csv.writer(out), clock=lambda: "12:00:00", **kw)
    t.started = machine.now()
    t.csv = out
    return t


class SteppingTest(unittest.TestCase):
    def test_climbs_from_quiet_per_level_and_builds_table(self):
        m = FakeMachine({160: 300, 120: 260, 80: 215, 40: 0})
        events = []
        t = tuner(m, events=events)
        table = t.run()
        self.assertEqual([lv.gpu_w for lv in t.levels], [40, 80, 120, 160], "coolest first")
        self.assertEqual([r["floors"] for r in t.results], [[0, 0, 0], [35, 40, 70], [60, 60, 70], [75, 75, 75]])
        for level in (1, 2, 3, 4):
            steps = [s for s in t.steps if s["level"] == level]
            # Each level soaks at the quietest floors first, then only ever goes louder.
            self.assertEqual((steps[0]["floors"], steps[0]["soak"]), ([0, 0, 0], True))
            self.assertFalse(any(s["soak"] for s in steps[1:]))
            rungs = [s["rung"] for s in steps]
            self.assertEqual(rungs, list(range(len(at.LADDER) - 1, len(at.LADDER) - 1 - len(rungs), -1)))
            self.assertEqual([s["stalled"] for s in steps], [True] * (len(steps) - 1) + [False])
        self.assertEqual(table, [{"min_gpu_w": 0, "floors": [0, 0, 0]},
                                 {"min_gpu_w": 40, "floors": [35, 40, 70]},
                                 {"min_gpu_w": 80, "floors": [60, 60, 70]},
                                 {"min_gpu_w": 120, "floors": [75, 75, 75]}])
        # The proposal is accepted by both the panel's writer check and the service itself.
        self.assertEqual(at.core.check_model(table), table)
        fand.validate_table(table)
        self.assertEqual(json.loads(fand.json.dumps(table)), table)
        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds.count("level"), 4)
        self.assertEqual(kinds.count("level-result"), 4)
        self.assertEqual(kinds.count("result"), len(t.steps))
        self.assertTrue(all(0 <= e["progress"] <= 1 for e in events if e["kind"] == "sample"))
        self.assertEqual({e["phase"] for e in events if e["kind"] == "sample"}, {"soak", "settle", "judge"})
        rows = list(csv.reader(io.StringIO(t.csv.getvalue())))
        self.assertEqual(len(rows), sum(1 for e in events if e["kind"] == "sample"))

    def test_safe_curve_between_levels_before_the_load_changes(self):
        m = FakeMachine({160: 300, 40: 0})
        t = tuner(m, "160:4,40:2")
        t.run()
        hot = m.log.index(("start", 160.0))
        # The cooler level ends on its clean floors, then its load stops before the next one starts.
        self.assertEqual(m.log[hot - 2:hot], [("floors", (0, 0, 0)), ("stop",)])
        self.assertEqual(m.log[hot + 1], ("floors", (0, 0, 0)), "and the next level starts quiet again")
        self.assertEqual(m.log[-2:], [("floors", (75, 75, 75)), ("stop",)])

    def test_steps_settle_then_judge_and_stalls_are_decided_while_settling(self):
        m = FakeMachine({160: 300})
        t = tuner(m, "160:4")
        t.run()
        stalled, clean = t.steps[0], t.steps[-1]
        self.assertTrue(stalled["stalled"] and stalled["early"])
        self.assertEqual((stalled["settle_s"], stalled["samples"], stalled["mean"]), (120, 60, 8.0),
                         "stalling and not cooling after the minimum settle: no judged window needed")
        self.assertFalse(clean["stalled"] or clean["early"])
        self.assertEqual((clean["settle_s"], clean["settled"], clean["samples"]), (120, True, 60),
                         "a steady board settles at the minimum, then the next 120 s are judged")
        self.assertEqual(clean["fan_rpm"], [4000, 4200, 5000], "the judged window's mean fan speeds")

    def test_one_usb_drop_in_the_judged_part_is_a_stall(self):
        m = FakeMachine({160: 0})
        m.usb_at = {150.0}                              # inside the first step's judged window
        t = tuner(m, "160:4")
        t.run()
        self.assertTrue(t.steps[0]["stalled"] and t.steps[0]["early"])
        self.assertEqual(t.steps[0]["usb_drops"], 1)
        self.assertEqual(t.results[0]["floors"], [0, 0, 50], "the next louder step is clean")

    def test_usb_drop_while_settling_is_not_judged(self):
        m = FakeMachine({160: 0})
        m.usb_at = {30.0}
        t = tuner(m, "160:4")
        t.run()
        self.assertFalse(t.steps[0]["stalled"])

    def test_usb_drop_after_the_minimum_settling_decides_the_step(self):
        kw = dict(ladder=at.QUICK_LADDER, light_soak_min_s=600, light_soak_s=900)
        # A light level's long soak at the quietest floors: a drop five minutes in ends it at once.
        m = FakeMachine({0: 0})
        m.usb_at = {300.0}
        t = tuner(m, "0:1", **kw)
        t.run()
        soak = t.steps[0]
        self.assertTrue(soak["soak"] and soak["stalled"] and soak["early"])
        self.assertEqual((soak["settle_s"], soak["usb_drops"], soak["mean"]), (300, 1, 0.0))
        self.assertEqual(t.results[0]["floors"], [0, 0, 50], "the fans go up one step, which is clean")
        # Any other step too: here the first louder step, 130 s into its own settling.
        m = FakeMachine({80: 60})
        t = tuner(m, "80:2", ladder=at.QUICK_LADDER)
        m.usb_at = {120.0 + 130.0}      # the quiet step is decided at 120 s by its stall rate
        t.run()
        self.assertEqual([(s["floors"], s["early"], s["usb_drops"]) for s in t.steps[:2]],
                         [([0, 0, 0], True, 0), ([0, 0, 50], True, 1)])
        self.assertEqual(t.results[0]["floors"], [25, 30, 60])
        # Before the minimum settling a drop is a start-up artefact (load starting, streams settling).
        m = FakeMachine({0: 0})
        m.usb_at = {100.0}
        t = tuner(m, "0:1", **kw)
        t.run()
        self.assertEqual((t.steps[0]["stalled"], t.steps[0]["early"], t.steps[0]["settle_s"]), (False, False, 600))
        # While the board is cooling the drop may be left over from the hotter moment before: not
        # decided early, and outside the judged window it does not count.
        m = FakeMachine({0: 0})
        m.usb_at = {300.0}
        m.override = lambda machine: dict(board_c=80 - machine.clock / 60)       # 1 C/min down
        t = tuner(m, "0:1", **kw)
        t.run()
        self.assertEqual((t.steps[0]["stalled"], t.steps[0]["early"], t.steps[0]["settle_s"]), (False, False, 900))
        self.assertEqual(t.results[0]["floors"], [0, 0, 0])

    def test_threshold_is_more_than_one_stall_per_second(self):
        window = [dict(stalls_per_s=1.0, usb_drops=0)] * 60
        self.assertFalse(at.judge(window)["stalled"])
        self.assertTrue(at.judge(window[:-1] + [dict(stalls_per_s=4.0, usb_drops=0)])["stalled"])
        self.assertFalse(at.stall_certain(window[:30], 60))
        self.assertTrue(at.stall_certain([dict(stalls_per_s=62.0, usb_drops=0)], 60))

    def test_never_clean_uses_full_fans(self):
        m = FakeMachine({160: 1000})
        t = tuner(m, "160:4")
        table = t.run()
        self.assertFalse(t.results[0]["clean"])
        self.assertEqual(len(t.steps), len(at.LADDER))
        self.assertEqual(table, [{"min_gpu_w": 0, "floors": [100, 100, 100]}])
        self.assertEqual(m.log[-2], ("floors", (100, 100, 100)))

    def test_cancel(self):
        m = FakeMachine({160: 300})
        m.cancel_at = 50
        with self.assertRaises(at.Cancelled):
            tuner(m, "160:4").run()


class MiddleHeavyMachine(FakeMachine):
    """Like FakeMachine, but the middle fan moves more air over the chipset (counts three times),
    so moving airflow from it to the CPU and GPU fans can stall, as it might on the laptop."""

    def sample(self):
        s = super().sample()
        if self.level is not None:
            c, g, m = self.floors
            clean = c + g + 3 * m >= self.need[self.level.gpu_w]
            s["stalls_per_s"] = 0.0 if clean else 8.0
        return s


class ThermalMachine(FakeMachine):
    """The board relaxes toward an equilibrium set by heat and airflow (time constant `tau`) and the
    chipset stalls above 70 C. Each fan runs at the higher of the saved curve's speed for the level
    and its floor; the middle fan counts double. The saved curve runs the fans fast only when the
    GPU is hot, so light load with quiet floors heats the board more than heavy load does."""
    STALL_C = 70.0
    BASE = {0: (15, 15, 25), 25: (18, 18, 28), 40: (20, 20, 30), 80: (30, 30, 40), 150: (90, 95, 95)}
    HEAT = {0: 30, 25: 38, 40: 45, 80: 80, 150: 120}

    def __init__(self, board=50.0, tau=180.0):
        super().__init__({})
        self.board, self.tau = board, tau

    def equilibrium(self):
        if self.level is None or self.floors is None:
            return 45.0
        c, g, m = (max(b, f) for b, f in zip(self.BASE[self.level.gpu_w], self.floors))
        return 40 + self.HEAT[self.level.gpu_w] - 0.25 * (c + g + 2 * m)

    def wait(self, seconds):
        target = self.equilibrium()
        self.board = target + (self.board - target) * math.exp(-seconds / self.tau)
        return super().wait(seconds)

    def sample(self):
        s = dict(stalls_per_s=8.0 if self.board > self.STALL_C else 0.03, usb_drops=0, cpu_w=40.0,
                 gpu_w=(self.level.gpu_w - 1) if self.level else 15.0, gpu_c=70, cpu_c=80,
                 board_c=round(self.board, 2), dimm_a_c=round(self.board - 3, 2), profile="performance",
                 ac=True, cpu_rpm=4000, gpu_rpm=4200, mid_rpm=5000)
        s.update(self.override(self))
        return s


class HeatSoakTest(unittest.TestCase):
    def quick(self, machine, **kw):
        q = at.PRESETS["quick"]
        kw = dict(dict(ladder=q["ladder"], settle_s=q["settle"], settle_max_s=q["settle_max"],
                       soak_s=q["soak"], judge_s=q["judge"], rebalance=q["rebalance"],
                       light_soak_min_s=q["light_soak_min"], light_soak_s=q["light_soak"]), **kw)
        return tuner(machine, q["levels"], **kw)

    def test_light_load_needs_more_than_heavy(self):
        """The case the first quick run (2026-11-20) missed: heavy load is clean at 0 % floors because
        the saved curve already runs the fans fast, while light load stalls once the board has
        heated up with slow fans."""
        m = ThermalMachine()
        t = self.quick(m)
        table = t.run()
        idle, r40, r80, r150 = t.results
        self.assertEqual((idle["floors"], r40["floors"], r150["floors"]), ([0, 0, 0], [0, 0, 0], [0, 0, 0]))
        first = t.steps[0]
        self.assertTrue(first["soak"] and first["settled"] and first["settle_s"] == 600,
                        "the light level holds its soak 10 minutes although the board settled sooner")
        self.assertGreaterEqual(r80["floors"][2], 60, "light load needs the middle fan")
        quiet80 = [s for s in t.steps if s["level"] == 3][0]
        self.assertTrue(quiet80["soak"] and quiet80["stalled"],
                        "the heat soak at quiet floors finds the light-load stall")
        # Floors never fall as power rises: the heavy row keeps the light-load floors.
        self.assertEqual(table, [{"min_gpu_w": 0, "floors": [0, 0, 0]},
                                 {"min_gpu_w": 40, "floors": r80["floors"]}])
        self.assertTrue(40 <= m.clock / 60 <= 80, "the quick run's estimate (about 40-80 minutes)")

    def test_cooling_stalls_are_not_decided_early(self):
        m = ThermalMachine()
        t = self.quick(m, rebalance=())
        t.run()
        cleared = [s for s in t.steps if s["level"] == 3][-1]
        self.assertEqual(cleared["floors"], [50, 50, 70])
        self.assertFalse(cleared["stalled"] or cleared["early"],
                         "stalls left over from the quieter step fade while the board cools")

    def test_soak_waits_for_the_board_to_settle(self):
        m = ThermalMachine()
        t = tuner(m, "40:2", ladder=at.QUICK_LADDER)
        t.run()
        soak = t.steps[0]
        self.assertTrue(soak["settled"])
        self.assertTrue(300 < soak["settle_s"] < 480, soak["settle_s"])
        self.assertLessEqual(abs(soak["board_slope"]), at.SETTLE_SLOPE)

    def test_soak_limit(self):
        m = ThermalMachine(board=20.0, tau=3000.0)       # still heating at about 0.8 C/min after 8 min
        t = tuner(m, "40:2", ladder=at.QUICK_LADDER)
        t.run()
        self.assertEqual((t.steps[0]["settle_s"], t.steps[0]["settled"]), (480, False),
                         "a board still heating at the limit is judged anyway")

    def test_light_levels_hold_a_longer_soak(self):
        kw = dict(ladder=at.QUICK_LADDER, light_soak_min_s=600, light_soak_s=900)
        m = ThermalMachine()
        t = tuner(m, "0:1,25:1,40:2", **kw)
        t.run()
        idle, light, heavier = t.steps
        self.assertEqual([(s["settle_s"], s["settled"]) for s in (idle, light)], [(600, True)] * 2,
                         "GPU 25 W and below: held the minimum although the board settled sooner")
        self.assertLess(heavier["settle_s"], 480, "other levels keep the usual soak")
        m = ThermalMachine(board=20.0, tau=3000.0)       # still heating after 15 min
        t = tuner(m, "0:1", **kw)
        t.run()
        self.assertEqual((t.steps[0]["settle_s"], t.steps[0]["settled"]), (900, False), "up to the light limit")
        # A light level that stalls is still decided early, and its later steps settle as usual.
        m = FakeMachine({0: 60})
        t = tuner(m, "0:1", **kw)
        t.run()
        self.assertTrue(t.steps[0]["early"] and t.steps[0]["settle_s"] == 120 and t.steps[0]["soak"])
        self.assertEqual((t.steps[1]["floors"], t.steps[1]["stalled"]), ([0, 0, 50], False))
        self.assertLessEqual(t.steps[1]["settle_s"], 240)
        with self.assertRaisesRegex(ValueError, "light soak"):
            tuner(FakeMachine({0: 0}), "0:1", light_soak_min_s=900, light_soak_s=600)
        # Without the two settings a light level soaks like any other (older callers).
        t = tuner(ThermalMachine(), "0:1", ladder=at.QUICK_LADDER)
        t.run()
        self.assertLess(t.steps[0]["settle_s"], 480)

    def test_settling_helpers(self):
        flat = [(t, dict(board_c=60.0, dimm_a_c=None)) for t in range(0, 122, 2)]
        self.assertTrue(at.settled(flat))
        rising = [(t, dict(board_c=50 + t / 60, dimm_a_c=40.0)) for t in range(0, 122, 2)]
        self.assertFalse(at.settled(rising), "1 C/min is still heating")
        falling = [(t, dict(board_c=60 - t / 60)) for t in range(0, 122, 2)]
        self.assertTrue(at.cooling(falling))
        self.assertFalse(at.settled([(t, dict(board_c=60.0)) for t in range(0, 40, 2)]), "too short to tell")
        self.assertFalse(at.settled([(t, {}) for t in range(0, 122, 2)]), "no board sensor: not settled")


class QuieterMixTest(unittest.TestCase):
    def test_noise_score(self):
        self.assertEqual(at.NOISE_WEIGHTS, (1, 1, 2), "taken from the service's noise_weights")
        self.assertLess(at.noise_cost((45, 50, 60)), at.noise_cost((35, 40, 70)))
        self.assertLess(at.noise_cost((60, 60, 60)), at.noise_cost((50, 50, 70)))
        self.assertEqual(at.rebalanced((35, 40, 70), 10), (45, 50, 60))
        self.assertEqual(at.rebalanced((35, 40, 70), 20), (55, 60, 50))
        self.assertIsNone(at.rebalanced((80, 80, 80), 10), "spreading an even mix is louder")
        self.assertIsNone(at.rebalanced((60, 60, 70), 10), "an equal score is not quieter")
        self.assertIsNone(at.rebalanced((0, 0, 0), 10))
        self.assertEqual(at.rebalanced((95, 100, 70), 10, weights=(1, 1, 10)), (100, 100, 60), "capped at 100 %")

    def test_keeps_the_quietest_clean_mix_and_stops_at_a_stall(self):
        # 160 W needs 280: ladder clean at 35/40/70 (285), 25/30/60 stalls (235).
        #   10 points -> 45/50/60 (275): stalls, keep 35/40/70.
        # 120 W needs 270: same ladder result; 45/50/60 (275) clean, 55/60/50 (265) stalls.
        # 40 W needs 0: the ladder reaches 0/0/0 and nothing quieter exists.
        m = MiddleHeavyMachine({160: 280, 120: 270, 40: 0})
        events = []
        t = tuner(m, "160:4,120:3,40:2", events=events, rebalance=at.REBALANCE)
        table = t.run()
        r40, r120, r160 = t.results
        self.assertEqual((r160["floors"], r160["rebalanced"]), ([35, 40, 70], False))
        self.assertEqual([x["stalled"] for x in r160["tried"]], [True])
        self.assertEqual((r120["floors"], r120["ladder_floors"], r120["rebalanced"]),
                         ([45, 50, 60], [35, 40, 70], True))
        self.assertEqual([(x["floors"], x["stalled"]) for x in r120["tried"]],
                         [([45, 50, 60], False), ([55, 60, 50], True)])
        self.assertEqual((r40["floors"], r40["tried"]), ([0, 0, 0], []))
        self.assertLess(r120["noise"], at.noise_cost((35, 40, 70)))
        # The table uses the chosen mixes. Floors still never fall as power rises, so the 160 W row
        # takes the higher of each fan from the 120 W mix and its own (never less airflow).
        self.assertEqual(table, [{"min_gpu_w": 0, "floors": [0, 0, 0]},
                                 {"min_gpu_w": 40, "floors": [45, 50, 60]},
                                 {"min_gpu_w": 120, "floors": [45, 50, 70]}])
        fand.validate_table(table)
        # Every level starts again at the quietest floors.
        self.assertEqual([s["rung"] for s in t.steps if s["level"] == 3][0], len(at.LADDER) - 1)
        mixes = [s for s in t.steps if s["mix"]]
        self.assertEqual(len(mixes), 3)
        self.assertTrue(all(s["name"].startswith("Level") and "quieter mix" in s["name"] for s in mixes))
        self.assertIn("moved from 35/40/70", [e for e in events if e["kind"] == "level-result"][1]["message"])

    def test_safe_curve_is_the_chosen_mix(self):
        m = MiddleHeavyMachine({120: 270, 40: 0})
        t = tuner(m, "120:3,40:2", rebalance=at.REBALANCE)
        t.run()
        stall = m.log.index(("floors", (55, 60, 50)))
        self.assertEqual(m.log[stall + 1:stall + 3], [("floors", (45, 50, 60)), ("stop",)])

    def test_even_airflow_model_keeps_shifting(self):
        # With the plain model (middle counts twice) a shift keeps airflow equal, so both are clean.
        m = FakeMachine({80: 215})
        t = tuner(m, "80:2", rebalance=at.REBALANCE)
        t.run()
        self.assertEqual(t.results[0]["ladder_floors"], [35, 40, 70])
        self.assertEqual(t.results[0]["floors"], [55, 60, 50])

    def test_measured_noise_decides_with_a_microphone(self):
        # Both shifts stay clean (plain airflow model). Measured: 45/50/60 is 1 dB quieter than the
        # ladder step and kept; 55/60/50 is only 0.2 dB quieter than that and not kept.
        noise = {(35, 40, 70): -40.0, (45, 50, 60): -41.0, (55, 60, 50): -41.2}
        m = FakeMachine({80: 215})
        m.override = lambda machine: {"noise_db": noise.get(machine.floors)}
        events = []
        t = tuner(m, "80:2", events=events, rebalance=at.REBALANCE)
        t.run()
        r = t.results[0]
        self.assertEqual((r["ladder_floors"], r["floors"], r["noise_db"]), ([35, 40, 70], [45, 50, 60], -41.0))
        self.assertEqual([(x["floors"], x["kept"], x["noise_db"]) for x in r["tried"]],
                         [([45, 50, 60], True, -41.0), ([55, 60, 50], False, -41.2)])
        self.assertIn("-41.0 dB(A)", [e for e in events if e["kind"] == "level-result"][0]["message"])
        self.assertTrue(any("noise -41.2 dB(A)" in e["message"] for e in events if e["kind"] == "result"))
        rows = list(csv.DictReader(io.StringIO(",".join(at.COLUMNS) + "\n" + t.csv.getvalue())))
        self.assertIn("-41.0", [r["noise_db"] for r in rows])

    def test_louder_by_measurement_is_not_kept(self):
        noise = {(35, 40, 70): -40.0, (45, 50, 60): -39.0, (55, 60, 50): -38.0}
        m = FakeMachine({80: 215})
        m.override = lambda machine: {"noise_db": noise.get(machine.floors)}
        t = tuner(m, "80:2", rebalance=at.REBALANCE)
        t.run()
        self.assertEqual(t.results[0]["floors"], [35, 40, 70])
        self.assertFalse(t.results[0]["rebalanced"])

    def test_plan_mentions_the_microphone(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            at.main(["--plan", "--mic", "alsa_input.usb-Mic-00.mono"])
        self.assertIn("measured from alsa_input.usb-Mic-00.mono", out.getvalue())

    def test_board_temperatures_in_the_log(self):
        m = FakeMachine({80: 215})
        m.override = lambda machine: {"lan_c": 61.5, "dimm_a_c": 58.0}
        t = tuner(m, "80:2")
        t.run()
        rows = list(csv.DictReader(io.StringIO(",".join(at.COLUMNS) + "\n" + t.csv.getvalue())))
        self.assertTrue(rows and all(r["lan_c"] == "61.5" and r["dimm_a_c"] == "58.0" and r["ssd1_c"] == ""
                                     for r in rows))
        self.assertEqual(at.COLUMNS[-len(at.core.BOARD_TEMPS) - 4:-4], at.core.BOARD_TEMPS)

    def test_chipset_traffic_in_the_log_and_results(self):
        m = FakeMachine({0: 0, 80: 215})
        m.override = lambda machine: dict(disk_read_mbps=398.0 if machine.level.gpu_w else 402.5,
                                          disk_write_mbps=0.1, net_mbps=1.5)
        events = []
        t = tuner(m, "80:2,0:1:250", events=events)
        t.run()
        self.assertEqual(at.COLUMNS[-4:], ("io_target_mbps", "disk_read_mbps", "disk_write_mbps", "net_mbps"))
        rows = list(csv.DictReader(io.StringIO(",".join(at.COLUMNS) + "\n" + t.csv.getvalue())))
        self.assertEqual({(r["target_gpu_w"], r["io_target_mbps"], r["disk_read_mbps"], r["disk_write_mbps"],
                           r["net_mbps"]) for r in rows},
                         {("0.0", "250.0", "402.5", "0.1", "1.5"), ("80.0", "0", "398.0", "0.1", "1.5")})
        self.assertEqual([s["disk_read_mbps"] for s in t.steps if not s["stalled"]], [402.5, 398.0],
                         "each step keeps the judged window's mean read rate")
        self.assertEqual([r["io_mbps"] for r in t.results], [250.0, 0])
        levels = [e for e in events if e["kind"] == "level"]
        self.assertEqual([e["message"] for e in levels],
                         ["Level 1 of 2 (GPU idle, SSD 250 MB/s), CPU 1 thread in bursts",
                          "Level 2 of 2 (GPU 80 W), CPU 2 threads"])
        self.assertEqual([(e["io_mbps"], e["light"]) for e in levels], [(250.0, True), (0, False)])
        # A machine that reports no rates (an older sensor module) leaves the columns empty.
        t = tuner(FakeMachine({80: 0}), "80:2")
        t.run()
        self.assertIsNone(t.steps[0]["disk_read_mbps"])
        self.assertTrue(t.csv.getvalue().splitlines()[0].endswith(",0,,,"))

    def test_clean_without_the_ssd_load_is_not_called_clean(self):
        # Review 2026-12: the reader pauses for a hot SSD; the step was judged "clean" all the same.
        m = FakeMachine({0: 0, 80: 0})
        m.override = lambda machine: dict(disk_read_mbps=120.0 if machine.level.gpu_w else 390.0)
        events = []
        t = tuner(m, "80:2:400,0:1:400", events=events)
        t.run()
        self.assertEqual([(s["io_target_mbps"], s["disk_read_mbps"], s["load_delivered"], s["stalled"])
                          for s in t.steps], [(400.0, 390.0, True, False), (400.0, 120.0, False, False)])
        self.assertEqual([r["load_delivered"] for r in t.results], [True, False])
        results = [e["message"] for e in events if e["kind"] == "result"]
        self.assertIn(" · clean · ", results[0])
        self.assertIn("clean, but SSD load not delivered (120 of 400 MB/s)", results[1])
        level = [e["message"] for e in events if e["kind"] == "level-result"]
        self.assertNotIn("SSD load", level[0])
        self.assertIn("judged without the full SSD load (400 MB/s asked)", level[1])
        self.assertTrue(at.load_delivered(400, 200.0) and at.load_delivered(0, 0.0) and at.load_delivered(400, None))
        self.assertFalse(at.load_delivered(400, 199.9))

    def test_switch_off(self):
        m = MiddleHeavyMachine({120: 270})
        t = tuner(m, "120:3")
        t.run()
        self.assertEqual((t.results[0]["floors"], t.results[0]["tried"]), ([35, 40, 70], []))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(at.main(["--plan", "--no-rebalance"]), 0)
        self.assertIn("Quieter-mix search: off", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(at.main(["--plan"]), 0)
        self.assertIn("move 10 then 20 points from the middle fan", out.getvalue())

    def test_quick_preset(self):
        self.assertEqual(at.check_ladder(at.QUICK_LADDER), list(at.QUICK_LADDER))
        self.assertTrue(set(at.QUICK_LADDER) <= set(at.LADDER) | {(100, 100, 100)},
                        "quick steps are full-ladder steps, so both runs compare")
        quick = at.PRESETS["quick"]
        self.assertEqual([lv.gpu_w for lv in at.parse_levels(quick["levels"])], [0, 40, 80, 150],
                         "coolest first; desktop work without GPU load, then a low level")
        self.assertEqual([(lv.gpu_w, lv.cpu_threads) for lv in at.parse_levels(at.LEVELS)],
                         [(0, 1), (25, 1), (40, 2), (80, 2), (120, 3), (160, 4)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(at.main(["--plan", "--preset", "quick"]), 0)
        text = out.getvalue()
        self.assertIn("Preset: quick (about 40-80 minutes", text)
        self.assertIn("climbed from quiet to loud: 0/0/0  0/0/50", text)
        self.assertIn("soaks up to 480 s", text)
        self.assertIn("Steps settle 120-240 s, then are judged on the next 90 s; stops after 100 minutes", text)
        self.assertIn("Light levels (GPU 25 W or less) soak at least 600 s and up to 900 s.", text)
        self.assertIn("GPU idle + 1 CPU thread in bursts + SSD 400 MB/s, GPU 40 W + 2 CPU threads + SSD 400 MB/s, "
                      "GPU 80 W + 2 CPU threads + SSD 400 MB/s, GPU 150 W", text)
        self.assertIn("move 10 points from the middle fan", text)
        self.assertIn("up to 1 extra step per level", text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(at.main(["--plan", "--preset", "quick", "--settle", "150", "--levels", "100:2"]), 0)
        self.assertIn("Steps settle 150-240 s", out.getvalue(), "explicit options win")
        self.assertIn("Levels (coolest first): GPU 100 W + 2 CPU threads + SSD 400 MB/s\n", out.getvalue())
        self.assertNotIn("Light levels", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(at.main(["--plan", "--preset", "quick", "--no-io", "--levels", "0:1,40:2:150",
                                      "--light-soak-min", "300", "--light-soak", "400"]), 0)
        self.assertIn("GPU idle + 1 CPU thread in bursts, GPU 40 W + 2 CPU threads + SSD 150 MB/s\n", out.getvalue(),
                      "--no-io is the default rate 0; a level's own rate still applies")
        self.assertIn("soak at least 300 s and up to 400 s", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(at.main(["--plan", "--io-mbps", "0"]), 0)
        self.assertIn("Chipset load: off", out.getvalue())
        self.assertNotIn("SSD 400", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(at.main(["--plan"]), 0)
        self.assertIn("Preset: full (about 95-195 minutes", out.getvalue())
        self.assertIn("Steps settle 180-360 s, then are judged on the next 120 s; stops after 240", out.getvalue())
        self.assertIn("soak at least 900 s and up to 1200 s", out.getvalue())
        for bad in (["--light-soak-min", "1300"], ["--io-mbps", "3001"], ["--io-mbps", "-1"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                at.main(["--plan", *bad])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            at.main(["--plan", "--settle", "300", "--settle-max", "200"])


class SafetyTest(unittest.TestCase):
    def stop_reason(self, **values):
        m = FakeMachine({160: 0})
        m.override = lambda m: values if m.clock >= 10 else {}
        with self.assertRaises(at.SafetyStop) as caught:
            tuner(m, "160:4").run()
        self.assertEqual(m.clock, 10)
        return str(caught.exception)

    def test_hard_stops(self):
        self.assertIn("CPU reached 95 C", self.stop_reason(cpu_c=95.0))
        self.assertIn("GPU reached 85 C", self.stop_reason(gpu_c=85))
        self.assertIn("Board sensor reached 90 C", self.stop_reason(board_c=90.0))
        self.assertIn("battery", self.stop_reason(ac=False))
        self.assertIn("mains", self.stop_reason(ac=None))
        self.assertIn("Quiet profile", self.stop_reason(profile="quiet"))

    def test_just_below_the_limits_keeps_going(self):
        m = FakeMachine({160: 300})
        m.override = lambda m: dict(cpu_c=94.9, gpu_c=84, board_c=89.9)
        tuner(m, "160:4").run()

    def test_missing_temperature_stops_after_three_samples(self):
        m = FakeMachine({160: 0})
        m.override = lambda m: dict(board_c=None) if 10 <= m.clock else {}
        with self.assertRaisesRegex(at.SafetyStop, "unavailable"):
            tuner(m, "160:4").run()
        self.assertEqual(m.clock, 14)
        m = FakeMachine({160: 300})
        m.override = lambda m: dict(gpu_c=None) if m.clock in (10, 12) else {}
        tuner(m, "160:4").run()

    def test_time_limit(self):
        with self.assertRaisesRegex(at.SafetyStop, "longer than 10 minutes"):
            tuner(FakeMachine({160: 1000}), "160:4", max_s=600).run()


class TableAndInputTest(unittest.TestCase):
    def test_rows_merge_start_above_the_measured_power_and_never_fall(self):
        results = [dict(gpu_w=79.7, floors=[0, 0, 40]), dict(gpu_w=39.2, floors=[0, 0, 50]),
                   dict(gpu_w=121.0, floors=[60, 60, 70])]
        self.assertEqual(at.build_table(results), [{"min_gpu_w": 0, "floors": [0, 0, 50]},
                                                   {"min_gpu_w": 80, "floors": [60, 60, 70]}])

    def test_idle_result_is_used_at_idle(self):
        # Review 2026-12: idle measured at 18.3 W gave a second row from 15 W, so the real idle ran
        # the next level's floors and the idle result was never used.
        idle, light = [0, 0, 30], [35, 40, 70]
        table = at.build_table([dict(gpu_w=18.3, floors=idle), dict(gpu_w=24.6, floors=light),
                                dict(gpu_w=80.0, floors=[60, 60, 70])])
        self.assertEqual(table, [{"min_gpu_w": 0, "floors": idle}, {"min_gpu_w": 20, "floors": light},
                                 {"min_gpu_w": 25, "floors": [60, 60, 70]}])
        self.assertEqual(fand.row_for(table, 18.3)["floors"], idle)
        self.assertEqual(fand.row_for(table, 19.9)["floors"], idle)
        fand.validate_table(table)
        # A measurement on a boundary still gets the row above it: the power wanders around its mean.
        self.assertEqual(at.build_table([dict(gpu_w=20.0, floors=idle), dict(gpu_w=80.0, floors=light)])[1]["min_gpu_w"], 25)

    def test_levels_and_ladder(self):
        self.assertEqual([lv.gpu_w for lv in at.parse_levels("160:4,40:2")], [40, 160])
        levels = at.parse_levels("160:4,0:1:250,25:1:0,40:2", 400)
        self.assertEqual([(lv.gpu_w, lv.cpu_threads, lv.io_mbps, lv.light) for lv in levels],
                         [(0, 1, 250, True), (25, 1, 0, True), (40, 2, 400, False), (160, 4, 400, False)])
        self.assertEqual([lv.describe() for lv in levels],
                         ["GPU idle, SSD 250 MB/s", "GPU 25 W", "GPU 40 W, SSD 400 MB/s", "GPU 160 W, SSD 400 MB/s"])
        self.assertEqual(at.parse_levels("40:2")[0].io_mbps, 0)
        for bad in ("", "160", "160:4,160:2", "300:4", "160:-1", "a:b", "5:1", "0:1:3001", "0:1:-1", "0:1:x",
                    "0:1:400:1", "0:1,0:2", "0:1:nan"):
            with self.subTest(levels=bad), self.assertRaises(ValueError):
                at.parse_levels(bad)
        self.assertEqual(at.parse_ladder("100,100,100;0,0,0"), [(100, 100, 100), (0, 0, 0)])
        for bad in ("100,100,100", "100,100,100;100,100,100", "80,80,80;90,70,70", "101,0,0;0,0,0", "x"):
            with self.subTest(ladder=bad), self.assertRaises(ValueError):
                at.parse_ladder(bad)
        at.check_ladder(at.LADDER)

    def test_floor_curves_match_the_service(self):
        base = fand.config()["base_curve"]
        for floors in at.LADDER:
            self.assertEqual(at.floor_curves(base, floors), {
                fan: [tuple(p) for p in points] for fan, points in fand.build_curves(base, floors).items()})


class HardwareTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.stop = threading.Event()
        self.fans = unittest.mock.Mock()
        base = {f: [(40 + 6 * i, 30 * i) for i in range(8)] for f in at.FANS}
        self.hw = at.Hardware(self.stop, (base, dict.fromkeys(at.FANS, True)), self.fans)
        self.addCleanup(self.hw.close)
        self.profile = stack.enter_context(patch.object(at.cal, "rd", return_value="performance"))
        self.service = stack.enter_context(patch.object(at.core, "fan_service"))

    def status(self, t, *devices, error=None):
        return "Running", dict(t=t, sensors=dict(cpu_w=33.0), usb=dict(error=error, devices=list(devices)))

    def test_floors_write_changed_fans_only(self):
        self.hw.set_floors((0, 0, 70))
        self.assertEqual([c.args[0] for c in self.fans.set.call_args_list], list(at.FANS))
        self.assertEqual(self.fans.set.call_args_list[2].args[1][0], (40, 179))
        self.fans.reset_mock()
        self.hw.set_floors((0, 0, 50))
        self.assertEqual([c.args[0] for c in self.fans.set.call_args_list], ["mid"])
        self.fans.command.assert_called_with("--enable-fan-curves", "true")
        self.assertTrue(self.hw.changed)
        self.profile.return_value = "balanced"
        with self.assertRaises(at.SafetyStop):
            self.hw.set_floors((10, 0, 50))

    def test_usb_drops_from_every_status_sample_once(self):
        dev = lambda skipped, warm=0: dict(packets=16000, skipped=skipped, warmup_skipped=warm)
        self.service.side_effect = [self.status("a", dev(3)), self.status("a", dev(3)),
                                    self.status("b", dev(5, 5)), self.status("c", dev(2))]
        for _ in range(4):
            self.hw.poll_status()
        self.assertEqual(self.hw.drops, 5)          # a once, b only start-up skips, c
        self.assertEqual(self.hw.cpu_w, 33.0)

    def test_usb_drops_survive_a_missed_status_sample(self):
        # Review 2026-12: a block of more than 2 s lost a status sample and its drops. A service
        # that reports running totals makes every sample carry them.
        def status(t, skipped, warm=0, dev=12):
            row = dict(bus=1, dev=dev, packets=16000, skipped=skipped, warmup_skipped=warm)
            state, s = self.status(t, dict(packets=16000, skipped=0))
            s["usb"]["totals"] = [row]
            return state, s
        self.service.side_effect = [status("a", 50, 5), status("b", 53, 5), status("b", 53, 5),
                                    status("d", 60, 6),         # "c" (4 of these 7) was never read
                                    status("e", 2),             # the service restarted
                                    status("f", 2), status("g", 4, dev=13)]
        seen = []
        for _ in range(7):
            self.hw.poll_status()
            seen.append(self.hw.drops)
        self.assertEqual(seen, [0, 3, 3, 9, 11, 11, 15], "what came before the run is not counted")

    def test_status_problems_stop_the_run(self):
        self.service.return_value = ("Stale", None)
        with self.assertRaisesRegex(RuntimeError, "Stale"):
            self.hw.poll_status()
        self.service.return_value = self.status("x", error="usbmon unavailable: denied")
        with self.assertRaisesRegex(RuntimeError, "usbmon"):
            self.hw.poll_status()
        self.service.side_effect = [self.status(str(i), dict(packets=0, skipped=0)) for i in range(5)]
        with self.assertRaisesRegex(RuntimeError, "No USB audio traffic"):
            for _ in range(5):
                self.hw.poll_status()

    def test_load_generator_exit(self):
        class Proc:
            def __init__(self, code, text=""):
                self.code, self.err = code, io.StringIO(text)

            def poll(self):
                return self.code
        self.hw.loads = [("GPU", Proc(3))]
        with self.assertRaisesRegex(at.SafetyStop, "85 C"):
            self.hw.check_loads()
        self.hw.loads = [("CPU", Proc(None)), ("GPU", Proc(1, "trace\nCUDA failed\n"))]
        with self.assertRaisesRegex(RuntimeError, "GPU load generator stopped .exit 1.: CUDA failed"):
            self.hw.check_loads()
        self.hw.loads = []
        # SSD reads that find nowhere to read from are a warning; the run and the other loads go on.
        notes = []
        self.hw.report = lambda kind, message, **v: notes.append((kind, message))
        cpu, ssd = Proc(None), Proc(at.IO_NO_TARGET, "No SSD target: no NVMe filesystem\n")
        ssd.stdin = io.BytesIO()
        self.hw.loads, self.hw.ssd = [("CPU", cpu)], ssd
        self.hw.check_loads()
        self.hw.check_loads()
        self.assertEqual(notes, [("warning", "No SSD reads in this run (No SSD target: no NVMe filesystem). "
                                             "It continues without them.")])
        self.assertEqual((self.hw.loads, self.hw.ssd, self.hw.ssd_off), ([("CPU", cpu)], None, True))
        self.assertTrue(ssd.err.closed and ssd.stdin.closed)
        with patch.object(self.hw, "spawn") as spawn:
            self.hw.set_io(400)
        spawn.assert_not_called()       # not tried again at every level
        self.hw.loads, self.hw.ssd = [], Proc(1, "Reading in /x failed\n")
        self.hw.ssd.stdin = io.BytesIO()
        with self.assertRaisesRegex(RuntimeError, "SSD load generator stopped .exit 1.: Reading in /x failed"):
            self.hw.check_loads()
        self.hw.ssd = None

    def test_loads_started_per_level(self):
        class Proc:
            def __init__(self):
                self.err, self.stdin = io.StringIO(), io.BytesIO()

        def spawn(argv, name, stdin=None):
            spawned.append((name, argv, stdin))
            return Proc()
        spawned, ended = [], []
        self.hw.loadgen = Path("loadgen")
        self.hw.bound_s = 900
        with patch.object(self.hw, "spawn", side_effect=spawn), patch.object(at, "end", side_effect=ended.append):
            self.hw.start_load(at.Level(40, 2))
            self.assertEqual([name for name, *_ in spawned], ["gpu", "cpu"])
            self.assertIsNone(self.hw.ssd, "no SSD reads wanted yet: ioload is not started")
            del spawned[:]
            self.hw.start_load(at.Level(0, 1, 400))
            # GPU 0: no GPU load at all. Light: the CPU works in bursts. SSD reads: one ioload, told
            # the level's rate on its standard input.
            self.assertEqual([name for name, *_ in spawned], ["cpu", "ssd"])
            self.assertEqual(spawned[0][1], ["loadgen", "cpu", "1", "900", "0.5", "2000"])
            self.assertEqual(spawned[1][1][2:], [str(HERE / "ioload.py"), "--control", "--mbps", "0", "--seconds",
                                                 "900", "--max-ssd-c", "75", "--json"])
            self.assertEqual(spawned[1][2], at.subprocess.PIPE)
            ssd = self.hw.ssd
            self.assertEqual(ssd.stdin.getvalue(), b"400\n", "started idle, then told the level's rate")
            del spawned[:], ended[:]
            self.hw.start_load(at.Level(80, 2))
            self.assertEqual(len(ended), 1, "the previous level's CPU load ends")
            self.assertIs(self.hw.ssd, ssd, "the SSD reader stays, so its files are written once per run")
            self.assertEqual(ssd.stdin.getvalue(), b"400\n0\n0\n", "a level without SSD reads idles it")
            self.assertEqual([name for name, *_ in spawned], ["gpu", "cpu"])
            self.assertEqual(spawned[0][1][3:5], ["--watts", "80"])
            self.assertEqual(spawned[1][1], ["loadgen", "cpu", "2", "900"], "heavier levels stay steady")
            del spawned[:]
            self.hw.start_load(at.Level(25, 0, 1500))
            self.assertEqual([name for name, *_ in spawned], ["gpu"])
            self.assertTrue(ssd.stdin.getvalue().endswith(b"0\n1500\n"))
            self.hw.stop_load()
            self.assertTrue(ssd.stdin.getvalue().endswith(b"1500\n0\n") and self.hw.ssd is ssd and ssd not in ended)
            ssd.stdin.write = unittest.mock.Mock(side_effect=BrokenPipeError)
            self.hw.set_io(100)         # a reader that has gone is check_loads' business, not an error here
            self.hw.close()
        self.assertEqual((ssd in ended, self.hw.ssd, self.hw.loads), (True, None, []), "closing ends the SSD reader")
        self.assertTrue(ssd.err.closed)

    def test_sample_measures_disk_and_network(self):
        class Rates:
            def sample(self, now):
                return dict(disk={}, net={}, disk_read_mbps=401.5, disk_write_mbps=0.2, net_rx_mbps=1.25,
                            net_tx_mbps=None)
        hw = at.Hardware(self.stop, counter=False, usb_name=None)
        self.addCleanup(hw.close)
        self.assertIsNotNone(hw.io, "the service's sensor module provides the rates")
        hw.io = Rates()
        with patch.object(at.cal, "gpu", return_value=(50, 20.0)), patch.object(at.cal, "zone", return_value=60.0), \
                patch.object(at.core, "read_fans", return_value=dict.fromkeys(("cpu_rpm", "gpu_rpm", "mid_rpm"), 2000)), \
                patch.object(at.core, "board_temps", return_value={}), patch.object(at, "mains_online", return_value=True):
            s = hw.sample()
            self.assertEqual((s["disk_read_mbps"], s["disk_write_mbps"], s["net_mbps"]), (401.5, 0.2, 1.25))
            hw.io = None        # an older installed sensor module: no rates, no error
            s = hw.sample()
            self.assertEqual((s["disk_read_mbps"], s["net_mbps"]), (None, None))

    def test_mains_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.profile.side_effect = lambda p, default=None: Path(p).read_text().strip() \
                if Path(p).exists() else default
            self.assertIsNone(at.mains_online(root))
            for name, kind, online in (("BAT0", "Battery", "1"), ("ADP0", "Mains", "0")):
                (root / name).mkdir()
                (root / name / "type").write_text(kind)
                (root / name / "online").write_text(online)
            self.assertFalse(at.mains_online(root))
            (root / "ADP0" / "online").write_text("1")
            self.assertTrue(at.mains_online(root))


class FakeHardware(FakeMachine):
    """Stands in for Hardware inside run(): records the order of the cleanup steps."""
    instances = []

    def __init__(self, stop, saved, fans, **kw):
        super().__init__({160: 300, 40: 0}, log=[])
        self.stop, self.changed = stop, False
        self.fail_at = None
        FakeHardware.instances.append(self)

    def wait(self, seconds):
        self.clock += seconds
        return self.stop.is_set()

    def start(self):
        self.log.append(("hw-start",))

    def set_floors(self, floors):
        self.changed = True
        super().set_floors(floors)

    def sample(self):
        if self.fail_at is not None and self.clock >= self.fail_at:
            raise RuntimeError("Lost the PCH stall counter")
        return super().sample()

    def close(self):
        self.log.append(("close",))


class RunLifecycleTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.out = tmp / "logs" / "autotune.csv"
        self.args = argparse.Namespace(out=str(self.out), model_out=None, settle=20, settle_max=30, soak=40,
                                       judge=10, warmup=4, max_minutes=60, usb="Volt 2", panel_json=True)
        self.saved = ({f: [(40, 0)] * 8 for f in at.FANS}, dict.fromkeys(at.FANS, True))
        FakeHardware.instances = []
        stack.enter_context(patch.object(at, "Hardware", FakeHardware))
        stack.enter_context(patch.object(at, "preflight"))
        stack.enter_context(patch.object(at.cal, "calibration_lease", contextlib.nullcontext))
        stack.enter_context(patch.object(at.cal, "rd", return_value="performance"))
        stack.enter_context(patch.object(at.cal, "snapshot", return_value=self.saved))
        self.restore = stack.enter_context(patch.object(at.cal, "restore", side_effect=lambda fans, saved:
                                                        FakeHardware.instances[-1].log.append(("restore",))))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stop = threading.Event()

    def events(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def session(self, setup=lambda hw: None):
        original = FakeHardware.__init__

        def init(hw, *a, **kw):
            original(hw, *a, **kw)
            setup(hw)
        with patch.object(FakeHardware, "__init__", init):
            return at.run(self.args, at.parse_levels("160:4,40:2"), at.LADDER, self.stop)

    def test_complete_run_publishes_log_and_proposal(self):
        table, _, outcome = self.session()
        self.assertEqual(outcome, dict(cancelled=False, safety=None))
        log = FakeHardware.instances[-1].log
        self.assertEqual(log[-3:], [("stop",), ("restore",), ("close",)])
        self.restore.assert_called_once()
        self.assertEqual(self.restore.call_args.args[1], self.saved)
        with self.out.open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(list(rows[0]), list(at.COLUMNS))
        self.assertEqual({r["phase"] for r in rows}, {"warmup", "soak", "settle", "judge"})
        proposal = json.loads(self.out.with_suffix(".model.json").read_text())
        self.assertEqual(proposal["table"], table)
        self.assertEqual(proposal["preset"], "full", "a namespace without a preset is a full run")
        self.assertEqual(proposal["log"], self.out.name)
        events = self.events()
        self.assertEqual([e["kind"] for e in events[-3:]], ["restore", "proposal", "done"])
        self.assertEqual(events[-2]["table"], table)
        self.assertFalse(list(self.out.parent.glob(".autotune-*")))

    def test_safety_stop_ends_load_restores_and_reports(self):
        def hot(hw):
            hw.override = lambda m: dict(gpu_c=86) if m.clock >= 30 else {}
        table, _, outcome = self.session(hot)
        self.assertIsNone(table)
        self.assertIn("GPU reached 86 C", outcome["safety"])
        self.assertEqual(FakeHardware.instances[-1].log[-3:], [("stop",), ("restore",), ("close",)])
        kinds = [e["kind"] for e in self.events()]
        self.assertEqual(kinds[-3:], ["safety", "restore", "done"])
        self.assertNotIn("proposal", kinds)
        self.assertFalse(self.out.with_suffix(".model.json").exists())
        self.assertTrue(self.out.is_file())

    def test_cancel_restores_and_writes_no_proposal(self):
        def cancel(hw):
            hw.override = lambda m: (self.stop.set(), {})[1] if m.clock >= 20 else {}
        table, _, outcome = self.session(cancel)
        self.assertTrue(outcome["cancelled"])
        self.restore.assert_called_once()
        self.assertTrue(self.events()[-1]["cancelled"])
        self.assertFalse(self.out.with_suffix(".model.json").exists())

    def test_error_still_restores_and_keeps_the_partial_log(self):
        def broken(hw):
            hw.fail_at = 12
        with self.assertRaisesRegex(RuntimeError, "stall counter"):
            self.session(broken)
        self.assertEqual(FakeHardware.instances[-1].log[-3:], [("stop",), ("restore",), ("close",)])
        self.assertTrue(self.out.is_file())

    def test_plan_changes_nothing(self):
        with patch.object(at, "run") as run, patch.object(at, "check_load") as check:
            self.assertEqual(at.main(["--plan", "--out", str(self.out)]), 0)
        run.assert_not_called()
        check.assert_not_called()
        self.assertIn("100/100/100", self.output.getvalue())
        self.assertFalse(self.out.exists())


class GpuLoadTest(unittest.TestCase):
    def test_kernel_and_controller(self):
        ptx = gl.kernel_ptx(2)
        self.assertIn(".visible .entry burn", ptx)
        self.assertEqual(ptx.count("fma.rn.f32"), 2 * 4 * 2)
        c = gl.Controller(120)
        watts = 20.0
        for _ in range(60):              # a plant of 20 W idle + 160 W per unit duty
            c.update(watts)
            watts = 20 + 160 * c.duty
        self.assertAlmostEqual(watts, 120, delta=1)
        c = gl.Controller(200)
        for _ in range(30):
            c.update(175)
        self.assertTrue(c.saturated)

    def test_stops_at_temperature_limit_without_cuda(self):
        class FakeCuda:
            name, bus, sms = "fake", "0000:01:00.0", 2
            launches = closed = 0

            def launch(self, iters):
                FakeCuda.launches += 1

            def close(self):
                FakeCuda.closed += 1

        class FakeNvml:
            closed = 0

            def sample(self, now):
                return 100.0, 90

            def close(self):
                FakeNvml.closed += 1
        events = []
        args = argparse.Namespace(watts=100.0, duty=None, seconds=30, max_temp=85)
        with patch.object(gl, "calibrate", return_value=10):
            code = gl.run(args, threading.Event(), lambda **e: events.append(e), FakeCuda, FakeNvml)
        self.assertEqual(code, 3)
        self.assertEqual(events[-1]["kind"], "stop")
        self.assertEqual((FakeCuda.closed, FakeNvml.closed), (1, 1))


if __name__ == "__main__":
    unittest.main()
