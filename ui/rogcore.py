#!/usr/bin/env python3
"""Shared logic for the ROG G18 settings panel and the calibration tools: readers, presets, validation, whitelisted actions. Standard library only."""
import glob, json, os, re, stat, subprocess, time
import math
from datetime import datetime
from pathlib import Path
import tempfile
# The laptop's own sound chip is ALSA card "PCH"; its number changes between boots
# (it was card 0 until 2026-11-16, then card 1), so look it up instead of assuming card 0.
HDA_LABEL = ("snd_hda_intel:" + os.path.basename(os.readlink("/proc/asound/PCH"))
             if os.path.islink("/proc/asound/PCH") else None)

UI = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(UI)
TOOLS = os.path.join(ROOT, "tools")
SETUP = os.path.join(ROOT, "root-tests", "setup-cool-performance.sh")
CPU_CAP_HELPER = os.path.join(ROOT, "root-tests", "cpu_cap_profiles.py")    # run by SETUP, as root
USB_DROP = os.path.join(ROOT, "root-tests", "usb-drop-count.sh")
STALL_STATUS = "/proc/asound/PCH/pcm0p/sub0/status"
PSTATE = "/sys/devices/system/cpu/intel_pstate"
PROFILE_FILE = "/sys/firmware/acpi/platform_profile"
CPUFREQ = "/sys/devices/system/cpu/cpu0/cpufreq"

# Preset -> (script, description, curves {fan: [(temp C, pwm 0-255), ...]}) as written in the scripts.
def _c(s):
    return [(int(a[:-1]), int(b)) for a, b in (p.split(":") for p in s.split(","))]

_CPU_ORIG = _c("40c:20,58c:35,62c:53,66c:76,70c:109,74c:147,78c:170,88c:216")
_GPU_ORIG = _c("40c:33,58c:38,62c:68,66c:73,70c:104,74c:130,78c:153,88c:178")
_MID_ORIG = _c("40c:35,58c:58,62c:71,66c:84,70c:94,74c:104,78c:112,88c:112")
_CPU_MAX = _c("40c:20,58c:35,62c:53,66c:150,70c:255,74c:255,78c:255,88c:255")
_GPU_MAX = _c("40c:33,58c:38,62c:68,66c:150,70c:255,74c:255,78c:255,88c:255")
_MID_MAX = _c("40c:35,58c:58,62c:71,66c:150,70c:255,74c:255,78c:255,88c:255")
_GPU_RAMP = _c("40c:33,58c:38,62c:68,66c:90,70c:130,74c:170,77c:215,80c:255")
_CPU_BAL = _c("40c:20,58c:50,62c:68,66c:100,70c:150,72c:204,80c:204,88c:255")
_GPU_BAL = _c("40c:33,58c:38,62c:68,66c:100,70c:153,72c:204,82c:204,86c:255")
_MID_BAL = _c("40c:35,52c:58,58c:80,62c:100,66c:130,70c:178,72c:204,86c:255")
PRESETS = {
    "balanced": ("fans-balanced.sh", "Recommended (calibrated 2026-11-16): airflow spread over all three fans, 80 % from 72 C, full only from 86-88 C",
                 {1: _CPU_BAL, 2: _GPU_BAL, 3: _MID_BAL}),
    "original": ("fans-original.sh", "Factory-like, quiet; crackle returns under load",
                 {1: _CPU_ORIG, 2: _GPU_ORIG, 3: _MID_ORIG}),
    "ramped": ("fans-ramped.sh", "CPU original, GPU full at 80 C, middle full from 70 C (louder)",
               {1: _CPU_ORIG, 2: _GPU_RAMP, 3: _MID_MAX}),
    "mid-max": ("fans-mid-max.sh", "Middle fan full only",
                {1: _CPU_ORIG, 2: _GPU_ORIG, 3: _MID_MAX}),
    "max": ("fans-max.sh", "All three full from 70 C, loudest setting",
            {1: _CPU_MAX, 2: _GPU_MAX, 3: _MID_MAX}),
}
FAN_NAMES = {1: "cpu", 2: "gpu", 3: "mid"}
FANS = ("cpu", "gpu", "mid")
PROFILES = ("performance", "balanced", "quiet")
FAN_RON = "/etc/asusd/fan_curves.ron"
FAND_PROGRAM = Path(ROOT) / "service" / "rog_fand.py"
PRESET_FILE = os.path.join(UI, "custom-presets.json")
INSTALLED = (Path(ROOT) / "rog_fand.py").is_file()   # installed layout beside the root-owned service
if INSTALLED:
    FAND_PROGRAM = Path(ROOT) / "rog_fand.py"
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    PRESET_FILE = str(config_home / "rog-settings-panel" / "custom-presets.json")
UPDATER = FAND_PROGRAM.parent / "rog_update.py"                 # this copy's update helper
USB_TIMING = str(FAND_PROGRAM.parent / "rog_usb_timing.py")
UPDATER_INSTALLED = Path("/usr/local/lib/rog-fand/rog_update.py")  # the root-owned copy pkexec runs
MAX_PRESETS = 20
NAME_RE = re.compile(r"[A-Za-z0-9 _-]{1,32}")

def validate_points(points, label="points"):
    """Return a clean list of 8 (temp, pwm) int tuples or raise ValueError."""
    if not isinstance(points, list) or len(points) != 8:
        raise ValueError("%s must be a list of exactly 8 [temp, pwm] pairs" % label)
    out = []
    for i, p in enumerate(points, 1):
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise ValueError("%s: point %d must be a [temp, pwm] pair" % (label, i))
        for v in p:
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError("%s: point %d must contain integers only" % (label, i))
        t, pw = p
        if not 30 <= t <= 100:
            raise ValueError("%s: point %d temperature %d is outside 30-100 C" % (label, i, t))
        if not 0 <= pw <= 255:
            raise ValueError("%s: point %d pwm %d is outside 0-255" % (label, i, pw))
        if out and t <= out[-1][0]:
            raise ValueError("%s: temperatures must be strictly increasing (point %d)" % (label, i))
        if out and pw < out[-1][1]:
            raise ValueError("%s: pwm must not decrease (point %d)" % (label, i))
        out.append((t, pw))
    if out[-1][1] < 102:
        raise ValueError("%s: the last point must be at least 102 pwm (40 %%) so a fan cannot stay nearly off when hot" % label)
    return out

def validate_curves(curves):
    if not isinstance(curves, dict) or set(curves) != set(FANS):
        raise ValueError("curves must be an object with exactly cpu, gpu and mid")
    return {f: validate_points(curves[f], f) for f in FANS}

def read_stored_curves():
    """Parse /etc/asusd/fan_curves.ron into {profile: {fan: {enabled, points}}}; None if unreadable."""
    try:
        with open(FAN_RON) as f:
            txt = f.read()
        heads = list(re.finditer(r"\b(performance|balanced|quiet)\s*:\s*\[", txt))
        out = {}
        for i, h in enumerate(heads):
            seg = txt[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(txt)]
            fans = {}
            for m in re.finditer(r"fan:\s*(CPU|GPU|MID)\s*,\s*pwm:\s*\(([\d,\s]+)\)\s*,\s*temp:\s*\(([\d,\s]+)\)\s*,\s*enabled:\s*(true|false)", seg):
                pw = [int(x) for x in m.group(2).replace(" ", "").strip(",").split(",")]
                tp = [int(x) for x in m.group(3).replace(" ", "").strip(",").split(",")]
                if len(pw) != 8 or len(tp) != 8:
                    return None
                fans[m.group(1).lower()] = {"enabled": m.group(4) == "true", "points": [list(x) for x in zip(tp, pw)]}
            if set(fans) != set(FANS):
                return None
            out[h.group(1)] = fans
        return out if set(out) == set(PROFILES) else None
    except Exception:
        return None

def load_custom_presets():
    """{name: {fan: [[temp, pwm] x 8]}} from the presets file. An entry that is not three valid
    curves (edited by hand, cut short, a fan missing) is skipped, so the editor never meets one."""
    try:
        with open(PRESET_FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for name, curves in (d.items() if isinstance(d, dict) else ()):
        try:
            good = validate_curves(curves)
        except ValueError:
            continue
        if NAME_RE.fullmatch(name):
            out[name] = {f: [list(p) for p in good[f]] for f in FANS}
    return out

def store_custom_presets(d):
    Path(PRESET_FILE).parent.mkdir(parents=True, exist_ok=True)
    tmp = PRESET_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, PRESET_FILE)

def rd(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return None

def rd_int(path):
    v = rd(path)
    try:
        return int(v)
    except (TypeError, ValueError):
        return None

def run(args, timeout=10, **kw):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=ROOT, **kw)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return None, str(e)

def hwmon(name):
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        if rd(d + "/name") == name:
            return d
    return None

def num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None

def read_temps():
    out = {"cpu_c": None, "board_c": None}
    for z in glob.glob("/sys/class/thermal/thermal_zone*"):
        t, v = rd(z + "/type"), rd_int(z + "/temp")
        if v is None:
            continue
        if t == "x86_pkg_temp":
            out["cpu_c"] = v / 1000
        elif t == "SEN3":
            out["board_c"] = v / 1000
    out["board_hot"] = out["board_c"] is not None and out["board_c"] >= 85
    return out

def read_fans():
    d = hwmon("asus")
    return {k: (rd_int(d + "/fan%d_input" % i) if d else None) for i, k in ((1, "cpu_rpm"), (2, "gpu_rpm"), (3, "mid_rpm"))}

def read_curves():
    d = hwmon("asus_custom_fan_curve")
    live = {}
    for n in (1, 2, 3):
        pts = []
        if d:
            for m in range(1, 9):
                t = rd_int("%s/pwm%d_auto_point%d_temp" % (d, n, m))
                p = rd_int("%s/pwm%d_auto_point%d_pwm" % (d, n, m))
                if t is None or p is None:
                    pts = None
                    break
                pts.append((t, p))
        live[n] = pts or None
    match = None
    if all(live.values()):
        for name, (_, _, curves) in PRESETS.items():
            if all(live[n] == curves[n] for n in (1, 2, 3)):
                match = name
                break
    fans = {}
    for n in (1, 2, 3):
        pts = live[n]
        fans[FAN_NAMES[n]] = {
            "enabled": rd_int("%s/pwm%d_enable" % (d, n)) if d else None,
            "top_pct": round(max(p for _, p in pts) * 100 / 255) if pts else None,
            "points": pts,
        }
    return {"fans": fans, "matches_preset": match}

# Slow or rarely-changing readings are cached so the 2 s poll stays cheap while a game is running.
_cache = {}

def cached(key, ttl, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    return val

def _tuned_active():
    _, tuned = run(["tuned-adm", "active"], 5)
    return tuned.replace("Current active profile:", "").strip() if tuned and "Current" in tuned else None

def read_cpu():
    tuned = cached("tuned", 10, _tuned_active)
    return {
        "max_perf_pct": rd_int(PSTATE + "/max_perf_pct"),
        "min_perf_pct": rd_int(PSTATE + "/min_perf_pct"),
        "governor": rd(CPUFREQ + "/scaling_governor"),
        "epp": rd(CPUFREQ + "/energy_performance_preference"),
        "tuned": tuned,
        "platform_profile": rd("/sys/firmware/acpi/platform_profile"),
    }

def read_gpu():
    out = {"temp_c": None, "power_w": None, "util_pct": None, "mem_used_mb": None,
           "mem_total_mb": None, "mem_high": False, "apps": []}
    rc, txt = run(["nvidia-smi", "--query-gpu=temperature.gpu,power.draw,utilization.gpu,memory.used,memory.total",
                   "--format=csv,noheader,nounits"], 8)
    if rc == 0:
        f = [x.strip() for x in txt.strip().splitlines()[0].split(",")]
        if len(f) == 5:
            out.update(temp_c=num(f[0]), power_w=num(f[1]), util_pct=num(f[2]), mem_used_mb=num(f[3]), mem_total_mb=num(f[4]))
            out["mem_high"] = bool(out["mem_used_mb"] and out["mem_total_mb"] and out["mem_used_mb"] > 0.95 * out["mem_total_mb"])
    out["apps"] = cached("gpu_apps", 6, _gpu_apps)
    return out

def _gpu_apps():
    rc, txt = run(["nvidia-smi", "--query-compute-apps=pid,used_memory,name", "--format=csv,noheader,nounits"], 8)
    apps = []
    if rc == 0:
        for line in txt.strip().splitlines():
            f = [x.strip() for x in line.split(",", 2)]
            if len(f) == 3 and num(f[1]) is not None:
                apps.append({"pid": f[0], "mem_mb": num(f[1]), "name": f[2][:80]})
    return sorted(apps, key=lambda a: -a["mem_mb"])[:5]

def read_jellyfin():
    rc, txt = run(["bash", os.path.join(TOOLS, "jellyfin-software-ui.sh"), "status"], 10)
    txt = txt.strip()
    return txt if rc == 0 and txt in ("on", "off") else None

def status():
    return {"temps": read_temps(), "fans": read_fans(), "curves": read_curves(), "cpu": read_cpu(),
            "gpu": read_gpu(), "jellyfin_software_ui": cached("jellyfin", 10, read_jellyfin),
            "presets": {k: v[1] for k, v in PRESETS.items()},
            "preset_curves": {k: {FAN_NAMES[n]: [list(p) for p in c] for n, c in v[2].items()} for k, v in PRESETS.items()},
            "custom_presets": load_custom_presets(),
            "stored_curves": cached("ron", 5, read_stored_curves)}

# ---- actions -------------------------------------------------------------------------------
BASH, PYTHON = "/usr/bin/bash", "/usr/bin/python3"      # absolute: pkexec must not search PATH
PASSWORD_NOTE = "A system password dialog will appear."


def root_script(*paths):
    """The note for a script pkexec runs as root (and the helpers it runs). The installed copies
    must be root-owned (nobody else can swap one between the password dialog and the run); a
    checkout cannot be, so say so."""
    if not INSTALLED:
        return PASSWORD_NOTE + " It runs the script from this checkout as root, not a root-owned installed copy."
    for path in paths:
        if not root_owned(path):
            raise ValueError("%s is not a root-owned file, so it is not run as root. Reinstall the panel "
                             "(service/install.sh install)." % path)
    return PASSWORD_NOTE


def build_action(name, body):
    """Return (argv, timeout, note) or raise ValueError. Only whitelisted commands exist."""
    if name == "fan-preset":
        p = body.get("preset")
        if not isinstance(p, str) or p not in PRESETS:
            raise ValueError("unknown preset")
        reason = curve_lock("performance")      # the preset scripts write Performance
        if reason:
            raise ValueError(reason)
        return [BASH, os.path.join(TOOLS, PRESETS[p][0])], 30, None
    if name == "fan-curve":
        prof, fan = body.get("profile"), body.get("fan")
        if not isinstance(prof, str) or prof not in PROFILES:
            raise ValueError("profile must be one of: " + ", ".join(PROFILES))
        if not isinstance(fan, str) or fan not in FANS:
            raise ValueError("fan must be one of: " + ", ".join(FANS))
        pts = validate_points(body.get("points"))
        reason = curve_lock(prof)
        if reason:
            raise ValueError(reason)
        data = ",".join("%dc:%d" % p for p in pts)
        return [["asusctl", "fan-curve", "--mod-profile", prof, "--fan", fan, "--data", data],
                ["asusctl", "fan-curve", "--mod-profile", prof, "--enable-fan-curves", "true"]], 20, None
    if name == "jellyfin":
        v = body.get("value")
        if v not in ("on", "off"):
            raise ValueError("value must be on or off")
        return [BASH, os.path.join(TOOLS, "jellyfin-software-ui.sh"), v], 30, "Applies at Jellyfin's next start (not restarted)."
    if name == "cpu-cap":
        c = body.get("cap")
        if isinstance(c, bool) or not isinstance(c, int) or not 40 <= c <= 100:
            raise ValueError("cap must be an integer from 40 to 100")
        # The cap is an argument: pkexec clears the environment, and `env` would be one more PATH lookup.
        return ["pkexec", BASH, SETUP, "install", str(c)], 180, root_script(SETUP, CPU_CAP_HELPER)
    if name == "cpu-undo":
        return ["pkexec", BASH, SETUP, "undo"], 180, root_script(SETUP)
    if name == "stall-test":
        return [PYTHON, "-I", os.path.join(TOOLS, "stall-counter.py"), "10", "panel"], 40, None
    if name == "usb-drop-check":
        return ["pkexec", BASH, USB_DROP, "10"], 90, root_script(USB_DROP) + (
            " Percent and counts are estimates (usbmon's text interface shows only the first 5 packets of each URB).")
    if name == "usb-timing":
        return ["pkexec", PYTHON, "-IB", USB_TIMING, "--seconds", "30"], 120, root_script(
            USB_TIMING, str(FAND_PROGRAM.parent / "rog_sensors.py"))
    raise ValueError("unknown action")


def preset_action(name, body):
    if name == "save-preset":
        pn = body.get("name")
        if not isinstance(pn, str) or not NAME_RE.fullmatch(pn) or not pn.strip():
            raise ValueError("name must be 1-32 characters: letters, digits, space, dash, underscore")
        curves = validate_curves(body.get("curves"))
        d = load_custom_presets()
        if pn not in d and len(d) >= MAX_PRESETS:
            raise ValueError("at most %d custom presets; delete one first" % MAX_PRESETS)
        d[pn] = {f: [list(p) for p in curves[f]] for f in FANS}
        store_custom_presets(d)
        return {"ok": True, "output": "Saved preset '%s' (not applied)." % pn}
    pn = body.get("name")
    d = load_custom_presets()
    if not isinstance(pn, str) or pn not in d:
        raise ValueError("no such custom preset")
    del d[pn]
    store_custom_presets(d)
    return {"ok": True, "output": "Deleted preset '%s'." % pn}


def action_refusal(name, argv):
    """A last check right before a built action runs: why it must not, or None."""
    if name == "fan-preset" or (name == "fan-curve" and "performance" in argv):
        return manual_fan_problem()
    if name == "stall-test" and sound_device_busy():
        return "internal sound device busy"
    return None


def action_result(name, code, output):
    """The result of a finished action; a stall test also carries its rate."""
    res = {"ok": code == 0, "returncode": code, "output": output}
    if name == "stall-test":
        for line in output.splitlines():
            m = re.search(r"DMA/FIFO errors ~(\d+) \(([\d.]+)/s\)", line)
            if m:
                res["stalls_per_s"] = float(m.group(2))
                res["first_line"] = line
                break
            if "=>" in line:
                res["first_line"] = line
                break
    return res


# ---- live stall monitor (no root) and USB drop check parsing ---------------------------------
MONITOR_APLAY = ["aplay", "-q", "-D", "hw:CARD=PCH,DEV=0", "-f", "S16_LE", "-r", "48000", "-c", "2",
                 "--period-size=8192", "--buffer-size=32768", "/dev/zero"]
NORMAL_IRQ_PER_S = 48000 / 8192     # 5.86 period interrupts per second while the silence plays

def sound_device_busy():
    st = rd(STALL_STATUS)
    return st is not None and "RUNNING" in st

def parse_irq_total(text, label=HDA_LABEL):
    """Sum of the per-CPU counts on the /proc/interrupts line for label; None if absent."""
    for line in (text or "").splitlines():
        if label and label in line:
            total, seen = 0, False
            for tok in line.split(":", 1)[1].split():
                if not tok.isdigit():
                    break
                total += int(tok)
                seen = True
            return total if seen else None
    return None

def read_irq_total():
    return parse_irq_total(rd("/proc/interrupts"))

class StallRate:
    """Turns successive IRQ totals into stalls per second (extra interrupts above the normal period rate).

    The first `warmup` intervals after a (re)start are dropped: while aplay opens the device and
    starts the stream the controller raises a burst of extra interrupts (63.5/s measured on the
    first interval, then about 0), which would otherwise show up as a false peak."""
    def __init__(self, warmup=2):
        self.last = None
        self.warmup = warmup
    def feed(self, total, now):
        prev, self.last = self.last, (total, now)
        if prev is None or total is None or now <= prev[1] or total < prev[0]:
            return None
        if self.warmup > 0:
            self.warmup -= 1
            return None
        return max(0.0, (total - prev[0]) / (now - prev[1]) - NORMAL_IRQ_PER_S)

_KV = re.compile(r'(\w+)=("[^"]*"|\S+)')

def parse_usbdrop(text):
    """Parse usb-drop-count.sh stdout. Returns {"devices": [...], "none": bool, "error": str|None}."""
    out = {"devices": [], "none": False, "error": None}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("USBDROP"):
            continue
        rest = line[7:].strip()
        if rest == "none":
            out["none"] = True
        elif rest.startswith("error"):
            m = re.search(r'msg="([^"]*)"', rest)
            out["error"] = m.group(1) if m else rest[5:].strip() or "error"
        else:
            kv = {k: v.strip('"') for k, v in _KV.findall(rest)}
            try:
                out["devices"].append({
                    "name": kv.get("name") or kv.get("path") or "device",
                    "packets": int(kv["packets"]), "skipped": int(kv["skipped"]),
                    "pct": float(kv["pct"]), "events_per_s": float(kv["events_per_s"])})
            except (KeyError, ValueError):
                continue
    return out


# The root service owns status. Modes are the desktop user's only control input.
FAND_RUN = Path("/run/rog-fand")
FAND_UNIT = Path("/etc/systemd/system/rog-fand.service")
FAND_MODES = {"auto": "Automatic", "off": "Off · base curve", "preset:light": "Light",
              "preset:heavy": "Heavy", "preset:max": "Maximum"}
last_mode_request = None     # (mode, monotonic time) of this panel's latest request
# What the service itself accepts (service/rog_fand.py; ui/test_contract.py compares them). Reading
# its status must not be stricter than this, or a valid service shows as "Unreadable".
MAX_LEVEL = 300                                         # learned airflow: three fans at 100
TABLE_MAX_W = 1000                                      # highest GPU threshold of a table row
EDGE_LIMITS = {"gpu_w": (1, 1000), "board_c": (20, 110)}   # learning band edges
MAX_EDGES = 8


def validate_fand_sample(s):
    if not isinstance(s, dict) or s.get("version") != 1:
        raise ValueError("Unsupported service status version")
    if s.get("mode") not in FAND_MODES or not isinstance(s.get("dry_run"), bool):
        raise ValueError("Invalid service mode")
    stamp = datetime.fromisoformat(s["t"])
    if stamp.tzinfo is None:
        raise ValueError("Missing status timezone")
    def metric(v):
        if v is not None and (type(v) not in (float, int) or not math.isfinite(v)):
            raise ValueError("Invalid sensor value")
    sensors = s["sensors"]
    if sensors.get("profile") is not None and not isinstance(sensors["profile"], str):
        raise ValueError("Invalid platform profile")
    if "controlled" in s and not isinstance(s["controlled"], bool):
        raise ValueError("Invalid protection state")
    if "profiles" in s and not (isinstance(s["profiles"], list) and all(isinstance(x, str) for x in s["profiles"])):
        raise ValueError("Invalid protected profiles")
    for key in ("cpu_w", "gpu_w", "board_c"):
        metric(sensors.get(key))
    for fan in FANS:
        metric(sensors.get(fan + "_rpm"))
        floor = s["floors"][fan]
        metric(floor)
        if floor is None or not 0 <= floor <= 100:
            raise ValueError("Invalid fan floor")
    metric(s["heat_w"])
    metric(s["smoothed_gpu_w"])
    # Services before 0.9 report margins only; later ones keep the field for a release.
    for key, value in s.get("margins", {}).items():
        if not math.isfinite(float(key)):
            raise ValueError("Invalid GPU power bin")
        metric(value)
        if value is None:
            raise ValueError("Missing GPU-bin margin")
    learning = s.get("learning")
    if learning is not None:
        def points(v, optional=False):
            metric(v)
            if (v is None and not optional) or (v is not None and not 0 <= v <= MAX_LEVEL):
                raise ValueError("Invalid learned airflow")
        def evidence(entry):
            # Services since 0.11: the breaking point, the level clean hours prove, and the tallies.
            points(entry.get("estimate"), True)
            points(entry.get("proven"), True)
            for key in ("stream_h", "evidence_drops"):
                metric(entry.get(key))
                if entry.get(key) is not None and entry[key] < 0:
                    raise ValueError("Invalid learned airflow")
        points(learning["level"])
        points(learning.get("precool"), True)
        points(learning.get("bad"), True)
        points(learning.get("inherited"), True)
        evidence(learning)
        for key in ("target_h", "confidence"):
            metric(learning.get(key))
        if not isinstance(learning["cell"], str) or len(learning["added"]) != 3:
            raise ValueError("Invalid learned airflow")
        for v in learning["added"]:
            points(v)
        for key in ("clean_s", "next_down_s", "in_cell_s"):
            metric(learning.get(key))
        for key in ("gpu_band", "board_band"):
            low, high = learning[key]
            metric(low)
            metric(high)
            if low is None:
                raise ValueError("Invalid learned airflow")
        for key, values in learning.get("edges", {}).items():
            low, high = EDGE_LIMITS.get(key, (0, TABLE_MAX_W))
            if not isinstance(values, list) or len(values) > MAX_EDGES:
                raise ValueError("Invalid learning band edges")
            for v in values:
                if type(v) not in (int, float) or not math.isfinite(v) or not low <= v <= high:
                    raise ValueError("Invalid learning band edge")
        for key, cell in learning["cells"].items():
            if not all(math.isfinite(float(part)) for part in key.split("|")) or key.count("|") != 1:
                raise ValueError("Invalid learned airflow")
            points(cell["level"])
            points(cell.get("bad"), True)
            evidence(cell)
    usb = s["usb"]
    if not isinstance(usb["devices"], list) or not isinstance(s["events"], list):
        raise ValueError("Invalid service history")
    for device in usb["devices"]:
        metric(device["drops_per_s"])
        if device["drops_per_s"] is None:
            raise ValueError("Missing USB drop rate")
    for event in s["events"]:
        if not all(isinstance(event[k], str) for k in ("t", "message")):
            raise ValueError("Invalid service event")
    if not isinstance(s["unavailable"], list) or not all(isinstance(x, str) for x in s["unavailable"]):
        raise ValueError("Invalid sensor status")
    if "table" in s:
        table_rows(s["table"])      # any length: only tables the panel writes are capped (check_model)
    return stamp.timestamp()


def fan_service_detail():
    """(state, sample or None, reason or None). The reason says why the status is Stale or
    Unreadable, for the Overview; the sample is only given while it is fresh."""
    try:
        s = json.loads((FAND_RUN / "status.json").read_text())
        stamp = validate_fand_sample(s)
        age = time.time() - stamp
        if not -5 <= age <= 8:
            return "Stale", None, ("the last sample is %.0f s old" % age if age > 0 else
                                   "the last sample is dated %.0f s ahead of this clock" % -age)
        return ("Dry run" if s["dry_run"] else "Running"), s, None
    except FileNotFoundError:
        return ("Stopped" if FAND_UNIT.exists() else "Not installed"), None, None
    except json.JSONDecodeError:
        return "Unreadable", None, "status.json is not valid JSON"
    except KeyError as e:
        return "Unreadable", None, "status.json has no %s field" % (e.args[0] if e.args else "expected")
    except ValueError as e:
        return "Unreadable", None, str(e) or "status.json holds an invalid value"
    except OSError as e:
        return "Unreadable", None, e.strerror or str(e)
    except (TypeError, AttributeError, OverflowError):
        return "Unreadable", None, "status.json does not have the expected shape"


def fan_service():
    return fan_service_detail()[:2]


def pending_restore(s):
    """Profiles whose own curves the service still has to hand back (services that report it)."""
    names = (s or {}).get("pending_restore")
    return [p for p in names if isinstance(p, str)] if isinstance(names, list) else []


def request_fan_mode(mode, need_fresh=True):
    """Publish a mode for the service to read at its next sample. `need_fresh` False also writes
    while the status is not fresh (giving a borrowed mode back must not wait for the service)."""
    if mode not in FAND_MODES:
        raise ValueError("Unknown fan mode")
    if need_fresh and fan_service()[0] != "Running":
        raise ValueError("A fresh service sample is needed to change mode")
    directory = FAND_RUN / "control"
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(mode + "\n")
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, directory / "mode")
        finally:
            tmp.unlink(missing_ok=True)
    global last_mode_request
    last_mode_request = mode, time.monotonic()


# Motherboard-area temperatures logged besides SEN3 (same names as the service's rog_sensors).
BOARD_TEMPS = ("dimm_a_c", "dimm_b_c", "lan_c", "ssd1_c", "ssd2_c", "wifi_c")
_sensors = None


def sensor_module():
    """The service's sensor module (repository or installed copy), loaded once."""
    global _sensors
    if _sensors is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("rog_sensors", FAND_PROGRAM.parent / "rog_sensors.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _sensors = module
    return _sensors


def board_temps():
    """{name: C or None} for BOARD_TEMPS; all None if the service's sensor module is unavailable."""
    try:
        temps = sensor_module().board_temps()
    except (OSError, ImportError, SyntaxError, AttributeError):
        return dict.fromkeys(BOARD_TEMPS)
    return {k: temps.get(k) for k in BOARD_TEMPS}


def load_updater():
    import importlib.util
    spec = importlib.util.spec_from_file_location("rog_update", UPDATER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def root_owned(path):
    """A regular file that root owns and nobody else can write (pkexec runs it as root)."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022


def updater_installed():
    """The installed updater, if root owns it and nobody else can write it."""
    return root_owned(UPDATER_INSTALLED)


def update_command(tag):
    return ["pkexec", "/usr/bin/python3", "-IB", str(UPDATER_INSTALLED), "install", tag]


def performance_profile_command():
    """Switch the platform profile back to Performance. asusd does it over D-Bus, so no root is needed."""
    return ["asusctl", "profile", "set", "Performance"]


def profile_name(profile):
    """A platform profile as people read it: quiet -> Quiet, low-power -> Low power, None -> unknown."""
    return profile.replace("-", " ").capitalize() if profile else "unknown"


def fans_protected(s):
    """Whether rog-fand protects the active platform profile. A service without the controlled
    field (0.3.0 and older) protects Performance only."""
    controlled = s.get("controlled")
    return controlled if isinstance(controlled, bool) else s["sensors"].get("profile") == "performance"


def performance_protected(s):
    """Whether switching to Performance would bring the protection back (worth suggesting)."""
    return "performance" in s.get("profiles", ["performance"])


def off_released(state, s, holding_lease=False):
    """Whether the running service is in Off and has handed the fans over: it reports Off with its
    base curve applied (or the caller holds the lease), and the mode file still says Off."""
    if state != "Running" or not s or s.get("mode") != "off" or s.get("invalid_mode"):
        return False
    if not (s.get("applied") or holding_lease):
        return False
    path = FAND_RUN / "control/mode" if (FAND_RUN / "control").is_dir() else FAND_RUN / "mode"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            return os.read(fd, 64) in (b"off", b"off\n")
        finally:
            os.close(fd)
    except OSError:
        return False


SERVICE_UNKNOWN = {
    "Stale": "The fan service has stopped updating its status, so the panel cannot tell whether it still "
             "writes the fan curves. Wait for a fresh sample, or check the rog-fand journal.",
    "Unreadable": "The panel cannot read the fan service's status, so it cannot tell whether the service "
                  "still writes the fan curves. The Overview says what is wrong with the status.",
}


def manual_fan_problem(holding_lease=False, state=None, s=None):
    """Why setting the Performance fans by hand would fight the fan service now, or None."""
    if state is None:
        state, s = fan_service()
    if state in ("Not installed", "Stopped", "Dry run"):
        return None
    if state in SERVICE_UNKNOWN:
        return SERVICE_UNKNOWN[state]
    if off_released(state, s, holding_lease):
        return None
    return "Set the fan service to Off on the Overview and wait for the base curve first."


def curve_lock(profile, state=None, s=None, calibrating=False):
    """Why the panel must not apply curves to `profile` now, or None. The fan service writes the
    Performance curve itself (its base curve raised to the floors), so an edit there would soon be
    replaced, except in Off, where it writes the base curve once and then leaves the curve alone.
    Balanced and Quiet are raised only while their floors are above 0 and handed back afterwards.
    A calibration run owns every curve until it has restored them."""
    if state is None:
        state, s = fan_service()
    if calibrating or (s or {}).get("manual_control"):
        return "A calibration run owns the fans. Edit curves after it finishes and restores them."
    if profile == "performance" and state in SERVICE_UNKNOWN:
        return SERVICE_UNKNOWN[state]
    if state != "Running" or not s:
        return None
    name = profile.capitalize()
    active = (s.get("sensors") or {}).get("profile") == profile
    raising = active and s.get("applied") and any(s.get("floors", {}).values())
    if profile != "performance" and profile in pending_restore(s) and not raising:
        # The service keeps this profile's own curves until the profile is active again; a curve
        # applied now would be overwritten by that restore.
        if active:
            return "The fan service is handing the %s curves back. Apply again in a moment." % name
        return "Switch to %s once so the fan service can hand its curves back, then apply." % name
    if profile not in s.get("profiles", ["performance"]):
        return None
    if profile == "performance":
        if off_released(state, s):
            return None
        return ("The fan service manages the Performance curve: it writes its own base curve and raises it "
                "to the fan floors, so a curve applied here would soon be replaced. Calibrate on the Overview "
                "to change how fast the fans run under load, or set the fan service to Off to try a curve by "
                "hand. Balanced and Quiet stay editable.")
    if raising:
        return ("The fan service is raising the %s curve right now. It gives your curve back when the floors "
                "return to 0; apply changes then." % name)
    return None


OFF_CURVE_NOTE = ("The fan service is Off, so a Performance curve applied here stays only until the service "
                  "leaves Off, restarts, the laptop sleeps or the profile changes; then it writes its own curve again.")


HEAVY_STEPS = "cpu=100,gpu=100,mid=100;cpu=80,gpu=80,mid=80;mid=100;cpu=70,gpu=70,mid=70"


def calibration_steps(text):
    steps = []
    for part in text.split(";"):
        spec = {}
        for item in part.split(","):
            match = re.fullmatch(r"\s*(cpu|gpu|mid)\s*=\s*(\d{1,3})\s*", item)
            if not match or match[1] in spec or int(match[2]) > 100:
                raise ValueError("Use cpu, gpu or mid once per step with a percentage from 0 to 100")
            spec[match[1]] = int(match[2])
        steps.append((" + ".join(f"{fan} {v} %" for fan, v in spec.items()), spec))
    return steps


def log_dir():
    """Where long measurements keep their logs: the checkout's data/logs, or, for the installed
    panel (whose files are root-owned), ~/.local/share/rog-fand/logs."""
    repo = Path(ROOT) / "data" / "logs"
    if repo.is_dir() and os.access(repo, os.W_OK):
        return repo
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "rog-fand" / "logs"


AUTOTUNE_PRESETS = ("quick", "full")
AUTOTUNE_USB = "Volt 2"     # autotune.py's default USB audio interface (ALSA card name)


def autotune_args(output, mic=None, preset="full", usb=True, io=True):
    """`usb` False runs without a USB audio interface: only the internal stall counter judges.
    `io` False runs without chipset load (SSD reads), to compare."""
    if preset not in AUTOTUNE_PRESETS:
        raise ValueError("Unknown auto-tune preset")
    args = ["-IB", os.path.join(TOOLS, "autotune.py"), "--panel-json", "--out", str(output), "--preset", preset]
    return args + (["--mic", mic] if mic else []) + ([] if usb else ["--no-usb"]) + ([] if io else ["--no-io"])


def usb_audio_card(name=AUTOTUNE_USB, cards="/proc/asound/cards"):
    """Whether an ALSA card with this long name (the part after " - ") is connected."""
    for line in (rd(cards) or "").splitlines():
        match = re.match(r"\s*\d+ \[[^\]]*\]: \S+ - (.+)$", line)
        if match and match[1].strip() == name:
            return True
    return False


def noise_meter_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("noise_meter", os.path.join(TOOLS, "noise_meter.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def mic_sources():
    """Microphone inputs for noise measurement: [{name, description, usable}] (built-in inputs are
    listed but not usable while the stall counter runs)."""
    try:
        return noise_meter_module().list_sources()
    except (OSError, ImportError, SyntaxError):
        return []


FAND_ETC = Path("/etc/rog-fand")
FAND_INSTALLED = Path("/usr/local/lib/rog-fand/rog_fand.py")   # the root-owned copy pkexec runs
MAX_TABLE_ROWS = 16


def table_rows(table, max_rows=None):
    """A GPU-power table as the service accepts it: rows of min_gpu_w (from 0 W, rising) and three
    floors (cpu, gpu, mid %). Raises ValueError; returns plain dicts. The service does not limit
    the number of rows (config.json may hold any), so only `max_rows` does."""
    if not isinstance(table, list) or not table:
        raise ValueError("A fan table needs at least one row")
    if max_rows is not None and len(table) > max_rows:
        raise ValueError("A fan table needs 1 to %d rows" % max_rows)
    rows, last = [], None
    for row in table:
        if not isinstance(row, dict):
            raise ValueError("Each table row must be an object")
        watts, floors = row.get("min_gpu_w"), row.get("floors")
        if (type(watts) not in (int, float) or not math.isfinite(watts) or not 0 <= watts <= TABLE_MAX_W
                or (watts != 0 if last is None else watts <= last)):
            raise ValueError("GPU thresholds must start at 0 W and rise")
        if (not isinstance(floors, list) or len(floors) != 3
                or any(type(v) not in (int, float) or not 0 <= v <= 100 for v in floors)):
            raise ValueError("Floors must be three percentages from 0 to 100")
        rows.append({"min_gpu_w": watts, "floors": list(floors)})
        last = watts
    return rows


def check_model(table):
    """The stricter form the panel writes: at most MAX_TABLE_ROWS rows, whole numbers only and no
    other keys."""
    rows = table_rows(table, MAX_TABLE_ROWS)
    if any(set(r) != {"min_gpu_w", "floors"} for r in table) or any(
            type(r["min_gpu_w"]) is not int or any(type(v) is not int for v in r["floors"]) for r in rows):
        raise ValueError("A model table holds whole watts and whole percentages only")
    return rows


def current_table(s=False):
    """(rows or None, where they come from) for the table the service uses now. A running service
    from 0.4.0 reports it (`s`: its sample if the caller has one, None to skip it); otherwise
    /etc/rog-fand/model.json when present, else the installed default (which the root-only
    config.json may override)."""
    if s is False:
        s = fan_service()[1]
    if s is not None and "table" in s:
        return table_rows(s["table"]), "reported by the fan service"
    try:
        return table_rows(json.loads((FAND_ETC / "model.json").read_text())["table"]), str(FAND_ETC / "model.json")
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        return None, "unreadable " + str(FAND_ETC / "model.json")
    try:
        default = json.loads((FAND_PROGRAM.parent / "config.example.json").read_text())["table"]
        return table_rows(default), "service default (config.json may override it)"
    except (OSError, ValueError, KeyError, TypeError):
        return None, "unknown"


def model_command(table, preset=None):
    """Install an auto-tune table as /etc/rog-fand/model.json and restart the service. The
    installed, root-owned service program validates it again before writing."""
    if preset is not None and preset not in AUTOTUNE_PRESETS:
        raise ValueError("Unknown auto-tune preset")
    return (["pkexec", "/usr/bin/python3", "-IB", str(FAND_INSTALLED), "--write-model",
             json.dumps(check_model(table), separators=(",", ":"))]
            + (["--model-preset", preset] if preset else []))


USBAUDIO_INSTALLED = Path("/usr/local/lib/rog-fand/rog_usbaudio.py")   # the root-owned copy pkexec runs
USBAUDIO_ACTIONS = ("try", "keep", "off", "test")
USBAUDIO_PHASES = (120, 240)     # seconds without the fix per test (twice as long with it)
_usbaudio = None


def usbaudio_module():
    """The USB audio fix helper (repository or installed copy) for reading what is set, loaded once."""
    global _usbaudio
    if _usbaudio is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("rog_usbaudio", FAND_PROGRAM.parent / "rog_usbaudio.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _usbaudio = module
    return _usbaudio


def usbaudio_command(action, device, phase_s=None):
    """pkexec argv for the installed helper: try, keep or off for one device, or the A/B test."""
    if action not in USBAUDIO_ACTIONS:
        raise ValueError("unknown USB audio action")
    if not isinstance(device, str) or not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", device):
        raise ValueError("device must be vendor:product")
    argv = ["pkexec", "/usr/bin/python3", "-IB", str(USBAUDIO_INSTALLED), action, device]
    if action == "test":
        if phase_s not in USBAUDIO_PHASES:
            raise ValueError("unknown test length")
        argv += ["--phase-s", str(phase_s)]
    elif phase_s is not None:
        raise ValueError("only the test takes a length")
    return argv


def calibration_state(path=None):
    """None while no auto-tune model is installed, else {"preset": "quick"/"full"/None (written by
    an older panel), "written": aware datetime or None, "rows": n, "table": rows}, or {"error": text}."""
    path = Path(path) if path else FAND_ETC / "model.json"
    try:
        model = json.loads(path.read_text())
        rows = table_rows(model["table"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        return {"error": "unreadable %s (%s)" % (path, e)}
    try:
        written = datetime.fromisoformat(model.get("written"))
    except (TypeError, ValueError):
        written = None
    preset = model.get("preset")
    return {"preset": preset if preset in AUTOTUNE_PRESETS else None, "written": written, "rows": len(rows),
            "table": rows}


def calibration_args(preset, seconds, custom, output, mic=None):
    if preset not in ("Light", "Heavy", "Custom", "Observe") or type(seconds) != int or seconds < 1:
        raise ValueError("Invalid calibration preset or duration")
    args = ["-IB", os.path.join(TOOLS, "fan-calibrate.py"), "--panel-json", "--out", str(output)]
    if mic:
        args += ["--mic", mic]
    if preset == "Observe":
        return args + ["--observe", str(seconds)]
    args += ["--step", str(seconds)]
    if preset != "Light":
        steps = HEAVY_STEPS if preset == "Heavy" else custom
        calibration_steps(steps)
        args += ["--steps", steps]
    return args
