#!/usr/bin/env python3
"""Fan auto-tune: find the quietest fan floors that keep audio clean at several heat levels and
propose a GPU-power table for rog-fand. Unattended and loud: about 95-195 minutes for the full run,
about 40-80 minutes for the quick one.

    python3 tools/autotune.py                    # full run, log in data/logs/autotune-<time>.csv
    python3 tools/autotune.py --preset quick     # quick run: four levels, a coarser ladder
    python3 tools/autotune.py --no-io            # without SSD reads, to compare
    python3 tools/autotune.py --plan             # print the plan and change nothing
    python3 tools/autotune.py --check-load 30    # hold each heat level 30 s; fans untouched

Heat: GPU load from tools/gpuload.py (held at a target power on the NVIDIA GPU), CPU load from
tools/loadgen.c (compiled into a temporary directory at start). Chipset traffic: SSD reads from
tools/ioload.py (default 400 MB/s over the NVMe disks; --io-mbps, --no-io). On the G814JZ both SSDs,
the USB controller, Wi-Fi, Ethernet and Thunderbolt sit behind the chipset, and GPU/CPU load alone
moves almost nothing across it, unlike games and file work.
A level is GPU watts:CPU threads[:SSD MB/s]. GPU 0 runs no GPU load (the idle GPU draws about 18 W
anyway). Light levels (GPU 25 W or less) run the CPU threads in bursts (1 s on, 1 s off) and hold
their heat soak longer (full: 15-20 min, quick: 10-15 min), because light-load drops build up over
time with slow fans. Levels run coolest first, and each
one starts from the quietest fans and only ever raises them:
- The first step of a level is a heat soak: the quietest floors are held until the board and memory
  temperatures stop changing (or a time limit), so the chipset area reaches the heat it would reach
  in a long session. Chipset stalls build up over minutes at light load, where the saved curve keeps
  the fans slow; a short check after loud fans would miss them.
- Each step is then judged on its last window (full: 120 s, quick: 90 s). It stalls with more than
  1 stall/s on the internal counter, or any USB drop in the service's status. A step that keeps
  stalling while the board is not cooling is decided before its settling ends. So is a step with a
  USB drop after its minimum settling, also during a long heat soak.
- A stall raises the floors one ladder step, which settles again (at least 180 s, quick 120 s,
  longer while temperatures still move) before it is judged. The first clean step is the level's
  result. Measuring too early can only make a result louder, never let it crackle.
Floors are applied the way the service applies them: each point of the saved curve raised to the
floor. Light load can need higher floors than heavy load, because the saved curve runs the fans
slower when the CPU and GPU are cooler; the table keeps floors from falling as power rises.

Needs the Performance profile, the fan service in Off (Overview tab), mains power, a free internal
sound device (the stall counter plays silence on it, so the laptop speakers are blocked) and the
USB audio interface, which is kept busy with silence through PipeWire so USB drops can be counted.
Hard stops: CPU 95 C, GPU 85 C, board sensor 90 C, battery power, or the profile leaving
Performance. Any stop, cancel or error ends the load and restores the exact saved curves.

A complete run ends with a proposed table in the format of service/config.example.json, saved
beside the CSV as <name>.model.json. Nothing is written to /etc: the panel's Calibrate tab shows
the proposal next to the current table and installs it through pkexec.
"""
import argparse
import contextlib
import csv
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("fan_calibrate", HERE / "fan-calibrate.py")
cal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cal)
import noise_meter  # noqa: E402  (fan-calibrate put this directory on the path)
import fan_analysis  # noqa: E402
core = cal.core
FANS = cal.FANS
PROFILE = "/sys/firmware/acpi/platform_profile"

# Heat levels as GPU watts:CPU threads[:SSD MB/s], run coolest first. On the G814JZ (2026-11-17) one
# loadgen thread is about 15 W of CPU package power; 4 threads about 57 W at 77 C on their own.
# GPU 0 is no GPU load at all: the idle GPU draws about 18 W, so a lower target means nothing.
LEVELS = "0:1,25:1,40:2,80:2,120:3,160:4"
# Light levels (desktop work): CPU in bursts and a longer heat soak, see PRESETS.
LIGHT_GPU_W = 25
BURST = ("0.5", "2000")     # loadgen duty and period (ms) at light levels
IO_MBPS = 400               # SSD reads per level unless the level or --io-mbps says otherwise
IO_MAX_SSD_C = 75           # ioload pauses its reads while an SSD is this hot
IO_NO_TARGET = 4            # ioload's exit code when it finds no SSD filesystem to read from
IO_DELIVERED = 0.5          # a judged window with less than this share of its SSD target lacked the load
# Fan floors (cpu, gpu, middle %), written loud to quiet; a level climbs it from the quiet end.
# Weighted by the noise cost (middle fan twice), each rung is quieter than the one before. Earlier
# calibration: 80/80/80 clean at 150 W GPU, 70/70/70 marginal; middle 70 clean at 63-84 W.
LADDER = ((100, 100, 100), (90, 90, 90), (80, 80, 80), (75, 75, 75), (70, 70, 75), (60, 60, 70),
          (50, 50, 70), (35, 40, 70), (25, 30, 60), (0, 0, 50), (0, 0, 0))
LIMITS = {"cpu_c": 95, "gpu_c": 85, "board_c": 90}
# Quieter-mix search. Total airflow is what keeps the chipset area clean (calibration 2026-11-16:
# middle 60 % plus another fan at full was as clean as middle 70 %), and the middle fan is the
# whiny one. After a level's quietest clean ladder step, move these many points from the middle fan
# to the CPU and GPU fans, in order, keeping only mixes that score quieter; stop at the first stall.
REBALANCE = (10, 20)
# The quick run repeats the hand calibration of 2026-11-16 (a light and a heavy gaming load, a few
# fan mixes each) unattended, plus a low level so idle stays quiet and one desktop-work level: four
# levels, every other ladder rung plus the quiet end, shorter settling and one quieter-mix shift.
QUICK_LADDER = ((100, 100, 100), (80, 80, 80), (70, 70, 75), (50, 50, 70), (25, 30, 60), (0, 0, 50),
                (0, 0, 0))
# Steps: settle at least `settle` s, longer while the board temperatures still move (up to
# `settle_max` s; a level's first step soaks up to `soak` s), then judge the next `judge` s. A light
# level's first step soaks at least `light_soak_min` s, settled or not, and up to `light_soak` s.
# `minutes` is the usual run time: the estimate before the light levels (quick 30-50, full 60-120)
# plus, per light level, its soak and judging (shortest) to its longest soak and two more fan steps
# at `settle_max` (quick 12-28 min, full 17-38 min each). `max_minutes` stops a longer run.
PRESETS = {
    "full": dict(levels=LEVELS, ladder=LADDER, settle=180, settle_max=360, soak=720, judge=120,
                 light_soak_min=900, light_soak=1200, io_mbps=IO_MBPS,
                 warmup=0, max_minutes=240, rebalance=REBALANCE, minutes="95-195"),
    "quick": dict(levels="0:1,40:2,80:2,150:4", ladder=QUICK_LADDER, settle=120, settle_max=240, soak=480,
                  judge=90, light_soak_min=600, light_soak=900, io_mbps=IO_MBPS,
                  warmup=0, max_minutes=100, rebalance=(10,), minutes="40-80"),
}
# Settled: every board-area temperature (SEN3, the memory modules) changes by at most this much over
# the last SETTLE_WINDOW seconds (Theil-Sen slope, robust to SEN3's whole-degree steps). A sensor
# with too few readings is left out; with none at all a step settles only at its limit.
SETTLE_SENSORS = ("board_c", "dimm_a_c", "dimm_b_c")
SETTLE_SLOPE = 0.4      # C per minute
SETTLE_WINDOW = 120     # seconds
NOISE_EXPONENT = 5      # fan sound power grows roughly with speed^5 (fan affinity laws)
MIC_MARGIN_DB = 0.5     # with a microphone, a mix must measure this much quieter to replace another
STALL_LIMIT = 1.0       # stalls per second on the internal counter, mean of the judged window
PERIOD = 2              # seconds between samples
MISSING_LIMIT = 3       # consecutive samples without a temperature before stopping
STATUS_POLL = 0.5       # seconds between reads of the service status while waiting
COLUMNS = ("t", "level", "target_gpu_w", "cpu_threads", "step", "cpu_floor", "gpu_floor", "mid_floor",
           "phase", "elapsed_s", "stalls_per_s", "usb_drops", "cpu_w", "gpu_w", "cpu_c", "gpu_c",
           "board_c", "cpu_rpm", "gpu_rpm", "mid_rpm", "noise_db", *core.BOARD_TEMPS,
           "io_target_mbps", "disk_read_mbps", "disk_write_mbps", "net_mbps")
IO_COLUMNS = ("disk_read_mbps", "disk_write_mbps", "net_mbps")      # measured, all NVMe disks / interfaces


class Cancelled(Exception):
    pass


class SafetyStop(Exception):
    pass


@dataclass(frozen=True)
class Level:
    gpu_w: float            # 0: no GPU load
    cpu_threads: int
    io_mbps: float = 0      # SSD reads, MB/s over all NVMe disks

    @property
    def light(self):
        return self.gpu_w <= LIGHT_GPU_W

    def describe(self):
        return ("GPU %.0f W" % self.gpu_w if self.gpu_w else "GPU idle") + (
            ", SSD %g MB/s" % self.io_mbps if self.io_mbps else "")


def parse_levels(text, io_mbps=0):
    """Levels from "GPU watts:CPU threads[:SSD MB/s]"; `io_mbps` is the rate where none is given."""
    levels = []
    for part in text.split(","):
        try:
            watts, threads, *io = part.split(":")
            if len(io) > 1:
                raise ValueError
            level = Level(float(watts), int(threads), float(io[0]) if io else io_mbps)
        except ValueError:
            raise ValueError("Levels look like 160:4,120:3 or 0:1:400 (GPU watts:CPU threads[:SSD MB/s])") from None
        if (not (level.gpu_w == 0 or 10 <= level.gpu_w <= 175) or not 0 <= level.cpu_threads <= 32
                or not 0 <= level.io_mbps <= 3000):
            raise ValueError("GPU watts must be 0 (no GPU load) or 10-175, CPU threads 0-32 and SSD MB/s 0-3000")
        levels.append(level)
    if not 1 <= len(levels) <= 8 or len({lv.gpu_w for lv in levels}) != len(levels):
        raise ValueError("Use one to eight levels with different GPU watts")
    return sorted(levels, key=lambda lv: lv.gpu_w)


def parse_ladder(text):
    try:
        ladder = [tuple(int(v) for v in part.split(",")) for part in text.split(";")]
    except ValueError:
        raise ValueError("A ladder looks like 100,100,100;80,80,80;0,0,0") from None
    return check_ladder(ladder)


def check_ladder(ladder):
    if len(ladder) < 2 or any(len(f) != 3 or not all(0 <= v <= 100 for v in f) for f in ladder):
        raise ValueError("A ladder needs at least two cpu,gpu,mid steps of 0-100 %")
    for loud, quiet in zip(ladder, ladder[1:]):
        if quiet == loud or any(q > lo for q, lo in zip(quiet, loud)):
            raise ValueError("Each ladder step must lower at least one fan and raise none")
    return [tuple(f) for f in ladder]


def floor_curves(base, floors):
    """The saved curve with every point raised to the floor, as rog-fand's build_curves does."""
    return {fan: [(t, max(p, math.ceil(pct * 255 / 100))) for t, p in base[fan]]
            for fan, pct in zip(FANS, floors)}


def safety_reason(s, limits=LIMITS, performance=True):
    if s.get("ac") is False:
        return "The laptop is on battery power"
    if s.get("ac") is None:
        return "Cannot confirm mains power"
    if performance and s.get("profile") != "performance":
        return "The %s profile replaced Performance" % core.profile_name(s.get("profile"))
    for key, name in (("cpu_c", "CPU"), ("gpu_c", "GPU"), ("board_c", "Board sensor")):
        value = s.get(key)
        if value is not None and value >= limits[key]:
            return "%s reached %.0f C (limit %d C)" % (name, value, limits[key])
    return None


def load_noise_weights():
    """rog-fand's noise_weights (cpu, gpu, middle): the repository or the installed example config."""
    for path in (HERE.parent / "service" / "config.example.json", HERE.parent / "config.example.json"):
        try:
            weights = tuple(json.loads(path.read_text())["noise_weights"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if len(weights) == 3 and all(isinstance(w, (int, float)) and w >= 0 for w in weights):
            return weights
    return (1, 1, 2)


NOISE_WEIGHTS = load_noise_weights()


def noise_cost(floors, weights=NOISE_WEIGHTS):
    """Relative noise of a floor mix. Floors stand in for fan speeds; sound power grows roughly with
    speed^5, so one fast fan is louder than two medium ones, and the weights count the middle fan's
    whine extra."""
    return sum(w * (p / 100) ** NOISE_EXPONENT for w, p in zip(weights, floors))


def rebalanced(floors, shift, weights=NOISE_WEIGHTS):
    """`floors` with `shift` points moved from the middle fan to the CPU and GPU fans, or None when
    that would not be quieter (or changes nothing)."""
    c, g, m = floors
    mix = (min(100, c + shift), min(100, g + shift), max(0, m - shift))
    if mix == tuple(floors) or noise_cost(mix, weights) >= noise_cost(floors, weights):
        return None
    return mix


def judge(window, threshold=STALL_LIMIT):
    rates = [r["stalls_per_s"] for r in window if r["stalls_per_s"] is not None]
    drops = sum(r["usb_drops"] or 0 for r in window)
    mean = sum(rates) / len(rates) if rates else None
    return dict(samples=len(window), mean=mean, peak=max(rates) if rates else None, usb_drops=drops,
                stalled=bool(drops) or (mean is not None and mean > threshold),
                noise_db=noise_meter.summarize([r.get("noise_db") for r in window]))


def load_delivered(target_mbps, measured_mbps):
    """False when SSD reads were asked for and less than IO_DELIVERED of them was measured. No
    measurement (an older sensor module) is not held against the step."""
    return not (target_mbps and measured_mbps is not None and measured_mbps < IO_DELIVERED * target_mbps)


def stall_certain(window, expected, threshold=STALL_LIMIT):
    """True once the judged window must end stalled, whatever its remaining samples show."""
    return (any(r["usb_drops"] for r in window)
            or sum(r["stalls_per_s"] or 0 for r in window) > threshold * (expected + 1))


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def build_table(results):
    """Rows in service/config.example.json's format, one per level, coolest first.

    A level's floors cover GPU power from just above the power measured at the next cooler level
    to just above its own: the next row starts at the next multiple of 5 W above the measurement.
    Rounding down instead (idle measured at 18.3 W, next row from 15 W) left the idle result
    unused, with real idle running the next level's floors. Floors never fall as power rises, and
    a row identical to the one below it is merged into it."""
    table = []
    start = 0
    below = (0, 0, 0)
    for r in sorted(results, key=lambda r: r["gpu_w"]):
        floors = [max(a, b) for a, b in zip(r["floors"], below)]
        if not table or floors != table[-1]["floors"]:
            table.append({"min_gpu_w": start, "floors": floors})
        below = floors
        start = max(start + 5, int(r["gpu_w"] // 5 * 5) + 5)
    return table


def board_slopes(history, window=SETTLE_WINDOW):
    """{sensor: C per minute} over the last `window` seconds of [(elapsed, sample)], for the
    board-area sensors with enough readings."""
    if not history:
        return {}
    end = history[-1][0]
    out = {}
    for key in SETTLE_SENSORS:
        pts = [(t, s[key]) for t, s in history if t >= end - window and s.get(key) is not None]
        if len(pts) >= max(6, 0.6 * window / PERIOD) and pts[-1][0] - pts[0][0] >= 0.8 * window:
            value = fan_analysis.slope(pts)
            if value is not None:
                out[key] = value
    return out


def settled(history, limit=SETTLE_SLOPE):
    slopes = board_slopes(history)
    return bool(slopes) and all(abs(v) <= limit for v in slopes.values())


def cooling(history, limit=SETTLE_SLOPE):
    return any(v <= -limit for v in board_slopes(history).values())


class Tuner:
    """The stepping logic. `machine` provides now(), wait(seconds) -> cancelled, sample(),
    set_floors(floors), start_load(level) and stop_load(); tests pass a fake one."""

    def __init__(self, machine, levels, ladder, report, writer, *, settle_s=180, settle_max_s=360,
                 soak_s=720, judge_s=120, warmup_s=0, period=PERIOD, threshold=STALL_LIMIT, limits=LIMITS,
                 max_s=None, clock=lambda: time.strftime("%H:%M:%S"), rebalance=REBALANCE,
                 weights=NOISE_WEIGHTS, light_soak_min_s=None, light_soak_s=None):
        if not period <= judge_s or not 0 < settle_s <= settle_max_s <= soak_s:
            raise ValueError("Need a judged window of at least one sample and settle <= settle max <= soak")
        # A light level's heat soak; unset, it is like any other level's.
        self.light_soak_min_s = settle_s if light_soak_min_s is None else light_soak_min_s
        self.light_soak_s = soak_s if light_soak_s is None else light_soak_s
        if not 0 < self.light_soak_min_s <= self.light_soak_s:
            raise ValueError("Need light soak minimum <= light soak")
        self.machine, self.levels, self.ladder = machine, levels, check_ladder(ladder)
        self.report, self.writer, self.clock = report, writer, clock
        self.settle_s, self.settle_max_s, self.soak_s = settle_s, settle_max_s, soak_s
        self.judge_s, self.warmup_s, self.period = judge_s, warmup_s, period
        self.threshold, self.limits, self.max_s = threshold, limits, max_s
        self.rebalance, self.weights = tuple(rebalance or ()), weights
        self.results, self.steps = [], []
        self.missing = self.step_no = 0
        self.started = None
        self.level_steps = 0
        self.level_index = 0

    def tick(self):
        """Wait a period, then sample; raise on cancel or any hard stop."""
        if self.machine.wait(self.period):
            raise Cancelled()
        s = self.machine.sample()
        reason = safety_reason(s, self.limits)
        if reason:
            raise SafetyStop(reason)
        if any(s.get(k) is None for k in self.limits):
            self.missing += 1
            if self.missing >= MISSING_LIMIT:
                raise SafetyStop("A temperature reading is unavailable")
        else:
            self.missing = 0
        if self.max_s is not None and self.machine.now() - self.started > self.max_s:
            raise SafetyStop("Auto-tune ran longer than %d minutes" % (self.max_s // 60))
        return s

    def record(self, s, level, floors, phase, elapsed, label):
        row = dict(t=self.clock(), level=self.level_index, target_gpu_w=level.gpu_w,
                   cpu_threads=level.cpu_threads, step=self.step_no,
                   cpu_floor=floors[0], gpu_floor=floors[1], mid_floor=floors[2], phase=phase,
                   elapsed_s=round(elapsed, 1),
                   stalls_per_s=None if s["stalls_per_s"] is None else round(s["stalls_per_s"], 2),
                   usb_drops=s["usb_drops"],
                   **{k: None if s.get(k) is None else round(s[k], 1)
                      for k in ("cpu_w", "gpu_w", "cpu_c", "gpu_c", "board_c")},
                   **{f + "_rpm": s.get(f + "_rpm") for f in FANS}, noise_db=s.get("noise_db"),
                   **{k: s.get(k) for k in core.BOARD_TEMPS}, io_target_mbps=level.io_mbps,
                   **{k: s.get(k) for k in IO_COLUMNS})
        self.writer.writerow([row[c] for c in COLUMNS])
        # A rough share of the level: about three steps per level, each settle plus judge long.
        typical = self.settle_s + self.judge_s
        within = min(0.95, (max(0, self.level_steps - 1) + min(1, elapsed / typical)) / 3)
        drops = "--" if s["usb_drops"] is None else s["usb_drops"]
        self.report("sample", "%s · %s · %s %.0f s · %s stalls/s · %s USB drops" % (
            self.level_label(level), label, phase, elapsed, row["stalls_per_s"], drops),
            row=row, elapsed=elapsed, phase=phase,
            run_s=round(self.machine.now() - self.started, 1),
            progress=round((self.level_index - 1 + within) / len(self.levels), 3))

    def level_label(self, level):
        return "Level %d of %d (%s)" % (self.level_index, len(self.levels), level.describe())

    def hold(self, level, floors, seconds, phase):
        self.machine.set_floors(floors)
        start = self.machine.now()
        while True:
            s = self.tick()
            elapsed = self.machine.now() - start
            self.record(s, level, floors, phase, elapsed, "warming up at %d/%d/%d %%" % floors)
            if elapsed >= seconds:
                return

    def step(self, level, rung, watts, floors=None, soak=False):
        """Judge one fan mix: a ladder rung, or `floors` (a quieter mix tried after that rung).

        The mix first settles: at least settle_s, then until the board temperatures stop changing,
        up to settle_max_s (soak_s for a level's first step). A light level's first step is held at
        least light_soak_min_s, settled or not, and up to light_soak_s: its drops build up over time.
        The judged window follows. A mix that keeps stalling, or drops USB packets after its
        minimum settling, while the board is not cooling is decided during settling."""
        mix = floors is not None
        floors = tuple(floors) if mix else self.ladder[rung]
        self.step_no += 1
        self.level_steps += 1
        label = ("quieter mix %d/%d/%d %%" if mix else "%d/%d/%d %%") % floors
        self.report("step", "%s · fans %s%s" % (self.level_label(level), label,
                                                " · heat soak" if soak else ""),
                    level=self.level_index, index=self.step_no, rung=rung, floors=list(floors), soak=soak)
        self.machine.set_floors(floors)
        start = self.machine.now()
        longest = self.settle_max_s if not soak else self.light_soak_s if level.light else self.soak_s
        least = max(self.settle_s, self.light_soak_min_s) if soak and level.light else self.settle_s
        expected = self.judge_s / self.period
        history, window = [], []
        settle_end = None
        early = is_settled = False
        while True:
            s = self.tick()
            elapsed = self.machine.now() - start
            if settle_end is None:
                history.append((elapsed, s))
                self.record(s, level, floors, "soak" if soak else "settle", elapsed, label)
                if elapsed < self.settle_s:
                    continue
                recent = [x for t, x in history if t > elapsed - self.judge_s]
                rate = mean(x["stalls_per_s"] for x in recent)
                # A USB drop once the minimum settling is over counts like the stall rate: daily-use
                # drops build up during a long quiet soak, not only in the last two minutes of it.
                dropped = any(x["usb_drops"] for t, x in history
                              if t > elapsed - self.judge_s and t >= self.settle_s)
                if (dropped or (rate is not None and rate > self.threshold)) and not cooling(history):
                    window, early = recent, True      # stalling and not getting better
                    watts.extend(x.get("gpu_w") for x in recent)
                    break
                if elapsed >= least and settled(history):
                    settle_end, is_settled = elapsed, True
                elif elapsed >= longest:
                    settle_end = elapsed
                continue
            self.record(s, level, floors, "judge", elapsed, label)
            window.append(s)
            watts.append(s.get("gpu_w"))
            if stall_certain(window, expected, self.threshold):
                early = True
                break
            if elapsed - settle_end >= self.judge_s:
                break
        verdict = judge(window, self.threshold)
        slopes = board_slopes(history)
        verdict.update(name="Level %d · %s" % (self.level_index, label), level=self.level_index,
                       step=self.step_no, rung=rung, floors=list(floors), early=early, mix=mix, soak=soak,
                       settle_s=round(settle_end if settle_end is not None else elapsed, 1),
                       settled=is_settled,
                       board_slope=round(max(slopes.values(), key=abs), 2) if slopes else None,
                       watts=mean(r.get("gpu_w") for r in window), cpu_w=mean(r.get("cpu_w") for r in window),
                       board_c=window[-1].get("board_c") if window else None,
                       # What the fans really did: the firmware can run them faster than the floors ask.
                       fan_rpm=[rpm if rpm is None else round(rpm)
                                for rpm in (mean(r.get(f + "_rpm") for r in window) for f in FANS)])
        # Chipset traffic while judged: what the SSDs really delivered, not the target.
        disk = mean(r.get("disk_read_mbps") for r in window)
        verdict["disk_read_mbps"] = disk if disk is None else round(disk, 1)
        # A step judged without the SSD reads it asked for (the reader paused for a hot SSD, or
        # could not keep up) says little about the chipset: clean then is not a clean result.
        verdict["io_target_mbps"] = level.io_mbps
        verdict["load_delivered"] = delivered = load_delivered(level.io_mbps, disk)
        self.steps.append(verdict)
        outcome = "stalls" if verdict["stalled"] else "clean" if delivered else (
            "clean, but SSD load not delivered (%.0f of %g MB/s)" % (disk, level.io_mbps))
        self.report("result", "%s · %s · mean %s · peak %s stalls/s · %s USB drops · settled %s%s%s" % (
            verdict["name"], outcome,
            fmt(verdict["mean"]), fmt(verdict["peak"]), verdict["usb_drops"],
            "in %.0f s" % verdict["settle_s"] if is_settled else "not reached by %.0f s" % verdict["settle_s"],
            "" if verdict["noise_db"] is None else " · noise %.1f dB(A)" % verdict["noise_db"],
            " (decided early)" if early else ""), **verdict)
        return verdict

    def level(self, level):
        self.level_steps = 0
        self.report("level", "%s, CPU %d thread%s%s" % (
            self.level_label(level), level.cpu_threads, "" if level.cpu_threads == 1 else "s",
            " in bursts" if level.light and level.cpu_threads else ""),
            index=self.level_index, total=len(self.levels), gpu_w=level.gpu_w,
            cpu_threads=level.cpu_threads, io_mbps=level.io_mbps, light=level.light)
        self.machine.start_load(level)
        quietest = len(self.ladder) - 1
        if self.level_index == 1 and self.warmup_s:
            self.hold(level, self.ladder[quietest], self.warmup_s, "warmup")
        watts = []
        clean = None
        # Quiet to loud: the first step soaks at the quietest floors, each stall raises them.
        for rung in range(quietest, -1, -1):
            if not self.step(level, rung, watts, soak=rung == quietest)["stalled"]:
                clean = rung
                break
        floors = self.ladder[clean] if clean is not None else (100, 100, 100)
        chosen, tried = floors, []
        # The clean ladder step's own measurement, when a microphone is in use.
        chosen_db = next((s["noise_db"] for s in reversed(self.steps) if s["level"] == self.level_index
                          and s["rung"] == clean and not s["mix"] and not s["stalled"]), None)
        if clean is not None:
            # Same heat, same rules: shift airflow off the whiny middle fan while it stays clean.
            # The noise model picks which mixes are worth trying; with a microphone, the measurement
            # decides whether a clean mix is really quieter.
            for shift in self.rebalance:
                candidate = rebalanced(floors, shift, self.weights)
                if candidate is None or noise_cost(candidate, self.weights) >= noise_cost(chosen, self.weights):
                    continue
                verdict = self.step(level, clean, watts, candidate)
                quieter = (verdict["noise_db"] is None or chosen_db is None
                           or verdict["noise_db"] <= chosen_db - MIC_MARGIN_DB)
                tried.append((shift, candidate, verdict["stalled"], verdict["noise_db"],
                              not verdict["stalled"] and quieter))
                if verdict["stalled"]:
                    break
                if quieter:
                    chosen, chosen_db = candidate, verdict["noise_db"]
        # The safe curve between levels: back to the quietest clean combination at once.
        self.machine.set_floors(chosen)
        self.machine.stop_load()
        measured = mean(watts)
        result = dict(level=self.level_index, target_gpu_w=level.gpu_w, cpu_threads=level.cpu_threads,
                      io_mbps=level.io_mbps,
                      gpu_w=round(measured if measured is not None else level.gpu_w, 1),
                      floors=list(chosen), ladder_floors=list(floors), rebalanced=chosen != floors,
                      tried=[dict(shift=s, floors=list(f), stalled=st, noise_db=db, kept=kept)
                             for s, f, st, db, kept in tried],
                      noise=round(noise_cost(chosen, self.weights), 4), noise_db=chosen_db,
                      rung=clean, clean=clean is not None, steps=self.level_steps)
        # The steps the result rests on: the clean ladder step and the mixes that stayed clean.
        result["load_delivered"] = all(s["load_delivered"] for s in self.steps
                                       if s["level"] == self.level_index and not s["stalled"])
        self.results.append(result)
        if clean is None:
            text = "not clean even at the loudest combination tried; table uses 100/100/100 %"
        elif chosen != floors:
            text = "quietest clean fans %d/%d/%d %% (moved from %d/%d/%d %%)" % (chosen + floors)
        else:
            text = "quietest clean fans %d/%d/%d %%" % floors
        if chosen_db is not None:
            text += ", %.1f dB(A)" % chosen_db
        if not result["load_delivered"]:
            text += "; judged without the full SSD load (%g MB/s asked), so it may be too quiet" % level.io_mbps
        self.report("level-result", "%s: %s" % (self.level_label(level), text), **result)
        return result

    def run(self):
        self.started = self.machine.now()
        for index, level in enumerate(self.levels, 1):
            self.level_index = index
            self.level(level)
        return build_table(self.results)


def fmt(value):
    return "--" if value is None else "%.2f" % value


def mains_online(root=Path("/sys/class/power_supply")):
    """True when a mains adapter is online, False when all are offline, None when none is found."""
    found = None
    for supply in sorted(root.glob("*")):
        if cal.rd(str(supply / "type")) == "Mains":
            online = cal.rd(str(supply / "online"))
            if online == "1":
                return True
            if online == "0":
                found = False
    return found


def die_with_parent():
    """Child processes get SIGTERM if this process dies, so load never outlives a crash."""
    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def usb_sink(name):
    """PipeWire object serial of the USB audio interface's sink, matched by ALSA card name."""
    out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=15, check=True).stdout
    for obj in json.loads(out):
        props = (obj.get("info") or {}).get("props") or {}
        if props.get("media.class") == "Audio/Sink" and props.get("alsa.card_name") == name:
            return str(props.get("object.serial"))
    return None


class Hardware:
    """The real machine: fan curves through asusctl, sensors, the stall counter, the USB link and
    the load generators. Single-threaded on purpose (children are started with preexec_fn)."""

    def __init__(self, stop, saved=None, fans=None, *, counter=True, usb_name="Volt 2", limits=LIMITS,
                 bound_s=4 * 3600, mic=None, report=lambda kind, message, **values: None):
        self.stop, self.saved, self.fans = stop, saved, fans
        self.report = report
        try:
            # Disk and network rates, measured the way the fan service logs them with a drop.
            self.io = core.sensor_module().IoRates()
        except (OSError, ImportError, SyntaxError, AttributeError):     # an older installed service
            self.io = None
        self.mic, self.meter = mic, None
        self.counter, self.usb_name, self.limits, self.bound_s = counter, usb_name, limits, bound_s
        self.changed = False
        self.curves = None
        self.player = self.silence = None
        self.loads = []
        self.ssd = None             # one ioload for the whole run; only its rate changes per level
        self.ssd_off = False        # it found nowhere to read from: do not start it again
        self.irq = None
        self.status_t = None
        self.usb_totals = {}        # per device: counted skips in the service's running totals
        self.drops = 0
        self.cpu_w = None
        self.quiet = 0
        self.workdir = tempfile.TemporaryDirectory(prefix="rog-autotune-")
        self.loadgen = None

    # -- setup and teardown -----------------------------------------------------------------
    def build_loadgen(self):
        self.loadgen = Path(self.workdir.name) / "loadgen"
        try:
            subprocess.run(["gcc", "-O2", "-pthread", "-o", str(self.loadgen), str(HERE / "loadgen.c")],
                           check=True, timeout=120, capture_output=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("Could not build tools/loadgen.c with gcc: %s" % exc) from None

    def start(self):
        self.build_loadgen()
        if self.counter and not cal.counter_ready():
            self.player = subprocess.Popen(cal.APLAY, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           preexec_fn=die_with_parent)
            if self.stop.wait(3):
                raise Cancelled()
            if self.player.poll() is not None or not cal.counter_ready():
                raise RuntimeError("Could not start the PCH stall counter")
        if self.usb_name:
            serial = usb_sink(self.usb_name)
            if not serial:
                raise RuntimeError("No PipeWire sink for the %s; connect it or use --no-usb" % self.usb_name)
            argv = ["pw-cat", "--playback", "--raw", "--format", "s16", "--rate", "48000", "--channels", "2",
                    "--media-role", "Production", "-P", '{ media.name = "rog-fand auto-tune silence" }',
                    "--target", serial, "-"]
            with open("/dev/zero", "rb") as zero:
                self.silence = subprocess.Popen(argv, stdin=zero, stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL, preexec_fn=die_with_parent)
            if self.stop.wait(2):
                raise Cancelled()
            if self.silence.poll() is not None:
                raise RuntimeError("Could not play silence to the %s through PipeWire" % self.usb_name)
        if self.mic:
            # Levels only, one per second; no audio is kept.
            self.meter = noise_meter.NoiseMeter(self.mic)
            try:
                if not self.meter.wait_signal(self.stop):
                    raise Cancelled()
            except ValueError as exc:
                raise RuntimeError(str(exc)) from None
        if self.counter:
            self.irq = (cal.hda_irqs(), time.monotonic())

    def close(self):
        try:
            try:
                self.stop_load()
            finally:
                self.end_ssd()
        finally:
            try:
                if self.meter is not None:
                    self.meter.close()
            finally:
                for proc in (self.silence, self.player):
                    end(proc)
            self.silence = self.player = None
            self.workdir.cleanup()

    # -- load -------------------------------------------------------------------------------
    def start_load(self, level):
        self.stop_load()
        bound = str(int(self.bound_s))
        if level.gpu_w:
            gpu = [sys.executable, "-I", str(HERE / "gpuload.py"), "--watts", "%g" % level.gpu_w,
                   "--seconds", bound, "--max-temp", str(self.limits["gpu_c"]), "--json"]
            self.loads.append(("GPU", self.spawn(gpu, "gpu")))
        if level.cpu_threads:
            # Light levels work in bursts, like desktop use; heavier ones stay steady.
            cpu = [str(self.loadgen), "cpu", str(level.cpu_threads), bound, *(BURST if level.light else ())]
            self.loads.append(("CPU", self.spawn(cpu, "cpu")))
        self.set_io(level.io_mbps)

    def set_io(self, mbps):
        """SSD reads at `mbps` (0: idle). ioload starts with the first level that wants reads and
        then stays for the run, so each SSD's file is written once; later levels send it a rate."""
        if mbps and self.ssd is None and not self.ssd_off:
            argv = [sys.executable, "-I", str(HERE / "ioload.py"), "--control", "--mbps", "0", "--seconds",
                    str(int(self.bound_s)), "--max-ssd-c", str(IO_MAX_SSD_C), "--json"]
            self.ssd = self.spawn(argv, "ssd", stdin=subprocess.PIPE)
        if self.ssd is not None:
            try:
                self.ssd.stdin.write(b"%g\n" % mbps)
                self.ssd.stdin.flush()
            except OSError:
                pass        # it has stopped; check_loads reports why

    def end_ssd(self):
        proc, self.ssd = self.ssd, None
        if proc is not None:
            try:
                end(proc)
            finally:
                for stream in (proc.stdin, proc.err):
                    with contextlib.suppress(OSError):
                        stream.close()

    def spawn(self, argv, name, stdin=None):
        err = open(Path(self.workdir.name) / (name + ".err"), "w+")
        try:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.DEVNULL, stderr=err,
                                    preexec_fn=die_with_parent)
        except BaseException:
            err.close()
            raise
        proc.err = err
        return proc

    def stop_load(self):
        self.set_io(0)      # the SSD reads idle; the process itself ends with the run (close)
        loads, self.loads = self.loads, []
        for _, proc in loads:
            try:
                end(proc)
            finally:
                proc.err.close()

    def check_loads(self):
        for name, proc in [*self.loads, *([("SSD", self.ssd)] if self.ssd is not None else [])]:
            code = proc.poll()
            if code is None:
                continue
            if name == "GPU" and code == 3:
                raise SafetyStop("GPU reached the %d C limit" % self.limits["gpu_c"])
            proc.err.seek(0)
            detail = proc.err.read().strip().splitlines()
            if name == "SSD" and code == IO_NO_TARGET:
                # Nowhere to read from is no reason to lose the run: go on without chipset I/O.
                self.ssd_off = True
                self.end_ssd()
                self.report("warning", "No SSD reads in this run%s. It continues without them."
                            % (" (%s)" % detail[-1][:200] if detail else ""))
                continue
            raise RuntimeError("The %s load generator stopped (exit %s)%s" % (
                name, code, ": " + detail[-1][:200] if detail else ""))

    # -- fans -------------------------------------------------------------------------------
    def set_floors(self, floors):
        curves = floor_curves(self.saved[0], floors)
        previous, self.curves = self.curves, None
        for fan in FANS:
            if self.stop.is_set():
                raise Cancelled()
            if cal.rd(PROFILE) != "performance":
                raise SafetyStop("The Performance profile changed")
            if previous is None or curves[fan] != previous[fan]:
                self.changed = True
                self.fans.set(fan, curves[fan])
        self.fans.command("--enable-fan-curves", "true")
        self.curves = curves

    # -- sampling ---------------------------------------------------------------------------
    def now(self):
        return time.monotonic()

    def wait(self, seconds):
        """Wait, reading the service status often enough that no 2 s sample of it is missed."""
        until = time.monotonic() + seconds
        while True:
            self.poll_status()
            left = until - time.monotonic()
            if left <= 0:
                return self.stop.is_set()
            if self.stop.wait(min(STATUS_POLL, left)):
                return True

    def poll_status(self):
        state, s = core.fan_service()
        if not self.usb_name:
            # CPU power is only reported, so a missing service just leaves it empty.
            self.cpu_w = s["sensors"].get("cpu_w") if s else None
            return
        if state != "Running":
            raise RuntimeError("Lost the fan service status (needed for USB drops and CPU power): %s" % state)
        self.cpu_w = s["sensors"].get("cpu_w")
        if s["t"] == self.status_t:
            return
        if s["usb"].get("error"):
            raise RuntimeError("USB monitoring is unavailable: %s" % s["usb"]["error"])
        first, self.status_t = self.status_t is None, s["t"]
        devices = s["usb"]["devices"]
        self.quiet = 0 if any(d.get("packets") for d in devices) else self.quiet + 1
        if self.quiet >= 5:
            raise RuntimeError("No USB audio traffic: is the %s connected?" % self.usb_name)
        # Skips in a stream's first second are start-up artefacts, as in the service's feedback.
        totals = s["usb"].get("totals")
        if not isinstance(totals, list):        # a service before 0.11: one interval per status
            self.drops += sum(max(0, d.get("skipped", 0) - d.get("warmup_skipped", 0)) for d in devices)
            return
        # The service's running counts per device: a status sample this loop missed (it blocks
        # for seconds in places) no longer takes its drops with it.
        for d in totals:
            key = d.get("bus"), d.get("dev")
            count = max(0, d.get("skipped", 0) - d.get("warmup_skipped", 0))
            before = self.usb_totals.get(key)
            self.usb_totals[key] = count
            if first:
                continue                        # what happened before this run is not its drops
            # A count that went backwards is a restarted service (or a reused device number).
            self.drops += count - before if before is not None and count >= before else count

    def sample(self):
        rate = None
        if self.counter:
            irq, now = cal.hda_irqs(), time.monotonic()
            if not cal.counter_ready() or (self.player is not None and self.player.poll() is not None):
                raise RuntimeError("Lost the PCH stall counter")
            last = self.irq
            if irq is not None and last and last[0] is not None and now > last[1]:
                rate = max(0.0, (irq - last[0]) / (now - last[1]) - cal.NORMAL)
            self.irq = (irq, now)
        if self.silence is not None and self.silence.poll() is not None:
            raise RuntimeError("The silent stream to the %s stopped" % self.usb_name)
        if self.meter is not None and not self.meter.alive():
            raise RuntimeError("The microphone recording stopped")
        self.check_loads()
        drops, self.drops = self.drops, 0
        gpu_c, gpu_w = cal.gpu()
        rpm = core.read_fans()
        io = self.io.sample(time.monotonic()) if self.io else {}
        net = [io.get(k) for k in ("net_rx_mbps", "net_tx_mbps") if io.get(k) is not None]
        return dict(disk_read_mbps=io.get("disk_read_mbps"), disk_write_mbps=io.get("disk_write_mbps"),
                    net_mbps=round(sum(net), 2) if net else None, stalls_per_s=rate, usb_drops=drops if self.usb_name else None, cpu_w=self.cpu_w,
                    gpu_w=gpu_w, gpu_c=gpu_c, cpu_c=cal.zone("x86_pkg_temp"), board_c=cal.zone("SEN3"),
                    profile=cal.rd(PROFILE), ac=mains_online(), **{f + "_rpm": rpm[f + "_rpm"] for f in FANS},
                    noise_db=self.meter.level() if self.meter is not None else None, **core.board_temps())


def end(proc):
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class Reporter:
    def __init__(self, panel_json):
        self.panel_json = panel_json

    def __call__(self, kind, message, **values):
        if self.panel_json:
            print(json.dumps(dict(kind=kind, message=message, **values)), flush=True)
        elif kind != "sample" or values.get("elapsed", 0) % 30 < PERIOD:
            print(message, flush=True)


def atomic_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix="." + path.name + "-",
                                     delete=False) as out:
        json.dump(data, out, indent=1)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def preflight(a):
    if not core.HDA_LABEL:
        raise ValueError("The internal PCH sound device is unavailable")
    if "RUNNING" in cal.rd(cal.PCM + "/status", "") and not cal.counter_ready():
        raise ValueError("The internal sound device is busy")
    if cal.rd(PROFILE) != "performance":
        raise ValueError("Select the Performance profile for auto-tune")
    if mains_online() is not True:
        raise ValueError("Connect the power adapter for auto-tune")
    if getattr(a, "mic", None):
        noise_meter.check_source(a.mic)     # refuses the built-in inputs before anything changes
    state = core.fan_service()[0]
    if a.usb and state != "Running":
        raise ValueError("Auto-tune reads USB drops from the fan service; it is %s" % state.lower())


def run(a, levels, ladder, stop):
    report = Reporter(a.panel_json)
    preflight(a)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    model_out = Path(a.model_out) if a.model_out else out.with_suffix(".model.json")
    outcome = dict(cancelled=False, safety=None)
    table = None
    with contextlib.ExitStack() as stack:
        stack.enter_context(cal.calibration_lease())
        if cal.rd(PROFILE) != "performance":
            raise ValueError("Select the Performance profile for auto-tune")
        saved = cal.snapshot()
        fans = cal.Fans(False)
        hw = Hardware(stop, saved, fans, usb_name=a.usb or None, bound_s=a.max_minutes * 60 + 600,
                      mic=getattr(a, "mic", None), report=report)
        # Keep partial samples private until the CSV can be published atomically.
        fh = stack.enter_context(tempfile.NamedTemporaryFile(mode="w", newline="", dir=out.parent,
                                                              prefix=".autotune-", delete=False))
        writer = csv.writer(fh)
        writer.writerow(COLUMNS)
        preset = PRESETS[getattr(a, "preset", "full")]
        tuner = Tuner(hw, levels, ladder, report, writer, settle_s=a.settle, settle_max_s=a.settle_max,
                      soak_s=a.soak, judge_s=a.judge, light_soak_min_s=getattr(a, "light_soak_min", None),
                      light_soak_s=getattr(a, "light_soak", None),
                      rebalance=() if getattr(a, "no_rebalance", False) else preset["rebalance"],
                      warmup_s=a.warmup, max_s=a.max_minutes * 60)
        try:
            hw.start()
            table = tuner.run()
        except Cancelled:
            outcome["cancelled"] = True
        except SafetyStop as exc:
            outcome["safety"] = str(exc)
            report("safety", "Stopped: %s. Load ended; restoring the saved curves." % exc, reason=str(exc))
        finally:
            try:
                hw.stop_load()
            finally:
                try:
                    if hw.changed:
                        cal.restore(fans, saved)
                        report("restore", "Saved Performance curves and enable flags restored.")
                finally:
                    try:
                        hw.close()
                    finally:
                        fh.flush()
                        os.fsync(fh.fileno())
                        fh.close()
                        os.replace(fh.name, out)
        outcome["cancelled"] = outcome["cancelled"] or stop.is_set()
        if table is not None and not outcome["cancelled"]:
            proposal = dict(version=1, source="tools/autotune.py", preset=getattr(a, "preset", "full"),
                            created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            table=table, levels=tuner.results, steps=tuner.steps,
                            ladder=[list(f) for f in tuner.ladder], method="quiet-first, heat-soaked",
                            settle_s=a.settle, settle_max_s=a.settle_max, soak_s=a.soak, judge_s=a.judge,
                            light_soak_min_s=tuner.light_soak_min_s, light_soak_s=tuner.light_soak_s,
                            settle_slope=SETTLE_SLOPE, stall_limit=STALL_LIMIT, log=out.name)
            atomic_json(model_out, proposal)
            short = [str(r["level"]) for r in tuner.results if not r["load_delivered"]]
            report("proposal", "Proposed table saved to %s%s" % (model_out, "" if not short else (
                ". Level%s %s judged without the full SSD load: that part of the table may be too quiet"
                % ("" if len(short) == 1 else "s", ", ".join(short)))),
                table=table, levels=tuner.results, path=str(model_out), log=str(out),
                load_not_delivered=[int(n) for n in short])
        message = ("Cancelled." if outcome["cancelled"] else
                   "Stopped for safety: %s." % outcome["safety"] if outcome["safety"] else "Completed.")
        report("done", message, log=str(out), **outcome)
    return table, tuner, outcome


def check_load(a, levels, stop):
    """Hold each level's load for a while and report the power it reaches. Fans are not touched."""
    report = Reporter(a.panel_json)
    if mains_online() is not True:
        raise ValueError("Connect the power adapter first")
    hw = Hardware(stop, counter=False, usb_name=None, report=report)
    try:
        hw.build_loadgen()
        for index, level in enumerate(levels, 1):
            hw.start_load(level)
            start = hw.now()
            rows = []
            while hw.now() - start < a.check_load:
                if hw.wait(PERIOD):
                    report("done", "Cancelled.", cancelled=True)
                    return
                s = hw.sample()
                reason = safety_reason(s, performance=False)
                if reason:
                    report("safety", "Stopped: %s." % reason, reason=reason)
                    return
                rows.append(s)
            hw.stop_load()
            tail = rows[len(rows) // 2:]
            values = dict(target_gpu_w=level.gpu_w, cpu_threads=level.cpu_threads, io_mbps=level.io_mbps,
                          disk_read_mbps=mean(r["disk_read_mbps"] for r in tail),
                          gpu_w=mean(r["gpu_w"] for r in tail), cpu_w=mean(r["cpu_w"] for r in tail),
                          gpu_c=max((r["gpu_c"] for r in rows if r["gpu_c"] is not None), default=None),
                          cpu_c=max((r["cpu_c"] for r in rows if r["cpu_c"] is not None), default=None))
            report("check", "GPU target %.0f W: %s W measured, CPU %d threads: %s W, SSD target %g MB/s: %s "
                   "read, max GPU %s C, CPU %s C" % (
                       level.gpu_w, fmt(values["gpu_w"]), level.cpu_threads, fmt(values["cpu_w"]),
                       level.io_mbps, fmt(values["disk_read_mbps"]), values["gpu_c"], values["cpu_c"]),
                   index=index, **values)
        report("done", "Completed.", cancelled=False)
    finally:
        hw.close()


def plan(a, levels, ladder):
    preset = PRESETS[a.preset]
    print("Preset: %s (about %s minutes, loud)." % (a.preset, preset["minutes"]))
    print("Levels (coolest first): " + ", ".join(
        "%s + %d CPU thread%s%s%s" % ("GPU %g W" % lv.gpu_w if lv.gpu_w else "GPU idle", lv.cpu_threads,
                                    "" if lv.cpu_threads == 1 else "s",
                                    " in bursts" if lv.light and lv.cpu_threads else "",
                                    " + SSD %g MB/s" % lv.io_mbps if lv.io_mbps else "") for lv in levels))
    if not any(lv.io_mbps for lv in levels):
        print("Chipset load: off (no SSD reads).")
    print("Fan ladder (cpu/gpu/middle %), climbed from quiet to loud: "
          + "  ".join("%d/%d/%d" % f for f in reversed(ladder)))
    print("Each level starts at the quietest floors and soaks up to %d s until the board and memory "
          "temperatures change by at most %.1f C/min; a stall raises the floors one step." % (a.soak, SETTLE_SLOPE))
    if any(lv.light for lv in levels):
        print("Light levels (GPU %d W or less) soak at least %d s and up to %d s."
              % (LIGHT_GPU_W, a.light_soak_min, a.light_soak))
    print("Steps settle %d-%d s, then are judged on the next %d s%s; stops after %d minutes."
          % (a.settle, a.settle_max, a.judge, "; first level warms up %d s" % a.warmup if a.warmup else "",
             a.max_minutes))
    print("Limits: CPU %(cpu_c)d C, GPU %(gpu_c)d C, board %(board_c)d C; mains power; Performance profile."
          % LIMITS)
    print("Stall rule: mean above %.1f/s on the internal counter, or any USB drop%s." % (
        STALL_LIMIT, "" if a.usb else " (USB not measured: --no-usb)"))
    if getattr(a, "mic", None):
        print("Noise: measured from %s (A-weighted, relative dB, levels only); a quieter mix must "
              "measure at least %.1f dB lower." % (a.mic, MIC_MARGIN_DB))
    else:
        print("Noise: estimated from fan speeds (no microphone).")
    if a.no_rebalance:
        print("Quieter-mix search: off (--no-rebalance).")
    else:
        shifts = preset["rebalance"]
        print("Quieter-mix search: after each level's quietest clean step, move %s points from the middle "
              "fan to the CPU and GPU fans while that scores quieter and stays clean (noise weights "
              "cpu/gpu/middle %g/%g/%g, sound ~ speed^%d); up to %d extra step%s per level."
              % (" then ".join(map(str, shifts)), *NOISE_WEIGHTS, NOISE_EXPONENT, len(shifts),
                 "" if len(shifts) == 1 else "s"))
    print("Log: %s" % a.out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--preset", choices=sorted(PRESETS), default="full",
                    help="full (about 95-195 min) or quick (about 40-80 min); sets the defaults below")
    ap.add_argument("--levels", help="GPU watts:CPU threads[:SSD MB/s], comma separated; GPU 0 is no GPU "
                    "load (full: %s; quick: %s)" % (LEVELS, PRESETS["quick"]["levels"]))
    ap.add_argument("--io-mbps", type=float, metavar="N",
                    help="SSD reads at every level that names no rate, MB/s over all NVMe disks (default %d)"
                    % IO_MBPS)
    ap.add_argument("--no-io", action="store_true", help="no SSD reads (same as --io-mbps 0)")
    ap.add_argument("--ladder", help="fan floors written loud to quiet, cpu,gpu,mid;... and climbed from the quiet end (default: the preset's ladder)")
    ap.add_argument("--settle", type=int, help="minimum seconds a fan mix settles before judging (full 180, quick 120)")
    ap.add_argument("--settle-max", type=int, help="longest settling while temperatures move (full 360, quick 240)")
    ap.add_argument("--soak", type=int, help="longest heat soak at a level's quietest floors (full 720, quick 480)")
    ap.add_argument("--light-soak-min", type=int,
                    help="shortest heat soak at a light level (GPU 25 W or less), settled or not (full 900, quick 600)")
    ap.add_argument("--light-soak", type=int, help="longest heat soak at a light level (full 1200, quick 900)")
    ap.add_argument("--judge", type=int, help="judge each step on the next N seconds (full 120, quick 90)")
    ap.add_argument("--warmup", type=int, help="extra seconds of heat before the first level (default 0)")
    ap.add_argument("--max-minutes", type=int, help="stop if the run takes longer (full 240, quick 100)")
    ap.add_argument("--usb", default="Volt 2", help="ALSA card name of the USB audio interface")
    ap.add_argument("--no-usb", dest="usb", action="store_const", const="", help="do not measure USB drops")
    ap.add_argument("--out", default=str(core.log_dir() / time.strftime("autotune-%Y%m%d-%H%M.csv")))
    ap.add_argument("--model-out", help="proposal JSON (default: beside the CSV, .model.json)")
    ap.add_argument("--panel-json", action="store_true", help="emit progress as JSON lines")
    ap.add_argument("--no-rebalance", action="store_true",
                    help="skip the quieter-mix search (ladder steps only)")
    ap.add_argument("--mic", metavar="SOURCE",
                    help="measure fan noise from this PipeWire input (levels only, no audio kept); the "
                         "quieter-mix search then keeps a mix only if it measures quieter")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--plan", "--dry-run", action="store_true", help="print the plan; change nothing")
    mode.add_argument("--check-load", type=int, metavar="SECONDS", help="hold each level; fans untouched")
    a = ap.parse_args(argv)
    preset = PRESETS[a.preset]
    for key in ("levels", "settle", "settle_max", "soak", "judge", "warmup", "max_minutes", "light_soak_min",
                "light_soak", "io_mbps"):
        if getattr(a, key) is None:          # explicit options win over the preset
            setattr(a, key, preset[key])
    if a.no_io:
        a.io_mbps = 0
    try:
        if not 0 <= a.io_mbps <= 3000:
            raise ValueError("--io-mbps must be 0-3000")
        levels = parse_levels(a.levels, a.io_mbps)
        ladder = parse_ladder(a.ladder) if a.ladder else check_ladder(preset["ladder"])
    except ValueError as exc:
        ap.error(str(exc))
    if (a.judge < PERIOD or not 0 < a.settle <= a.settle_max <= a.soak or a.warmup < 0
            or a.max_minutes <= 0 or not 0 < a.light_soak_min <= a.light_soak):
        ap.error("need --judge >= 2, 0 < --settle <= --settle-max <= --soak, 0 < --light-soak-min <= "
                 "--light-soak, --warmup >= 0 and a positive --max-minutes")
    if a.check_load is not None and a.check_load < 2 * PERIOD:
        ap.error("--check-load needs at least 4 seconds")
    if a.plan:
        plan(a, levels, ladder)
        return 0
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    if a.check_load is not None:
        check_load(a, levels, stop)
        return 0
    table, tuner, outcome = run(a, levels, ladder, stop)
    if not a.panel_json:
        print("\nLevel results:")
        for r in tuner.results:
            print("  GPU %5.1f W (target %g), CPU %d threads, SSD %g MB/s: %s" % (
                r["gpu_w"], r["target_gpu_w"], r["cpu_threads"], r["io_mbps"],
                "%d/%d/%d %%" % tuple(r["floors"]) if r["clean"] else "never clean, 100/100/100 %")
                + ("" if r["load_delivered"] else "  (SSD load not delivered)"))
        if table:
            print("\nProposed table (service/config.example.json format):")
            print(json.dumps({"table": table}, indent=1))
            print("Review and install it from the panel's Calibrate tab.")
        print("Log:", a.out)
    # 3: stopped by a safety limit (reported, curves restored); errors exit with 1 and a message.
    return 3 if outcome["safety"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
