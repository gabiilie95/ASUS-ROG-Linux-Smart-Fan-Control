#!/usr/bin/python3
"""Fan controller for the ASUS G814JZ: raises fan floors in the protected platform profiles."""
import argparse
from collections import deque
import csv
import fcntl
from datetime import datetime, timezone
import io
import json
import logging
import math
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

# systemd runs Python in isolated mode. Import only from the installed sibling directory.
HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
from rog_sensors import (BOARD_TEMPS, FANS, IO_TOTALS, PROFILE, IoRates, Sensors, UsbMonitor, board_temps,
                         io_summary, read)

VERSION = 1
RUN = Path("/run/rog-fand")
STATE = Path("/var/lib/rog-fand")
ETC = Path("/etc/rog-fand")
LOG = Path("/var/log/rog-fand")
ZERO = (0, 0, 0)
PRESETS = {"light": (35, 40, 70), "heavy": (80, 80, 80), "max": (100, 100, 100)}
# Platform profiles asusd keeps fan curves for. Performance always runs the configured base curve;
# in the others the service leaves the laptop's own curves alone until the floors are above zero.
CONTROL_PROFILES = ("performance", "balanced", "quiet")
STORED_RE = re.compile(r"fan:\s*(\w+),\s*pwm:\s*\(([^)]*)\),\s*temp:\s*\(([^)]*)\),\s*enabled:\s*(true|false)")
MODES = {"auto", "off", *("preset:" + name for name in PRESETS)}
# Readings the decision depends on. RAPL (reported heat only) and usbmon (feedback only) are
# deliberately absent: losing them must not force the loud fallback.
ESSENTIAL = ("gpu_w", "cpu_c", "board_c", "cpu_rpm", "gpu_rpm", "mid_rpm")
# A reading counts as failed only after this many consecutive missing samples (2 s each). A single
# gap at start-up or a momentary NVML error would otherwise jump to the fallback and, through the
# 60 s hold and 5-point steps, keep the fans loud for about six minutes.
MISSING_LIMIT = 3
# Timing defaults before 2026-11-17. An installed config.json was generated as a full copy of the
# example, so values equal to these are treated as unset and pick up the current defaults.
OLD_TIMING_DEFAULTS = {"fall_s": (60,), "hold_s": (60,), "down_step_s": (20,), "clean_s": (1800, 900)}
# Learned state file format. Version 1 was {"margins": {table row: points}} without a version;
# version 2 kept a level and the highest level that dropped per cell, without the tallies.
STATE_VERSION = 3
NOISE_EXPONENT = 5      # fan sound power grows roughly with speed^5; same value as tools/autotune.py
BOOST = (10, 10, 20)    # temporary extra for the sample that sees the drops, middle-heavy
GPU_BAND_HYST_W = 5
BOARD_BAND_HYST_C = 3
REPEAT_BOOST_S = 600    # a second boost in the same situation this soon doubles the step up
MAX_LEVEL = 300         # three fans at 100
PRIOR_DROPS = 0.5       # every level starts as if it had seen half a drop in learn_prior_h hours
MAX_TALLY = 12          # levels with evidence kept per cell


def atomic_write(path, text, mode=0o600, owner=None):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + "-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            if owner:
                os.fchown(out.fileno(), owner.pw_uid, owner.pw_gid)
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_text())


def number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise ValueError(f"expected a number between {low} and {high}")
    return value


def triple(values, low=0, high=100):
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        raise ValueError("expected three values in cpu/gpu/mid order")
    return tuple(number(v, low, high) for v in values)


def multiple(value, low=0, high=MAX_LEVEL):
    if type(value) != int or not low <= value <= high or value % 5:
        raise ValueError(f"expected a multiple of 5 between {low} and {high}")
    return value


def band_edges(values, low, high):
    if (not isinstance(values, list) or len(values) > 8
            or any(a >= b for a, b in zip(values, values[1:]))):
        raise ValueError("expected up to eight increasing band edges")
    return [number(v, low, high) for v in values]


def validate_base(base):
    if set(base) != set(FANS):
        raise ValueError("base needs cpu, gpu and mid curves")
    for fan, points in base.items():
        if len(points) != 8:
            raise ValueError(f"{fan} needs eight points")
        prev_t, prev_pwm = 29, 0
        for temp, pwm in points:
            if type(temp) != int or type(pwm) != int:
                raise ValueError("curve points must be integers")
            if not prev_t < temp <= 100 or not prev_pwm <= pwm <= 255:
                raise ValueError(f"invalid {fan} temperature or PWM sequence")
            prev_t, prev_pwm = temp, pwm
        if prev_pwm != 255:
            raise ValueError(f"{fan} must reach full PWM")


def build_curves(base, floors):
    validate_base(base)
    return {fan: [(temp, max(pwm, math.ceil(pct * 255 / 100))) for temp, pwm in base[fan]]
            for fan, pct in zip(FANS, triple(floors))}


def config(installed=False):
    cfg = read_json(HERE / "config.example.json")
    if installed:
        overrides = read_json(ETC / "config.json")
        if not isinstance(overrides, dict) or overrides.keys() - cfg.keys():
            raise ValueError("invalid config keys")
        cfg.update(migrate_timing(overrides))
        try:
            cfg["table"] = read_json(ETC / "model.json")["table"]
        except FileNotFoundError:
            pass
    validate_base(cfg["base_curve"])
    triple(cfg["fallback"])
    triple(cfg["noise_weights"], 0, 100)
    for k in ("rise_s", "fall_s", "hold_s", "down_step_s", "hot_down_step_s", "clean_s"):
        number(cfg[k], 0.001, 86400)
    number(cfg["max_down_step"], 5, 100)
    number(cfg["max_up_step"], 5, 100)
    number(cfg["hot_board_c"], 30, 110)
    number(cfg["quick_boost_drops"], 1, 1e6)
    band_edges(cfg["learn_gpu_bands_w"], 1, 1000)
    band_edges(cfg["learn_board_bands_c"], 20, 110)
    for k in ("learn_up_step", "learn_down_step"):
        multiple(cfg[k], 5)
    number(cfg["learn_probe_s"], 60, 2592000)        # ignored since 0.11: retries follow the evidence
    number(cfg["learn_target_h"], 0.1, 10000)
    number(cfg["learn_confidence"], 0.5, 0.999)
    number(cfg["learn_half_life_h"], 1, 100000)
    number(cfg["learn_prior_h"], 0.1, 100000)
    if gamma_p(PRIOR_DROPS, cfg["learn_prior_h"] / cfg["learn_target_h"]) < cfg["learn_confidence"]:
        # Otherwise a level with a faded drop would never count as safe again.
        raise ValueError("learn_prior_h is too small for learn_target_h and learn_confidence")
    triple(cfg["learn_cap"])
    if type(cfg["log_csv"]) != bool:
        raise ValueError("log_csv must be a boolean")
    profiles = cfg["profiles"]
    if (not isinstance(profiles, list) or len(set(profiles)) != len(profiles)
            or not set(profiles) <= set(CONTROL_PROFILES)):
        raise ValueError("profiles must list distinct names from " + ", ".join(CONTROL_PROFILES))
    user = cfg.get("control_user")
    if user is not None:
        if not isinstance(user, str):
            raise ValueError("control_user must be a user name or null")
        try:
            pwd.getpwnam(user)
        except KeyError:
            raise ValueError(f"control_user {user!r} does not exist") from None
    validate_table(cfg["table"])
    return cfg


def validate_table(table):
    last = -1
    for row in table:
        threshold = number(row["min_gpu_w"], 0, 1000)
        if threshold <= last or (last == -1 and threshold != 0):
            raise ValueError("GPU thresholds must start at zero and increase")
        triple(row["floors"])
        last = threshold
    if last == -1:
        raise ValueError("empty GPU table")
    return table


MODEL_PRESETS = ("quick", "full")     # which auto-tune run produced a model, for the panel


def write_model(text, preset=None):
    """Install an auto-tune table as model.json (root; the panel runs this through pkexec), then
    restart the service so it loads it. Accepts only whole numbers in the table's own shape."""
    if preset is not None and preset not in MODEL_PRESETS:
        raise ValueError("unknown auto-tune preset")
    if len(text) > 4096:
        raise ValueError("model too large")
    table = json.loads(text)
    if not isinstance(table, list) or not 1 <= len(table) <= 16:
        raise ValueError("expected a list of 1 to 16 table rows")
    for row in table:
        if (not isinstance(row, dict) or set(row) != {"min_gpu_w", "floors"}
                or type(row["min_gpu_w"]) != int or not isinstance(row["floors"], list)
                or any(type(v) != int for v in row["floors"])):
            raise ValueError("rows must be {\"min_gpu_w\": int, \"floors\": [int, int, int]}")
    validate_table(table)
    model = dict(version=1, source="auto-tune", table=table,
                 written=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if preset:
        model["preset"] = preset
    atomic_write(ETC / "model.json", json.dumps(model, indent=1) + "\n", 0o644)
    # try-restart: only a running service is restarted; a stopped one reads the model at start.
    subprocess.run(["/usr/bin/systemctl", "try-restart", "rog-fand.service"], check=True, timeout=180)


def migrate_timing(overrides):
    """Drop timing values that are just the old defaults, so updates bring the new ones."""
    return {k: v for k, v in overrides.items()
            if not any(type(v) in (int, float) and v == old for old in OLD_TIMING_DEFAULTS.get(k, ()))}


def parse_mode(raw):
    mode = raw.decode("ascii").removesuffix("\n")
    if mode not in MODES:
        raise ValueError("unknown or malformed mode")
    return mode


class Gaps:
    """Track consecutive missing essential readings and briefly hold the last GPU power."""
    def __init__(self):
        self.missing = dict.fromkeys(ESSENTIAL, 0)
        self.last_gpu = None

    def update(self, values):
        for key in ESSENTIAL:
            # Keys a caller does not provide are not counted as missing.
            if key in values:
                self.missing[key] = self.missing[key] + 1 if values[key] is None else 0
        gpu = values.get("gpu_w")
        if gpu is not None:
            self.last_gpu = gpu
        elif self.missing["gpu_w"] < MISSING_LIMIT:
            gpu = self.last_gpu
        degraded = any(count >= MISSING_LIMIT for count in self.missing.values())
        return gpu, degraded


def read_mode(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular mode file")
        return parse_mode(os.read(fd, 64))
    finally:
        os.close(fd)


def smooth(previous, value, dt, cfg):
    if value is None or previous is None:
        return value
    tau = cfg["rise_s"] if value > previous else cfg["fall_s"]
    return previous + (value - previous) * -math.expm1(-dt / tau)


class Ramp:
    """Up quickly (at most max_up_step points per sample, so a game starting is a quick ramp, not a
    jump); down after a hold, in steps. Steps cover a third of the gap (5 to
    max_down_step points) every down_step_s, so large gaps close quickly and the last points
    gently. While the board is heat-soaked (hot_board_c and above) it keeps the cautious pace of
    5 points every hot_down_step_s. A mode the user picks skips the hold."""
    def __init__(self):
        self.floors = ZERO
        self.down_at = [None] * 3

    def step(self, target, now, cfg, board=None, skip_hold=False):
        hot = board is not None and board >= cfg["hot_board_c"]
        levels = list(self.floors)
        for i, (old, wanted) in enumerate(zip(self.floors, target)):
            # Start going down only past the 5-point dead band; once going, finish at the target.
            if wanted <= old - 5 or (wanted < old and self.down_at[i] is not None):
                if self.down_at[i] is None or skip_hold:
                    self.down_at[i] = min(self.down_at[i] or math.inf, now if skip_hold else now + cfg["hold_s"])
                if now >= self.down_at[i]:
                    step = 5 if hot else min(cfg["max_down_step"], max(5, math.ceil((old - wanted) / 3)))
                    levels[i] = max(wanted, old - step)
                    self.down_at[i] = now + (cfg["hot_down_step_s"] if hot else cfg["down_step_s"])
            else:
                self.down_at[i] = None
                if wanted >= old + 5:
                    levels[i] = min(wanted, old + cfg["max_up_step"])
        self.floors = tuple(levels)
        return self.floors


def row_for(table, watts):
    return next(row for row in reversed(table) if row["min_gpu_w"] <= watts)


def band(value, edges, current, hyst):
    """Lower edge of the band `value` is in (0 below the first edge). Going up happens at the edge;
    leaving `current` downwards needs `hyst` below its edge, so a reading on an edge does not flip."""
    new = max([0] + [e for e in edges if value >= e])
    return current if current is not None and new < current < value + hyst else new


def span(low, edges):
    return [low, next((e for e in edges if e > low), None)]


def spread(row_floors, level, weights, cap):
    """The table row's floors plus `level` airflow points, handed out in 5-point steps. Each step goes
    to the fan where it adds the least noise (weight * speed^5; ties go cpu, gpu, mid), so the three
    rise together and the weighted middle fan trails. No fan passes its cap or drops below the row."""
    floors = list(row_floors)
    for _ in range(int(level) // 5):
        costs = [(w * (((p + 5) / 100) ** NOISE_EXPONENT - (p / 100) ** NOISE_EXPONENT), i)
                 for i, (p, w, top) in enumerate(zip(floors, weights, cap)) if p + 5 <= top]
        if not costs:
            break
        floors[min(costs)[1]] += 5
    return tuple(floors)


def cap_level(row_floors, cap):
    """The level at which spread() has every fan at its cap."""
    return sum(max(0, int(top - p) // 5 * 5) for p, top in zip(row_floors, cap))


def gamma_p(a, x):
    """Regularized lower incomplete gamma function P(a, x): the chance that a Gamma(a) value is at
    most x. Series below a + 1, continued fraction above (the usual split; both converge fast)."""
    if x <= 0:
        return 0.0
    scale = math.exp(a * math.log(x) - x - math.lgamma(a))
    if x < a + 1:
        term = total = 1 / a
        n = a
        while term > total * 1e-14:
            n += 1
            term *= x / n
            total += term
        return min(1.0, total * scale)
    tiny = 1e-300
    b = x + 1 - a
    c, d = 1 / tiny, 1 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2
        d = an * d + b
        c = b + an / c
        d = 1 / (d if abs(d) > tiny else tiny)
        c = c if abs(c) > tiny else tiny
        h *= d * c
        if abs(d * c - 1) < 1e-14:
            break
    return max(0.0, 1 - h * scale)


def gamma_quantile(p, a):
    """The value a Gamma(a) variable stays below with probability p (bisection on gamma_p). Times
    learn_target_h it is the hours a level needs to count as safe with a - 0.5 drops: the numbers
    in the README and the tests. Memory.safe() asks the same question through gamma_p directly."""
    low, high = 0.0, max(1.0, a)
    while gamma_p(a, high) < p:
        high *= 2
    for _ in range(100):
        mid = (low + high) / 2
        if gamma_p(a, mid) < p:
            low = mid
        else:
            high = mid
    return high


def blank_cell(**fields):
    return dict(dict(level=0, clean_s=0, drops=0, last_drop=None, tally={}), **fields)


class Memory:
    """What auto mode has learned, per situation. A cell is a GPU-power band and a board-temperature
    band ("<gpu edge>|<board edge>"), independent of the table rows, so a new table keeps the memory.
    `level` is the added airflow (points over the three fans together) and `clean_s` the clean
    streaming time since it last changed. `tally` is the evidence: per level, the seconds of clean
    streaming and the drop boosts seen there, both fading with streaming time in the cell. A level
    counts as safe when its drop rate is, with learn_confidence, below one per learn_target_h (see
    safe() and breaking()); `drops` and `last_drop` are plain history."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.cells = {}
        self.recent = {}          # per cell, this run only: last boost time, boosts at the cap
        self.notes = []           # journal events for the caller to publish
        self.cache = {}           # per cell: estimate() and the wait for a held level
        self.aged = 0             # counted seconds since the cache was cleared
        self.urgent = self.dirty = self.unreadable = False

    def keys(self):
        return {f"{g:g}|{b:g}" for g in [0, *self.cfg["learn_gpu_bands_w"]]
                for b in [0, *self.cfg["learn_board_bands_c"]]}

    @classmethod
    def load(cls, raw, cfg):
        """Tolerant: whatever is malformed is dropped, the rest is kept."""
        memory = cls(cfg)
        if isinstance(raw, dict) and "version" not in raw and "margins" in raw:
            memory.migrate(raw["margins"])
        elif (not isinstance(raw, dict) or type(raw.get("version")) != int
              or raw["version"] not in (2, STATE_VERSION)):
            memory.unreadable = True
        else:
            cells = raw.get("cells")
            parse = cls.parse_v2 if raw["version"] == 2 else cls.parse
            for key in memory.keys() & (cells.keys() if isinstance(cells, dict) else set()):
                try:
                    memory.cells[key] = parse(cells[key])
                except (AttributeError, TypeError, ValueError):
                    continue
            try:
                old = validate_table(raw["table"])
            except (KeyError, TypeError, ValueError):
                old = cfg["table"]
            memory.rebase(old)
            # An older format is rewritten at once.
            memory.urgent = memory.urgent or (raw["version"] != STATE_VERSION and bool(memory.cells))
        return memory

    @staticmethod
    def parse(cell):
        c = blank_cell(**cell)
        if c.keys() != blank_cell().keys():
            raise ValueError("unknown cell field")
        multiple(c["level"])
        number(c["clean_s"], 0, 1e9)
        if type(c["drops"]) != int or not 0 <= c["drops"] <= 1e9:
            raise ValueError("invalid drops")
        if not (c["last_drop"] is None or (isinstance(c["last_drop"], str) and len(c["last_drop"]) <= 40)):
            raise ValueError("invalid cell")
        if not isinstance(c["tally"], dict) or len(c["tally"]) > 4 * MAX_TALLY:
            raise ValueError("invalid tally")
        tally = {}
        for level, entry in c["tally"].items():
            if not isinstance(entry, list) or len(entry) != 2 or str(int(level)) != level:
                raise ValueError("invalid tally")
            tally[multiple(int(level))] = [number(entry[0], 0, 1e9), number(entry[1], 0, 1e4)]
        c["tally"] = tally
        Memory.prune(c)
        return c

    @staticmethod
    def parse_v2(cell):
        """Version 2 kept a level, the highest level that dropped (`bad`) and probe counters. The same
        behaviour as evidence: the clean time at the level, and at `bad` one drop plus one per failed
        probe, so the cell still holds one step above it and tries below only later."""
        old = dict(level=0, bad=None, clean_s=0, probe_n=0, probed=False, drops=0, last_drop=None)
        c = {**old, **cell}
        if c.keys() != old.keys() or type(c["probed"]) != bool:
            raise ValueError("unknown cell field")
        if type(c["probe_n"]) != int or not 0 <= c["probe_n"] <= 1e9:
            raise ValueError("invalid probe_n")
        new = Memory.parse({k: c[k] for k in ("level", "clean_s", "drops", "last_drop")})
        if c["clean_s"]:
            new["tally"][c["level"]] = [c["clean_s"], 0]
        if c["bad"] is not None:
            new["tally"].setdefault(multiple(c["bad"]), [0, 0])[1] += 1 + min(c["probe_n"], 3)
        return new

    def migrate(self, margins):
        """Version 1 kept one margin per table row, added to all three fans."""
        for gpu in [0, *self.cfg["learn_gpu_bands_w"]]:
            try:
                margin = number(margins[str(row_for(self.cfg["table"], gpu)["min_gpu_w"])], 0, 20)
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            if margin > 0:
                for board in [0, *self.cfg["learn_board_bands_c"]]:
                    self.cells[f"{gpu:g}|{board:g}"] = blank_cell(level=math.ceil(3 * margin / 5) * 5)
        self.urgent = bool(self.cells)

    def rebase(self, old_table):
        """After a table change, keep each cell's floors: the smallest level that gives every fan at
        least its old learned floor. Clean time moves the same way (more air is at least as safe);
        drops move to the highest level that gives no fan more than the floors they happened at."""
        weights, cap = self.cfg["noise_weights"], self.cfg["learn_cap"]
        for key, c in self.cells.items():
            gpu = float(key.split("|")[0])
            old, new = row_for(old_table, gpu)["floors"], row_for(self.cfg["table"], gpu)["floors"]
            if list(old) == list(new):
                continue
            levels = {level: spread(new, level, weights, cap) for level in range(0, cap_level(new, cap) + 5, 5)}
            def up(level):
                wanted = spread(old, level, weights, cap)
                return next((k for k, floors in levels.items() if all(a >= b for a, b in zip(floors, wanted))),
                            max(levels))
            def down(level):
                was = spread(old, level, weights, cap)
                return max((k for k, floors in levels.items() if all(a <= b for a, b in zip(floors, was))),
                           default=None)
            tally = {}
            for level, (seconds, drops) in c["tally"].items():
                if seconds:
                    tally.setdefault(up(level), [0, 0])[0] += seconds
                if drops and down(level) is not None:
                    tally.setdefault(down(level), [0, 0])[1] += drops
            c.update(level=up(c["level"]), clean_s=0, tally=tally)
            self.urgent = True

    @staticmethod
    def prune(c):
        """Keep the state small: forget levels whose evidence has faded away, and beyond MAX_TALLY
        levels the ones with the least evidence."""
        tally = c["tally"]
        for level in [k for k, (seconds, drops) in tally.items() if seconds < 1 and drops < 0.005]:
            del tally[level]
        while len(tally) > MAX_TALLY:
            del tally[min((k for k in tally if k != c["level"]), key=lambda k: tally[k][::-1])]

    def dump(self):
        return dict(version=STATE_VERSION, table=self.cfg["table"],
                    cells={k: dict(c, clean_s=round(c["clean_s"]),
                                   tally={str(level): [round(c["tally"][level][0], 1), round(c["tally"][level][1], 4)]
                                          for level in sorted(c["tally"])})
                           for k, c in sorted(self.cells.items()) if c != blank_cell()})

    def related(self, key, hotter):
        """The other cells of this GPU band with a hotter (or cooler) board band."""
        gpu, board = key.split("|")
        return [k for k in self.cells if k.split("|")[0] == gpu
                and k != key and (float(k.split("|")[1]) > float(board)) == hotter]

    def safe(self, drops, seconds, prior_h):
        """Is the drop rate behind this evidence below the target, with the configured confidence?
        Gamma-Poisson: half a drop in `prior_h` hours to start with, then count drops and hours."""
        expected = (prior_h + seconds / 3600) / self.cfg["learn_target_h"]     # drops at the target rate
        return gamma_p(PRIOR_DROPS + drops, expected) >= self.cfg["learn_confidence"]

    def certified(self, key, level, prior_h, tally=None):
        """More airflow never hurts, so a level is at least as safe as the levels below it, and as
        the same levels with a hotter board. Its drops are therefore weighed against the clean time
        of any range of levels up to it, alone or together with the hotter cells' evidence there."""
        own = self.cells[key]["tally"] if tally is None else tally
        hotter = [self.cells[k]["tally"] for k in self.related(key, True)]
        seconds = drops = 0
        for low in sorted({0, *(k for k in own if k <= level)}, reverse=True):
            if low in own:
                seconds, drops = seconds + own[low][0], drops + own[low][1]
            if self.safe(drops, seconds, prior_h):
                return True
            shared = [t[k] for t in hotter for k in t if low <= k <= level]
            if shared and self.safe(drops + sum(e[1] for e in shared), seconds + sum(e[0] for e in shared), prior_h):
                return True
        return False

    def breaking(self, key, tally=None):
        """The cell's breaking point: one step above the highest level whose drops are not outweighed
        by clean time. Untried levels get the benefit of the doubt (learn_prior_h)."""
        own = self.cells[key]["tally"] if tally is None else tally
        for level in sorted(own, reverse=True):
            if own[level][1] > 0 and not self.certified(key, level, self.cfg["learn_prior_h"], tally):
                return min(MAX_LEVEL, level + self.cfg["learn_down_step"])
        return 0

    def estimate(self, key):
        """`estimate`: the breaking point. `proven`: the quietest level at or above it that real
        clean hours alone (no benefit of the doubt) show to be safe, or None. Then the evidence."""
        cached = self.cache.setdefault(key, {})
        if "estimate" not in cached:
            c = self.cells.get(key)
            point = self.breaking(key) if c else 0
            tally = c["tally"] if c else {}
            cached.update(estimate=point, stream_h=round(sum(e[0] for e in tally.values()) / 3600, 1),
                          evidence_drops=round(sum(e[1] for e in tally.values()), 1),
                          proven=next((k for k in sorted(tally) if k >= point and self.certified(key, k, 0)), None))
        return {k: cached[k] for k in ("estimate", "proven", "stream_h", "evidence_drops")}

    def inherited(self, key):
        """A hotter board never needs less airflow: the breaking points of this GPU band's cooler cells."""
        return max((self.estimate(k)["estimate"] for k in self.related(key, False)), default=0)

    def floor(self, key):
        """The level this cell does not step below for now."""
        return max(self.estimate(key)["estimate"], self.inherited(key))

    def level(self, key):
        return max(self.cells[key]["level"] if key in self.cells else 0, self.inherited(key))

    def acting(self, key):
        """estimate() as the cell acts on it: with the cooler cells' breaking points applied."""
        found, floor = self.estimate(key), self.floor(key)
        return dict(found, estimate=floor, proven=None if (found["proven"] or 0) < floor else found["proven"])

    def wait(self, key):
        """Clean streaming seconds until the next step down (None: nothing of its own to step down).
        Above the breaking point that is the rest of clean_s; held at it, the time the evidence
        against the level below needs to fade (found by bisection, as if no more drops come)."""
        level = self.level(key)
        if level <= self.inherited(key):
            return None
        c = self.cells[key]
        rest = max(0, self.cfg["clean_s"] - c["clean_s"])
        if level > self.floor(key):
            return rest
        cached = self.cache.setdefault(key, {})
        if "fade_s" not in cached:
            half = self.cfg["learn_half_life_h"] * 3600
            low, high = 0, 10 * half
            for _ in range(16):
                mid = (low + high) / 2
                fade = 0.5 ** (mid / half)
                faded = {k: [seconds * fade, drops * fade] for k, (seconds, drops) in c["tally"].items()}
                if self.breaking(key, faded) < level:
                    high = mid
                else:
                    low = mid
            cached["fade_s"] = high
        return max(rest, cached["fade_s"])

    def rise(self, key, now, cap, in_force=None):
        """A drop boost in this cell: count it at the airflow that was in force and add airflow."""
        c = self.cells.setdefault(key, blank_cell())
        recent = self.recent.setdefault(key, dict(boost_at=None, at_cap=0))
        old = self.level(key)
        again = recent["boost_at"] is not None and now - recent["boost_at"] < REPEAT_BOOST_S
        recent["boost_at"] = now
        if old >= cap:
            recent["at_cap"] += 1
            if recent["at_cap"] == 3:
                self.notes.append(f"learned {key}: drops persist at full airflow; probably not cooling")
            # Drops even at full airflow say more air is not the cure here, so no level is known to
            # be bad: forget the evidence and let the hourly steps down bring the fans back once
            # drops stop, instead of holding them at the cap until it fades.
            c["tally"] = {}
        else:
            # The ramp may not have reached the level yet: the drop belongs to the lower airflow.
            c["tally"].setdefault(old if in_force is None else min(old, in_force), [0, 0])[1] += 1
        self.cache.clear()
        # Always up at once, by a fixed step (doubled on a quick repeat): the audio is dropping now.
        # How far the level comes back down afterwards is decided by the evidence.
        step = self.cfg["learn_up_step"] * (2 if again else 1)
        c.update(level=max(old, min(cap, max(old + step, self.floor(key)))), clean_s=0, drops=c["drops"] + 1,
                 last_drop=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self.prune(c)
        self.urgent = True
        if c["level"] != old:
            self.notes.append(f"learned {key}: level {old} -> {c['level']} (drops)")

    def clean(self, key, seconds):
        """Clean streaming time at this cell's own airflow: evidence for its level, and time for the
        cell's older evidence to fade. After clean_s of it the level steps down, if the estimate
        allows the level below."""
        cfg = self.cfg
        c = self.cells.setdefault(key, blank_cell())
        level = self.level(key)
        fade = 0.5 ** (seconds / (cfg["learn_half_life_h"] * 3600))
        for entry in c["tally"].values():
            entry[0] *= fade
            entry[1] *= fade
        c["tally"].setdefault(level, [0, 0])[0] += seconds
        c["clean_s"] = min(c["clean_s"] + seconds, 1e9)
        self.dirty = True
        self.aged += seconds
        if self.aged >= 60:     # estimates move slowly: refresh them once a minute
            self.aged = 0
            self.cache.clear()
            self.prune(c)
        if c["clean_s"] < cfg["clean_s"] or level <= self.floor(key):
            return
        new = max(self.floor(key), level - cfg["learn_down_step"])
        why = (f"clean {c['clean_s'] / 60:.0f} min" if c["clean_s"] < 2 * cfg["clean_s"]
               else f"retry after {c['clean_s'] / 3600:.0f} h clean")
        c.update(level=new, clean_s=0)
        self.recent.get(key, {})["at_cap"] = 0
        self.cache.clear()
        self.urgent = True
        self.notes.append(f"learned {key}: level {level} -> {new} ({why})")


class Policy:
    def __init__(self, cfg, memory=None):
        self.cfg = cfg
        self.gpu = self.heat = self.last = None
        self.memory = memory or Memory(cfg)
        self.gpu_band = self.board_band = 0
        self.cell, self.cell_since = "0|0", None
        self.row = cfg["table"][0]
        self.last_boost = None
        self.reset_control()

    def reset_control(self):
        self.mode = None
        self.ramp = Ramp()
        self.bad_samples = 0
        self.settled = None       # the cell of the previous controlled sample

    @property
    def margins(self):
        """The pre-0.9 status field, for older panels: per table row, a third of its highest level."""
        table = self.cfg["table"]
        out = {str(row["min_gpu_w"]): 0 for row in table}
        for key in self.memory.cells:
            row = str(row_for(table, float(key.split("|")[0]))["min_gpu_w"])
            out[row] = max(out[row], round(self.memory.level(key) / 3, 2))
        return out

    def learning(self, now):
        """The current cell and everything learned, for status.json. `bad`, `held` and `next_down_s`
        are what panels before 0.11 show."""
        cfg, memory = self.cfg, self.memory
        def bad(point):
            return point - cfg["learn_down_step"] if point else None
        acting = memory.acting(self.cell)
        level, wait = memory.level(self.cell), memory.wait(self.cell)
        floors = spread(self.row["floors"], level, cfg["noise_weights"], cfg["learn_cap"])
        cells = {key: dict(level=c["level"], bad=bad(memory.estimate(key)["estimate"]), clean_s=c["clean_s"],
                           drops=c["drops"], last_drop=c["last_drop"], **memory.estimate(key))
                 for key, c in memory.dump()["cells"].items()}
        return dict(cell=self.cell, gpu_band=span(self.gpu_band, cfg["learn_gpu_bands_w"]),
                    board_band=span(self.board_band, cfg["learn_board_bands_c"]),
                    level=level, bad=bad(acting["estimate"]),
                    added=[a - b for a, b in zip(floors, self.row["floors"])],
                    clean_s=round(memory.cells.get(self.cell, blank_cell())["clean_s"]),
                    held=0 < level <= acting["estimate"], next_down_s=wait and round(wait),
                    in_cell_s=0 if self.cell_since is None else round(now - self.cell_since),
                    **acting, inherited=memory.inherited(self.cell),
                    target_h=cfg["learn_target_h"], confidence=cfg["learn_confidence"],
                    edges=dict(gpu_w=cfg["learn_gpu_bands_w"], board_c=cfg["learn_board_bands_c"]),
                    cells=cells)

    def step(self, now, gpu, cpu, *, active=False, traffic=False, drops=0, degraded=False,
             mode="auto", controlled=True, board=None):
        cfg = self.cfg
        dt = 0 if self.last is None else max(0, now - self.last)
        self.last = now
        self.gpu = smooth(self.gpu, gpu, dt, cfg)
        total = None if gpu is None or cpu is None else gpu + cpu
        self.heat = smooth(self.heat, total, dt, cfg)
        if not controlled or mode == "off":
            self.reset_control()
            return ZERO, None

        row = self.row = row_for(cfg["table"], self.gpu or 0)
        # A missing reading keeps the last band; learning then waits (see `learn`).
        if self.gpu is not None:
            self.gpu_band = band(self.gpu, cfg["learn_gpu_bands_w"], self.gpu_band, GPU_BAND_HYST_W)
        if board is not None:
            self.board_band = band(board, cfg["learn_board_bands_c"], self.board_band, BOARD_BAND_HYST_C)
        key = f"{self.gpu_band:g}|{self.board_band:g}"
        if key != self.cell or self.cell_since is None:
            self.cell, self.cell_since = key, now
        auto = mode == "auto"
        learn = auto and gpu is not None and board is not None and not degraded
        # The user picking another mode is a decision, not a load dip: no hold before stepping down.
        mode_changed = self.mode is not None and mode != self.mode
        self.mode = mode
        self.bad_samples = self.bad_samples + 1 if active and drops and auto else 0
        # Two drop samples in a row, or one large burst (real stalls skip hundreds of packets).
        boosted = self.bad_samples >= 2 or (active and auto and drops >= cfg["quick_boost_drops"])
        weights, cap = cfg["noise_weights"], cfg["learn_cap"]
        level = self.memory.level(key) if gpu is not None else 0
        # The table stays the minimum: learned airflow is only ever added to the row.
        learned = spread(row["floors"], level, weights, cap)
        event = None
        if boosted:
            self.bad_samples = 0
            event = "USB drop boost"
            if learn:
                # Airflow above the row, in level points; a boost or a preset may have left more.
                in_force = max(0, int(sum(self.ramp.floors) - sum(row["floors"])) // 5 * 5)
                self.memory.rise(key, now, cap_level(row["floors"], cap), in_force)
            after = self.memory.level(key) if gpu is not None else 0
            estimate = self.memory.acting(key)
            self.last_boost = dict(
                cell=key, in_cell_s=now - self.cell_since, drops=drops, smoothed_gpu_w=self.gpu,
                floors=self.ramp.floors, level=(level, after), estimate=estimate,
                bad=estimate["estimate"] - cfg["learn_down_step"] if estimate["estimate"] else None,
                target=spread(row["floors"], after, weights, cap))
        elif (learn and active and traffic and not drops and key == self.settled
              # Leftover airflow from a boost, a preset or a hotter cell proves nothing about this level.
              and all(abs(have - want) <= 5 for have, want in zip(self.ramp.floors, learned))):
            self.memory.clean(key, min(dt, 10))
        self.settled = key

        if auto:
            # A boost adds 10/10/20 to the previous baseline; the level learned from it applies next.
            target = list(learned)
        else:
            target = list(PRESETS[mode.removeprefix("preset:")])
        if degraded or gpu is None:
            target = [max(v, floor) for v, floor in zip(target, cfg["fallback"])]
        if boosted:
            target = [v + extra for v, extra in zip(target, BOOST)]
        return self.ramp.step([min(100, v) for v in target], now, cfg, board, mode_changed), event


def drop_report(values, board, info, rates=None):
    """One journal line with the conditions of a drop boost (`info` is Policy.last_boost), so a
    stutter can be traced to its load, temperatures, airflow and chipset traffic (`rates`, from
    IoRates: disk_mbps is read/write per SSD, net_mbps is received/sent) afterwards. `estimate` is
    the cell's breaking point after this drop, `proven` the level clean hours alone show to be safe,
    `evidence` the faded drops/streaming hours behind both."""
    def show(v):
        if isinstance(v, (list, tuple)):
            return "/".join(show(x) for x in v)
        return "-" if v is None else f"{round(v, 1):g}" if type(v) in (int, float) else str(v)
    estimate = info["estimate"]
    fields = dict(cell=info["cell"], in_cell_s=round(info["in_cell_s"]), drops=info["drops"],
                  gpu_w=values.get("gpu_w"), smoothed_gpu_w=info["smoothed_gpu_w"],
                  cpu_w=values.get("cpu_w"), board_c=values.get("board_c"), cpu_c=values.get("cpu_c"),
                  gpu_c=values.get("gpu_c"), rpm=[values.get(fan + "_rpm") for fan in FANS],
                  floors=info["floors"], level="->".join(show(v) for v in info["level"]), bad=info["bad"],
                  target=info["target"], estimate=estimate["estimate"], proven=estimate["proven"],
                  evidence=f"{estimate['evidence_drops']:g}/{estimate['stream_h']:g}h",
                  profile=values.get("profile"), **board, **io_summary(rates))
    return "drop conditions: " + " ".join(f"{k}={show(v)}" for k, v in fields.items())


def load_memory(path, cfg):
    """The learned state, or a fresh one. An unusable file is kept as state.json.bad for inspection
    and must never stop the service from starting."""
    try:
        memory = Memory.load(read_json(path), cfg)
    except FileNotFoundError:
        return Memory(cfg)
    except (OSError, ValueError):
        memory = Memory(cfg)
        memory.unreadable = True
    if memory.unreadable:
        try:
            os.replace(path, path.with_name(path.name + ".bad"))
        except OSError:
            pass
        memory.notes.append("learned state unreadable; starting fresh")
    return memory


def replay(path, cfg, memory=None):
    """Run the policy over recorded samples: one CSV, or a directory of them in name order. The
    service's own CSVs (log_csv) also carry audio and drops, so learning is replayed too. Their
    `skipped` column includes stream warm-up skips, which the live service ignores, and the mode is
    not recorded (auto is assumed)."""
    policy = Policy(cfg, memory)
    previous_t = None
    now = 0
    for file in sorted(path.glob("*.csv")) if path.is_dir() else [path]:
        with file.open(newline="") as src:
            rows = csv.DictReader(src)
            fields = set(rows.fieldnames or [])
            if not {"t", "gpu_w"} <= fields:
                raise ValueError("CSV needs t and gpu_w columns")
            feedback = {"audio_active", "skipped"} <= fields
            for row in rows:
                def value(name, high=1000):
                    try:
                        return number(float(row[name]), 0, high)
                    except (KeyError, TypeError, ValueError):
                        return None
                stamp = datetime.strptime(row["t"], "%H:%M:%S")
                seconds = stamp.hour * 3600 + stamp.minute * 60 + stamp.second
                if previous_t is not None:
                    now += (seconds - previous_t) % 86400
                previous_t = seconds
                gpu = value("gpu_w")
                extra = {}
                if feedback:
                    active = row["audio_active"] == "True"
                    extra = dict(active=active, traffic=active, drops=int(value("skipped", 1e9) or 0))
                # Older logs predate RAPL and usbmon, and call the board sensor sen3.
                floors, event = policy.step(
                    now, gpu, value("cpu_w"), board=value("board_c" if "board_c" in fields else "sen3", 150),
                    controlled=row.get("profile") in (None, *cfg["profiles"]), **extra)
                events = [e for e in (event, *policy.memory.notes) if e]
                policy.memory.notes.clear()
                out = dict(t=row["t"], gpu_w=gpu, smoothed_gpu_w=rounded(policy.gpu),
                           floors=dict(zip(FANS, floors)), cell=policy.cell,
                           level=policy.memory.level(policy.cell), event="; ".join(events) or None)
                if feedback:
                    out["drops"] = extra["drops"]
                yield out


def rounded(value):
    return None if value is None else round(value, 2)


def write_curves(curves, restoring=False, previous=None, profile="performance", enabled=True):
    """Write `curves` (None: flags only) and the enable flags (bool, or a bool per fan) to `profile`.
    Recheck before *each* command: a profile switch can interrupt a three-fan update, and asusd only
    writes a profile's curves to the hardware while that profile is active."""
    args = [] if curves is None else [
        ["--fan", fan, "--data", ",".join(f"{t}c:{p}" for t, p in curves[fan])]
        for fan in FANS if previous is None or curves[fan] != previous[fan]]
    flags = enabled if isinstance(enabled, dict) else dict.fromkeys(FANS, bool(enabled))
    if len(set(flags.values())) == 1:
        args.append(["--enable-fan-curves", "true" if flags["cpu"] else "false"])
    else:
        args += [["--fan", fan, "--enable-fan-curve", "true" if flags[fan] else "false"] for fan in FANS]
    failures = []
    for suffix in args:
        if read(PROFILE) != profile:
            logging.warning("%s profile inactive; curve write deferred", profile.capitalize())
            return False
        try:
            subprocess.run(["/usr/bin/asusctl", "fan-curve", "--mod-profile", profile,
                            *suffix], check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            if not restoring:
                raise
            failures.append(str(exc))
    if failures:
        raise RuntimeError("base restore incomplete: " + ", ".join(failures))
    return True


def check_stored(stored):
    """A profile's own curves and enable flags, as asusd reports them (points may repeat)."""
    curves, enabled = stored["curves"], stored["enabled"]
    if set(curves) != set(FANS) or set(enabled) != set(FANS):
        raise ValueError("stored curves need cpu, gpu and mid")
    for fan, points in curves.items():
        if len(points) != 8 or type(enabled[fan]) != bool:
            raise ValueError(f"invalid stored {fan} curve")
        prev_t, prev_pwm = 0, 0
        for temp, pwm in points:
            if type(temp) != int or type(pwm) != int or not prev_t <= temp <= 120 or not 0 <= pwm <= 255:
                raise ValueError(f"invalid stored {fan} curve")
            prev_t = temp
    return curves, enabled


def read_stored(profile):
    """Read a profile's curves and enable flags from asusd before the service changes them."""
    out = subprocess.run(["/usr/bin/asusctl", "fan-curve", "--mod-profile", profile], check=True,
                         timeout=10, capture_output=True, text=True).stdout
    curves, enabled = {}, {}
    for name, pwm, temp, flag in STORED_RE.findall(out):
        fan = name.lower()
        temps = [int(x) for x in temp.replace(",", " ").split()]
        pwms = [int(x) for x in pwm.replace(",", " ").split()]
        if fan not in FANS or len(temps) != len(pwms):
            raise ValueError("unexpected asusctl fan-curve output")
        curves[fan] = [[t, p] for t, p in zip(temps, pwms)]
        enabled[fan] = flag == "true"
    stored = {"curves": curves, "enabled": enabled}
    check_stored(stored)
    return stored


class Actuator:
    """Root-only receipts survive partial writes, process death and profile changes.

    Performance's receipt is the configured base curve (enabled), as before. Another profile's
    receipt holds the curves and enable flags asusd had for it before the service raised its fans."""
    def __init__(self):
        self.receipt = STATE / "restore.json"
        self.last = None
        self.last_profile = None

    def receipt_for(self, profile):
        return self.receipt if profile == "performance" else STATE / f"restore-{profile}.json"

    def pending(self, profile=None):
        """Profiles whose receipt still waits (or whether `profile`'s does)."""
        waiting = [p for p in CONTROL_PROFILES if self.receipt_for(p).exists()]
        return waiting if profile is None else profile in waiting

    def restore_profile(self, profile):
        """Restore `profile` if a receipt waits for it. Only possible while it is active."""
        path = self.receipt_for(profile)
        try:
            data = read_json(path)
        except FileNotFoundError:
            return True
        if profile == "performance":
            validate_base(data)
            if not write_curves(data, restoring=True):
                return False
            last = build_curves(data, ZERO)
        else:
            curves, enabled = check_stored(data)
            # A profile whose curves were disabled runs the laptop's own curve; switching custom
            # curves off again restores that. Its stored points are rewritten only when in use.
            if not write_curves(curves if any(enabled.values()) else None, restoring=True,
                                profile=profile, enabled=enabled):
                return False
            last = None
        path.unlink()
        self.last, self.last_profile = last, profile if last else None
        logging.info("restored exact %s curve", profile)
        return True

    def restore(self):
        """Restore what the active profile allows; True when no receipt is left anywhere."""
        active = read(PROFILE)
        done = True
        for profile in self.pending():
            done = (profile == active and self.restore_profile(profile)) and done
        return done

    def apply(self, base, floors, profile="performance", stored=None):
        curves = build_curves(base, floors)
        if curves == self.last and profile == self.last_profile:
            return True
        path = self.receipt_for(profile)
        if not path.exists():
            if profile != "performance":
                if stored is None:
                    raise ValueError(f"the {profile} profile's own curves are needed before changing them")
                check_stored(stored)
            atomic_write(path, json.dumps(base if profile == "performance" else stored))
        previous = self.last if profile == self.last_profile else None
        self.last = None
        if not write_curves(curves, previous=previous, profile=profile):
            return False
        self.last, self.last_profile = curves, profile
        if profile == "performance" and not any(floors):
            path.unlink()
        return True


class SampleCsv:
    """Publish each minute's bounded CSV atomically, including the current partial minute."""
    def __init__(self):
        self.minute = self.path = self.buffer = self.writer = None

    def add(self, timestamp, sensors, floors, usb, board=None, rates=None):
        board = board or dict.fromkeys(BOARD_TEMPS)
        rates = rates or {}
        minute = timestamp[:16]
        if self.minute != minute:
            self.minute = minute
            self.path = LOG / (timestamp.replace(":", "-") + ".csv")
            self.buffer = io.StringIO()
            self.writer = csv.writer(self.buffer)
            self.writer.writerow(["t", *sensors, "cpu_floor", "gpu_floor", "mid_floor",
                                  "audio_active", "skipped", *BOARD_TEMPS, *IO_TOTALS])
        self.writer.writerow([timestamp[11:19], *sensors.values(), *floors, usb["audio_active"],
                              sum(d["skipped"] for d in usb["devices"]),
                              *(board.get(k) for k in BOARD_TEMPS), *(rates.get(k) for k in IO_TOTALS)])
        atomic_write(self.path, self.buffer.getvalue())


def init_mode(cfg):
    user = cfg["control_user"]
    owner = pwd.getpwnam(user) if user else None
    # Only the control directory is replaceable by the desktop user. Status stays root-owned.
    public = RUN / "mode"
    directory = RUN / "control"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / "mode"
    old = public if not public.is_symlink() and public.exists() else path
    mode = "auto"
    try:
        if old.lstat().st_uid == (owner.pw_uid if owner else 0):
            mode = read_mode(old)
    except (OSError, ValueError):
        pass
    # Stage privileged writes under the root-owned parent, never inside the user directory.
    with tempfile.TemporaryDirectory(dir=RUN) as staging:
        tmp = Path(staging) / "mode"
        atomic_write(tmp, mode + "\n", 0o644, owner)
        os.replace(tmp, path)
        tmp.symlink_to("control/mode")
        os.replace(tmp, public)
    os.chmod(directory, 0o700)
    if owner:
        os.chown(directory, owner.pw_uid, owner.pw_gid)
    elif os.geteuid() == 0:
        os.chown(directory, 0, 0)
    return path


def run_service(dry, duration):
    cfg = config(installed=not dry)
    actuator = None if dry else Actuator()
    memory = Memory(cfg) if dry else load_memory(STATE / "state.json", cfg)
    if not dry:
        mode_path = init_mode(cfg)
    policy = Policy(cfg, memory)
    sensors = Sensors()
    io_rates = IoRates()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    usbmon = UsbMonitor(stop)
    samples = SampleCsv() if cfg["log_csv"] and not dry else None
    gaps = Gaps()
    events = deque(maxlen=12)
    mode, last_mode_error = "auto", None
    last_profile = last_problems = last_decision = None
    actuated = object()       # the profile the actuator last saw; forces a recovery check at start
    needs_recovery = False

    def event(message):
        events.append({"t": timestamp, "message": message})
        logging.info("%s", message)

    def save():
        memory.urgent = memory.dirty = False
        atomic_write(STATE / "state.json", json.dumps(memory.dump()) + "\n")

    start = saved_at = time.monotonic()
    until = start + duration if duration else math.inf
    try:
        usbmon.start()
        while not stop.is_set() and time.monotonic() < until:
            now = time.monotonic()
            timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            values = sensors.sample(now)
            # Logged and reported only: missing ones are not problems and never force the fallback.
            board = board_temps()
            rates = io_rates.sample(now)       # disk and network traffic since the last sample
            usb = usbmon.snapshot(time.monotonic())
            profile = values["profile"]
            if profile != last_profile:
                event(f"platform profile: {profile}")
                last_profile = profile
            if not dry:
                try:
                    selected = read_mode(mode_path)
                    last_mode_error = None
                    if mode != selected:
                        if mode == "off":
                            # A manual editor may have changed any point while control was released.
                            actuator.last = None
                        event(f"mode: {selected}")
                    mode = selected
                except (OSError, ValueError) as exc:
                    # Never put user-supplied bytes into the journal.
                    if last_mode_error != type(exc):
                        event("invalid mode file; keeping " + mode)
                    last_mode_error = type(exc)
            problems = [("RAPL CPU W unreadable or awaiting delta" if k == "cpu_w"
                         else f"{k} unavailable") for k, v in values.items() if v is None]
            if usb["error"]:
                problems.append(usb["error"])
            if problems != last_problems:
                event(", ".join(problems) if problems else "all sensors available")
                last_problems = problems
            controlled = profile in cfg["profiles"]
            gpu, degraded = gaps.update(values)
            floors, boost = policy.step(
                now, gpu, values["cpu_w"], active=usb["audio_active"],
                traffic=bool(usb["devices"]),
                # Skips in a stream's first second are start-up artefacts, not chipset stalls.
                drops=sum(d["skipped"] - d.get("warmup_skipped", 0) for d in usb["devices"]),
                degraded=degraded, mode=mode, controlled=controlled, board=values.get("board_c"))
            if boost:
                event(boost)
                logging.info("%s", drop_report(values, board, policy.last_boost, rates))
            for note in memory.notes:
                event(note)
            memory.notes.clear()
            # A level change is saved at once; clean time only now and then (and when stopping).
            if not dry and (memory.urgent or (memory.dirty and now - saved_at >= 300)):
                save()
                saved_at = now
            applied = manual_control = False
            if actuator:
                if profile != actuated:
                    # asusd rewrites a profile's own curves when it becomes active.
                    actuator.last = actuator.last_profile = None
                    needs_recovery = profile in CONTROL_PROFILES and actuator.pending(profile)
                    actuated = profile
                if profile in CONTROL_PROFILES:
                    # A desktop calibration takes this lease only after Off is acknowledged.
                    # It holds the lease through exact-curve restoration on finish or cancel.
                    lock = os.open(mode_path.parent, os.O_DIRECTORY)
                    try:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            manual_control = True
                        else:
                            if needs_recovery:
                                needs_recovery = not actuator.restore_profile(profile)
                            if needs_recovery:
                                pass    # the receipt stays; retried next sample
                            elif controlled and (profile == "performance" or any(floors)):
                                stored = None
                                if profile != "performance" and not actuator.pending(profile):
                                    stored = read_stored(profile)
                                applied = actuator.apply(cfg["base_curve"], floors, profile, stored)
                                needs_recovery = not applied
                            elif actuator.pending(profile):
                                # Floors are back at zero (or Off): hand the profile its own curves back.
                                needs_recovery = not actuator.restore_profile(profile)
                    finally:
                        os.close(lock)
            decision = floors if controlled else None
            if decision != last_decision:
                event(f"{'planned' if dry else 'requested'} floors (% cpu/gpu/mid): {decision}")
                last_decision = decision
            status = dict(version=VERSION, t=timestamp, elapsed_s=round(now-start, 2),
                          dry_run=dry, mode=mode, invalid_mode=last_mode_error is not None,
                          controlled=controlled, profiles=cfg["profiles"], board_temps=board, io=rates,
                          sensors=values, unavailable=problems, degraded=degraded, heat_w=rounded(policy.heat),
                          smoothed_gpu_w=rounded(policy.gpu), floors=dict(zip(FANS, floors)), table=cfg["table"],
                          applied=applied, manual_control=manual_control, margins=policy.margins,
                          learning=policy.learning(now), usb=usb, events=list(events))
            if dry:
                print(json.dumps(status), flush=True)
            else:
                atomic_write(RUN / "status.json", json.dumps(status) + "\n", 0o644)
            if samples:
                samples.add(timestamp, values, floors, usb, board, rates)
            stop.wait(max(0, min(now + 2, until) - time.monotonic()))
    finally:
        stop.set()
        try:
            if not dry and (memory.urgent or memory.dirty):
                try:
                    save()
                except OSError as exc:      # must not keep the curves from being restored
                    logging.warning("learned state not saved: %s", exc)
            if actuator and not actuator.restore():
                logging.warning("restore pending for %s; select it and run --restore",
                                ", ".join(actuator.pending()))
        finally:
            if usbmon.thread.is_alive():
                usbmon.thread.join(timeout=2)
            sensors.gpu.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="read sensors and print JSON only")
    modes.add_argument("--replay", type=Path, metavar="CSV", help="replay a recorded CSV, or a directory of them")
    modes.add_argument("--restore", action="store_true", help="finish a pending base restore")
    modes.add_argument("--write-model", metavar="JSON", help="install an auto-tune table (root)")
    modes.add_argument("--restore-on-stop", action="store_true",
                       help="systemd cleanup: keep inactive-profile receipts for later recovery")
    parser.add_argument("--seconds", type=int, help="end the dry run after this many seconds")
    parser.add_argument("--model-preset", choices=MODEL_PRESETS,
                        help="with --write-model: the auto-tune run that produced it")
    args = parser.parse_args(argv)
    if args.model_preset and args.write_model is None:
        parser.error("--model-preset requires --write-model")
    if args.seconds is not None and (not args.dry_run or args.seconds <= 0):
        parser.error("--seconds requires --dry-run and a positive duration")
    if args.replay:
        cfg = config()
        memory, feedback = Memory(cfg), False
        for row in replay(args.replay, cfg, memory):
            feedback = feedback or "drops" in row
            print(json.dumps(row))
        if feedback:    # only the service's own CSVs carry audio, so only they can teach anything
            print(json.dumps({"learned": memory.dump(),
                              "estimate": {key: memory.estimate(key) for key in sorted(memory.cells)}}))
    elif args.dry_run:
        run_service(True, args.seconds)
    elif os.geteuid() != 0:
        parser.error("live control requires root; use --dry-run or --replay")
    elif args.write_model is not None:
        try:
            write_model(args.write_model, args.model_preset)
        except ValueError as exc:
            print(f"invalid model: {exc}", file=sys.stderr)
            return 1
        print(f"wrote {ETC / 'model.json'} and restarted rog-fand if it was running")
    else:
        # Serialize manual restore, service startup, and systemd stop-post recovery.
        lock = os.open(STATE, os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.restore or args.restore_on_stop:
                actuator = Actuator()
                if actuator.restore():
                    return 0
                print("restore pending for " + ", ".join(actuator.pending()) + "; select that profile "
                      "and run --restore again", file=sys.stderr)
                # Deferred profiles remain recoverable on their next activation. Actual command
                # or receipt errors still raise, so systemd reports failed cleanup.
                return 0 if args.restore_on_stop else 1
            run_service(False, None)
        finally:
            os.close(lock)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
