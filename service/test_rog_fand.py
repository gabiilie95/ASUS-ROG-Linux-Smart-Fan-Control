"""Run with python3 -B -m unittest discover -s service. Hardware writes are mocked."""
import contextlib
import gzip
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rog_fand as fand
import rog_sensors as sensors

ROOT = HERE.parent
DEFAULTS = fand.config()
# Most tests check where the floors go, not how fast they climb: let them climb at once.
CFG = dict(DEFAULTS, max_up_step=100)
BASE = CFG["base_curve"]
# The timings before 2026-11-17; with a heat-soaked board the ramp still moves at this pace.
LEGACY = dict(CFG, fall_s=60, hold_s=60, down_step_s=20, hot_down_step_s=20, clean_s=1800, max_up_step=100)
HOT = 80


class PolicyTest(unittest.TestCase):
    def test_falling_power_keeps_the_row_of_the_held_band(self):
        # Dec 15: the 50|55 cell was still active at 49.2 W, but the ramp
        # had already reached 0/0/4 when the Volt started dropping packets.
        p = fand.Policy(DEFAULTS)
        for t in range(0, 322, 2):
            floors, event = p.step(t, 52 if t < 200 else 49.15, 11, board=63,
                                   active=True, traffic=True, drops=43 if t >= 318 else 0)
        self.assertAlmostEqual(p.gpu, 49.2, places=1)
        self.assertEqual(p.cell, "50|55")
        self.assertEqual(p.last_boost["floors"], (35, 40, 70))
        self.assertEqual(p.last_boost["target"], (55, 50, 70))
        self.assertEqual((floors, event), ((45, 50, 90), "USB drop boost"))

    def test_table_and_band_release_together_without_moving_custom_thresholds(self):
        cfg = dict(CFG, fall_s=0.01, rise_s=0.01)
        for edge, lower in [(50, 0), (110, 50), (140, 110)]:
            p = fand.Policy(cfg)
            p.step(0, edge, 10)
            p.step(2, edge - 4.9, 10)
            self.assertEqual((p.gpu_band, p.row["min_gpu_w"]), (edge, edge))
            p.step(4, edge - 5, 10)
            self.assertEqual(p.row["min_gpu_w"], lower)
        # A custom threshold inside a learning band still uses actual smoothed watts.
        p = fand.Policy(dict(cfg, table=[cfg["table"][0], dict(min_gpu_w=72, floors=[40, 50, 70])]))
        for t, watts, row in [(0, 73, 72), (2, 71, 0), (4, 72, 72)]:
            p.step(t, watts, 10)
            self.assertEqual(p.row["min_gpu_w"], row)

    def test_table_edges(self):
        for watts, expected in [(0, (0, 0, 0)), (49.99, (0, 0, 0)), (50, (35, 40, 70)),
                                (109.99, (35, 40, 70)), (110, (60, 60, 75)),
                                (139.99, (60, 60, 75)), (140, (80, 80, 80))]:
            with self.subTest(watts=watts):
                # CPU contributes to total heat, but never selects the GPU bin.
                p = fand.Policy(CFG)
                self.assertEqual(p.step(0, watts, 100)[0], expected)
                self.assertEqual(p.heat, watts + 100)

    def test_smoothing_and_missing_heat(self):
        p = fand.Policy(LEGACY)
        p.step(0, 40, 10)
        p.step(6, 100, 20)
        self.assertAlmostEqual(p.gpu, 77.9272, places=3)
        self.assertAlmostEqual(p.heat, 94.2484, places=3)
        p.step(12, 40, None)
        self.assertGreater(p.gpu, 74)
        self.assertIsNone(p.heat)

    def test_consecutive_boost_raises_the_cell_level_to_the_cap(self):
        p = fand.Policy(CFG)
        def bad(t):
            return p.step(t, 80, 10, active=True, traffic=True, drops=5, board=60)
        self.assertIsNone(bad(0)[1])
        p.step(2, 80, 10, active=False, drops=10, board=60)
        self.assertIsNone(bad(4)[1])
        floors, event = bad(6)
        self.assertEqual(event, "USB drop boost")
        self.assertEqual(floors, (45, 50, 90), "the boosting sample gets +10/+10/+20 on the old baseline")
        cell = p.memory.cells["50|55"]
        self.assertEqual((cell["level"], cell["tally"], cell["drops"]), (30, {0: [0, 1]}, 1))
        self.assertEqual(list(p.memory.cells), ["50|55"])
        self.assertEqual(p.margins, {"0": 0, "50": 10, "110": 0, "140": 0})
        self.assertEqual(bad(8)[0], (55, 50, 90), "then the learned level, spread by noise")
        self.assertEqual(bad(10)[0], (75, 70, 100),
                         "a second boost of the incident adds the extra again, at once")
        self.assertEqual((cell["level"], cell["tally"], cell["drops"]), (30, {0: [0, 1]}, 2),
                         "but the level waits until the first step has had RISE_PACE_S to act")
        bad(20)
        bad(22)
        self.assertEqual((cell["level"], cell["tally"]), (90, {0: [0, 1]}),
                         "a repeat within ten minutes doubles the step, but is the same incident")
        self.assertEqual(p.memory.estimate("50|55")["estimate"], 15, "one step above the level that dropped")
        for t in range(24, 90, 2):
            floors, _ = bad(t)
        self.assertEqual(floors, (100, 100, 100), "the boosts have every fan full")
        self.assertEqual(cell["level"], 90, "so the level stops: more would add nothing now, and stay loud after")
        self.assertEqual(cell["tally"], {0: [0, 1]}, "the incident's first drop still counts")
        self.assertEqual(p.memory.estimate("50|55")["estimate"], 15)
        full = [n for n in p.memory.notes if "drops persist at the requested fan limit" in n]
        self.assertEqual(len(full), 1, "logged once")
        self.assertEqual(p.memory.wait("50|55"), CFG["clean_s"], "so it steps down after a clean hour")

    def test_drops_at_full_airflow_preserve_the_history_below_it(self):
        memory = fand.Memory(CFG)
        memory.cells["50|55"] = fand.blank_cell(level=155)    # 35/40/70 saturates 155 points up
        memory.cells["50|55"]["tally"] = {30: [0, 1]}
        p = fand.Policy(CFG, memory)
        for t in range(0, 12, 2):
            floors, _ = p.step(t, 80, 10, active=True, traffic=True, drops=5, board=60)
        cell = memory.cells["50|55"]
        self.assertEqual(floors, (100, 100, 100))
        self.assertEqual((cell["level"], cell["tally"]), (155, {30: [0, 1]}))
        self.assertEqual(memory.estimate("50|55")["estimate"], 45)
        self.assertEqual(memory.wait("50|55"), 3600, "hourly steps can still start")

    def test_step_down_requires_clean_active_time_in_the_same_cell(self):
        memory = fand.Memory(CFG)
        memory.cells.update({"50|55": fand.blank_cell(level=30), "140|75": fand.blank_cell(level=60)})
        p = fand.Policy(CFG, memory)
        cell = memory.cells["50|55"]
        def clean(start, end, **changes):
            for t in range(start, end, 2):
                p.step(t, 80, 10, **dict(dict(active=True, traffic=True, board=60), **changes))
        clean(0, 3600)
        self.assertEqual((cell["level"], cell["clean_s"]), (30, 3598))
        clean(3600, 3700)
        self.assertEqual(cell["level"], 15)
        self.assertIn("learned 50|55: level 30 -> 15 (clean 60 min)", memory.notes)
        counted = cell["clean_s"]
        self.assertTrue(0 < counted < 80, "nothing counts until the floors have come down to the new level")
        # None of these is clean streaming at this cell's own airflow.
        t = 3700
        for changes in (dict(traffic=False), dict(active=False), dict(degraded=True), dict(board=None),
                        dict(mode="preset:light"), dict(drops=1, active=False), dict(controlled=False)):
            with self.subTest(changes=changes):
                clean(t, t + 2, **changes)
                counted = cell["clean_s"]
                clean(t + 2, t + 100, **changes)
                self.assertEqual(cell["clean_s"], counted)
                t += 500
                clean(t - 400, t)
                self.assertGreater(cell["clean_s"], counted + 200, "and it resumes afterwards")
        self.assertEqual(cell["level"], 15)
        clean(t, t + 3600)
        self.assertEqual(cell["level"], 0)
        self.assertEqual(memory.cells["140|75"]["level"], 60, "other cells keep their level and time")
        self.assertEqual(memory.cells["140|75"]["clean_s"], 0)
        self.assertEqual(set(cell["tally"]), {0, 15, 30}, "the clean time is tallied per level")

    def test_ramp_per_fan(self):
        ramp = fand.Ramp()
        def step(t, target):
            return ramp.step(target, t, LEGACY, board=HOT)
        self.assertEqual(step(0, (80, 80, 80)), (80, 80, 80))
        step(2, (35, 40, 70))
        self.assertEqual(step(61, (83, 40, 90)), (83, 80, 90), "up has no dead band")
        self.assertEqual(step(62, (35, 40, 70)), (83, 75, 90))
        self.assertEqual(step(81, (35, 40, 70)), (83, 75, 90))
        self.assertEqual(step(82, (35, 40, 70)), (83, 70, 90))
        self.assertEqual(step(122, (35, 40, 70)), (78, 65, 85))

    def test_ramp_never_stops_below_the_target(self):
        # Review 2026-12: with a 5-point dead band upwards, 0 -> 33 stopped at 30 (max_up_step) and
        # 35/40/70 never followed a table asking for 38/43/74.
        ramp = fand.Ramp()
        self.assertEqual(ramp.step((33, 33, 33), 0, DEFAULTS), (30, 30, 30))
        self.assertEqual(ramp.step((33, 33, 33), 2, DEFAULTS), (33, 33, 33))
        ramp.floors = (35, 40, 70)
        self.assertEqual(ramp.step((38, 43, 74), 4, DEFAULTS), (38, 43, 74))
        # Downwards the dead band stays: a target a few points lower does not start a descent.
        self.assertEqual(ramp.step((35, 40, 70), 6, DEFAULTS), (38, 43, 74))
        self.assertEqual(ramp.step((35, 40, 70), 600, DEFAULTS), (38, 43, 74))

    def test_degradation_and_manual_modes(self):
        p = fand.Policy(CFG)
        self.assertEqual(p.step(0, None, None, degraded=True)[0], (60, 60, 80))
        self.assertEqual(p.step(2, 150, None, degraded=True)[0], (80, 80, 80))
        self.assertEqual(p.step(4, 150, None, mode="off")[0], fand.ZERO)
        self.assertEqual(p.step(6, 150, None, mode="preset:light")[0], (35, 40, 70))
        self.assertEqual(p.step(8, 150, None, controlled=False)[0], fand.ZERO)


class FasterResponseTest(unittest.TestCase):
    """Faster on the way down without spikes: proportional steps, heat-soak pace, mode changes."""

    def ramp_down(self, board, start=(80, 80, 80), cfg=CFG):
        ramp = fand.Ramp()
        ramp.step(start, 0, cfg)
        t, seen = 2, []
        while any(ramp.floors) and t < 2000:
            seen.append((t, ramp.step((0, 0, 0), t, cfg, board=board)))
            t += 2
        return t, seen

    def test_cool_board_steps_by_a_third_and_lands_on_target(self):
        t, seen = self.ramp_down(board=50)
        mids = [f[2] for _, f in seen]
        self.assertEqual(mids[:15], [80] * 15, "30 s hold before the first step")
        steps = [a - b for a, b in zip(mids, mids[1:]) if a != b]
        self.assertTrue(all(5 <= d <= 20 for d in steps[:-1]) and 0 < steps[-1] <= 20, steps)
        self.assertEqual(mids[-1], 0)
        self.assertLess(t, 150, "80 % to 0 within about two minutes")
        ramp = fand.Ramp()
        ramp.step((80, 80, 80), 0, CFG)
        for t in range(2, 400, 2):
            ramp.step((35, 40, 70), t, CFG, board=50)
        self.assertEqual(ramp.floors, (35, 40, 70), "no residue inside the dead band")

    def test_heat_soaked_board_keeps_the_cautious_pace(self):
        t, seen = self.ramp_down(board=HOT)
        steps = [a[2] - b[2] for (_, a), (_, b) in zip(seen, seen[1:]) if a != b]
        self.assertEqual(set(steps), {5})
        self.assertGreater(t, 300)

    def test_mode_change_skips_the_hold(self):
        p = fand.Policy(CFG)
        for t in range(0, 60, 2):
            floors, _ = p.step(t, 20, 10, mode="preset:max", board=50)
        self.assertEqual(floors, (100, 100, 100))
        floors, _ = p.step(60, 20, 10, mode="auto", board=50)
        self.assertLess(floors[2], 100, "the first step comes with the change, not after the hold")
        for t in range(62, 300, 2):
            floors, _ = p.step(t, 20, 10, mode="auto", board=50)
            if not any(floors):
                break
        self.assertLess(t - 60, 120)
        # A dip in load is not a decision: it still waits for the hold.
        p = fand.Policy(CFG)
        for t in range(0, 300, 2):
            p.step(t, 150, 40, board=50)
        p.step(300, 20, 10, board=50)
        self.assertEqual(p.ramp.floors, (80, 80, 80))

    def test_loading_screen_causes_no_dip(self):
        p = fand.Policy(CFG)
        for t in range(0, 300, 2):
            p.step(t, 150, 40, board=60)
        lowest = 100
        for t in range(300, 420, 2):
            gpu = 40 if t < 320 else 150
            floors, _ = p.step(t, gpu, 40, board=60)
            lowest = min(lowest, floors[2])
        self.assertEqual(lowest, 80)

    def test_quick_boost_on_a_large_burst_only(self):
        p = fand.Policy(CFG)
        p.step(0, 150, 40, active=True, traffic=True)
        _, event = p.step(2, 150, 40, active=True, traffic=True, drops=50)
        self.assertIsNone(event, "a small single sample still needs a second one")
        p = fand.Policy(CFG)
        p.step(0, 150, 40, active=True, traffic=True)
        _, event = p.step(2, 150, 40, active=True, traffic=True, drops=2000)
        self.assertEqual(event, "USB drop boost")
        p = fand.Policy(CFG)
        _, event = p.step(2, 150, 40, active=True, traffic=True, drops=2000, mode="preset:heavy")
        self.assertIsNone(event, "presets never boost")

    def test_up_is_a_quick_ramp_not_a_jump(self):
        ramp = fand.Ramp()
        ups = [ramp.step((80, 80, 100), t, DEFAULTS)[2] for t in (0, 2, 4, 6, 8)]
        self.assertEqual(ups, [30, 60, 90, 100, 100])
        ramp = fand.Ramp()
        self.assertEqual(ramp.step((35, 40, 70), 0, DEFAULTS), (30, 30, 30))
        self.assertEqual(ramp.step((35, 40, 70), 2, DEFAULTS), (35, 40, 60))
        self.assertEqual(ramp.step((35, 40, 70), 4, DEFAULTS), (35, 40, 70))
        self.assertEqual(DEFAULTS["max_up_step"], 30)

    def test_old_default_timings_migrate(self):
        installed = dict(fall_s=60, hold_s=60, down_step_s=20, clean_s=1800, rise_s=6)
        self.assertEqual(fand.migrate_timing(installed), dict(rise_s=6))
        self.assertEqual(fand.migrate_timing(dict(hold_s=45, clean_s=1800)), dict(hold_s=45))
        self.assertEqual(fand.migrate_timing(dict(clean_s=900, fall_s=900)), dict(fall_s=900))
        self.assertEqual(fand.migrate_timing(dict(clean_s=1200, profiles=["quiet"])),
                         dict(clean_s=1200, profiles=["quiet"]))
        with tempfile.TemporaryDirectory() as tmp, patch.object(fand, "ETC", Path(tmp)):
            # A full copy of the 0.8 example: no learn_* keys, clean_s at its old default.
            old = {k: v for k, v in DEFAULTS.items() if not k.startswith("learn_")}
            (Path(tmp) / "config.json").write_text(json.dumps(dict(old, hold_s=60, down_step_s=12, clean_s=900)))
            cfg = fand.config(installed=True)
        self.assertEqual((cfg["hold_s"], cfg["down_step_s"]), (DEFAULTS["hold_s"], 12))
        self.assertEqual((cfg["clean_s"], cfg["learn_up_step"], cfg["learn_half_life_h"]), (3600, 30, 40))

    def test_learning_config_is_validated(self):
        for changes in (dict(learn_gpu_bands_w=[50, 25]), dict(learn_gpu_bands_w=[25, 25]),
                        dict(learn_gpu_bands_w=list(range(1, 10))), dict(learn_gpu_bands_w="25"),
                        dict(learn_board_bands_c=[10]), dict(learn_up_step=32), dict(learn_up_step=0),
                        dict(learn_down_step=2.5), dict(rate_boost_samples=1), dict(learn_cap=[100, 100]),
                        dict(learn_cap=[100, 100, 101]), dict(learn_target_h=0), dict(learn_confidence=1),
                        dict(learn_confidence=0.4), dict(learn_half_life_h="40"), dict(learn_prior_h=-1),
                        # An untried level must count as safe, or nothing would ever be tried again.
                        dict(learn_prior_h=8), dict(learn_target_h=24), dict(learn_confidence=0.99)):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(fand, "ETC", Path(tmp)), self.assertRaises(ValueError):
                (Path(tmp) / "config.json").write_text(json.dumps(changes))
                fand.config(installed=True)
        with tempfile.TemporaryDirectory() as tmp, patch.object(fand, "ETC", Path(tmp)):
            (Path(tmp) / "config.json").write_text(json.dumps(dict(
                learn_gpu_bands_w=[], learn_cap=[90, 90, 80], learn_target_h=4, learn_confidence=0.95,
                learn_half_life_h=20, learn_prior_h=16, learn_probe_s=600)))
            cfg = fand.config(installed=True)
        self.assertEqual((cfg["learn_target_h"], cfg["learn_prior_h"]), (4, 16))
        self.assertEqual([DEFAULTS[k] for k in ("learn_target_h", "learn_confidence", "learn_half_life_h",
                                                "learn_prior_h")], [8, 0.9, 40, 24])
        self.assertEqual(fand.Memory(cfg).keys(), {"0|0", "0|55", "0|65", "0|75"})


class CurveTest(unittest.TestCase):
    def test_exact_base_from_balanced_script_and_pointwise_max(self):
        original = (ROOT / "tools/fans-balanced.sh").read_text()
        curves = fand.build_curves(BASE, (35, 40, 70))
        for fan, pwm in zip(fand.FANS, (90, 102, 179)):
            data = re.search(fr'--fan {fan} --data "([^"]+)"', original).group(1)
            expected = [tuple(map(int, p.split("c:"))) for p in data.split(",")]
            self.assertEqual(fand.build_curves(BASE, fand.ZERO)[fan], expected)
            self.assertEqual(curves[fan], [(t, max(v, pwm)) for t, v in expected])
        self.assertTrue(all(c[-1][1] == 255 for c in curves.values()))

    def test_invalid_inputs(self):
        for points in [BASE["cpu"][:-1], [[40,20]] * 8,
                       [[29,1], *BASE["cpu"][1:]], [[40,99], *BASE["cpu"][1:]],
                       [*BASE["cpu"][:-1], [88,254]], [[40,False], *BASE["cpu"][1:]]]:
            with self.subTest(points=points), self.assertRaises(ValueError):
                fand.build_curves({**BASE, "cpu": points}, fand.ZERO)
        for floors in [(0, 0), (1, 2, 101), (False, 1, 1), (float("nan"), 0, 0)]:
            with self.assertRaises(ValueError):
                fand.build_curves(BASE, floors)

    def test_mode_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mode"
            for mode in fand.MODES:
                fand.atomic_write(path, mode + "\n")
                self.assertEqual(fand.read_mode(path), mode)
            for raw in (" auto", "OFF", "preset:custom", "auto\noff", "off\n\n", "auto"*100):
                fand.atomic_write(path, raw)
                with self.assertRaises(ValueError):
                    fand.read_mode(path)
            path.unlink()
            os.mkfifo(path)
            with self.assertRaises(ValueError):
                fand.read_mode(path)
            path.unlink()
            path.symlink_to("/dev/null")
            with self.assertRaises(OSError):
                fand.read_mode(path)


class SensorTest(unittest.TestCase):
    def test_board_temps_by_stable_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hwmon"
            devices = Path(tmp) / "devices"
            def hwmon(index, name, millic, device):
                h = root / f"hwmon{index}"
                h.mkdir(parents=True)
                (h / "name").write_text(name + "\n")
                if millic is not None:
                    (h / "temp1_input").write_text(f"{millic}\n")
                (devices / device).mkdir(parents=True, exist_ok=True)
                (h / "device").symlink_to(devices / device)
            # Numbering in reverse of the device order: names must follow the devices.
            hwmon(1, "spd5118", 54000, "12-0052")
            hwmon(2, "spd5118", 52500, "12-0050")
            hwmon(3, "nvme", 43900, "nvme1")
            hwmon(4, "nvme", 41900, "nvme0")
            hwmon(5, "r8169_0_6c00:00", 50000, "r8169-0-6c00:00")
            hwmon(6, "iwlwifi_1", 999999, "thermal_zone5")
            hwmon(7, "coretemp", 70000, "coretemp.0")
            temps = sensors.board_temps(root)
        self.assertEqual(temps, dict(dimm_a_c=52.5, dimm_b_c=54.0, lan_c=50.0, ssd1_c=41.9, ssd2_c=43.9,
                                     wifi_c=None))
        self.assertEqual(tuple(temps), sensors.BOARD_TEMPS)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(sensors.board_temps(Path(tmp)), dict.fromkeys(sensors.BOARD_TEMPS))

    def test_sample_csv_has_board_columns(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fand, "LOG", Path(tmp)):
            log = fand.SampleCsv()
            usb = dict(audio_active=True, devices=[dict(skipped=3)])
            log.add("2026-11-19T12:00:00.000+00:00", dict(gpu_w=100, board_c=60), (35, 40, 70), usb,
                    dict(sensors.BOARD_TEMPS and {k: 50.0 for k in sensors.BOARD_TEMPS}, lan_c=51.5))
            log.add("2026-11-19T12:00:02.000+00:00", dict(gpu_w=100, board_c=60), (35, 40, 70), usb,
                    rates=dict(disk={}, net={}, disk_read_mbps=812.5, disk_write_mbps=3.0, net_rx_mbps=1.25,
                               net_tx_mbps=None))
            header, first, second = next(Path(tmp).glob("*.csv")).read_text().splitlines()
        self.assertTrue(header.endswith(",".join(sensors.BOARD_TEMPS + sensors.IO_TOTALS)))
        self.assertIn("51.5", first.split(","))
        self.assertTrue(first.endswith("," * len(sensors.IO_TOTALS)), "absent readings are empty")
        self.assertTrue(second.endswith("," * len(sensors.BOARD_TEMPS) + "812.5,3.0,1.25,"))

    def test_io_rates_from_fake_proc(self):
        disk = "{:4d} {:7d} {} 100 0 {} 50 200 0 {} 60 0 70 80 0 0 0 0\n"
        net = ("Inter-|   Receive                                                |  Transmit\n"
               " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets\n")
        iface = "{:>6}: {} 10 0 0 0 0 0 0 {} 20 0 0 0 0 0 0\n"
        with tempfile.TemporaryDirectory() as tmp:
            stats, dev = Path(tmp) / "diskstats", Path(tmp) / "net"
            def write(disks, nets):
                stats.write_text("".join(disk.format(259, i, name, r, w) for i, (name, r, w) in enumerate(disks))
                                 + "garbage line\n")
                dev.write_text(net + "".join(iface.format(*n) for n in nets))
            netroot = Path(tmp) / "class-net"
            for name in ("wlan0", "enp1s0", "lo"):      # tun0 has no device behind it: virtual
                (netroot / name / "device").mkdir(parents=True)
            rates = sensors.IoRates(stats, dev, netroot)
            # Sectors are 512 bytes. Partitions, other disk types, lo and virtual interfaces are left out.
            write([("nvme0n1", 0, 0), ("nvme0n1p1", 5, 5), ("sda", 9, 9), ("nvme1n1", 1000, 1000)],
                  [("lo", 500, 500), ("wlan0", 0, 0), ("enp1s0", 10**6, 0)])
            first = rates.sample(100.0)
            self.assertEqual(first["disk"], {"nvme0n1": [None, None], "nvme1n1": [None, None]})
            self.assertEqual(first["net"], {"enp1s0": [None, None], "wlan0": [None, None]})
            self.assertEqual([first[k] for k in sensors.IO_TOTALS], [None] * 4, "no rate before a second sample")
            # 2 s later: 3,125,000 sectors read = 1600 MB -> 800 MB/s; nvme1n1 is gone, nvme2n1 is new.
            write([("nvme0n1", 3125000, 15625), ("nvme2n1", 7, 7)],
                  [("lo", 9999, 9999), ("wlan0", 2500000, 500000), ("enp1s0", 500, 0), ("tun0", 1, 1)])
            second = rates.sample(102.0)
            self.assertEqual(second["disk"], {"nvme0n1": [800.0, 4.0], "nvme2n1": [None, None]})
            # enp1s0's receive counter went backwards (reset): no rate for it, the rest still counts.
            self.assertEqual(second["net"], {"enp1s0": [None, 0.0], "wlan0": [1.25, 0.25]})
            self.assertIn("tun0", sensors.net_counters(dev, None), "without a sysfs root every interface counts")
            self.assertEqual([second[k] for k in sensors.IO_TOTALS], [800.0, 4.0, 1.25, 0.25])
            self.assertEqual(sensors.io_summary(second), dict(disk_mbps="nvme0n1:800/4,nvme2n1:-/-",
                                                              net_mbps="1.2/0.2"))
            # The same instant twice (no elapsed time) and unreadable files give no rates, no error.
            self.assertEqual(rates.sample(102.0)["disk"]["nvme0n1"], [None, None])
            stats.unlink()
            dev.unlink()
            gone = rates.sample(104.0)
            self.assertEqual((gone["disk"], gone["net"], gone["disk_read_mbps"]), ({}, {}, None))
        self.assertEqual(sensors.io_summary(None), dict(disk_mbps="-", net_mbps="-/-"))

    def test_reference_capture(self):
        counts = sensors.UsbCounts()
        with gzip.open(ROOT / "data/fixtures/usbmon-volt-isoc-out-completions-30s.txt.gz", "rt") as src:
            for line in src:
                counts.add(sensors.parse_usbmon(line), 0)
        self.assertEqual(dict(counts.interval), {(1, 12): [239990, 22718, 2522]})

    def test_packet_filter_and_tail_estimate(self):
        line = "ab 25 C Zo:1:003:1 0:1:8:0 7 0:0:48 -18:48:0 0:96:48 0:144:48 -18:192:0 336 >"
        self.assertEqual(sensors.parse_usbmon(line), ((1, 3), 25, 7, 4))
        for bad in ("", line.replace("C Zo", "S Zo"), line.replace("Zo", "Zi"), line[:30]):
            self.assertIsNone(sensors.parse_usbmon(bad))
        self.assertEqual(sensors.parse_usbmon(line.replace("-18:192:0", "-18:192:48"))[-1], 4)

    def test_intervals_device_names_and_audio_expiry(self):
        u = sensors.UsbMonitor(threading.Event())
        u.error, u.sample_at = None, 20
        u.counts.add(((1,3), 1000, 10, 4), 21)
        u.counts.add(((2,3), 1100, 7, 0), 21)
        with patch.object(sensors, "usb_names", return_value={(1,3): ("1-2", "DAC")}):
            snapshot = u.snapshot(22)
        self.assertTrue(snapshot["audio_active"])
        self.assertEqual(snapshot["devices"][0]["name"], "DAC")
        self.assertEqual(snapshot["devices"][0]["drops_per_s"], 2)
        self.assertEqual(len(snapshot["devices"]), 2)
        self.assertEqual(u.snapshot(24)["devices"], [])
        self.assertTrue(u.snapshot(26)["audio_active"])
        self.assertFalse(u.snapshot(26.1)["audio_active"])

    def test_rapl_wrap_failure_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = sensors.Rapl()
            r.zone = Path(tmp)
            fand.atomic_write(r.zone / "max_energy_range_uj", "100000000")
            def sample(now, value):
                fand.atomic_write(r.zone / "energy_uj", str(value))
                return r.watts(now)
            self.assertIsNone(sample(1, 90000000))
            self.assertEqual(sample(3, 30000000), 20)
            self.assertIsNone(sample(5, "bad"))
            self.assertIsNone(sample(7, 40000000))
            self.assertEqual(sample(9, 60000000), 10)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for attr in ("STATE", "RUN", "ETC", "LOG"):
            stack.enter_context(patch.object(fand, attr, self.path))
        self.profile = stack.enter_context(patch.object(fand, "read", return_value="performance"))
        self.command = stack.enter_context(patch.object(subprocess, "run"))
        self.actuator = fand.Actuator()

    def test_partial_write_profile_change_and_stop_post_recovery(self):
        self.profile.side_effect = ["performance", "quiet"]
        self.assertFalse(self.actuator.apply(BASE, (80, 80, 80)))
        self.assertEqual(self.command.call_count, 1)
        self.profile.side_effect = None
        self.profile.return_value = "balanced"
        self.assertFalse(fand.Actuator().restore())
        self.assertEqual(self.command.call_count, 1)
        self.assertTrue(self.actuator.receipt.exists())
        self.profile.return_value = "performance"
        self.assertTrue(fand.Actuator().restore())
        self.assertFalse(self.actuator.receipt.exists())
        for fan, call in zip(fand.FANS, self.command.call_args_list[1:4]):
            self.assertEqual(call.args[0], ["/usr/bin/asusctl", "fan-curve", "--mod-profile",
                "performance", "--fan", fan, "--data", ",".join(f"{t}c:{p}" for t,p in BASE[fan])])
        self.assertTrue(fand.Actuator().restore())
        self.assertEqual(self.command.call_count, 5)

    def test_stop_post_defers_inactive_profile_but_manual_restore_requires_it(self):
        fand.atomic_write(self.actuator.receipt, json.dumps(BASE))
        self.profile.return_value = "balanced"
        with patch.object(fand.os, "geteuid", return_value=0), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(fand.main(["--restore-on-stop"]), 0)
            self.assertEqual(fand.main(["--restore"]), 1)
            self.assertIn("restore pending for performance", err.getvalue())
            self.assertEqual(fand.read_json(self.actuator.receipt), BASE)
            self.command.assert_not_called()
            self.profile.return_value = "performance"
            self.assertEqual(fand.main(["--restore-on-stop"]), 0)
        self.assertFalse(self.actuator.receipt.exists())
        self.assertEqual(self.command.call_count, 4)

    def test_stop_post_keeps_command_failure_and_invalid_receipt_visible(self):
        fand.atomic_write(self.actuator.receipt, json.dumps(BASE))
        self.command.side_effect = OSError("asusd unavailable")
        with patch.object(fand.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "base restore incomplete"):
                fand.main(["--restore-on-stop"])
            self.assertTrue(self.actuator.receipt.exists())
            fand.atomic_write(self.actuator.receipt, "{")
            with self.assertRaises(ValueError):
                fand.main(["--restore-on-stop"])
        self.assertTrue(self.actuator.receipt.exists())

    def test_no_duplicate_writes_and_off(self):
        self.actuator.apply(BASE, (80, 80, 80))
        self.actuator.apply(BASE, (80, 80, 80))
        self.assertEqual(self.command.call_count, 4)
        self.actuator.apply(BASE, (80, 80, 85))
        self.assertEqual(self.command.call_count, 6)
        self.actuator.apply(BASE, fand.ZERO)
        self.assertEqual(self.command.call_count, 10)
        self.assertFalse(self.actuator.receipt.exists())

    def test_failed_restore_remains_retryable(self):
        self.actuator.apply(BASE, (80, 80, 80))
        self.command.side_effect = [OSError("asusd unavailable"), None, None, None]
        with self.assertRaises(RuntimeError):
            self.actuator.restore()
        self.assertTrue(self.actuator.receipt.exists())
        self.command.side_effect = None
        self.assertTrue(self.actuator.restore())

    def live_loop(self, samples, usb):
        """Run the service loop over fake samples until the sensor fails. Nothing real is touched."""
        with contextlib.ExitStack() as stack:
            sensor = stack.enter_context(patch.object(fand, "Sensors")).return_value
            sensor.sample.side_effect = [*samples, RuntimeError("sensor error")]
            monitor = stack.enter_context(patch.object(fand, "UsbMonitor")).return_value
            monitor.snapshot.return_value = usb
            stack.enter_context(patch.object(fand, "config", return_value=CFG))
            stack.enter_context(patch.object(fand.signal, "signal"))
            stack.enter_context(patch.object(threading.Event, "wait", return_value=False))
            with self.assertRaisesRegex(RuntimeError, "sensor error"), self.assertLogs(level="INFO") as logs:
                fand.run_service(False, None)
        return logs.output

    def test_live_loop_restores_on_error_and_persists_learning(self):
        # Simulate three samples, then a failed sensor read. All paths and hardware are fakes.
        sample = dict(cpu_w=20, gpu_w=70, gpu_c=60, cpu_c=55, board_c=70, profile="performance",
                      cpu_rpm=3000, gpu_rpm=3100, mid_rpm=4000)
        usb = dict(audio_active=True, devices=[dict(skipped=2)], error=None)
        logs = self.live_loop([sample] * 3, usb)
        state = fand.read_json(self.path / "state.json")
        self.assertEqual((state["version"], state["table"]), (3, CFG["table"]))
        self.assertEqual(list(state["cells"]), ["50|65"])
        self.assertEqual(state["cells"]["50|65"]["tally"], {"0": [0, 1]})
        self.assertEqual(fand.Memory.load(state, CFG).cells["50|65"]["level"], 30)
        status = fand.read_json(self.path / "status.json")
        self.assertEqual((self.path / "status.json").stat().st_mode & 0o777, 0o644)
        self.assertEqual(status["floors"]["mid"], 90)
        self.assertEqual(set(status["board_temps"]), set(sensors.BOARD_TEMPS))
        self.assertEqual(set(status["io"]), {"disk", "net", *sensors.IO_TOTALS})
        self.assertEqual(status["table"], CFG["table"])
        learning = status["learning"]
        self.assertEqual((learning["cell"], learning["gpu_band"], learning["board_band"]), ("50|65", [50, 110], [65, 75]))
        self.assertEqual((learning["level"], learning["bad"], learning["added"]), (30, 0, [20, 10, 0]))
        self.assertEqual((learning["held"], learning["next_down_s"]), (False, 3600))
        self.assertEqual((learning["estimate"], learning["proven"], learning["stream_h"], learning["evidence_drops"]),
                         (15, None, 0, 1))
        self.assertEqual((learning["target_h"], learning["confidence"], learning["inherited"]), (8, 0.9, 0))
        self.assertEqual(learning["cells"], {"50|65": dict(
            level=30, bad=0, clean_s=0, drops=1, last_drop=state["cells"]["50|65"]["last_drop"],
            estimate=15, proven=None, stream_h=0, evidence_drops=1)})
        self.assertEqual(status["margins"], {"0": 0, "50": 10, "110": 0, "140": 0}, "kept for older panels")
        messages = [e["message"] for e in status["events"]]
        self.assertIn("USB drop boost", messages, "the tray matches this text exactly")
        self.assertIn("learned 50|65: level 0 -> 30 (drops)", messages)
        self.assertFalse(any("margins" in m for m in messages))
        report = [line for line in logs if "drop conditions: " in line]
        self.assertEqual(len(report), 1)
        self.assertIn("cell=50|65 in_cell_s=0 drops=2 gpu_w=70 smoothed_gpu_w=70 cpu_w=20 board_c=70 "
                      "cpu_c=55 gpu_c=60 rpm=3000/3100/4000 floors=35/40/70 level=0->30 bad=0 "
                      "target=55/50/70 estimate=15 proven=- evidence=1/0h profile=performance dimm_a_c=", report[0])
        self.assertRegex(report[0], r" wifi_c=\S+ disk_mbps=\S+ net_mbps=\S+/\S+ disk_1m_mbps=\S+/\S+ "
                                    r"disk_15m_mbps=\S+/\S+ board_15m_c=\S+ profile_s=\S+ "
                                    r"window_samples=2 window_s=\S+ window_skipped=4$")
        self.assertEqual(report[0].count("\n"), 0)
        self.assertFalse(self.actuator.receipt.exists())
        self.assertEqual(self.command.call_args_list[-4].args[0][-1],
                         ",".join(f"{t}c:{p}" for t,p in BASE["cpu"]))

    def test_unreadable_state_is_set_aside_and_the_service_starts(self):
        sample = dict(cpu_w=20, gpu_w=70, gpu_c=60, cpu_c=55, board_c=70, profile="performance")
        usb = dict(audio_active=False, devices=[], error=None)
        for text in ("{", "[1, 2]", '{"version": 99, "cells": {}}', "\x00\xff"):
            with self.subTest(text=text):
                (self.path / "state.json.bad").unlink(missing_ok=True)
                (self.path / "state.json").write_bytes(text.encode("latin-1"))
                self.live_loop([sample], usb)
                self.assertEqual((self.path / "state.json.bad").read_bytes(), text.encode("latin-1"))
                self.assertFalse((self.path / "state.json").exists(), "nothing learned, nothing written")
                messages = [e["message"] for e in fand.read_json(self.path / "status.json")["events"]]
                self.assertIn("learned state unreadable; starting fresh", messages)

    def test_old_margins_state_is_migrated_and_rewritten(self):
        fand.atomic_write(self.path / "state.json", json.dumps({"margins": {"0": 0, "50": 7.5, "110": 0, "140": 0}}))
        sample = dict(cpu_w=20, gpu_w=70, gpu_c=60, cpu_c=55, board_c=70, profile="performance")
        self.live_loop([sample], dict(audio_active=False, devices=[], error=None))
        state = fand.read_json(self.path / "state.json")
        self.assertEqual(state["version"], 3)
        self.assertEqual({k: c["level"] for k, c in state["cells"].items()},
                         dict.fromkeys(("50|0", "50|55", "50|65", "50|75"), 25))
        self.assertFalse((self.path / "state.json.bad").exists())
        self.assertEqual(fand.read_json(self.path / "status.json")["floors"], dict(cpu=50, gpu=50, mid=70))
        # A version 2 state (0.9 and 0.10) likewise: same level, its `bad` as evidence.
        fand.atomic_write(self.path / "state.json", json.dumps(dict(version=2, table=CFG["table"], cells={
            "50|65": dict(level=45, bad=30, clean_s=600, probe_n=0, probed=False, drops=2, last_drop=None)})))
        self.live_loop([sample], dict(audio_active=False, devices=[], error=None))
        state = fand.read_json(self.path / "state.json")
        self.assertEqual((state["version"], state["cells"]), (3, {"50|65": dict(
            level=45, clean_s=600, drops=2, last_drop=None, tally={"30": [0, 1], "45": [600, 0]})}))
        self.assertFalse((self.path / "state.json.bad").exists())
        status = fand.read_json(self.path / "status.json")
        self.assertEqual(status["floors"], dict(cpu=60, gpu=60, mid=70))
        learning = status["learning"]
        self.assertEqual((learning["level"], learning["bad"], learning["held"]), (45, 30, True))

    def test_mode_restart_preserves_off_for_configured_owner(self):
        import pwd
        owner = pwd.getpwuid(os.geteuid())
        path = self.path / "mode"
        fand.atomic_write(path, "off\n")
        fand.init_mode({**CFG, "control_user": owner.pw_name})
        self.assertEqual(path.read_text(), "off\n")
        control = self.path / "control"
        fand.atomic_write(control / "mode", "preset:heavy\n")
        self.assertEqual(fand.read_mode(fand.init_mode({"control_user": owner.pw_name})), "preset:heavy")
        self.assertEqual(control.stat().st_uid, owner.pw_uid)
        self.assertEqual(path.stat().st_uid, owner.pw_uid)

    def test_live_rejects_invalid_mode_and_suspends_when_inactive(self):
        sample = dict(cpu_w=20, gpu_w=70, profile="performance")
        records = []
        def capture_status(path, text, *args, **kwargs):
            if path.name == "status.json":
                records.append(json.loads(text))
            original_write(path, text, *args, **kwargs)
        original_write = fand.atomic_write
        with contextlib.ExitStack() as stack:
            sensor = stack.enter_context(patch.object(fand, "Sensors")).return_value
            sensor.sample.side_effect = [sample, sample, {**sample, "profile": "quiet"},
                                         RuntimeError("end of simulation")]
            monitor = stack.enter_context(patch.object(fand, "UsbMonitor")).return_value
            monitor.snapshot.return_value = dict(audio_active=False, devices=[], error=None)
            stack.enter_context(patch.object(fand, "config", return_value=CFG))
            stack.enter_context(patch.object(fand.signal, "signal"))
            stack.enter_context(patch.object(fand, "atomic_write", side_effect=capture_status))
            stack.enter_context(patch.object(fand, "read_mode", side_effect=[
                "preset:heavy", ValueError("invalid"), "off"]))
            stack.enter_context(patch.object(threading.Event, "wait", return_value=False))
            self.profile.side_effect = ["performance"] * 4 + ["quiet"]
            with self.assertRaisesRegex(RuntimeError, "end of simulation"):
                fand.run_service(False, None)
        self.assertEqual(self.command.call_count, 4)
        self.assertEqual(records[1]["mode"], "preset:heavy")
        self.assertTrue(records[1]["invalid_mode"])
        self.assertFalse(records[2]["applied"])
        self.assertTrue(self.actuator.receipt.exists())

    def test_dry_run_has_no_writers_or_usb_thread_as_user(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(os, "geteuid", return_value=1000))
            stack.enter_context(patch.object(fand.signal, "signal"))
            stack.enter_context(patch.object(threading.Event, "wait", return_value=False))
            writer = stack.enter_context(patch.object(fand, "atomic_write"))
            thread = stack.enter_context(patch.object(threading.Thread, "start"))
            sensor = stack.enter_context(patch.object(fand, "Sensors")).return_value
            sensor.sample.side_effect = [dict(profile="performance", gpu_w=81, cpu_w=None),
                                         RuntimeError("end of simulation")]
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            with self.assertRaisesRegex(RuntimeError, "end of simulation"):
                fand.run_service(True, 120)
        status = json.loads(output.getvalue())
        # RAPL and usbmon are unavailable to the user; they are reported but must not force the
        # fallback (review fix 2026-11-17). 81 W selects the 50-110 W row (35/40/70); the first
        # sample is the first step of the up-ramp toward it.
        self.assertEqual(tuple(status["floors"].values()), (30, 30, 30))
        self.assertFalse(status["degraded"])
        self.assertFalse(status["applied"])
        self.assertIn("usbmon requires root", status["unavailable"])
        self.command.assert_not_called()
        writer.assert_not_called()
        thread.assert_not_called()

    def test_calibration_lease_and_mode_resume(self):
        control = self.path / "control"
        control.mkdir()
        fd = os.open(control, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fand.fcntl.flock(fd, fand.fcntl.LOCK_EX)
        records = []
        original_write = fand.atomic_write
        def publish(path, text, *args, **kwargs):
            original_write(path, text, *args, **kwargs)
            if path.name == "status.json":
                records.append(json.loads(text))
                if len(records) == 1:
                    self.assertEqual(self.command.call_count, 0)
                    fand.fcntl.flock(fd, fand.fcntl.LOCK_UN)
        sample = dict(cpu_w=20, gpu_w=10, profile="performance")
        with contextlib.ExitStack() as stack:
            sensor = stack.enter_context(patch.object(fand, "Sensors")).return_value
            sensor.sample.side_effect = [sample, sample, sample, RuntimeError("end")]
            monitor = stack.enter_context(patch.object(fand, "UsbMonitor")).return_value
            monitor.snapshot.return_value = dict(audio_active=False, devices=[], error=None)
            stack.enter_context(patch.object(fand, "config", return_value=CFG))
            stack.enter_context(patch.object(fand.signal, "signal"))
            stack.enter_context(patch.object(fand, "atomic_write", side_effect=publish))
            stack.enter_context(patch.object(fand, "read_mode", side_effect=["off", "off", "auto"]))
            stack.enter_context(patch.object(threading.Event, "wait", return_value=False))
            with self.assertRaisesRegex(RuntimeError, "end"):
                fand.run_service(False, None)
        self.assertTrue(records[0]["manual_control"])
        self.assertFalse(records[0]["applied"])
        self.assertTrue(records[1]["applied"])
        # Off -> Auto must reassert the curves even if both decisions request a zero floor.
        self.assertEqual(self.command.call_count, 8)

    def test_model_override_and_invalid_config(self):
        fand.atomic_write(self.path / "config.json", "{}")
        model = self.path / "model.json"
        fand.atomic_write(model, '{"table":[{"min_gpu_w":0,"floors":[20,30,45]}]}')
        cfg = fand.config(installed=True)
        self.assertEqual(fand.Policy(dict(cfg, max_up_step=100)).step(0, 42, 10)[0], (20,30,45))
        fand.atomic_write(model, '{"table":[]}')
        with self.assertRaises(ValueError):
            fand.config(installed=True)

    def test_write_model_validates_installs_and_restarts(self):
        table = [{"min_gpu_w": 0, "floors": [0, 0, 0]}, {"min_gpu_w": 75, "floors": [35, 40, 70]}]
        fand.write_model(json.dumps(table))
        model = self.path / "model.json"
        self.assertEqual(model.stat().st_mode & 0o777, 0o644)
        self.assertEqual(fand.read_json(model)["table"], table)
        self.assertEqual(fand.read_json(model)["source"], "auto-tune")
        self.assertEqual(self.command.call_args.args[0],
                         ["/usr/bin/systemctl", "try-restart", "rog-fand.service"])
        fand.atomic_write(self.path / "config.json", "{}")
        self.assertEqual(fand.config(installed=True)["table"], table)
        row = lambda w, f: {"min_gpu_w": w, "floors": f}
        bad = ["[]", "{}", "not json", json.dumps([row(0, [0.5, 0, 0])]), json.dumps([row(0.0, [0, 0, 0])]),
               json.dumps([row(0, [True, 0, 0])]), json.dumps([dict(row(0, [0, 0, 0]), note="x")]),
               json.dumps([row(5, [0, 0, 0])]), json.dumps([row(0, [0, 0, 0]), row(0, [1, 1, 1])]),
               json.dumps([row(0, [0, 0, 101])]), json.dumps([row(0, [0, 0])]),
               json.dumps([row(i * 10, [0, 0, 0]) for i in range(17)]), " " * 4097]
        for text in bad:
            with self.subTest(text=text[:60]), self.assertRaises(ValueError):
                fand.write_model(text)
        self.assertEqual(fand.read_json(model)["table"], table)
        self.assertEqual(self.command.call_count, 1)
        self.assertNotIn("preset", fand.read_json(model), "older panels write no preset")
        fand.write_model(json.dumps(table), "quick")
        self.assertEqual(fand.read_json(model)["preset"], "quick")
        with self.assertRaises(ValueError):
            fand.write_model(json.dumps(table), "turbo")
        self.assertEqual(fand.read_json(model)["preset"], "quick")

    def test_write_model_needs_root_and_reports_invalid_input(self):
        with patch.object(fand.os, "geteuid", return_value=1000), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            fand.main(["--write-model", "[]"])
        err = io.StringIO()
        with patch.object(fand.os, "geteuid", return_value=0), contextlib.redirect_stderr(err):
            self.assertEqual(fand.main(["--write-model", "[]"]), 1)
        self.assertIn("invalid model", err.getvalue())
        self.assertFalse((self.path / "model.json").exists())
        self.command.assert_not_called()
        for argv in (["--model-preset", "quick"], ["--write-model", "[]", "--model-preset", "turbo"]):
            with self.subTest(argv=argv), patch.object(fand.os, "geteuid", return_value=0), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                fand.main(argv)
        table = json.dumps([{"min_gpu_w": 0, "floors": [0, 0, 0]}])
        with patch.object(fand.os, "geteuid", return_value=0), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(fand.main(["--write-model", table, "--model-preset", "full"]), 0)
        self.assertEqual(fand.read_json(self.path / "model.json")["preset"], "full")


QUIET_OUTPUT = """
Fan curves for Quiet

[
    (
        fan: CPU,
        pwm: (2, 2, 12, 12, 35, 35, 53, 76),
        temp: (64, 64, 72, 72, 76, 76, 80, 85),
        enabled: false,
    ),
    (
        fan: GPU,
        pwm: (2, 2, 28, 28, 38, 38, 73, 73),
        temp: (64, 64, 72, 72, 76, 76, 80, 85),
        enabled: false,
    ),
    (
        fan: MID,
        pwm: (2, 2, 25, 25, 58, 58, 71, 84),
        temp: (64, 64, 72, 72, 76, 76, 80, 85),
        enabled: false,
    ),
]
"""


class AllProfilesTest(unittest.TestCase):
    """Balanced and Quiet: untouched at zero floors, raised with an exact receipt, handed back."""
    setUp = LifecycleTest.setUp

    def stored(self):
        self.command.return_value = subprocess.CompletedProcess([], 0, stdout=QUIET_OUTPUT, stderr="")
        return fand.read_stored("quiet")

    def argv(self, i):
        return self.command.call_args_list[i].args[0]

    def test_read_stored_parses_asusctl_output(self):
        stored = self.stored()
        self.assertEqual(stored["curves"]["mid"][0], [64, 2])
        self.assertEqual(stored["curves"]["cpu"][-1], [85, 76])
        self.assertEqual(stored["enabled"], dict(cpu=False, gpu=False, mid=False))
        self.assertEqual(self.argv(0), ["/usr/bin/asusctl", "fan-curve", "--mod-profile", "quiet"])
        self.command.return_value = subprocess.CompletedProcess([], 0, stdout="no curves", stderr="")
        with self.assertRaises(ValueError):
            fand.read_stored("quiet")

    def test_raise_and_hand_back_quiet(self):
        stored = self.stored()
        self.command.reset_mock()
        self.profile.return_value = "quiet"
        with self.assertRaisesRegex(ValueError, "own curves"):
            self.actuator.apply(BASE, (35, 40, 70), "quiet")
        self.assertTrue(self.actuator.apply(BASE, (35, 40, 70), "quiet", stored))
        receipt = self.path / "restore-quiet.json"
        self.assertEqual(fand.read_json(receipt), stored)
        self.assertFalse(self.actuator.receipt.exists(), "Performance's receipt is separate")
        self.assertEqual([self.argv(i)[3] for i in range(4)], ["quiet"] * 4)
        self.assertEqual(self.argv(3)[-2:], ["--enable-fan-curves", "true"])
        mid = dict(zip(fand.FANS, fand.build_curves(BASE, (35, 40, 70)).values()))["mid"]
        self.assertEqual(self.argv(2)[-1], ",".join(f"{t}c:{p}" for t, p in mid))
        # The stored curves were disabled: handing back only switches custom curves off again.
        self.assertTrue(self.actuator.restore_profile("quiet"))
        self.assertEqual(self.argv(4), ["/usr/bin/asusctl", "fan-curve", "--mod-profile", "quiet",
                                        "--enable-fan-curves", "false"])
        self.assertFalse(receipt.exists())

    def test_enabled_stored_curves_are_rewritten_with_their_flags(self):
        stored = self.stored()
        stored["enabled"]["mid"] = True
        self.command.reset_mock()
        self.profile.return_value = "balanced"
        self.actuator.apply(BASE, (80, 80, 80), "balanced", stored)
        self.command.reset_mock()
        self.assertTrue(self.actuator.restore_profile("balanced"))
        calls = [self.argv(i)[4:] for i in range(self.command.call_count)]
        self.assertEqual(calls[2], ["--fan", "mid", "--data", ",".join(f"{t}c:{p}" for t, p in stored["curves"]["mid"])])
        self.assertEqual(calls[3:], [["--fan", "cpu", "--enable-fan-curve", "false"],
                                     ["--fan", "gpu", "--enable-fan-curve", "false"],
                                     ["--fan", "mid", "--enable-fan-curve", "true"]])

    def test_receipt_waits_for_its_own_profile(self):
        stored = self.stored()
        self.profile.return_value = "quiet"
        self.actuator.apply(BASE, (35, 40, 70), "quiet", stored)
        self.command.reset_mock()
        self.profile.return_value = "performance"
        self.assertFalse(fand.Actuator().restore(), "Quiet can only be handed back while active")
        self.assertEqual(self.command.call_count, 0)
        self.assertEqual(fand.Actuator().pending(), ["quiet"])
        self.profile.return_value = "quiet"
        self.assertTrue(fand.Actuator().restore())
        self.assertEqual(fand.Actuator().pending(), [])

    def test_config_profiles(self):
        self.assertEqual(CFG["profiles"], ["performance", "balanced", "quiet"])
        for bad in (["turbo"], ["quiet", "quiet"], "quiet"):
            with patch.object(fand, "read_json", side_effect=[dict(CFG, profiles=bad)]):
                with self.assertRaisesRegex(ValueError, "profiles"):
                    fand.config()

    def run_loop(self, samples, cfg=CFG, drops=0):
        records = []
        original_write = fand.atomic_write
        def capture(path, text, *args, **kwargs):
            if path.name == "status.json":
                records.append(json.loads(text))
            original_write(path, text, *args, **kwargs)
        usb = dict(audio_active=True, devices=[dict(skipped=drops)], error=None)
        with contextlib.ExitStack() as stack:
            sensor = stack.enter_context(patch.object(fand, "Sensors")).return_value
            sensor.sample.side_effect = [*samples, RuntimeError("end of simulation")]
            stack.enter_context(patch.object(fand, "UsbMonitor")).return_value.snapshot.return_value = usb
            stack.enter_context(patch.object(fand, "config", return_value=cfg))
            stack.enter_context(patch.object(fand.signal, "signal"))
            stack.enter_context(patch.object(fand, "atomic_write", side_effect=capture))
            stack.enter_context(patch.object(fand, "read_mode", return_value="auto"))
            stack.enter_context(patch.object(threading.Event, "wait", return_value=False))
            stored = stack.enter_context(patch.object(fand, "read_stored", return_value=self.stored()))
            self.command.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "end of simulation"):
                fand.run_service(False, None)
        return records, stored

    def test_live_loop_protects_quiet_only_when_needed(self):
        self.profile.return_value = "quiet"
        idle = dict(cpu_w=8, gpu_w=12, gpu_c=45, cpu_c=50, board_c=50, cpu_rpm=2000, gpu_rpm=2000,
                    mid_rpm=2000, profile="quiet")
        records, stored = self.run_loop([idle] * 3)
        self.assertEqual(self.command.call_count, 0, "an idle Quiet profile is left alone")
        self.assertTrue(records[0]["controlled"] and records[0]["profiles"] == CFG["profiles"])
        stored.assert_not_called()
        gaming = dict(idle, gpu_w=54)
        records, stored = self.run_loop([gaming] * 3, drops=40)
        stored.assert_called_once_with("quiet")
        self.assertTrue(records[-1]["applied"] and records[-1]["floors"]["mid"] >= 70)
        self.assertTrue(all(c.args[0][3] == "quiet" for c in self.command.call_args_list[:4]))
        # The service stops while still raised: the finally block hands Quiet back exactly.
        self.assertEqual(self.argv(-1)[3:], ["quiet", "--enable-fan-curves", "false"])
        self.assertFalse((self.path / "restore-quiet.json").exists())

    def test_excluded_profile_is_never_touched(self):
        self.profile.return_value = "quiet"
        sample = dict(cpu_w=8, gpu_w=150, gpu_c=70, cpu_c=80, board_c=80, cpu_rpm=2000, gpu_rpm=2000,
                      mid_rpm=2000, profile="quiet")
        records, stored = self.run_loop([sample] * 3, cfg=dict(CFG, profiles=["performance"]), drops=40)
        self.assertEqual(self.command.call_count, 0)
        stored.assert_not_called()
        self.assertFalse(records[-1]["controlled"])
        self.assertEqual(records[-1]["floors"], dict(cpu=0, gpu=0, mid=0))


class ReplayTest(unittest.TestCase):
    def test_all_four_recordings(self):
        logs = sorted((ROOT / "data/logs").glob("1[0123]-*.csv"))
        self.assertEqual(len(logs), 4)
        for path in logs:
            with self.subTest(path=path.name):
                output = io.StringIO()
                with contextlib.redirect_stdout(output), patch.object(fand, "Sensors") as hardware:
                    self.assertEqual(fand.main(["--replay", str(path)]), 0)
                hardware.assert_not_called()
                rows = [json.loads(line) for line in output.getvalue().splitlines()]
                light = sum(tuple(r["floors"].values()) == (35,40,70) for r in rows)
                heavy = sum(tuple(r["floors"].values()) == (80,80,80) for r in rows)
                if path.name.startswith("10"):
                    self.assertGreater(light, len(rows) * 0.8)
                elif path.name.startswith("13"):
                    self.assertGreater(min(light, heavy), len(rows) / 3)
                else:
                    self.assertGreater(heavy, len(rows) * 0.9)

    def test_temperature_log_format_and_unavailable_gpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.csv"
            fand.atomic_write(path, "t,err_per_s,sen3,cpu,gpu_temp,gpu_w\n"
                              "23:59:59,40,70,65,65,75\n00:00:01,40,70,65,-1,-1\n")
            rows = list(fand.replay(path, CFG))
            self.assertEqual(tuple(rows[0]["floors"].values()), (35,40,70))
            self.assertEqual(tuple(rows[1]["floors"].values()), (60,60,80))


    def test_service_csv_replays_learning(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fand, "LOG", Path(tmp)):
            log = fand.SampleCsv()
            values = dict(cpu_w=20.5, gpu_w=18.0, gpu_c=48, cpu_c=60.0, board_c=50.0, profile="performance",
                          cpu_rpm=2100, gpu_rpm=2300, mid_rpm=2000)
            for i in range(60):
                # Skips in samples 20 and 21 only; one sample has no GPU reading.
                usb = dict(audio_active=i >= 10, devices=[dict(skipped=7 if i in (20, 21) else 0)])
                log.add(f"2026-11-25T12:{i // 30:02}:{i % 30 * 2:02}.000+00:00",
                        dict(values, gpu_w=None if i == 40 else 18.0), (0, 0, 0), usb)
            self.assertEqual(len(list(Path(tmp).glob("*.csv"))), 2)
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch.object(fand, "Sensors") as hardware:
                self.assertEqual(fand.main(["--replay", tmp]), 0)
            hardware.assert_not_called()
            one = list(fand.replay(sorted(Path(tmp).glob("*.csv"))[0], CFG))
        *rows, last = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual((len(rows), len(one)), (60, 30))
        boosts = [r for r in rows if r["event"]]
        self.assertEqual(len(boosts), 1)
        self.assertEqual(boosts[0], dict(t="12:00:42", gpu_w=18.0, smoothed_gpu_w=18.0, drops=7, cell="0|0", level=30,
                                         floors=dict(cpu=10, gpu=10, mid=20),
                                         event="USB drop boost; learned 0|0: level 0 -> 30 (drops)"))
        self.assertGreater(rows[40]["floors"]["mid"], rows[39]["floors"]["mid"] + 20,
                           "a missing GPU reading heads for the fallback")
        self.assertEqual(rows[-1]["cell"], "0|0")
        self.assertEqual(set(last), {"learned", "estimate"})
        cell = last["learned"]["cells"]["0|0"]
        self.assertEqual((cell["level"], cell["drops"], cell["tally"]["0"][1] > 0.99), (30, 1, True))
        self.assertEqual(last["estimate"], {"0|0": dict(estimate=15, proven=None, stream_h=0, evidence_drops=1)})


def cell_of(memory, key="0|0"):
    """The cell's level and its breaking point."""
    return memory.cells[key]["level"], memory.estimate(key)["estimate"]


class LearningTest(unittest.TestCase):
    """Auto mode's memory: situations (cells), an airflow level per cell, the evidence per level (clean
    streaming time and drops) and how the level follows it."""
    W, CAP = DEFAULTS["noise_weights"], DEFAULTS["learn_cap"]
    ONE_ROW = dict(DEFAULTS, table=[{"min_gpu_w": 0, "floors": [0, 0, 0]}])

    def test_spread_hand_computed_mixes(self):
        # Weights 1/1/2, noise ~ speed^5. From 0/0/0 the three rise together at first...
        self.assertEqual(fand.spread((0, 0, 0), 30, self.W, self.CAP), (10, 10, 10))
        self.assertEqual(fand.spread((0, 0, 0), 15, self.W, self.CAP), (5, 5, 5))
        # ...then the middle fan trails at about 2^(-1/4) = 0.84 of the others.
        self.assertEqual(fand.spread((0, 0, 0), 150, self.W, self.CAP), (55, 50, 45))
        self.assertEqual(fand.spread((0, 0, 0), 200, self.W, self.CAP), (70, 70, 60))
        # From 35/40/70 the CPU and GPU fans fill to 85 before the middle fan moves.
        self.assertEqual(fand.spread((35, 40, 70), 30, self.W, self.CAP), (55, 50, 70))
        self.assertEqual(fand.spread((35, 40, 70), 95, self.W, self.CAP), (85, 85, 70))
        self.assertEqual(fand.spread((35, 40, 70), 100, self.W, self.CAP), (85, 85, 75))

    def test_spread_never_below_the_row_capped_and_monotone(self):
        for row in ((0, 0, 0), (35, 40, 70), (60, 60, 75), (80, 80, 80), (20, 30, 45), (33, 41, 99)):
            for cap in ((100, 100, 100), (90, 90, 80), (50, 50, 50)):
                previous = fand.spread(row, 0, self.W, cap)
                self.assertEqual(previous, row)
                top = fand.cap_level(row, cap)
                for level in range(5, 320, 5):
                    floors = fand.spread(row, level, self.W, cap)
                    with self.subTest(row=row, cap=cap, level=level):
                        self.assertTrue(all(a >= b for a, b in zip(floors, previous)), "monotone")
                        self.assertTrue(all(f <= max(c, r) for f, c, r in zip(floors, cap, row)), "capped")
                        self.assertEqual(sum(floors) - sum(row), min(level, top))
                    previous = floors
        self.assertEqual(fand.cap_level((35, 40, 70), self.CAP), 155)
        self.assertEqual(fand.spread((0, 0, 0), 300, self.W, (100, 100, 60)), (100, 100, 60))

    def test_band_hysteresis(self):
        board = DEFAULTS["learn_board_bands_c"]
        seen, current = [], None
        for temp in (50, 54.9, 55, 53, 52.1, 52, 54, 66, 80, 73, 72, 61.9, 40):
            current = fand.band(temp, board, current, 3)
            seen.append(current)
        self.assertEqual(seen, [0, 0, 55, 55, 55, 0, 0, 65, 75, 75, 65, 55, 0])
        gpu = DEFAULTS["learn_gpu_bands_w"]
        self.assertEqual([fand.band(w, gpu, c, 5) for w, c in ((24.9, 0), (25, 0), (21, 25), (20, 25),
                                                               (150, 0), (136, 140), (100, 140))],
                         [0, 25, 25, 0, 140, 140, 50])
        self.assertEqual(fand.band(500, [], None, 5), 0)
        p = fand.Policy(CFG)
        for t, (watts, temp) in enumerate([(15, 50), (15, 56), (15, 53), (15, None), (15, 51), (80, 51)]):
            p.step(t * 100, watts, 10, board=temp)
        self.assertEqual(p.cell, "50|0", "the cell follows the smoothed GPU power")
        self.assertEqual(p.learning(600)["gpu_band"], [50, 110])
        self.assertEqual(p.learning(600)["board_band"], [0, 55])

    def run_clean(self, p, start, seconds, **changes):
        for t in range(start, start + seconds, 2):
            _, event = p.step(t, 15, 20, **dict(dict(active=True, traffic=True, board=50), **changes))
        return start + seconds, event

    def test_leftover_airflow_is_not_clean_time(self):
        memory = fand.Memory(DEFAULTS)
        memory.cells["0|0"] = fand.blank_cell(level=30)
        p = fand.Policy(DEFAULTS, memory)
        t, _ = self.run_clean(p, 0, 20, mode="preset:max")
        self.assertEqual(p.ramp.floors, (100, 100, 100))
        t, _ = self.run_clean(p, t, 20)
        self.assertGreater(min(p.ramp.floors), 15)
        self.assertEqual(memory.cells["0|0"]["clean_s"], 0, "still far above this cell's 10/10/10")
        t, _ = self.run_clean(p, t, 200)
        self.assertEqual(p.ramp.floors, (10, 10, 10))
        self.assertTrue(100 < memory.cells["0|0"]["clean_s"] < 200)
        # A stall in the sampling loop is not an hour of clean audio either.
        before = memory.cells["0|0"]["clean_s"]
        p.step(t + 5000, 15, 20, active=True, traffic=True, board=50)
        self.assertEqual(memory.cells["0|0"]["clean_s"], before + 10)
        self.assertEqual(list(memory.cells["0|0"]["tally"]), [30])
        self.assertAlmostEqual(memory.cells["0|0"]["tally"][30][0], before + 10, delta=0.5)

    def test_holds_at_the_breaking_point_and_retries_when_the_evidence_fades(self):
        cfg = dict(CFG, clean_s=100, learn_half_life_h=1)
        memory = fand.Memory(cfg)
        memory.cells["0|0"] = fand.blank_cell(level=60, tally={15: [0, 2]})
        p = fand.Policy(cfg, memory)
        t, _ = self.run_clean(p, 0, 110)
        self.assertEqual(cell_of(memory), (45, 30))
        # The full 5-point ramp down is excluded from the new level's clean time.
        t, _ = self.run_clean(p, t, 150)
        self.assertEqual(cell_of(memory), (30, 30))
        self.assertTrue(p.learning(t)["held"])
        self.assertEqual(p.learning(t)["bad"], 15)
        # Two drops must fade to 0.92 of one before level 15 counts as safe again: 1.12 half-lives.
        wait = p.learning(t)["next_down_s"]
        self.assertTrue(3600 < wait < 4000, wait)
        t, _ = self.run_clean(p, t, wait - 200)
        self.assertEqual(cell_of(memory), (30, 30), "no fixed timer: clean_s has passed 35 times over")
        t, _ = self.run_clean(p, t, 300)
        self.assertEqual(cell_of(memory), (15, 0), "the predicted wait was right to a minute or two")
        self.assertIn("learned 0|0: level 30 -> 15 (retry after 1 h clean)", memory.notes)
        # The retry fails: back up at once, and the drop is added to what is left of the old ones.
        t, event = self.run_clean(p, t, 4, drops=3)
        self.assertEqual(event, "USB drop boost")
        self.assertEqual(cell_of(memory), (45, 30))
        self.assertTrue(1.85 < memory.cells["0|0"]["tally"][15][1] < 1.95)
        t, _ = self.run_clean(p, t, 200)
        self.assertEqual(cell_of(memory), (30, 30))
        # This time it holds: 15 after the wait, and a clean_s later the table's floors again.
        t, _ = self.run_clean(p, t, p.learning(t)["next_down_s"] + 400)
        self.assertEqual(cell_of(memory), (0, 0))
        self.assertIn("learned 0|0: level 15 -> 0 (clean 2 min)", memory.notes)
        self.assertEqual(p.ramp.floors, (0, 0, 0))
        learning = p.learning(t)
        self.assertEqual((learning["held"], learning["next_down_s"], learning["bad"]), (False, None, None))
        before = memory.cells["0|0"]["level"], memory.cells["0|0"]["drops"]
        self.run_clean(p, t, 5000)
        self.assertEqual((memory.cells["0|0"]["level"], memory.cells["0|0"]["drops"]), before)


    def test_gamma_functions_against_known_values(self):
        # Exact forms: P(1/2, x) = erf(sqrt(x)), and for a whole a one minus a Poisson sum.
        for x in (0.01, 0.3, 1.4, 1.6, 3, 12, 40):
            self.assertAlmostEqual(fand.gamma_p(0.5, x), math.erf(math.sqrt(x)), places=11)
            for a in (1, 2, 5, 30):
                poisson = sum(math.exp(-x) * x ** k / math.factorial(k) for k in range(a))
                self.assertAlmostEqual(fand.gamma_p(a, x), 1 - poisson, places=11)
        self.assertEqual((fand.gamma_p(2, 0), fand.gamma_p(2, -1)), (0, 0))
        # Quantiles: half the chi-square table value for 2a degrees of freedom.
        for p, a, expected in ((0.9, 0.5, 1.352772), (0.9, 1, 2.302585), (0.9, 1.5, 3.125694), (0.5, 1, 0.693147),
                               (0.5, 0.5, 0.227468), (0.95, 5, 9.153519), (0.1, 5, 2.432591), (0.99, 10, 18.783117)):
            with self.subTest(p=p, a=a):
                self.assertAlmostEqual(fand.gamma_quantile(p, a), expected, places=5)
                self.assertAlmostEqual(fand.gamma_p(a, fand.gamma_quantile(p, a)), p, places=11)


    def test_one_level_is_safe_when_clean_hours_outweigh_its_drops(self):
        memory = fand.Memory(DEFAULTS)
        def safe(drops, hours, prior=DEFAULTS["learn_prior_h"]):
            return memory.safe(drops, hours * 3600, prior)
        # 90 % sure of under one drop per 8 h. The 90 % point of Gamma(0.5 + drops) times 8 h is the
        # time needed: 10.8 h without a drop, 25.0 h with one, 36.9 h with two. 24 h are given.
        self.assertEqual([safe(0, 0), safe(0.9, 0), safe(0.93, 0), safe(1, 0)], [True, True, False, False])
        self.assertEqual([safe(1, 0.9), safe(1, 1.1), safe(2, 12.8), safe(2, 13.1)], [False, True, False, True])
        # "Proven" gives no benefit of the doubt.
        self.assertEqual([safe(0, 10.7, 0), safe(0, 10.9, 0), safe(1, 24.9, 0), safe(1, 25.1, 0)],
                         [False, True, False, True])
        self.assertAlmostEqual(8 * fand.gamma_quantile(0.9, 2.5), 36.945, places=2)
        strict = fand.Memory(dict(DEFAULTS, learn_target_h=4, learn_prior_h=12))
        self.assertEqual([strict.safe(1, 0.4 * 3600, 12), strict.safe(1, 0.6 * 3600, 12)], [False, True])


    def test_breaking_point_is_monotone_in_the_level(self):
        hour = 3600
        memory = fand.Memory(DEFAULTS)
        def estimate(tally, level=0):
            memory.cells = {"0|0": fand.blank_cell(level=level, tally={k: list(v) for k, v in tally.items()})}
            memory.cache.clear()
            found = memory.estimate("0|0")
            return found["estimate"], found["proven"]
        self.assertEqual(memory.estimate("0|0"), dict(estimate=0, proven=None, stream_h=0, evidence_drops=0))
        self.assertEqual(estimate({0: [3 * hour, 0]}), (0, None))
        self.assertEqual(estimate({0: [11 * hour, 0]}), (0, 0))
        # One step above the highest level that dropped; untried levels above it count as fine.
        burst = {0: [0, 1], 30: [0, 1], 90: [0, 1]}
        self.assertEqual(estimate({**burst, 150: [5 * hour, 0]}), (105, None))
        self.assertEqual(estimate({**burst, 150: [11 * hour, 0]}), (105, 150))
        # An isolated drop is weighed against the clean time at that level...
        self.assertEqual(estimate({0: [0, 1]}), (15, None))
        self.assertEqual(estimate({0: [2 * hour, 1]}), (0, None))
        self.assertEqual(estimate({0: [26 * hour, 1]}), (0, 0))
        self.assertEqual(estimate({0: [26 * hour, 3]}), (0, None))
        self.assertEqual(estimate({0: [26 * hour, 4]}), (15, None))
        # ...and at the levels below it, which can only be worse: 60 is as safe as 45 has shown to be.
        self.assertEqual(estimate({45: [20 * hour, 0], 60: [0, 2]}), (0, 45))
        # Clean time above a level says nothing about it.
        self.assertEqual(estimate({60: [0, 2], 75: [20 * hour, 0]}), (75, 75))
        # A safe-looking level under a bad one does not make the bad one safe.
        self.assertEqual(estimate({15: [2 * hour, 0], 30: [0, 3]}), (45, None))
        # Every level below the breaking point is unsafe, whatever its own tally says.
        self.assertEqual(estimate({15: [30 * hour, 0], 30: [0, 9], 60: [2 * hour, 1]}), (45, None))
        # More drops never lower the estimate, more clean time never raises it.
        for drops in range(8):
            points = [estimate({30: [seconds * hour, drops]})[0] for seconds in (0, 5, 20, 50)]
            self.assertEqual(points, sorted(points, reverse=True))
            self.assertLessEqual(estimate({30: [20 * hour, drops]})[0], estimate({30: [20 * hour, drops + 1]})[0])


    def test_evidence_fades_with_streaming_time_in_the_cell(self):
        # (And in the hotter cells that inherit from it: see
        # test_inherited_level_fades_with_streaming_in_the_hotter_cell.)
        memory = fand.Memory(DEFAULTS)
        memory.cells["0|0"] = fand.blank_cell(level=45, tally={30: [7200, 4]})
        memory.cells["50|55"] = fand.blank_cell(level=45, tally={30: [7200, 4]})
        for _ in range(40 * 360):
            memory.clean("0|0", 10)
        tally = memory.cells["0|0"]["tally"]
        self.assertAlmostEqual(tally[30][0], 3600, delta=1)
        self.assertAlmostEqual(tally[30][1], 2, places=3)
        # The level's own time approaches half-life / ln 2 = 57.7 h however long it streams.
        self.assertAlmostEqual(tally[45][0] / 3600, 40 / math.log(2) / 2, places=1)
        self.assertEqual(memory.cells["50|55"]["tally"], {30: [7200, 4]},
                         "a situation that does not occur keeps its evidence")
        self.assertEqual((memory.cells["0|0"]["level"], memory.cells["0|0"]["clean_s"]), (45, 40 * 3600))
        # Faded levels are forgotten; the current one settles at half-life / ln 2 hours.
        fast = fand.Memory(dict(DEFAULTS, learn_half_life_h=1))
        fast.cells["0|0"] = fand.blank_cell(level=45, tally={30: [7200, 4]})
        for _ in range(60 * 360):
            fast.clean("0|0", 10)
        self.assertEqual(list(fast.cells["0|0"]["tally"]), [0])
        self.assertAlmostEqual(fast.cells["0|0"]["tally"][0][0] / 3600, 1 / math.log(2), places=2)


    def test_related_cells_share_evidence(self):
        hour = 3600
        memory = fand.Memory(DEFAULTS)
        def cells(**tallies):
            memory.cells = {key.replace("_", "|")[1:]: fand.blank_cell(tally=tally) for key, tally in tallies.items()}
            memory.cache.clear()
        # Clean hours with a hotter board at the same or less airflow count for the cooler cell too.
        cells(c0_0={105: [0, 1]})
        self.assertEqual(memory.estimate("0|0")["estimate"], 120)
        cells(c0_0={105: [0, 1]}, c0_65={105: [2 * hour, 0]})
        self.assertEqual(memory.estimate("0|0")["estimate"], 0)
        cells(c0_0={105: [0, 1]}, c0_65={90: [2 * hour, 0]})
        self.assertEqual(memory.estimate("0|0")["estimate"], 0)
        cells(c0_0={105: [0, 1]}, c0_65={120: [2 * hour, 0]})
        self.assertEqual(memory.estimate("0|0")["estimate"], 120, "more airflow there proves nothing here")
        cells(c0_55={105: [0, 1]}, c0_0={105: [2 * hour, 0]}, c25_65={105: [2 * hour, 0]})
        self.assertEqual(memory.estimate("0|55")["estimate"], 120, "nor do a cooler board or another GPU band")
        cells(c0_0={105: [0, 1]}, c0_65={105: [20 * hour, 9]})
        self.assertEqual(memory.estimate("0|0")["estimate"], 120, "the hotter cell's drops are not held against it")
        # A hotter board never needs less: cooler cells' breaking points are the floor of hotter ones.
        cells(c0_0={105: [0, 2]}, c0_55={30: [0, 2]}, c25_0={60: [0, 2]})
        self.assertEqual([memory.level(k) for k in ("0|0", "0|55", "0|65", "0|75", "25|55", "50|0")],
                         [0, 120, 120, 120, 75, 0])
        self.assertEqual((memory.inherited("0|55"), memory.floor("0|55"), memory.wait("0|55")), (120, 120, None))
        self.assertEqual(memory.estimate("0|55")["estimate"], 45, "its own estimate stays its own")
        # A drop there raises that cell alone, and it comes back to the inherited floor, not below.
        memory.rise("0|65", 0, 300)
        self.assertEqual([memory.level(k) for k in ("0|0", "0|55", "0|65", "0|75")], [0, 120, 150, 135])
        self.assertEqual(memory.cells["0|65"]["tally"], {120: [0, 1]})
        for _ in range(12 * 360):
            memory.clean("0|65", 10)
        self.assertEqual((memory.level("0|65"), memory.estimate("0|65")["estimate"]), (120, 0))
        self.assertEqual([n.split(": ")[1] for n in memory.notes],
                         ["level 120 -> 150 (drops)", "level 150 -> 135 (clean 60 min)",
                          "level 135 -> 120 (retry after 4 h clean)"])

    def test_first_boost_step_and_slow_repeat(self):
        p = fand.Policy(CFG)
        t, event = self.run_clean(p, 0, 4, drops=3)
        self.assertEqual((event, cell_of(p.memory)), ("USB drop boost", (30, 15)))
        t, event = self.run_clean(p, 700, 4, drops=3)
        self.assertEqual(cell_of(p.memory), (60, 45), "over ten minutes later: a single step")
        self.assertEqual(p.memory.cells["0|0"]["tally"], {0: [0, 1], 30: [0, 1]})
        self.assertIsNotNone(p.memory.cells["0|0"]["last_drop"])
        # A drop while the fans are still on their way up belongs to the airflow they had reached.
        slow = fand.Policy(dict(CFG, max_up_step=5))
        slow.memory.cells["0|0"] = fand.blank_cell(level=90)
        t, event = self.run_clean(slow, 0, 4, drops=3)
        self.assertEqual((event, slow.ramp.floors), ("USB drop boost", (10, 10, 10)))
        self.assertEqual(slow.memory.cells["0|0"]["tally"], {15: [0, 1]})
        self.assertEqual(cell_of(slow.memory), (120, 30))
        # Without the board reading the boost still happens, but nothing is learned.
        p = fand.Policy(CFG)
        t, event = self.run_clean(p, 0, 4, drops=3, board=None)
        self.assertEqual((event, p.ramp.floors, p.memory.cells), ("USB drop boost", (10, 10, 20), {}))
        self.assertEqual(p.last_boost["level"], (0, 0))

    def test_memory_load_tolerates_anything(self):
        table = DEFAULTS["table"]
        good = dict(level=45, clean_s=1260.4, drops=4, last_drop="2026-11-25T20:00:00+00:00",
                    tally={"30": [0, 2.5], "45": [1260.44, 0]})
        raw = dict(version=3, table=table, cells={
            "0|0": good, "25|55": dict(level=30), "140|75": dict(level=7), "50|0": dict(level="30"),
            "50|55": dict(level=30, tally={"35": [-1, 0]}), "50|65": [30],
            "50|75": dict(level=30, clean_s=float("inf")),
            "110|0": dict(level=30, extra=1), "110|55": dict(tally={"15": [0, 1]}), "110|65": dict(level=True),
            "999|0": dict(level=30), "junk": dict(level=30), "0|55": dict(level=305),
            "0|65": dict(tally={"7": [1, 1]}), "0|75": dict(tally={"15": [1]}), "25|0": dict(tally=[1]),
            "25|65": dict(level=30, bad=15), "25|75": dict(tally={"15.0": [5, 0]}),
            "140|0": dict(tally={"15": [True, 0]}),
            "140|55": dict(tally={str(k): [9, 0] for k in range(0, 300, 5)}), "140|65": dict(drops=-1),
            "110|75": dict(tally={"15": [0, 1e5]})})
        memory = fand.Memory.load(json.loads(json.dumps(raw).replace("Infinity", "1e999")), DEFAULTS)
        self.assertFalse(memory.unreadable or memory.urgent)
        self.assertEqual(set(memory.cells), {"0|0", "25|55", "110|55"})
        self.assertEqual(memory.cells["0|0"], dict(good, tally={30: [0, 2.5], 45: [1260.44, 0]}))
        self.assertEqual(memory.dump()["cells"]["0|0"],
                         dict(good, clean_s=1260, tally={"30": [0, 2.5], "45": [1260.4, 0]}))
        self.assertEqual(fand.Memory.load(memory.dump(), DEFAULTS).dump(), memory.dump())
        self.assertEqual((memory.dump()["version"], memory.dump()["table"]), (3, table))
        for junk in (None, [], [1], "x", 5, {}, {"version": 4}, {"version": 1}, {"version": "3"}, {"version": True},
                     {"version": 3.0, "cells": {"0|0": good}}):
            with self.subTest(junk=junk):
                empty = fand.Memory.load(junk, DEFAULTS)
                self.assertTrue(empty.unreadable)
                self.assertEqual(empty.cells, {})
        for cells in (None, [], "0|0", 5):
            partial = fand.Memory.load(dict(version=3, table="?", cells=cells), DEFAULTS)
            self.assertEqual((partial.unreadable, partial.cells), (False, {}))
        # Bounded: at most twelve levels per cell, the ones with the most drops (then time) and the
        # cell's own level; faded leftovers go first.
        many = {str(5 * i): [100 + i, i % 3] for i in range(30)}
        big = fand.Memory.load(dict(version=3, cells={"0|0": dict(level=0, tally=dict(many, **{"295": [0.4, 0.001]}))}),
                               DEFAULTS).cells["0|0"]["tally"]
        self.assertEqual(sorted(big), [0, 10, 25, 40, 55, 70, 85, 100, 115, 130, 140, 145])
        text = json.dumps(fand.Memory.load(dict(version=3, cells={
            key: dict(level=295, clean_s=1e9 - 1, drops=10 ** 9, last_drop="2026-11-25T20:00:00+00:00",
                      tally={str(5 * i): [1e9 - 0.1, 1e4 - 0.0001] for i in range(40)})
            for key in fand.Memory(DEFAULTS).keys()}), DEFAULTS).dump())
        self.assertLess(len(text), 16000, "20 cells, 12 levels each")


    def test_memory_migrates_version_2(self):
        raw = dict(version=2, table=DEFAULTS["table"], cells={
            "0|0": dict(level=120, bad=105, clean_s=5000, probe_n=1, probed=True, drops=4,
                        last_drop="2026-11-25T20:00:00+00:00"),
            "25|55": dict(level=30), "110|55": dict(bad=15), "50|0": dict(level=30, bad=-5),
            "50|55": dict(level=30, tally={}), "50|65": dict(level=45, bad=30, probed="x"),
            "140|0": dict(level=45, bad=30, clean_s=40), "140|55": dict(probe_n=-1)})
        memory = fand.Memory.load(raw, DEFAULTS)
        self.assertFalse(memory.unreadable)
        self.assertTrue(memory.urgent, "rewritten in the new format at once")
        self.assertEqual(set(memory.cells), {"0|0", "25|55", "110|55", "140|0"})
        # The clean time stays at the level; `bad` becomes a drop there, plus one per failed probe.
        self.assertEqual(memory.cells["0|0"], dict(level=120, clean_s=5000, drops=4, tally={120: [5000, 0], 105: [0, 2]},
                                                   last_drop="2026-11-25T20:00:00+00:00"))
        self.assertEqual(memory.cells["140|0"]["tally"], {45: [40, 0], 30: [0, 1]})
        # Behaviour continues: the same level, held one step above `bad`, the level below tried later.
        self.assertEqual([cell_of(memory, key) for key in ("0|0", "25|55", "110|55", "140|0")],
                         [(120, 120), (30, 0), (0, 30), (45, 45)])
        self.assertTrue(4 * 3600 < memory.wait("140|0") < 6 * 3600, "about 5 h after a first drop")
        self.assertTrue(40 * 3600 < memory.wait("0|0") < 48 * 3600, "about 45 h after a failed probe")
        self.assertEqual(memory.dump()["version"], 3)
        again = fand.Memory.load(json.loads(json.dumps(memory.dump())), DEFAULTS)
        self.assertEqual((again.dump(), again.urgent), (memory.dump(), False))
        self.assertEqual(fand.Memory.load(dict(version=2, cells={}), DEFAULTS).urgent, False)

    def test_memory_migrates_old_margins(self):
        memory = fand.Memory.load({"margins": {"0": 0, "50": 5, "110": 2.5, "140": 20}}, DEFAULTS)
        self.assertFalse(memory.unreadable)
        levels = {k: c["level"] for k, c in memory.cells.items()}
        self.assertEqual(len(levels), 12)
        self.assertEqual({levels[f"{g}|{b}"] for b in (0, 55, 65, 75) for g in (50,)}, {15})
        self.assertEqual((levels["110|0"], levels["140|75"]), (10, 60))
        self.assertTrue(all(c["tally"] == {} for c in memory.cells.values()))
        self.assertTrue(memory.urgent, "rewritten in the new format at once")
        # A one-row table: its margin covers every GPU band.
        one = fand.Memory.load({"margins": {"0": 10}}, self.ONE_ROW)
        self.assertEqual({c["level"] for c in one.cells.values()}, {30})
        self.assertEqual(len(one.cells), 20)
        for margins in (None, [], "x", {"50": "5"}, {"50": 99}, {"50": True}, {"75": 5}, {"0": 0}):
            with self.subTest(margins=margins):
                self.assertEqual(fand.Memory.load({"margins": margins}, DEFAULTS).cells, {})

    def test_table_change_rebases_levels_to_the_same_floors(self):
        old = [{"min_gpu_w": 0, "floors": [0, 0, 0]}, {"min_gpu_w": 50, "floors": [35, 40, 70]}]
        raw = dict(version=2, table=old, cells={
            "0|0": dict(level=60, bad=30, clean_s=500), "25|0": dict(level=15),
            "50|0": dict(level=30, bad=0), "140|0": dict(level=30)})
        new = [{"min_gpu_w": 0, "floors": [10, 10, 30]}, {"min_gpu_w": 50, "floors": [35, 40, 70]},
               {"min_gpu_w": 140, "floors": [80, 80, 80]}]
        cfg = dict(DEFAULTS, table=new)
        memory = fand.Memory.load(raw, cfg)
        # 60 over 0/0/0 was 20/20/20: 10/10/30 needs 20 more for that. Its bad 10/10/10 is below the row.
        self.assertEqual(cell_of(memory), (20, 0))
        self.assertEqual(memory.cells["0|0"]["clean_s"], 0)
        self.assertEqual(cell_of(memory, "25|0"), (0, 0), "5/5/5 is already covered")
        self.assertEqual(cell_of(memory, "50|0"), (30, 15), "an unchanged row keeps its cell")
        self.assertEqual(cell_of(memory, "140|0"), (0, 0), "55/50/70 is below the new 80/80/80")
        self.assertTrue(memory.urgent)
        for key, c in fand.Memory.load(raw, dict(DEFAULTS, table=old)).cells.items():
            want = fand.spread(fand.row_for(old, float(key.split("|")[0]))["floors"], c["level"], self.W, self.CAP)
            got = fand.spread(fand.row_for(new, float(key.split("|")[0]))["floors"], memory.cells[key]["level"],
                              self.W, self.CAP)
            self.assertTrue(all(a >= b for a, b in zip(got, want)), key)
        # A lower table keeps the learned floors by raising the level.
        lower = fand.Memory.load(dict(raw, table=new, cells={"140|0": dict(level=0, bad=None, drops=1)}),
                                 dict(DEFAULTS, table=old))
        level = cell_of(lower, "140|0")[0]
        self.assertEqual(fand.spread((35, 40, 70), level, self.W, self.CAP), (90, 90, 80))
        self.assertLess(fand.spread((35, 40, 70), level - 5, self.W, self.CAP)[2], 80, "and it is the smallest")
        # The evidence moves with the floors: clean time to the level that gives at least the old
        # floors, drops to the highest level that gives no more; drops below the new row are dropped.
        tallied = fand.Memory.load(dict(version=3, table=old, cells={"0|0": dict(
            level=60, clean_s=700, tally={"30": [100, 3], "60": [900, 0], "105": [50, 1]})}), cfg).cells["0|0"]
        self.assertEqual(tallied, fand.blank_cell(level=20, tally={0: [100, 0], 20: [900, 0], 55: [50, 1]}))
        self.assertEqual(fand.spread((0, 0, 0), 105, self.W, self.CAP), fand.spread((10, 10, 30), 55, self.W, self.CAP))

    def test_drop_report_has_every_field(self):
        p = fand.Policy(CFG)
        values = dict(cpu_w=31.04, gpu_w=18.23, gpu_c=48, cpu_c=61.0, board_c=53.5, profile="performance",
                      cpu_rpm=2100, gpu_rpm=2300, mid_rpm=None)
        for t in (0, 1240, 1242):
            _, event = p.step(t, values["gpu_w"], values["cpu_w"], active=True, traffic=True,
                              drops=12 if t else 0, board=values["board_c"])
        self.assertEqual(event, "USB drop boost")
        board = dict(dict.fromkeys(sensors.BOARD_TEMPS), dimm_a_c=52.5, ssd1_c=41.9)
        io = dict(disk={"nvme0n1": [812.04, 3.0], "nvme1n1": [0.0, None]}, net={"wlan0": [1.21, 0.3]},
                  disk_read_mbps=812.04, disk_write_mbps=3.0, net_rx_mbps=1.21, net_tx_mbps=0.3)
        history = dict(disk_1m_mbps=(0.04, 2.5), disk_15m_mbps=(91.47, 30.0), board_15m_c=(51, 56.5),
                       profile_s=612.3)
        self.assertEqual(
            fand.drop_report(values, board, p.last_boost, io, history),
            "drop conditions: cell=0|0 in_cell_s=1242 drops=12 gpu_w=18.2 smoothed_gpu_w=18.2 cpu_w=31 "
            "board_c=53.5 cpu_c=61 gpu_c=48 rpm=2100/2300/- floors=0/0/0 level=0->30 bad=0 "
            "target=10/10/10 estimate=15 proven=- evidence=1/0h profile=performance "
            "dimm_a_c=52.5 dimm_b_c=- lan_c=- ssd1_c=41.9 ssd2_c=- wifi_c=- "
            "disk_mbps=nvme0n1:812/3,nvme1n1:0/- net_mbps=1.2/0.3 "
            "disk_1m_mbps=0/2.5 disk_15m_mbps=91.5/30 board_15m_c=51/56.5 profile_s=612.3 "
            "window_samples=2 window_s=2 window_skipped=24")
        report = fand.drop_report({}, {}, p.last_boost)
        self.assertIn("profile=- ", report)
        self.assertTrue(report.endswith(" disk_mbps=- net_mbps=-/- disk_1m_mbps=-/- disk_15m_mbps=-/- "
                                        "board_15m_c=- profile_s=- window_samples=2 window_s=2 window_skipped=24"),
                        "no I/O reading yet")
        # Still one "key=value" per space-separated field.
        self.assertTrue(all("=" in field for field in report.removeprefix("drop conditions: ").split(" ")))

    def plant(self, policy, start, seconds, limit=110, gpu=15, board=50, audio_from=0, step=2, log=None):
        """A fake chipset: packets drop while the three floors together are under `limit`. `log`
        collects the boost times. Long runs sample every 10 s (`step`) to stay quick."""
        boosts = dropped = 0
        for t in range(start, start + seconds, step):
            active = t >= audio_from
            drops = 40 if active and sum(policy.ramp.floors) < limit else 0
            _, event = policy.step(t, gpu, 20, active=active, traffic=active, drops=drops, board=board)
            boosts += event is not None
            dropped += bool(drops)
            if event and log is not None:
                log.append(t)
        return boosts, dropped

    def test_scenario_2026_11_25_desktop_drops_stop_and_stay_stopped(self):
        # Desktop use, cool board, a table that asks for nothing: the rules before 0.9 added at most 20
        # points per fan and were back at zero after 2.5 clean hours, so the crackle returned every evening.
        p = fand.Policy(self.ONE_ROW)
        boosts, dropped = self.plant(p, 0, 600)
        self.assertEqual(boosts, 4, "0 -> 30 -> 90 -> 150, a step at most every RISE_PACE_S")
        self.assertLess(dropped, 12)
        self.assertEqual(cell_of(p.memory), (150, 15), "one incident: only level 0 is known to drop")
        self.assertEqual({k: round(v[1], 2) for k, v in p.memory.cells["0|0"]["tally"].items() if v[1]}, {0: 1})
        self.assertGreaterEqual(sum(p.ramp.floors), 110)
        self.assertEqual(self.plant(p, 600, 9000), (0, 0), "2.5 clean hours")
        self.assertEqual(cell_of(p.memory), (120, 15), "it steps down hourly towards the edge")
        # The following day of streaming: it finds the edge once (105 drops), tries it once more about
        # five hours later and then holds one step above it.
        log = []
        boosts, dropped = self.plant(p, 9600, 86400, log=log)
        self.assertEqual((boosts, [round(t / 3600, 1) for t in log]), (2, [3.1, 7.9]))
        self.assertLessEqual(dropped, 4)
        self.assertEqual(cell_of(p.memory), (120, 120), "one step above the level that dropped")
        estimate = p.memory.estimate("0|0")
        self.assertEqual(estimate["proven"], 120, "and by now clean hours alone show that 120 is safe")
        self.assertTrue(18 < estimate["stream_h"] < 24 and 1.9 < estimate["evidence_drops"] < 2.5, estimate)
        self.assertTrue(20 * 3600 < p.memory.wait("0|0") < 30 * 3600, "the next try of 105 is a day of audio away")
        self.memory = p.memory

    def test_scenario_2026_11_30_restart_keeps_what_was_learned(self):
        self.test_scenario_2026_11_25_desktop_drops_stop_and_stay_stopped()
        state = json.loads(json.dumps(self.memory.dump()))
        self.assertEqual(sorted(map(int, state["cells"]["0|0"]["tally"])), [0, 105, 120, 135, 150])
        # The restarted service also has the full table: the cell keeps its floors.
        memory = fand.Memory.load(state, DEFAULTS)
        p = fand.Policy(DEFAULTS, memory)
        self.assertEqual(self.plant(p, 0, 3600, audio_from=10), (0, 0), "an hour without a drop")
        self.assertEqual(p.ramp.floors, fand.spread((0, 0, 0), 120, self.W, self.CAP))
        self.assertEqual(cell_of(memory), (120, 120))
        self.assertGreater(memory.cells["0|0"]["clean_s"], state["cells"]["0|0"]["clean_s"] + 3500,
                           "clean time carries over a restart")
        self.assertGreater(memory.cells["0|0"]["tally"][120][0], state["cells"]["0|0"]["tally"]["120"][0] + 2000)
        # A heavy game is another situation: the table's floors, nothing added.
        heavy = fand.Policy(DEFAULTS, fand.Memory.load(state, DEFAULTS))
        for t in range(0, 600, 2):
            floors, _ = heavy.step(t, 150, 40, active=True, traffic=True, board=80)
        self.assertEqual((heavy.cell, floors), ("140|75", (80, 80, 80)))
        self.assertEqual(cell_of(heavy.memory, "140|75"), (0, 0))

    def test_precooling_uses_a_rising_board_and_repeated_failures_in_the_next_band(self):
        def approach(failures, *, active=True, rise=True, gap=False):
            p = fand.Policy(DEFAULTS)
            p.memory.cells["25|55"] = fand.blank_cell(level=90, tally={45: [0, failures]})
            for t in range(0, 32, 2):
                board = 51 + t / 10 if rise else 54
                p.step(t, 35, 12, board=board, active=active, traffic=active, reliable=not (gap and t == 20))
            return p
        for p in (approach(1), approach(2, active=False), approach(2, rise=False), approach(2, gap=True)):
            self.assertEqual((p.precool, p.ramp.floors), (0, fand.ZERO))
        p = approach(2)
        self.assertEqual((p.cell, p.learning(30)["precool"], p.ramp.floors), ("25|0", 30, (10, 10, 10)))
        self.assertEqual(p.memory.level("25|0"), 0, "nothing permanently learned from the forecast")
        clean = p.memory.cells["25|0"]["clean_s"]
        for t in range(32, 70, 2):
            p.step(t, 35, 12, board=54, active=True, traffic=True)
        self.assertEqual(p.precool, 0, "the predicted rise did not materialize")
        self.assertEqual(p.memory.cells["25|0"]["clean_s"], clean, "the extra airflow is not evidence")
        for t in range(70, 200, 2):
            p.step(t, 35, 12, board=54, active=True, traffic=True)
        self.assertEqual(p.ramp.floors, fand.ZERO)
        self.assertGreater(p.memory.cells["25|0"]["clean_s"], clean)

    def test_learned_head_start_can_cover_fan_spin_up(self):
        # Synthetic plant: a 6 s delay between requesting airflow and getting it.
        # Level 15 is needed from 55 C. A cold start reaches it only after crossing.
        for failures, expected in [(1, 3), (2, 0)]:
            p = fand.Policy(DEFAULTS)
            p.memory.cells["25|55"] = fand.blank_cell(level=15, tally={0: [0, failures]})
            requests = []
            missed = 0
            for t in range(0, 62, 2):
                temp = 51 + t / 10
                loss = temp >= 55 and requests[-3] < 15
                missed += loss
                floors, _ = p.step(t, 35, 12, board=temp, active=True, traffic=True, drops=9 if loss else 0)
                requests.append(sum(floors))
            self.assertEqual(missed, expected)

    def test_return_to_a_quieter_level_needs_direct_evidence_and_an_isolated_boost(self):
        def boosted(hours):
            p = fand.Policy(DEFAULTS)
            p.memory.cells["0|0"] = fand.blank_cell(tally={0: [hours * 3600, 0]})
            self.run_clean(p, 0, 4, drops=8)
            return p
        p = boosted(26)
        self.assertEqual(p.learning(4)["next_down_s"], 900)
        self.run_clean(p, 4, 1000)
        self.assertEqual(p.memory.level("0|0"), 15)
        self.run_clean(p, 1004, 1000)
        self.assertEqual(p.memory.level("0|0"), 0)
        self.assertEqual(boosted(24).memory.wait("0|0"), 3600, "24 prior hours must not qualify")
        for seconds in (2, 4):
            p = boosted(40)
            self.run_clean(p, 4, seconds, drops=8)
            self.assertEqual(p.memory.wait("0|0"), 3600, "even one more bad sample cancels fast recovery")

    def test_no_clean_credit_during_a_ramp_or_unreliable_control(self):
        p = fand.Policy(DEFAULTS)
        p.step(0, 15, 12, board=50, active=True, traffic=True)
        p.ramp.floors = (5, 5, 5)
        p.step(2, 15, 12, board=50, active=True, traffic=True)
        p.ramp.floors = fand.ZERO
        p.step(4, 15, 12, board=50, active=True, traffic=True, reliable=False)
        self.assertFalse(p.memory.cells)
        _, event = p.step(6, 15, 12, board=50, active=True, traffic=True, reliable=False, drops=300)
        self.assertEqual(event, "USB drop boost")
        self.assertFalse(p.memory.cells, "keep the emergency response without training on unreliable inputs")

    def test_scenario_isolated_drop_after_many_clean_hours(self):
        hour = 3600
        p = fand.Policy(self.ONE_ROW)
        self.assertEqual(self.plant(p, 0, 40 * hour, limit=0, step=10), (0, 0))
        self.assertEqual(self.plant(p, 40 * hour, 4, limit=999)[0], 1)
        self.assertEqual(cell_of(p.memory), (30, 0), "up at once, but one drop in 40 h does not make level 0 bad")
        self.assertEqual(self.plant(p, 40 * hour + 4, 2 * hour + 300, limit=0, step=10), (0, 0))
        self.assertEqual((cell_of(p.memory), p.ramp.floors), ((0, 0), (0, 0, 0)), "back at the proven baseline")
        # The same at a learned level: the cell holds 120 above a 105 that dropped twice.
        p = fand.Policy(self.ONE_ROW)
        self.plant(p, 0, 30 * hour, step=10)
        self.assertEqual(cell_of(p.memory), (120, 120))
        self.assertEqual(self.plant(p, 30 * hour, 4, limit=999)[0], 1)
        self.assertEqual(cell_of(p.memory), (150, 120))
        self.assertEqual(self.plant(p, 30 * hour + 4, 2 * hour + 300, step=10), (0, 0))
        self.assertEqual(cell_of(p.memory), (120, 120))

    def test_scenario_a_bad_level_is_retried_less_and_less_often(self):
        # 105 points always drop. It is tried at 3 h (first time down), 4.8 h later, then about every
        # 42 h: each failure adds a drop, and what is left of them must fade to under one before the
        # next try. Fading also bounds the wait at about one half-life, a fifth of the target drop rate.
        hour = 3600
        p = fand.Policy(self.ONE_ROW)
        log = []
        boosts, _ = self.plant(p, 0, 200 * hour, step=10, log=log)
        tries = [t for t in log if t > 600]
        self.assertEqual(len(tries), 6)
        for at, expected in zip(tries, (3.1, 7.9, 50.4, 92.9, 135.3, 177.8)):
            self.assertAlmostEqual(at / hour, expected, delta=0.1)
        self.assertEqual(boosts, 3 + len(tries), "each try costs one boost")
        gaps = [(b - a) / hour for a, b in zip(tries, tries[1:])]
        self.assertTrue(all(b > a - 0.1 for a, b in zip(gaps, gaps[1:])), gaps)
        self.assertTrue(4 < gaps[0] < 6 and all(41 < gap < 44 for gap in gaps[1:]), gaps)
        self.assertEqual(cell_of(p.memory), (120, 120), "one step above it")
        self.assertEqual(p.memory.cells["0|0"]["drops"], 9)
        tally = p.memory.cells["0|0"]["tally"]
        self.assertLess(tally[0][1], 0.04, "the first burst has faded away")
        self.assertTrue(0.92 < tally[105][1] < 1.93 and tally[120][0] > 50 * hour, tally)

    def test_scenario_conditions_improve(self):
        # The threshold falls from 110 to 40 points. Nothing shows it until the next try of 105, at
        # most one retry interval (42 h) away; then the level comes down by a step per clean hour.
        hour = 3600
        p = fand.Policy(self.ONE_ROW)
        self.plant(p, 0, 60 * hour, step=10)
        self.assertEqual(cell_of(p.memory), (120, 120))
        t = 60 * hour
        while p.memory.cells["0|0"]["level"] > 45:
            self.assertEqual(self.plant(p, t, hour, limit=40, step=10), (0, 0))
            t += hour
        self.assertEqual((t - 60 * hour) // hour, 37, "here 33 h to the try, 4 h for the steps; never over 47 h")
        # 30 is below the new threshold: found once, tried again later, and 45 holds.
        log = []
        boosts, _ = self.plant(p, t, 30 * hour, limit=40, step=10, log=log)
        self.assertEqual(len(log), 2)
        for at, expected in zip(log, (37.9, 42.7)):
            self.assertAlmostEqual(at / hour - 60, expected, delta=0.1)
        self.assertEqual(cell_of(p.memory), (45, 45))

    def test_scenario_conditions_get_worse(self):
        hour = 3600
        p = fand.Policy(self.ONE_ROW)
        self.plant(p, 0, 20 * hour, step=10)
        self.assertEqual(cell_of(p.memory), (120, 120))
        boosts, dropped = self.plant(p, 20 * hour, 120, limit=170)
        self.assertEqual((boosts, p.memory.cells["0|0"]["level"]), (3, 210), "120 -> 150 -> 210 within half a minute")
        self.assertLess(dropped, 8)
        self.assertGreaterEqual(sum(p.ramp.floors), 170)
        boosts, _ = self.plant(p, 20 * hour + 120, 12 * hour, limit=170, step=10)
        self.assertEqual((boosts, cell_of(p.memory)), (2, (180, 180)), "and it settles one step above the new edge")

    def test_scenario_hotter_board_starts_from_the_cooler_cells_level(self):
        hour = 3600
        memory = fand.Memory(self.ONE_ROW)
        memory.cells["0|0"] = fand.blank_cell(level=120, tally={105: [0, 2], 120: [20 * hour, 0]})
        p = fand.Policy(self.ONE_ROW, memory)
        self.assertEqual(self.plant(p, 0, 2 * hour, board=60, audio_from=20), (0, 0), "no drop to learn it again")
        self.assertEqual((p.cell, p.ramp.floors), ("0|55", fand.spread((0, 0, 0), 120, self.W, self.CAP)))
        learning = p.learning(2 * hour)
        self.assertEqual((learning["level"], learning["inherited"], learning["estimate"], learning["next_down_s"]),
                         (120, 120, 120, None))
        self.assertEqual((learning["held"], learning["bad"], learning["cells"]["0|55"]["estimate"]), (True, 105, 0))
        own = memory.cells["0|55"]
        self.assertEqual((own["level"], list(own["tally"])), (0, [120]), "nothing of its own but clean time at 120")
        # Other GPU bands and cooler boards inherit nothing.
        self.assertEqual([memory.level(k) for k in ("0|65", "0|75", "25|0", "25|55")], [120, 120, 0, 0])
        memory.cells = {"0|55": memory.cells["0|0"]}
        memory.cache.clear()
        self.assertEqual([memory.level(k) for k in ("0|0", "0|55", "0|65")], [0, 120, 120])


class ReviewFixesTest(unittest.TestCase):
    """Regressions from the 2026-11-17 review: start-up fallback, reader, stream warm-up, config."""

    def idle(self, **missing):
        values = dict(cpu_w=8.0, gpu_w=15.0, gpu_c=45, cpu_c=52.0, board_c=50.0,
                      cpu_rpm=2100, gpu_rpm=2500, mid_rpm=3100, profile="performance")
        values.update(missing)
        return values

    def test_startup_gap_does_not_force_fallback(self):
        # First sample after a start: RAPL has no delta and usbmon is still starting.
        gaps, policy = fand.Gaps(), fand.Policy(CFG)
        gpu, degraded = gaps.update(self.idle(cpu_w=None))
        self.assertFalse(degraded)
        self.assertEqual(policy.step(0, gpu, None, degraded=degraded)[0], (0, 0, 0))
        for t in range(2, 400, 2):
            gpu, degraded = gaps.update(self.idle())
            self.assertEqual(policy.step(t, gpu, 8.0, degraded=degraded)[0], (0, 0, 0))

    def test_rapl_and_usbmon_never_degrade(self):
        gaps = fand.Gaps()
        for _ in range(10):
            self.assertFalse(gaps.update(self.idle(cpu_w=None))[1])

    def test_short_gpu_gap_holds_last_value_then_falls_back(self):
        gaps = fand.Gaps()
        self.assertEqual(gaps.update(self.idle(gpu_w=120.0)), (120.0, False))
        self.assertEqual(gaps.update(self.idle(gpu_w=None)), (120.0, False))
        self.assertEqual(gaps.update(self.idle(gpu_w=None)), (120.0, False))
        self.assertEqual(gaps.update(self.idle(gpu_w=None)), (None, True))
        self.assertEqual(gaps.update(self.idle(gpu_w=130.0)), (130.0, False))

    def test_persistent_missing_temperature_degrades(self):
        gaps = fand.Gaps()
        results = [gaps.update(self.idle(board_c=None))[1] for _ in range(4)]
        self.assertEqual(results, [False, False, True, True])
        self.assertFalse(gaps.update(self.idle())[1])

    def test_stream_warmup_skips_are_separated(self):
        counts = sensors.UsbCounts()
        dev = (1, 12)
        counts.add((dev, 1_000_000, 8, 3), 0)       # stream starts: skip inside warm-up
        counts.add((dev, 1_900_000, 8, 2), 0)       # still inside the first second
        counts.add((dev, 2_100_000, 8, 4), 0)       # after warm-up: a real skip
        interval, warmup = counts.take()
        self.assertEqual(interval[dev][:2], [24, 9])
        self.assertEqual(warmup[dev], 5)
        counts.add((dev, 5_000_000, 8, 1), 0)       # 2.9 s gap: a new stream, warm-up again
        self.assertEqual(counts.take()[1][dev], 1)
        counts.add((dev, 5_500_000, 8, 0), 0)
        counts.add((dev, 6_200_000, 8, 2), 0)       # 1.2 s into the stream: counted
        self.assertEqual(counts.take()[1].get(dev, 0), 0)

    def test_policy_ignores_warmup_skips_in_snapshot(self):
        u = sensors.UsbMonitor(threading.Event())
        u.error, u.sample_at = None, 0
        u.counts.add(((1, 12), 1_000_000, 8, 4), 1)
        with patch.object(sensors, "usb_names", return_value={}):
            device = u.snapshot(2)["devices"][0]
        self.assertEqual((device["skipped"], device["warmup_skipped"]), (4, 4))

    def test_reader_blocks_and_counts_from_a_stream(self):
        lines = [
            "aa 1000000 S Zo:1:012:1 -115:1:1 7 -18:0:48 -18:48:48 -18:96:48 -18:144:48 -18:192:48 336 = 00",
            "aa 1000100 C Zi:1:012:1 0:8:2:0 1 0:0:4 4 = 00",
            "aa 2500000 C Zo:1:012:1 0:1:1:0 7 0:0:48 0:48:48 0:96:48 0:144:48 0:192:48 336 >",
            "aa 2600000 C Zo:1:012:1 0:1:8:0 6 -18:0:0 -18:48:0 -18:96:0 -18:144:0 -18:192:0 288 >",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "0u"
            os.mkfifo(fifo)
            stop = threading.Event()
            u = sensors.UsbMonitor(stop)
            with patch.object(sensors, "USBMON", str(fifo)):
                reader = threading.Thread(target=u.run, daemon=True)
                reader.start()
                with open(fifo, "w") as out:
                    # Two events in one write and one split across writes.
                    out.write(lines[0] + "\n" + lines[1] + "\n" + lines[2][:30])
                    out.flush()
                    out.write(lines[2][30:] + "\n" + lines[3] + "\n")
                # Let the reader drain the pipe before stopping it (closing the writer gives EOF).
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with u.lock:
                        if u.counts.interval.get((1, 12), [0])[0] >= 13:
                            break
                    time.sleep(0.01)
                stop.set()
                reader.join(timeout=5)
        interval, _ = u.counts.take()
        self.assertEqual(dict(interval), {(1, 12): [13, 6, 1]})

    def test_unknown_control_user_is_a_clear_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            etc = Path(tmp)
            fand.atomic_write(etc / "config.json", json.dumps({"control_user": "no-such-user-xyz"}))
            with patch.object(fand, "ETC", etc):
                with self.assertRaisesRegex(ValueError, "does not exist"):
                    fand.config(installed=True)
                fand.atomic_write(etc / "config.json", json.dumps({"control_user": 5}))
                with self.assertRaisesRegex(ValueError, "user name or null"):
                    fand.config(installed=True)


SAMPLE = dict(cpu_w=20, gpu_w=70, gpu_c=60, cpu_c=55, board_c=70, profile="performance",
              cpu_rpm=3000, gpu_rpm=3100, mid_rpm=4000)
QUIET_USB = dict(audio_active=True, devices=[dict(skipped=0)], error=None)
DROPPING = dict(audio_active=True, devices=[dict(skipped=40)], error=None)


class LoopFaultTest(unittest.TestCase):
    """Review 2026-12: nothing that fails around the loop may stop it. The service is stepped by
    hand with its own clock; files and asusctl are the fakes of LifecycleTest."""
    setUp = LifecycleTest.setUp

    def service(self, cfg=CFG, usb=QUIET_USB):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.sensor = stack.enter_context(patch.object(fand, "Sensors")).return_value
        self.sensor.sample.return_value = dict(SAMPLE)
        self.monitor = stack.enter_context(patch.object(fand, "UsbMonitor")).return_value
        self.monitor.snapshot.return_value = usb
        stack.enter_context(patch.object(fand, "config", return_value=cfg))
        stack.enter_context(patch.object(fand, "read_mode", return_value="auto"))
        stack.enter_context(self.assertLogs(level="INFO"))
        return fand.Service(False)

    def status(self):
        return fand.read_json(self.path / "status.json")

    def messages(self, service):
        return [e["message"] for e in service.events]

    def test_full_disk_keeps_the_loop_and_the_fans_going(self):
        import errno
        service = self.service(usb=DROPPING)
        full = True
        write = fand.atomic_write
        def writer(path, *args, **kwargs):
            if full:
                raise OSError(errno.ENOSPC, "No space left on device")
            write(path, *args, **kwargs)
        with patch.object(fand, "atomic_write", side_effect=writer):
            for now in (0, 2, 4, 6, 8):
                service.step(now)       # before the fix: OSError out of the first sample
            self.assertEqual(service.memory.cells["50|65"]["level"], 30, "the drops were learned from")
            self.assertTrue(service.memory.urgent, "and stay to be saved")
            self.assertFalse((self.path / "state.json").exists())
            raised = ",".join(f"{t}c:{p}" for t, p in fand.build_curves(BASE, service.policy.ramp.floors)["mid"])
            self.assertIn(raised, [c.args[0][-1] for c in self.command.call_args_list], "the fans were raised")
            self.assertEqual(service.actuator.pending(), ["performance"], "the receipt is kept in memory")
            failures = [m for m in self.messages(service) if "failed" in m]
            self.assertEqual(sorted(failures), ["saving the learned state failed (No space left on device); retrying",
                                                "writing status.json failed (No space left on device); retrying"],
                             "one line per step, not one per sample")
            full = False
            service.step(40)
        self.assertGreaterEqual(fand.read_json(self.path / "state.json")["cells"]["50|65"]["level"], 90)
        self.assertFalse(service.memory.urgent)
        self.assertIn("saving the learned state working again", self.messages(service))
        self.assertTrue(self.status()["applied"])
        self.command.reset_mock()
        service.close()
        self.assertEqual(self.command.call_count, 4, "stopping restores the base curve without a receipt file")
        self.assertEqual(service.actuator.pending(), [])

    def test_asusctl_failure_is_retried_with_a_pause(self):
        service = self.service()
        self.command.side_effect = subprocess.CalledProcessError(1, ["asusctl"])
        service.step(0)                 # before the fix: CalledProcessError, fans back to the base curve
        self.assertFalse(self.status()["applied"])
        self.assertEqual((self.status()["faults"], self.status()["pending_restore"]), (["fan control"], ["performance"]))
        self.assertEqual(self.status()["floors"], dict(cpu=35, gpu=40, mid=70), "the decision carries on")
        self.assertTrue(service.actuator.receipt.exists(), "what was half written stays restorable")
        service.step(2)
        service.step(3)                 # 4 s pause after the second failure
        self.assertEqual(self.command.call_count, 2)
        self.command.side_effect = subprocess.TimeoutExpired(["asusctl"], 10)
        service.step(6)
        self.command.side_effect = None
        self.command.reset_mock()
        service.step(7)
        self.assertEqual(self.command.call_count, 0, "still pausing")
        service.step(20)
        self.assertEqual(self.command.call_count, 4, "every curve is written again")
        self.assertTrue(self.status()["applied"])
        self.assertEqual(self.status()["faults"], [])
        self.assertEqual([m for m in self.messages(service) if m.startswith("fan control")],
                         ["fan control failed (command exit status 1); retrying",
                          "fan control failed (command timed out); retrying", "fan control working again"])

    def test_unreadable_asusctl_output_or_receipt_is_no_crash_loop(self):
        self.profile.return_value = "quiet"
        service = self.service()
        self.sensor.sample.return_value = dict(SAMPLE, profile="quiet")
        self.command.return_value = subprocess.CompletedProcess([], 0, stdout="a new format", stderr="")
        for now in (0, 2, 10):
            service.step(now)           # before the fix: ValueError from read_stored, every restart
        self.assertEqual([m for m in self.messages(service) if "fan control" in m],
                         ["fan control failed (stored curves need cpu, gpu and mid); retrying"])
        self.assertEqual(service.actuator.pending(), [], "Quiet was never touched")
        self.assertFalse(self.status()["applied"])
        self.assertTrue(all(c.args[0][-2:] == ["--mod-profile", "quiet"] for c in self.command.call_args_list))
        # A damaged receipt: kept for inspection, reported, and the loop goes on.
        receipt = self.path / "restore-quiet.json"
        receipt.write_text("{")
        service = self.service()
        self.sensor.sample.return_value = dict(SAMPLE, profile="quiet")
        service.step(0)
        service.step(2)
        self.assertEqual(receipt.read_text(), "{")
        self.assertEqual(len([m for m in self.messages(service) if m.startswith("fan control failed")]), 1)

    def test_one_failed_profile_read_keeps_control(self):
        service = self.service()
        for now in range(0, 20, 2):
            service.step(now)
        self.assertEqual(self.status()["floors"], dict(cpu=35, gpu=40, mid=70))
        self.command.reset_mock()
        self.sensor.sample.return_value = dict(SAMPLE, profile=None)
        for now in (20, 22):
            service.step(now)           # before the fix: floors 0/0/0, the base curve, the ramp again
            status = self.status()
            self.assertEqual((status["controlled"], status["floors"], status["applied"]),
                             (True, dict(cpu=35, gpu=40, mid=70), True))
            self.assertIn("profile unavailable", status["unavailable"])
        self.assertEqual(self.command.call_count, 0)
        self.assertNotIn("platform profile: None", self.messages(service))
        service.step(24)
        self.assertEqual((self.status()["controlled"], self.status()["floors"]), (False, dict(cpu=0, gpu=0, mid=0)),
                         "after MISSING_LIMIT samples it is really gone")
        self.assertIn("platform profile: None", self.messages(service))

    def test_first_sample_without_gpu_power_is_not_the_fallback(self):
        service = self.service()
        self.sensor.sample.return_value = dict(SAMPLE, gpu_w=None)
        service.step(0)                 # before the fix: straight to the fallback
        self.assertEqual((self.status()["floors"], self.status()["degraded"]), (dict(cpu=0, gpu=0, mid=0), False))
        service.step(2)
        self.assertEqual(self.status()["floors"], dict(cpu=0, gpu=0, mid=0))
        service.step(4)
        self.assertEqual((self.status()["floors"], self.status()["degraded"]), (dict(cpu=60, gpu=60, mid=80), True))

    def test_resume_from_suspend(self):
        clocks = {time.CLOCK_BOOTTIME: 100.0, time.CLOCK_MONOTONIC: 100.0}
        watch = sensors.Suspend(clock=clocks.get)
        self.assertEqual(watch.resumed(), 0)
        clocks[time.CLOCK_BOOTTIME] += 0.4
        self.assertEqual(watch.resumed(), 0, "jitter between two clock reads")
        clocks[time.CLOCK_BOOTTIME] += 3600
        self.assertEqual(watch.resumed(), 3600)
        self.assertEqual(watch.resumed(), 0)

        service = self.service()
        service.suspend = sensors.Suspend(clock=clocks.get)
        for now in range(0, 20, 2):
            service.step(now)
        self.monitor.snapshot.return_value = DROPPING
        service.step(20)                # one drop sample before the lid closes
        self.command.reset_mock()
        clocks[time.CLOCK_BOOTTIME] += 7200
        service.step(22)
        self.assertIn("resumed after 7200 s suspended", self.messages(service))
        self.assertEqual(self.command.call_count, 4, "the curves are written again, unchanged as they are")
        self.sensor.resume.assert_called_once_with()
        self.monitor.resume.assert_called_once_with()
        for now in (24, 26, 28, 30):
            service.step(now)
        self.assertNotIn("USB drop boost", self.messages(service), "drops while devices come back are ignored")
        self.assertEqual([c["drops"] for c in service.memory.cells.values()], [0])
        service.step(32)
        service.step(34)
        self.assertIn("USB drop boost", self.messages(service), "ten seconds later they count again")
        real = sensors.Sensors()
        real.rapl.previous = (1, 2)
        real.resume()
        self.assertIsNone(real.rapl.previous)

    def test_restore_while_the_service_runs_explains_itself(self):
        fd = os.open(self.path, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fand.fcntl.flock(fd, fand.fcntl.LOCK_EX)
        with patch.object(fand.os, "geteuid", return_value=0), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(fand.main(["--restore"]), 1)       # before the fix: a BlockingIOError traceback
        self.assertIn("systemctl stop rog-fand", err.getvalue())

    def test_sample_csv_appends_without_sync_and_prunes_old_files(self):
        old = ["2026-10-01T00-00-00.000+00-00.csv", "2026-11-03T23-59-58.000+00-00.csv"]
        kept = ["2026-11-04T00-00-00.000+00-00.csv", "notes.csv", "2026-01-01.txt"]
        for name in old + kept:
            (self.path / name).write_text("x\n")
        log = fand.SampleCsv()
        with patch.object(os, "fsync") as fsync, patch.object(os, "replace") as replace:
            log.add("2026-12-04T12:00:00.000+00:00", dict(gpu_w=1), (0, 0, 0), QUIET_USB)
            log.add("2026-12-04T12:00:02.000+00:00", dict(gpu_w=2), (0, 0, 0), QUIET_USB)
            log.add("2026-12-04T12:01:00.000+00:00", dict(gpu_w=3), (0, 0, 0), QUIET_USB)
        fsync.assert_not_called()
        replace.assert_not_called()
        self.assertEqual(sorted(p.name for p in self.path.glob("*") if p.name not in kept),
                         ["2026-12-04T12-00-00.000+00-00.csv", "2026-12-04T12-01-00.000+00-00.csv"],
                         "30 days are kept; other people's files are not touched")
        first = (self.path / "2026-12-04T12-00-00.000+00-00.csv").read_text().splitlines()
        self.assertEqual([line.split(",")[:2] for line in first], [["t", "gpu_w"], ["12:00:00", "1"], ["12:00:02", "2"]])
        self.assertEqual((self.path / "2026-12-04T12-00-00.000+00-00.csv").stat().st_mode & 0o777, 0o600)
        # A failed write starts over with a header, so no file is left without one.
        log = fand.SampleCsv()
        with patch.object(os, "write", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                log.add("2026-12-04T13:00:00.000+00:00", dict(gpu_w=1), (0, 0, 0), QUIET_USB)
        log.add("2026-12-04T13:00:02.000+00:00", dict(gpu_w=2), (0, 0, 0), QUIET_USB)
        self.assertEqual((self.path / "2026-12-04T13-00-02.000+00-00.csv").read_text().splitlines()[0][:7], "t,gpu_w")


class IncidentPaceTest(unittest.TestCase):
    """2026-12-04: four drop bursts in 12 s on a Balanced desktop took the level from 0 to 210
    (the cap) before the fans had spun up, then the drops stopped by themselves. Coming back down
    at 15 points per clean hour meant about 14 hours of loud fans in that situation."""

    def test_fan_limit_warning_counts_only_requests_in_one_incident(self):
        m = fand.Memory(DEFAULTS)
        m.cells["140|75"] = fand.blank_cell(level=60)
        for t in (0, 150, 300):
            m.rise("140|75", t, 60, in_force=60)
        for t in (302, 304, 306):
            m.rise("140|75", t, 60, in_force=30)
        self.assertEqual(m.notes, [], "separate incidents and a ramp are not sustained at the limit")
        for t in (308, 310, 312):
            m.rise("140|75", t, 60, in_force=60)
        self.assertEqual(m.notes, ["learned 140|75: USB drops persist at the requested fan limit"])

    def test_drop_report_counts_pending_samples_once(self):
        p = fand.Policy(DEFAULTS)
        def step(t, drops=0, mode="auto"):
            return p.step(t, 40, 10, active=True, traffic=True, board=62, drops=drops, mode=mode)[1]
        def window():
            return tuple(p.last_boost[k] for k in ("drops", "window_samples", "window_s", "window_skipped"))
        for t, count in [(0, 11), (2, 0), (302, 8), (304, 0), (320, 9), (322, 0)]:
            self.assertIsNone(step(t, count))
        self.assertEqual(step(330, 7), "USB drop boost")
        self.assertEqual(window(), (7, 3, 28, 24), "the first sample expired")
        self.assertEqual(step(332, 201), "USB drop boost")
        self.assertEqual(window(), (201, 1, 0, 201), "the previous boost consumed its window")
        step(334, 40)
        step(336, mode="preset:light")
        step(338, 8)
        step(340)
        self.assertIsNone(step(342, 9), "a preset interrupts the auto window")
        self.assertEqual(step(344, 10), "USB drop boost")
        self.assertEqual(window(), (10, 3, 6, 27))

    def test_a_short_incident_is_answered_by_the_boost_not_the_learned_level(self):
        p = fand.Policy(DEFAULTS)
        floors = []
        for t in range(0, 300, 2):
            f, _ = p.step(t, 20, 10, active=True, traffic=True, drops=40 if 2 <= t <= 14 else 0, board=56)
            floors.append(f)
        self.assertEqual(p.cell, "0|55")
        self.assertEqual(p.memory.level("0|55"), 30, "one step: the others came before it could act")
        self.assertEqual(floors[7], (40, 40, 70), "while the boosts add up: 1, 2, 3 times +10/+10/+20")
        self.assertEqual(floors[-1], fand.spread((0, 0, 0), 30, DEFAULTS["noise_weights"], DEFAULTS["learn_cap"]),
                         "and two minutes later only the learned level is left")
        tally = p.memory.cells["0|55"]["tally"]
        self.assertEqual({k: round(v[1], 2) for k, v in tally.items() if v[1]}, {0: 1.0}, "one drop, at level 0")

    def test_the_boost_streak_ends_with_the_incident(self):
        p = fand.Policy(DEFAULTS)
        for t in (0, 2, 4, 6):
            p.step(t, 20, 10, active=True, traffic=True, drops=40, board=56)
        self.assertEqual(p.streak, 2)
        t = 6 + fand.INCIDENT_S
        for t in (t, t + 2):
            floors, event = p.step(t, 20, 10, active=True, traffic=True, drops=40, board=56)
        self.assertEqual((event, p.streak), ("USB drop boost", 1), "a new incident starts at one boost again")
        self.assertEqual(fand.RISE_PACE_S, 15)

    def test_the_level_stops_rising_once_the_fans_are_full(self):
        # 2026-12-14, Balanced, light GPU, board 65 °C, CPU at 85-90 W: a minute of drops took the
        # level 15 -> 45 -> 105 -> 165 -> 225, the last two with the boosts already at 100/100/100.
        p = fand.Policy(DEFAULTS)
        p.memory.cells["25|65"] = fand.blank_cell(level=15)
        full_at = None
        for t in range(0, 300, 2):
            floors, _ = p.step(t, 30, 85, active=True, traffic=True, drops=20 if 2 <= t <= 62 else 0, board=65)
            if full_at is None and floors == (100, 100, 100):
                full_at = t
        self.assertEqual(p.cell, "25|65")
        self.assertEqual(full_at, 28, "the boosts have every fan at 100 within half a minute")
        self.assertEqual(p.memory.level("25|65"), 105, "two steps, then none: the fans were already full")
        tally = p.memory.cells["25|65"]["tally"]
        self.assertEqual({k: round(v[1], 2) for k, v in tally.items() if v[1]}, {15: 1.0},
                         "one drop, at the level the incident started at")

    def test_history_looks_back_fifteen_minutes(self):
        h = fand.History()
        for t in range(0, 1200, 2):
            busy = t < 900
            h.add(t, dict(disk_read_mbps=100.0 if busy else 0.0, disk_write_mbps=None), 50 + t / 100)
        summary = h.summary(1198)
        self.assertEqual(summary["disk_1m_mbps"], (0.0, None))
        self.assertAlmostEqual(summary["disk_15m_mbps"][0], 100 * 301 / 451, places=3)
        self.assertEqual([round(v, 2) for v in summary["board_15m_c"]], [52.98, 61.98])
        self.assertEqual(fand.History().summary(0), dict(disk_1m_mbps=(None, None),
                                                         disk_15m_mbps=(None, None), board_15m_c=None))


class ReviewFixes2Test(unittest.TestCase):
    """Regressions from the 2026-12 review of the learning rules, the usbmon reader and the config."""
    ONE_ROW = LearningTest.ONE_ROW

    def test_one_stall_is_one_drop_in_the_tally(self):
        # Three drop samples in a row from level 0 used to leave {0: 1, 30: 1, 70: 1}: a breaking
        # point of 85 and eleven clean hours to get back, for a single stall.
        p = fand.Policy(self.ONE_ROW)
        for t in (0, 2, 4, 6, 8, 10):
            p.step(t, 15, 20, active=True, traffic=True, drops=40, board=50)
        cell = p.memory.cells["0|0"]
        self.assertEqual((cell["level"], cell["drops"]), (30, 3),
                         "the boosts add airflow; the level rises once (RISE_PACE_S)")
        self.assertEqual(cell["tally"], {0: [0, 1]})
        self.assertEqual(p.memory.estimate("0|0")["estimate"], 15)
        # Clean for three minutes, then it drops again: a new incident, at the level then in force.
        for t in range(12, 200, 2):
            p.step(t, 15, 20, active=True, traffic=True, board=50)
        for t in (200, 202):
            p.step(t, 15, 20, active=True, traffic=True, drops=40, board=50)
        self.assertEqual({k: round(v[1], 2) for k, v in cell["tally"].items() if v[1]}, {0: 1, 30: 1})
        self.assertEqual(fand.INCIDENT_S, 120)

    def test_small_separate_drops_boost_and_are_not_clean_time(self):
        # 150 skipped packets every other sample: never two in a row, never a burst of 200.
        p = fand.Policy(self.ONE_ROW)
        events = [p.step(t, 15, 20, active=True, traffic=True, drops=150 if t % 4 == 0 else 0, board=50)[1]
                  for t in range(0, 12, 2)]
        self.assertEqual(events, [None, None, None, None, "USB drop boost", None],
                         "the third drop sample within five minutes")
        self.assertEqual(p.memory.cells["0|0"]["tally"], {0: [0, 1]}, "and nothing in between counted as clean")
        # The window: three drop samples spread over more than five minutes do not add up.
        p = fand.Policy(self.ONE_ROW)
        for t in range(0, 700, 2):
            _, event = p.step(t, 15, 20, active=True, traffic=True, drops=8 if t in (0, 160, 320) else 0, board=50)
            self.assertIsNone(event)
        # One isolated drop: no boost, and the minute after it is not evidence for the level.
        p = fand.Policy(self.ONE_ROW)
        for t in range(0, 200, 2):
            p.step(t, 15, 20, active=True, traffic=True, drops=8 if t == 100 else 0, board=50)
        cell = p.memory.cells["0|0"]
        self.assertEqual((cell["level"], cell["drops"]), (0, 0))
        self.assertEqual(cell["clean_s"], 98 + 40, "2..98 s, then again from 160 s")
        # Drops in another mode, or without audio, start nothing.
        p = fand.Policy(self.ONE_ROW)
        for t in range(0, 20, 2):
            self.assertIsNone(p.step(t, 15, 20, active=True, traffic=True, drops=8 if t % 4 == 0 else 0,
                                     board=50, mode="preset:light")[1])
        self.assertEqual(DEFAULTS["rate_boost_samples"], 3)
        self.assertEqual(DEFAULTS["rate_boost_window_s"], 300)

    def test_inherited_level_fades_with_streaming_in_the_hotter_cell(self):
        # Two boosts in the cool cell, then only ever the warm one: it used to hold 45 for good.
        memory = fand.Memory(DEFAULTS)
        memory.cells["0|0"] = fand.blank_cell(level=45, tally={0: [0, 1], 30: [0, 1]})
        memory.cells["25|0"] = fand.blank_cell(level=45, tally={0: [0, 1], 30: [0, 1]})
        memory.cells["0|65"] = fand.blank_cell(tally={30: [0, 4]})
        self.assertEqual(memory.level("0|55"), 45)
        hours = 0
        while memory.level("0|55") and hours < 1000:
            memory.clean("0|55", 600)
            hours += 1 / 6
        self.assertEqual(memory.level("0|55"), 0)
        self.assertTrue(4 < hours < 12, hours)      # one drop per level is outweighed once it fades a little
        self.assertEqual(memory.estimate("0|0")["estimate"], 0)
        self.assertEqual(memory.cells["25|0"]["tally"], {0: [0, 1], 30: [0, 1]}, "another GPU band keeps its evidence")
        self.assertEqual(memory.cells["0|65"]["tally"], {30: [0, 4]}, "and so does a hotter board")

    def test_prune_keeps_the_level_in_use_and_the_heaviest_evidence(self):
        memory = fand.Memory(DEFAULTS)
        hour = 3600
        # The cooler cell holds this one at 45; its own level is 0.
        memory.cells["0|0"] = fand.blank_cell(level=45, tally={30: [0, 3]})
        tally = {level: [hour, 1] for level in range(60, 60 + 15 * fand.MAX_TALLY, 15)}
        tally[45] = [30, 0]             # the level in use: little time yet, no drops
        tally[270] = [50 * hour, 0]     # clean evidence only: used to go first
        tally[15] = [60, 0]
        cell = memory.cells["0|55"] = fand.blank_cell(level=0, tally=dict(tally))
        self.assertEqual(memory.level("0|55"), 45)
        memory.prune(cell, "0|55")
        self.assertEqual(len(cell["tally"]), fand.MAX_TALLY)
        self.assertIn(45, cell["tally"], "the inherited level in use")
        self.assertIn(270, cell["tally"], "fifty clean hours weigh more than one drop")
        self.assertNotIn(15, cell["tally"], "a minute of clean time weighs least")
        # Loading prunes the same way, once every cell is known.
        state = dict(version=3, table=DEFAULTS["table"], cells={
            "0|0": dict(level=45, tally={"30": [0, 3]}),
            "0|55": dict(level=0, tally={str(k): v for k, v in tally.items()})})
        loaded = fand.Memory.load(state, DEFAULTS)
        self.assertEqual(set(loaded.cells["0|55"]["tally"]), set(cell["tally"]))

    def test_cancelled_urbs_are_not_skips(self):
        line = "ab 25 C Zo:1:003:1 {}:1:8:0 5 -18:0:0 -18:48:0 -18:96:0 -18:144:0 -18:192:0 240 >"
        self.assertEqual(sensors.parse_usbmon(line.format(0)), ((1, 3), 25, 5, 5))
        for status in (-2, -108, -71, -19):     # unlinked, shutdown, protocol error, no device
            self.assertIsNone(sensors.parse_usbmon(line.format(status)), status)

    def test_timestamp_wrap_is_not_a_new_stream(self):
        counts = sensors.UsbCounts()
        dev = (1, 12)
        wrap = sensors.TS_WRAP_US
        self.assertEqual(wrap, 4096_000_000)
        counts.add((dev, wrap - 3_000_000, 8, 0), 100.0)
        counts.add((dev, wrap - 1_500_000, 8, 0), 101.5)
        counts.add((dev, wrap - 1_000, 8, 0), 103.0)
        counts.add((dev, 500, 8, 6), 103.0)             # 1.5 ms later, on the other side of the wrap
        counts.add((dev, 300_000, 8, 2), 103.3)
        interval, warmup = counts.take()
        self.assertEqual(interval[dev], [40, 8, 2])
        self.assertEqual(warmup.get(dev, 0), 0, "real skips, not a stream warming up")
        # Silence of a whole wrap leaves the timestamps looking continuous: the clock decides.
        counts.add((dev, 400_000 + wrap - wrap, 8, 3), 103.3 + 4096)
        self.assertEqual(counts.take()[1][dev], 3)
        # After a suspend every stream is a new one.
        counts.add((dev, 5_000_000, 8, 0), 4200.0)
        counts.resume()
        counts.add((dev, 5_001_000, 8, 2), 4200.0)
        self.assertEqual(counts.take()[1][dev], 2)

    def test_usb_totals_accumulate_per_device(self):
        u = sensors.UsbMonitor(threading.Event())
        u.error, u.sample_at = None, 0
        with patch.object(sensors, "usb_names", return_value={(1, 12): ("1-2", "DAC")}):
            u.counts.add(((1, 12), 1_000_000, 8, 4), 1)
            u.counts.add(((1, 12), 3_000_000, 8, 3), 1)
            first = u.snapshot(2)
            self.assertEqual(first["totals"], [dict(bus=1, dev=12, path="1-2", name="DAC", packets=16,
                                                    skipped=7, warmup_skipped=4)])
            self.assertEqual(u.snapshot(4)["totals"], first["totals"], "kept while the device is silent")
            u.counts.add(((1, 12), 3_500_000, 8, 1), 2.5)
            u.counts.add(((1, 13), 3_500_000, 8, 0), 2.5)
            totals = u.snapshot(6)["totals"]
        self.assertEqual([(t["dev"], t["packets"], t["skipped"], t["warmup_skipped"]) for t in totals],
                         [(12, 24, 8, 4), (13, 8, 0, 0)])
        for dev in range(20, 20 + 2 * sensors.MAX_TOTALS):
            u.counts.add(((1, dev), 4_000_000, 8, 0), 7)
            with patch.object(sensors, "usb_names", return_value={}):
                u.snapshot(8)
        self.assertEqual(len(u.totals), sensors.MAX_TOTALS)

    def test_a_dead_usbmon_reader_is_restarted(self):
        stop = threading.Event()
        u = sensors.UsbMonitor(stop)
        runs = []
        def crash():
            runs.append(1)
            raise KeyError("a bug in the reader")
        u.run = crash
        with patch.object(os, "geteuid", return_value=0), patch.object(threading, "excepthook"):
            u.start()
            u.thread.join(5)
            snapshot = u.snapshot(1)    # before the fix: audio_active False, error None, for good
            u.thread.join(5)
        self.assertEqual((snapshot["audio_active"], snapshot["error"]), (False, "usbmon reader stopped; restarting"))
        self.assertEqual(len(runs), 2)
        stop.set()
        u.snapshot(2)
        self.assertEqual(len(runs), 2, "not restarted while stopping")

    def test_deprecated_config_keys_are_dropped_not_rejected(self):
        self.assertIn("learn_probe_s", fand.DEPRECATED_KEYS)
        with tempfile.TemporaryDirectory() as tmp, patch.object(fand, "ETC", Path(tmp)), \
                patch.object(fand, "DEPRECATED_KEYS", {"learn_probe_s", "retired_key"}), \
                patch.object(fand, "deprecation_logged", set()):
            # A full copy of an older example, with a key this version no longer has at all.
            (Path(tmp) / "config.json").write_text(json.dumps(dict(DEFAULTS, retired_key=5, learn_probe_s=5)))
            with self.assertLogs(level="INFO") as logs:
                cfg = fand.config(installed=True)
            self.assertNotIn("retired_key", cfg)
            self.assertEqual(len(logs.output), 1)
            self.assertIn("learn_probe_s, retired_key no longer used", logs.output[0])
            with self.assertNoLogs(level="INFO"):
                fand.config(installed=True)
            (Path(tmp) / "config.json").write_text(json.dumps(dict(DEFAULTS, unknown_key=5)))
            with self.assertRaisesRegex(ValueError, "invalid config keys"):
                fand.config(installed=True)
            # The smallest config, and the example before the rate trigger existed.
            (Path(tmp) / "config.json").write_text("{}")
            self.assertEqual(fand.config(installed=True), DEFAULTS)
            older = {k: v for k, v in DEFAULTS.items() if not k.startswith("rate_boost")}
            (Path(tmp) / "config.json").write_text(json.dumps(older))
            self.assertEqual(fand.config(installed=True), DEFAULTS)

    def test_learning_lives_in_its_own_pure_module(self):
        import rog_learn
        for name in ("Memory", "gamma_p", "gamma_quantile", "spread", "cap_level", "blank_cell", "row_for",
                     "validate_table", "number", "triple", "multiple", "MAX_LEVEL", "STATE_VERSION"):
            self.assertIs(getattr(fand, name), getattr(rog_learn, name), name)
        source = (HERE / "rog_learn.py").read_text()
        for word in ("import os", "subprocess", "open(", "Path"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
