"""What auto mode learns, and the statistics behind it. Pure: no files, no hardware, no clock but
the timestamp put on a drop. rog_fand.py drives it and re-exports these names."""
from datetime import datetime, timezone
import math

# Learned state file format. Version 1 was {"margins": {table row: points}} without a version;
# version 2 kept a level and the highest level that dropped per cell, without the tallies.
STATE_VERSION = 3
NOISE_EXPONENT = 5      # fan sound power grows roughly with speed^5; same value as tools/autotune.py
REPEAT_BOOST_S = 600    # a second boost in the same situation this soon doubles the step up
# Boosts this soon after the cell's previous one are the same incident: one stall often spans
# several samples, and the airflow it raised has not arrived yet. The level still rises on each,
# but only the first is evidence against a level.
INCIDENT_S = 120
# Within an incident the level rises at most this often. The fans need seconds to spin up and the
# chipset longer to cool, so a boost every sample used to climb to full airflow before the first
# step could act (2026-12-04: 0 -> 210 in 12 s, then hours of loud fans to come back down). The
# quick answer to an incident is the boost's own extra airflow, which grows with each boost of the
# incident and fades after the ramp's hold (rog_fand.Policy.step). Once that boost has every fan at
# its cap the level stops rising: more learned airflow would add nothing now and only keep the fans
# loud afterwards (2026-12-14: 15 -> 225 in one minute, the last two steps with the fans already full).
RISE_PACE_S = 15
# After an isolated boost, return one step per 15 clean minutes only while
# the pre-boost level still passes on this cell's own observations.
RECOVERY_STEP_S = 900
MAX_LEVEL = 300         # three fans at 100
PRIOR_DROPS = 0.5       # every level starts as if it had seen half a drop in learn_prior_h hours
MAX_TALLY = 12          # levels with evidence kept per cell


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


def row_for(table, watts):
    return next(row for row in reversed(table) if row["min_gpu_w"] <= watts)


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
    streaming and the drop incidents seen there, both fading with streaming time in the cell or in a
    hotter cell of the same GPU band (which inherits this one's breaking point). A level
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
            for key, c in memory.cells.items():
                memory.prune(c, key)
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

    def prune(self, c, key=None):
        """Keep the state small: forget levels whose evidence has faded away, and beyond MAX_TALLY
        levels the ones that weigh least (a drop counts as learn_target_h clean hours, the rate
        the two are judged against). The level in use, which may be inherited from a cooler cell,
        is never dropped: its clean time is what will prove it."""
        tally = c["tally"]
        for level in [k for k, (seconds, drops) in tally.items() if seconds < 1 and drops < 0.005]:
            del tally[level]
        if len(tally) > MAX_TALLY:
            in_use = {c["level"]} | ({self.level(key)} if key in self.cells else set())
            hour = 3600 * self.cfg["learn_target_h"]
            while len(tally) > MAX_TALLY:
                del tally[min((k for k in tally if k not in in_use),
                              key=lambda k: (tally[k][1] + tally[k][0] / hour, k))]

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

    def repeated_failure_floor(self, key):
        """Only the cell's own breaking point, supported by multiple incidents."""
        point = self.estimate(key)["estimate"]
        if not point:
            return 0
        failed = point - self.cfg["learn_down_step"]
        return point if self.cells[key]["tally"].get(failed, (0, 0))[1] >= 1.5 else 0

    def cancel_recovery(self, key):
        """Any new skip in the cell ends its faster return, even below the boost threshold."""
        self.recent.get(key, {}).pop("return_to", None)

    def recovery_time(self, key):
        """Shorten the wait only on the way back to a well-tested level.

        No prior hours, pooling across levels, or borrowing from neighbours.
        Recheck after fading, and never accelerate a probe below that level.
        The shortcut is deliberately lost on restart or a second boost.
        """
        normal = self.cfg["clean_s"]
        previous = self.recent.get(key, {}).get("return_to")
        if previous is None or self.level(key) - self.cfg["learn_down_step"] < previous:
            return normal
        seconds, drops = self.cells[key]["tally"].get(previous, (0, 0))
        return min(normal, RECOVERY_STEP_S) if self.safe(drops, seconds, 0) else normal

    def wait(self, key):
        """Clean streaming seconds until the next step down (None: nothing of its own to step down).
        Above the breaking point that is the remaining recovery time. When held, the time the evidence
        against the level below needs to fade (found by bisection, as if no more drops come)."""
        level = self.level(key)
        if level <= self.inherited(key):
            return None
        c = self.cells[key]
        rest = max(0, self.recovery_time(key) - c["clean_s"])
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
        recent = self.recent.setdefault(key, dict(boost_at=None, at_cap=0, rise_at=None))
        old = self.level(key)
        since = math.inf if recent["boost_at"] is None else now - recent["boost_at"]
        again = since < REPEAT_BOOST_S
        recent["boost_at"] = now
        paced = recent.get("rise_at") is not None and now - recent["rise_at"] < RISE_PACE_S
        # The fans are already at full: the learned level is, or a boost has added the rest.
        full = old >= cap or (in_force is not None and in_force >= cap)
        # Count requests at the limit within this incident. A full learned
        # target can still be ramping up. Neither tells us what caused the loss.
        if since >= INCIDENT_S:
            recent["at_cap"] = 0
        if (old if in_force is None else in_force) >= cap:
            recent["at_cap"] += 1
            if recent["at_cap"] == 3:
                self.notes.append(f"learned {key}: USB drops persist at the requested fan limit")
        # A saturated controller cannot try more airflow. Keep the history
        # below the limit, without learning an impossible level above it.
        recent["return_to"] = old if not (again or full) and in_force == old else None
        if not full and since >= INCIDENT_S:
            # The ramp may not have reached the level yet: the drop belongs to the lower airflow.
            # Further boosts of the same incident raise the level but are not new evidence: the
            # stall was already under way, whatever airflow has been asked for since.
            c["tally"].setdefault(old if in_force is None else min(old, in_force), [0, 0])[1] += 1
        self.cache.clear()
        # Up at once, by a fixed step (doubled on a quick repeat): the audio is dropping now.
        # How far the level comes back down afterwards is decided by the evidence.
        # Not again before the last step has had RISE_PACE_S to act, and not once the fans are full.
        rising = not (paced or full)
        step = self.cfg["learn_up_step"] * (2 if again else 1) if rising else 0
        if rising:
            recent["rise_at"] = now
        c.update(level=max(old, min(cap, max(old + step, self.floor(key)))), clean_s=0, drops=c["drops"] + 1,
                 last_drop=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self.prune(c, key)
        self.urgent = True
        if c["level"] != old:
            self.notes.append(f"learned {key}: level {old} -> {c['level']} (drops)")

    def clean(self, key, seconds):
        """Clean streaming time at this cell's own airflow: evidence for its level, and time for the
        older evidence to fade, here and in the cooler cells of this GPU band. Their breaking points
        hold this cell up (inherited()); if only their own streaming time aged them, a level
        inherited from a situation that no longer occurs would never be retried. After clean_s
        the level steps down, if the estimate allows the level below."""
        cfg = self.cfg
        c = self.cells.setdefault(key, blank_cell())
        level = self.level(key)
        fade = 0.5 ** (seconds / (cfg["learn_half_life_h"] * 3600))
        cooler = self.related(key, False)
        for cell in (c, *(self.cells[k] for k in cooler)):
            for entry in cell["tally"].values():
                entry[0] *= fade
                entry[1] *= fade
        c["tally"].setdefault(level, [0, 0])[0] += seconds
        c["clean_s"] = min(c["clean_s"] + seconds, 1e9)
        self.dirty = True
        self.aged += seconds
        if self.aged >= 60:     # estimates move slowly: refresh them once a minute
            self.aged = 0
            self.cache.clear()
            self.prune(c, key)
            for k in cooler:
                self.prune(self.cells[k], k)
        if c["clean_s"] < self.recovery_time(key) or level <= self.floor(key):
            return
        new = max(self.floor(key), level - cfg["learn_down_step"])
        why = (f"clean {c['clean_s'] / 60:.0f} min" if c["clean_s"] < 2 * cfg["clean_s"]
               else f"retry after {c['clean_s'] / 3600:.0f} h clean")
        c.update(level=new, clean_s=0)
        recent = self.recent.get(key, {})
        if new <= (recent.get("return_to") or 0):
            self.cancel_recovery(key)
        recent["at_cap"] = 0
        self.cache.clear()
        self.urgent = True
        self.notes.append(f"learned {key}: level {level} -> {new} ({why})")
