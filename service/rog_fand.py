#!/usr/bin/python3
"""Fan controller for the ASUS G814JZ: raises fan floors in the protected platform profiles."""
import argparse
from collections import deque
import csv
import fcntl
from datetime import datetime, timedelta, timezone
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
from rog_learn import (INCIDENT_S, MAX_LEVEL, MAX_TALLY, NOISE_EXPONENT, PRIOR_DROPS, REPEAT_BOOST_S,
                       RISE_PACE_S,   # noqa: F401
                       STATE_VERSION, Memory, blank_cell, cap_level, gamma_p, gamma_quantile, multiple,
                       number, row_for, spread, triple, validate_table)
from rog_sensors import (BOARD_TEMPS, FANS, IO_TOTALS, PROFILE, IoRates, Sensors, Suspend, UsbMonitor,
                         board_temps, io_summary, read)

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
# Keys the service no longer uses. An installed config.json is a full copy of an older example, so
# they are dropped on load instead of rejected. (learn_probe_s: ignored since 0.11, retries follow
# the evidence; it stays in config.example.json until installs that reject unknown keys are gone.)
DEPRECATED_KEYS = {"learn_probe_s"}
BOOST = (10, 10, 20)    # temporary extra per boost of an incident, middle-heavy (see Policy.step)
GPU_BAND_HYST_W = 5
BOARD_BAND_HYST_C = 3
# A sample with drops says the airflow of the last minute was not clean, even when it is too small
# to boost on: no clean time is credited this long after one.
DROP_SHADOW_S = 60
HISTORY_S = 900          # the drop report's look back at disk traffic and board temperature
RESUME_QUIET_S = 10     # after a suspend, streams restart and devices re-enumerate: ignore drops
CSV_KEEP_DAYS = 30
CSV_NAME_RE = re.compile(r"\d{4}-\d\d-\d\dT[0-9.+-]+\.csv")      # only what SampleCsv itself writes
deprecation_logged = set()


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
        if not isinstance(overrides, dict) or overrides.keys() - cfg.keys() - DEPRECATED_KEYS:
            raise ValueError("invalid config keys")
        old = sorted(DEPRECATED_KEYS & overrides.keys() - deprecation_logged)
        if old:
            deprecation_logged.update(old)
            logging.info("config.json: %s no longer used; ignored", ", ".join(old))
        cfg.update(migrate_timing({k: v for k, v in overrides.items() if k not in DEPRECATED_KEYS}))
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
    if type(cfg["rate_boost_samples"]) != int or not 2 <= cfg["rate_boost_samples"] <= 1000:
        raise ValueError("rate_boost_samples must be a whole number from 2 to 1000")
    number(cfg["rate_boost_window_s"], 10, 86400)
    band_edges(cfg["learn_gpu_bands_w"], 1, 1000)
    band_edges(cfg["learn_board_bands_c"], 20, 110)
    for k in ("learn_up_step", "learn_down_step"):
        multiple(cfg[k], 5)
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
    """Track consecutive missing essential readings and briefly hold the last GPU power and
    platform profile."""
    def __init__(self):
        self.missing = dict.fromkeys(ESSENTIAL, 0)
        self.last_gpu = None
        self.last_profile = None
        self.profile_missing = 0

    def profile(self, value):
        """One failed read of platform_profile must not look like leaving the controlled profiles:
        that resets the ramp and hands the fans back for a sample."""
        if value is not None:
            self.last_profile, self.profile_missing = value, 0
            return value
        self.profile_missing += 1
        return self.last_profile if self.profile_missing < MISSING_LIMIT else None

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
    jump) and all the way: a floor is never left below its target. Down after a hold, in steps. Steps cover a third of the gap (5 to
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
                if wanted > old:
                    levels[i] = min(wanted, old + cfg["max_up_step"])
        self.floors = tuple(levels)
        return self.floors


def band(value, edges, current, hyst):
    """Lower edge of the band `value` is in (0 below the first edge). Going up happens at the edge;
    leaving `current` downwards needs `hyst` below its edge, so a reading on an edge does not flip."""
    new = max([0] + [e for e in edges if value >= e])
    return current if current is not None and new < current < value + hyst else new


def span(low, edges):
    return [low, next((e for e in edges if e > low), None)]


class Policy:
    def __init__(self, cfg, memory=None):
        self.cfg = cfg
        self.gpu = self.heat = self.last = None
        self.memory = memory or Memory(cfg)
        self.gpu_band = self.board_band = 0
        self.cell, self.cell_since = "0|0", None
        self.row = cfg["table"][0]
        self.last_boost = None
        self.boost_at, self.streak = None, 0     # the current incident's boosts
        self.last_drop = -math.inf    # the last sample with drops, boosted or not
        self.reset_control()

    def reset_control(self):
        self.mode = None
        self.ramp = Ramp()
        self.settled = None       # the cell of the previous controlled sample
        self.forget_drops()
        self.reset_trend()

    def forget_drops(self):
        """Drop samples not yet acted on (after a suspend they say nothing about now)."""
        self.bad_samples = 0
        self.pending_drops = deque()    # (sample time, skipped packets), cleared at each boost

    def reset_trend(self):
        self.temperatures = deque()
        self.precool = 0

    def anticipate(self, now, board, level):
        """Borrow at most one upward step from the next hotter board band.

        Compare ten-second averages at either end of a 30 s window. Require
        repeated failures at the level behind the hotter band's estimate.
        A temporary boost or a single failed probe there is insufficient.
        """
        samples = self.temperatures
        if samples and now - samples[-1][0] > 10:
            samples.clear()
        samples.append((now, board))
        while now - samples[0][0] > 30:
            samples.popleft()
        edge = span(self.board_band, self.cfg["learn_board_bands_c"])[1]
        if edge is None or not 0 < edge - board <= 2 or now - samples[0][0] < 25:
            return 0
        key = f"{self.gpu_band:g}|{edge:g}"
        point = self.memory.repeated_failure_floor(key)
        if point <= level:
            return 0
        first = [v for t, v in samples if now - t >= 20]
        last = [v for t, v in samples if now - t <= 10]
        if min(len(first), len(last)) < 2 or sum(last) / len(last) - sum(first) / len(first) < 1:
            return 0
        return min(point - level, self.cfg["learn_up_step"])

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
                    level=level, precool=self.precool, bad=bad(acting["estimate"]),
                    added=[a - b for a, b in zip(floors, self.row["floors"])],
                    clean_s=round(memory.cells.get(self.cell, blank_cell())["clean_s"]),
                    held=0 < level <= acting["estimate"], next_down_s=wait and round(wait),
                    in_cell_s=0 if self.cell_since is None else round(now - self.cell_since),
                    **acting, inherited=memory.inherited(self.cell),
                    target_h=cfg["learn_target_h"], confidence=cfg["learn_confidence"],
                    edges=dict(gpu_w=cfg["learn_gpu_bands_w"], board_c=cfg["learn_board_bands_c"]),
                    cells=cells)

    def step(self, now, gpu, cpu, *, active=False, traffic=False, drops=0, degraded=False,
             mode="auto", controlled=True, board=None, reliable=True):
        cfg = self.cfg
        dt = 0 if self.last is None else max(0, now - self.last)
        self.last = now
        self.gpu = smooth(self.gpu, gpu, dt, cfg)
        total = None if gpu is None or cpu is None else gpu + cpu
        self.heat = smooth(self.heat, total, dt, cfg)
        if not controlled or mode == "off":
            self.reset_control()
            return ZERO, None

        # A missing reading keeps the last band; learning then waits (see `learn`).
        if self.gpu is not None:
            self.gpu_band = band(self.gpu, cfg["learn_gpu_bands_w"], self.gpu_band, GPU_BAND_HYST_W)
        # At a shared threshold, hold the row for as long as we hold its band.
        # Otherwise 49 W can teach the 50 W cell about a 0/0/0 baseline.
        # Auto-tuned thresholds inside a band still follow smoothed watts.
        row = row_for(cfg["table"], self.gpu or 0)
        if self.gpu is not None and self.gpu < self.gpu_band:
            held = row_for(cfg["table"], self.gpu_band)
            if held["min_gpu_w"] == self.gpu_band:
                row = held
        self.row = row
        if board is not None:
            self.board_band = band(board, cfg["learn_board_bands_c"], self.board_band, BOARD_BAND_HYST_C)
        key = f"{self.gpu_band:g}|{self.board_band:g}"
        if key != self.cell or self.cell_since is None:
            self.cell, self.cell_since = key, now
            self.reset_trend()
        auto = mode == "auto"
        learn = auto and gpu is not None and board is not None and not degraded and reliable
        # The user picking another mode is a decision, not a load dip: no hold before stepping down.
        mode_changed = self.mode is not None and mode != self.mode
        self.mode = mode
        if mode_changed:
            self.forget_drops()
        bad = bool(active and drops and auto)
        self.bad_samples = self.bad_samples + 1 if bad else 0
        if drops:
            self.last_drop = now
            self.memory.cancel_recovery(key)
        if bad:
            self.pending_drops.append((now, drops))
        while self.pending_drops and now - self.pending_drops[0][0] > cfg["rate_boost_window_s"]:
            self.pending_drops.popleft()
        # Two drop samples in a row, or one large burst (real stalls skip hundreds of packets), or
        # several separate small ones within minutes: an audible dropout can be 1 ms (about 8
        # packets), so a level where they keep coming is not clean, however short each one is.
        boosted = (self.bad_samples >= 2 or (bad and drops >= cfg["quick_boost_drops"])
                   or len(self.pending_drops) >= cfg["rate_boost_samples"])
        weights, cap = cfg["noise_weights"], cfg["learn_cap"]
        level = self.memory.level(key) if gpu is not None else 0
        if learn and active and traffic:
            headroom = max(0, cap_level(row["floors"], cap) - level)
            self.precool = min(headroom, self.anticipate(now, board, level))
        else:
            self.reset_trend()
        # The table stays the minimum: learned airflow is only ever added to the row.
        learned = spread(row["floors"], level + self.precool, weights, cap)
        event = None
        if boosted:
            # Boosts of one incident: each adds BOOST again, so the airflow climbs fast while the
            # learned level, which stays for hours, rises only every RISE_PACE_S (Memory.rise).
            fresh = self.boost_at is None or now - self.boost_at >= INCIDENT_S
            self.streak = 1 if fresh else self.streak + 1
            self.boost_at = now
            event = "USB drop boost"
            if learn:
                # Airflow above the row, in level points; a boost or a preset may have left more.
                in_force = max(0, int(sum(self.ramp.floors) - sum(row["floors"])) // 5 * 5)
                self.memory.rise(key, now, cap_level(row["floors"], cap), in_force)
            after = self.memory.level(key) if gpu is not None else 0
            estimate = self.memory.acting(key)
            self.last_boost = dict(
                cell=key, in_cell_s=now - self.cell_since, drops=drops, smoothed_gpu_w=self.gpu,
                window_samples=len(self.pending_drops), window_s=now - self.pending_drops[0][0],
                window_skipped=sum(count for _, count in self.pending_drops),
                floors=self.ramp.floors, level=(level, after), estimate=estimate,
                bad=estimate["estimate"] - cfg["learn_down_step"] if estimate["estimate"] else None,
                target=spread(row["floors"], after, weights, cap))
            self.forget_drops()
        elif (learn and active and traffic and not self.precool and now - self.last_drop >= DROP_SHADOW_S
              and key == self.settled
              # Leftover airflow from a boost, a preset or a hotter cell proves nothing about this level.
              and all(abs(have - want) < 5 for have, want in zip(self.ramp.floors, learned))):
            self.memory.clean(key, min(dt, 10))
        self.settled = key if learn and not self.precool else None

        if auto:
            # A boost adds 10/10/20 to the previous baseline; the level learned from it applies next.
            target = list(learned)
        else:
            target = list(PRESETS[mode.removeprefix("preset:")])
        # `degraded` is the caller's verdict that readings are gone for good (Gaps: MISSING_LIMIT
        # samples). A single missing GPU reading keeps the row of the smoothed power.
        if degraded:
            target = [max(v, floor) for v, floor in zip(target, cfg["fallback"])]
        if boosted:
            target = [v + extra * self.streak for v, extra in zip(target, BOOST)]
        return self.ramp.step([min(100, v) for v in target], now, cfg, board, mode_changed), event



class History:
    """The last HISTORY_S of disk traffic and board temperature, for the drop report. A stall can
    come minutes after the chipset work that heated it: on 2026-12-04 an hour of SSD traffic ended
    about four minutes before the drops, which the report's two-second rates could not show."""
    def __init__(self, seconds=None):
        self.seconds = seconds or HISTORY_S
        self.samples = deque()

    def add(self, now, rates, board_c):
        rates = rates or {}
        self.samples.append((now, rates.get("disk_read_mbps"), rates.get("disk_write_mbps"), board_c))
        while self.samples and now - self.samples[0][0] > self.seconds:
            self.samples.popleft()

    def summary(self, now):
        """Mean disk read/write MB/s over the last minute and the whole window, and the board's
        lowest/highest temperature in the window (None where nothing was read)."""
        def mean(window, i):
            values = [s[i] for s in self.samples if now - s[0] <= window and s[i] is not None]
            return sum(values) / len(values) if values else None
        boards = [s[3] for s in self.samples if s[3] is not None]
        return dict(disk_1m_mbps=(mean(60, 1), mean(60, 2)),
                    disk_15m_mbps=(mean(self.seconds, 1), mean(self.seconds, 2)),
                    board_15m_c=(min(boards), max(boards)) if boards else None)


def drop_report(values, board, info, rates=None, history=None):
    """One journal line with the conditions of a drop boost (`info` is Policy.last_boost), so a
    stutter can be traced to its load, temperatures, airflow and chipset traffic (`rates`, from
    IoRates: disk_mbps is read/write per SSD, net_mbps is received/sent) afterwards. `estimate` is
    the cell's breaking point after this drop, `proven` the level clean hours alone show to be safe,
    `evidence` the faded drops/streaming hours behind both. `history` adds the minutes before
    (History.summary, with `profile_s`: seconds since the platform profile last changed)."""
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
    history = history or {}
    fields.update(disk_1m_mbps=history.get("disk_1m_mbps", (None, None)),
                  disk_15m_mbps=history.get("disk_15m_mbps", (None, None)),
                  board_15m_c=history.get("board_15m_c"), profile_s=history.get("profile_s"),
                  window_samples=info["window_samples"], window_s=info["window_s"],
                  window_skipped=info["window_skipped"])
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
                    controlled=row.get("profile") in (None, *cfg["profiles"]), degraded=gpu is None, **extra)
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
    receipt holds the curves and enable flags asusd had for it before the service raised its fans.

    If Performance's receipt cannot be written (a full disk), the fans are raised all the same and
    the base curve is kept in memory (`unwritten`): it is only a copy of the configuration, and a
    drop must not go unanswered for it. The other profiles' receipts are the only copy of their
    curves, so those are never changed without one."""
    def __init__(self):
        self.receipt = STATE / "restore.json"
        self.last = None
        self.last_profile = None
        self.unwritten = None

    def receipt_for(self, profile):
        return self.receipt if profile == "performance" else STATE / f"restore-{profile}.json"

    def pending(self, profile=None):
        """Profiles whose receipt still waits (or whether `profile`'s does)."""
        waiting = [p for p in CONTROL_PROFILES if self.receipt_for(p).exists()
                   or (p == "performance" and self.unwritten is not None)]
        return waiting if profile is None else profile in waiting

    def restore_profile(self, profile):
        """Restore `profile` if a receipt waits for it. Only possible while it is active."""
        path = self.receipt_for(profile)
        try:
            data = read_json(path)
        except FileNotFoundError:
            if profile != "performance" or self.unwritten is None:
                return True
            data = self.unwritten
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
        path.unlink(missing_ok=True)
        if profile == "performance":
            self.unwritten = None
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
                atomic_write(path, json.dumps(stored))
            else:
                try:
                    atomic_write(path, json.dumps(base))
                    self.unwritten = None
                except OSError as exc:
                    if self.unwritten is None:
                        logging.warning("restore receipt not written (%s); kept in memory", describe(exc))
                    self.unwritten = base
        previous = self.last if profile == self.last_profile else None
        self.last = None
        if not write_curves(curves, previous=previous, profile=profile):
            return False
        self.last, self.last_profile = curves, profile
        if profile == "performance" and not any(floors):
            path.unlink(missing_ok=True)
            self.unwritten = None
        return True


class SampleCsv:
    """One CSV per minute, a line appended per sample. Nothing is synced to disk: these are
    diagnostics, and the SSD sits behind the chipset whose stalls are being studied. Files older
    than CSV_KEEP_DAYS are removed, checked once an hour."""
    def __init__(self):
        self.minute = self.path = self.hour = None

    def add(self, timestamp, sensors, floors, usb, board=None, rates=None):
        board = board or dict.fromkeys(BOARD_TEMPS)
        rates = rates or {}
        rows = []
        path = self.path
        if self.minute != timestamp[:16]:
            if self.hour != timestamp[:13]:
                self.hour = timestamp[:13]
                self.prune(timestamp)
            path = LOG / (timestamp.replace(":", "-") + ".csv")
            rows.append(["t", *sensors, "cpu_floor", "gpu_floor", "mid_floor",
                         "audio_active", "skipped", *BOARD_TEMPS, *IO_TOTALS])
        rows.append([timestamp[11:19], *sensors.values(), *floors, usb["audio_active"],
                     sum(d["skipped"] for d in usb["devices"]),
                     *(board.get(k) for k in BOARD_TEMPS), *(rates.get(k) for k in IO_TOTALS)])
        text = io.StringIO()
        csv.writer(text).writerows(rows)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, text.getvalue().encode())      # one write: a reader never sees half a line
        finally:
            os.close(fd)
        # Only now: after a failed write the next sample starts a file with its own header.
        self.minute, self.path = timestamp[:16], path

    @staticmethod
    def prune(timestamp):
        """Remove the service's CSVs (named by their UTC start time) from before the cutoff day."""
        cutoff = (datetime.fromisoformat(timestamp) - timedelta(days=CSV_KEEP_DAYS)).date().isoformat()
        try:
            names = [entry.name for entry in os.scandir(LOG)]
        except OSError:
            return
        for name in names:
            if CSV_NAME_RE.fullmatch(name) and name[:10] < cutoff:
                try:
                    (LOG / name).unlink()
                except OSError:
                    pass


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


def describe(exc):
    """A short reason for the journal and the panel, without paths or command lines."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "command timed out"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"command exit status {exc.returncode}"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc)[:160] or type(exc).__name__


class Faults:
    """The control loop's one error boundary. A step that fails (a full disk, asusd restarting,
    asusctl output in a new format, a damaged receipt) is reported once per kind of error, skipped
    and retried with a growing pause, while the loop keeps sampling and deciding. Crashing instead
    would drop the fans to the base curve and lose the ramp and the unsaved clean time, most
    likely at the moment a drop asks for more airflow."""
    CAUGHT = (OSError, subprocess.SubprocessError, ValueError, RuntimeError)

    def __init__(self, report):
        self.report = report
        self.failing = {}       # step: [kind of error, retry at, pause]

    def reset(self):
        """Retry everything at the next sample (pauses start over)."""
        for state in self.failing.values():
            state[1:] = [-math.inf, 1]

    def run(self, step, now, action, limit=60):
        """action()'s result; None when it failed, or is still waiting for its retry."""
        state = self.failing.get(step)
        if state and now < state[1]:
            return None
        try:
            result = action()
        except self.CAUGHT as exc:
            kind = (type(exc), getattr(exc, "errno", None))
            pause = min(limit, state[2] * 2) if state else 2
            self.failing[step] = [kind, now + pause, pause]
            if state is None or state[0] != kind:
                self.report(f"{step} failed ({describe(exc)}); retrying")
            return None
        if state:
            del self.failing[step]
            self.report(f"{step} working again")
        return result


class Service:
    """The control loop, one sample at a time: sample, decide, actuate, publish. Reading sensors
    and deciding never touch anything that can fail for long; the steps that write (asusctl, the
    state, status and log files) run inside Faults."""
    def __init__(self, dry):
        self.dry = dry
        cfg = self.cfg = config(installed=not dry)
        self.actuator = None if dry else Actuator()
        self.memory = Memory(cfg) if dry else load_memory(STATE / "state.json", cfg)
        self.mode_path = None if dry else init_mode(cfg)
        self.policy = Policy(cfg, self.memory)
        self.sensors = Sensors()
        self.io_rates = IoRates()
        self.history = History()
        self.profile_since = None
        self.stop = threading.Event()
        self.usbmon = UsbMonitor(self.stop)
        self.samples = SampleCsv() if cfg["log_csv"] and not dry else None
        self.gaps = Gaps()
        self.suspend = Suspend()
        self.events = deque(maxlen=12)
        self.faults = Faults(self.event)
        self.mode, self.mode_error = "auto", None
        self.last_profile = self.last_problems = self.last_decision = None
        self.actuated = object()      # the profile the actuator last saw; forces a recovery check at start
        self.needs_recovery = False
        self.quiet_until = -math.inf
        self.timestamp = None
        self.start = self.saved_at = time.monotonic()

    def event(self, message):
        self.events.append({"t": self.timestamp, "message": message})
        logging.info("%s", message)

    def resume(self, now, slept):
        """The laptop slept. The loop's clock and usbmon's stood still meanwhile, so nothing else
        shows it: asusd or the firmware may have put other curves on the fans, devices come back
        one by one and streams restart with skipped packets that no airflow would have prevented."""
        self.event(f"resumed after {slept:.0f} s suspended")
        if self.actuator:
            self.actuator.last = self.actuator.last_profile = None      # write the curves again
        held, self.gaps = self.gaps, Gaps()
        self.gaps.last_profile = held.last_profile
        self.policy.forget_drops()
        self.policy.reset_trend()
        self.sensors.resume()
        self.io_rates.previous = None
        self.history = History()       # the clock stood still: older samples would look recent
        self.usbmon.resume()
        self.faults.reset()
        self.quiet_until = now + RESUME_QUIET_S

    def read_selected_mode(self):
        try:
            selected = read_mode(self.mode_path)
            self.mode_error = None
            if self.mode != selected:
                if self.mode == "off":
                    # A manual editor may have changed any point while control was released.
                    self.actuator.last = None
                self.event(f"mode: {selected}")
            self.mode = selected
        except (OSError, ValueError) as exc:
            # Never put user-supplied bytes into the journal.
            if self.mode_error != type(exc):
                self.event("invalid mode file; keeping " + self.mode)
            self.mode_error = type(exc)

    def sample(self, now):
        """Everything read for this sample. `profile` is the platform profile to act on."""
        self.timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        slept = self.suspend.resumed()
        if slept:
            self.resume(now, slept)
        values = self.sensors.sample(now)
        # Logged and reported only: missing ones are not problems and never force the fallback.
        board = board_temps()
        rates = self.io_rates.sample(now)       # disk and network traffic since the last sample
        usb = self.usbmon.snapshot(time.monotonic())
        profile = self.gaps.profile(values["profile"])
        if profile != self.last_profile:
            self.event(f"platform profile: {profile}")
            self.last_profile, self.profile_since = profile, now
        self.history.add(now, rates, values.get("board_c"))
        if not self.dry:
            self.read_selected_mode()
        problems = [("RAPL CPU W unreadable or awaiting delta" if k == "cpu_w"
                     else f"{k} unavailable") for k, v in values.items() if v is None]
        if usb["error"]:
            problems.append(usb["error"])
        if problems != self.last_problems:
            self.event(", ".join(problems) if problems else "all sensors available")
            self.last_problems = problems
        return dict(values=values, board=board, rates=rates, usb=usb, profile=profile, problems=problems)

    def decide(self, now, read):
        """The floors for this sample, and what was learned from it."""
        values, usb = read["values"], read["usb"]
        controlled = read["profile"] in self.cfg["profiles"]
        gpu, degraded = self.gaps.update(values)
        quiet = now < self.quiet_until
        floors, boost = self.policy.step(
            now, gpu, values["cpu_w"], active=usb["audio_active"] and not quiet,
            traffic=bool(usb["devices"]),
            reliable=("fan control" not in self.faults.failing and not self.needs_recovery
                      and all(values.get(k) is not None for k in ESSENTIAL)),
            # Skips in a stream's first second are start-up artefacts, not chipset stalls.
            drops=0 if quiet else sum(d["skipped"] - d.get("warmup_skipped", 0) for d in usb["devices"]),
            degraded=degraded, mode=self.mode, controlled=controlled, board=values.get("board_c"))
        if boost:
            self.event(boost)
            history = dict(self.history.summary(now), profile_s=None if self.profile_since is None
                           else now - self.profile_since)
            logging.info("%s", drop_report(values, read["board"], self.policy.last_boost, read["rates"], history))
        for note in self.memory.notes:
            self.event(note)
        self.memory.notes.clear()
        return dict(floors=floors, controlled=controlled, degraded=degraded)

    def drive(self, profile, controlled, floors):
        """One pass over the fan curves: (applied, manual_control). Raises what asusctl, asusd or
        a receipt throw at it; Actuator keeps the receipts consistent across that."""
        actuator, applied = self.actuator, False
        if profile != self.actuated:
            # asusd rewrites a profile's own curves when it becomes active.
            actuator.last = actuator.last_profile = None
            self.needs_recovery = profile in CONTROL_PROFILES and actuator.pending(profile)
            self.actuated = profile
        if profile not in CONTROL_PROFILES:
            return False, False
        # A desktop calibration takes this lease only after Off is acknowledged.
        # It holds the lease through exact-curve restoration on finish or cancel.
        lock = os.open(self.mode_path.parent, os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False, True
            if self.needs_recovery:
                self.needs_recovery = not actuator.restore_profile(profile)
            if self.needs_recovery:
                pass    # the receipt stays; retried next sample
            elif controlled and (profile == "performance" or any(floors)):
                stored = None
                if profile != "performance" and not actuator.pending(profile):
                    stored = read_stored(profile)
                applied = actuator.apply(self.cfg["base_curve"], floors, profile, stored)
                self.needs_recovery = not applied
            elif actuator.pending(profile):
                # Floors are back at zero (or Off): hand the profile its own curves back.
                self.needs_recovery = not actuator.restore_profile(profile)
        finally:
            os.close(lock)
        return applied, False

    def actuate(self, now, read, decision):
        if not self.actuator:
            return False, False
        result = self.faults.run("fan control", now, lambda: self.drive(
            read["profile"], decision["controlled"], decision["floors"]))
        if result is None:
            # Unknown what reached the fans: every curve is written again at the retry.
            self.actuator.last = self.actuator.last_profile = None
            return False, False
        return result

    def save(self):
        atomic_write(STATE / "state.json", json.dumps(self.memory.dump()) + "\n")
        # Only after the write: a failed one is retried instead of forgotten.
        self.memory.urgent = self.memory.dirty = False
        return True

    def publish(self, now, read, decision, applied, manual_control):
        cfg, policy, floors, controlled = self.cfg, self.policy, decision["floors"], decision["controlled"]
        wanted = floors if controlled else None
        if wanted != self.last_decision:
            self.event(f"{'planned' if self.dry else 'requested'} floors (% cpu/gpu/mid): {wanted}")
            self.last_decision = wanted
        # A level change is saved at once; clean time only now and then (and when stopping).
        if not self.dry and (self.memory.urgent or (self.memory.dirty and now - self.saved_at >= 300)):
            if self.faults.run("saving the learned state", now, self.save):
                self.saved_at = now
        status = dict(version=VERSION, t=self.timestamp, elapsed_s=round(now - self.start, 2),
                      dry_run=self.dry, mode=self.mode, invalid_mode=self.mode_error is not None,
                      controlled=controlled, profiles=cfg["profiles"], board_temps=read["board"],
                      io=read["rates"], sensors=read["values"], unavailable=read["problems"],
                      degraded=decision["degraded"], heat_w=rounded(policy.heat),
                      smoothed_gpu_w=rounded(policy.gpu), floors=dict(zip(FANS, floors)), table=cfg["table"],
                      applied=applied, manual_control=manual_control, margins=policy.margins,
                      learning=policy.learning(now), usb=read["usb"], events=list(self.events),
                      # Profiles whose own curves wait to be handed back; steps that are failing.
                      pending_restore=self.actuator.pending() if self.actuator else [],
                      faults=sorted(self.faults.failing))
        if self.dry:
            print(json.dumps(status), flush=True)
        else:
            self.faults.run("writing status.json", now, lambda: atomic_write(
                RUN / "status.json", json.dumps(status) + "\n", 0o644) or True, limit=10)
        if self.samples:
            self.faults.run("writing the sample log", now, lambda: self.samples.add(
                self.timestamp, read["values"], floors, read["usb"], read["board"], read["rates"]) or True)

    def step(self, now):
        read = self.sample(now)
        decision = self.decide(now, read)
        applied, manual_control = self.actuate(now, read, decision)
        self.publish(now, read, decision, applied, manual_control)

    def close(self):
        self.stop.set()
        try:
            if not self.dry and (self.memory.urgent or self.memory.dirty):
                try:
                    self.save()
                except OSError as exc:      # must not keep the curves from being restored
                    logging.warning("learned state not saved: %s", exc)
            if self.actuator and not self.actuator.restore():
                logging.warning("restore pending for %s; select it and run --restore",
                                ", ".join(self.actuator.pending()))
        finally:
            self.usbmon.join(2)
            self.sensors.gpu.close()


def run_service(dry, duration):
    service = Service(dry)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: service.stop.set())
    until = service.start + duration if duration else math.inf
    try:
        service.usbmon.start()
        while not service.stop.is_set() and time.monotonic() < until:
            now = time.monotonic()
            service.step(now)
            service.stop.wait(max(0, min(now + 2, until) - time.monotonic()))
    finally:
        service.close()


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
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if args.restore:
                    print("The rog-fand service is running and restores the curves itself when it "
                          "stops: use systemctl stop rog-fand first, or pick Off to hand the fans "
                          "back while it runs.", file=sys.stderr)
                else:
                    print("another rog-fand instance is running", file=sys.stderr)
                return 1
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
