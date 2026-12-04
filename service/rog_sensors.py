"""Read-only laptop sensors and interval counters for rog-fand."""
import ctypes as ct
import math
import os
from pathlib import Path
import re
import threading
import time
from collections import defaultdict

PROFILE = Path("/sys/firmware/acpi/platform_profile")
USBMON = "/sys/kernel/debug/usb/usbmon/0u"
FANS = ("cpu", "gpu", "mid")


def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def integer(path):
    try:
        return int(read(path))
    except (TypeError, ValueError):
        return None


# Motherboard-area temperatures besides SEN3, by stable names. The chipset has no readable sensor of
# its own, so these are logged to find which one tracks the chipset area (and its stalls) best.
BOARD_TEMPS = ("dimm_a_c", "dimm_b_c", "lan_c", "ssd1_c", "ssd2_c", "wifi_c")


def board_temps(root=Path("/sys/class/hwmon")):
    """Memory modules (spd5118, by bus address), the Ethernet chip (r8169), the SSDs (nvme, by
    controller) and the Wi-Fi card, in C; None when a sensor is absent or unreadable."""
    out = dict.fromkeys(BOARD_TEMPS)
    dimms, ssds = [], []
    for hwmon in sorted(root.glob("hwmon*")):
        name = read(hwmon / "name") or ""
        raw = integer(hwmon / "temp1_input")
        value = None if raw is None or not -40000 <= raw <= 150000 else round(raw / 1000, 1)
        device = os.path.basename(os.path.realpath(hwmon / "device"))
        if name == "spd5118":
            dimms.append((device, value))
        elif name == "nvme":
            ssds.append((device, value))
        elif name.startswith("r8169"):
            out["lan_c"] = value
        elif name.startswith("iwlwifi"):
            out["wifi_c"] = value
    for key, (_, value) in zip(("dimm_a_c", "dimm_b_c"), sorted(dimms)):
        out[key] = value
    for key, (_, value) in zip(("ssd1_c", "ssd2_c"), sorted(ssds)):
        out[key] = value
    return out


NVME_DISK = re.compile(r"nvme\d+n\d+$")      # whole disks only: no partitions (nvme0n1p2)
IO_TOTALS = ("disk_read_mbps", "disk_write_mbps", "net_rx_mbps", "net_tx_mbps")


def disk_counters(path=Path("/proc/diskstats")):
    """{disk: (bytes read, bytes written)} for the NVMe disks; sectors are 512 bytes."""
    out = {}
    for line in (read(path) or "").splitlines():
        parts = line.split()
        try:
            if NVME_DISK.match(parts[2]):
                out[parts[2]] = (int(parts[5]) * 512, int(parts[9]) * 512)
        except (IndexError, ValueError):
            continue
    return out


def net_counters(path=Path("/proc/net/dev"), netroot=Path("/sys/class/net")):
    """{interface: (bytes received, bytes sent)} for the network hardware: interfaces with a device
    behind them. Virtual ones (lo, bridges, containers, VPN tunnels) would count the same traffic
    again and never cross the chipset themselves. `netroot` None keeps every interface but lo."""
    out = {}
    for line in (read(path) or "").splitlines():
        name, colon, rest = line.partition(":")
        name = name.strip()
        parts = rest.split()
        try:
            if colon and name != "lo" and (netroot is None or (netroot / name / "device").exists()):
                out[name] = (int(parts[0]), int(parts[8]))
        except (IndexError, ValueError):
            continue
    return out


class IoRates:
    """Disk and network traffic per sampling interval, in MB/s (10^6 bytes). On the G814JZ both
    SSDs, Wi-Fi and Ethernet sit behind the chipset, beside the USB controller, so this is the
    chipset's other traffic at the moment of a drop. Logged and reported only."""
    def __init__(self, diskstats=Path("/proc/diskstats"), netdev=Path("/proc/net/dev"),
                 netroot=Path("/sys/class/net")):
        self.paths = diskstats, netdev, netroot
        self.previous = None

    def sample(self, now):
        """dict(disk={name: [read, write]}, net={name: [rx, tx]}, plus the IO_TOTALS). A device that
        just appeared, or whose counter went backwards (reset, wrap), has no rate for this sample;
        a total is None when no device has one."""
        counters = disk_counters(self.paths[0]), net_counters(self.paths[1], self.paths[2])
        prev, self.previous = self.previous, (now, counters)
        dt = now - prev[0] if prev else 0
        out = {}
        for kind, current, old in zip(("disk", "net"), counters, prev[1] if prev else ({}, {})):
            rates = {}
            for name, values in sorted(current.items()):
                deltas = [new - before for new, before in zip(values, old.get(name, ()))]
                rates[name] = [round(d / dt / 1e6, 2) if dt > 0 and d >= 0 else None for d in deltas] \
                    or [None, None]
            out[kind] = rates
        for i, key in enumerate(IO_TOTALS):
            values = [pair[i % 2] for pair in out["disk" if i < 2 else "net"].values()
                      if pair[i % 2] is not None]
            out[key] = round(sum(values), 2) if values else None
        return out


def io_summary(io):
    """The drop report's two fields: per-disk read/write and total network rx/tx, in MB/s."""
    def show(v):
        return "-" if v is None else f"{round(v, 1):g}"
    io = io or {}
    disks = ",".join(f"{name}:{show(r)}/{show(w)}" for name, (r, w) in (io.get("disk") or {}).items())
    return dict(disk_mbps=disks or "-", net_mbps=f"{show(io.get('net_rx_mbps'))}/{show(io.get('net_tx_mbps'))}")


class Suspend:
    """Notice a suspend that ended since the last call. CLOCK_BOOTTIME keeps counting while the
    laptop sleeps and CLOCK_MONOTONIC (the loop's clock, and usbmon's) does not, so the difference
    between the two grows by the time slept."""
    def __init__(self, clock=time.clock_gettime):
        self.clock = clock
        self.offset = None

    def resumed(self):
        """Seconds slept since the previous call, or 0. Less than a second is clock jitter."""
        try:
            offset = self.clock(time.CLOCK_BOOTTIME) - self.clock(time.CLOCK_MONOTONIC)
        except OSError:
            return 0
        previous, self.offset = self.offset, offset
        return offset - previous if previous is not None and offset - previous >= 1 else 0


class Rapl:
    def __init__(self):
        self.zone = next((p for p in Path("/sys/class/powercap").glob("intel-rapl:*")
                          if read(p / "name") == "package-0"), None)
        self.previous = None

    def watts(self, now):
        energy = integer(self.zone / "energy_uj") if self.zone else None
        prev = self.previous
        self.previous = None if energy is None else (now, energy)
        if energy is None or prev is None or now <= prev[0]:
            return None
        delta = energy - prev[1]
        if delta < 0:
            limit = integer(self.zone / "max_energy_range_uj")
            if not limit:
                return None
            delta += limit
        return delta / ((now - prev[0]) * 1e6) if delta >= 0 else None


class Nvidia:
    """Look up the NVIDIA display controller by its sysfs vendor and PCI address."""
    def __init__(self):
        self.lib = None
        self.handle = ct.c_void_p()
        self.retry_after = 0

    def connect(self):
        for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
            dev = card / "device"
            if read(dev / "vendor") == "0x10de":
                break
        else:
            return False
        lib = ct.CDLL("libnvidia-ml.so.1")
        if lib.nvmlInit_v2() != 0:
            return False
        self.lib = lib
        address = dev.resolve().name.encode("ascii")
        if lib.nvmlDeviceGetHandleByPciBusId_v2(address, ct.byref(self.handle)) != 0:
            self.close()
            return False
        return True

    def sample(self, now):
        try:
            if self.lib is None:
                if now < self.retry_after:
                    return None, None
                self.retry_after = now + 30
                if not self.connect():
                    return None, None
            power, temp = ct.c_uint(), ct.c_uint()
            pw = self.lib.nvmlDeviceGetPowerUsage(self.handle, ct.byref(power))
            tc = self.lib.nvmlDeviceGetTemperature(self.handle, 0, ct.byref(temp))
            if pw or tc:
                self.close()
            return (None if pw else power.value / 1000, None if tc else temp.value)
        except (AttributeError, OSError):
            self.close()
            return None, None

    def close(self):
        if self.lib is not None:
            self.lib.nvmlShutdown()
            self.lib = None


class Sensors:
    def __init__(self):
        self.rapl = Rapl()
        self.gpu = Nvidia()

    def resume(self):
        """After a suspend the energy counter may have restarted: take a new baseline."""
        self.rapl.previous = None

    def sample(self, now):
        gpu_w, gpu_c = self.gpu.sample(now)
        values = dict(cpu_w=self.rapl.watts(now), gpu_w=gpu_w, gpu_c=gpu_c,
                      cpu_c=None, board_c=None, profile=read(PROFILE))
        for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
            key = {"SEN3": "board_c", "x86_pkg_temp": "cpu_c"}.get(read(zone / "type"))
            if key:
                value = integer(zone / "temp")
                values[key] = value / 1000 if value is not None else None
        rpm = dict.fromkeys(FANS)
        for hw in Path("/sys/class/hwmon").glob("hwmon*"):
            if read(hw / "name") == "asus":
                for label in hw.glob("fan*_label"):
                    fan = (read(label) or "").removesuffix("_fan")
                    if fan in rpm:
                        rpm[fan] = integer(label.with_name(label.name.replace("_label", "_input")))
        values.update({f"{fan}_rpm": value for fan, value in rpm.items()})
        return values


def parse_usbmon(line):
    # usb-drop-count.sh's tail estimate: only the first five descriptors are visible.
    if " C Zo:" not in line:
        return None
    parts = line.split(maxsplit=12)
    try:
        if parts[2] != "C":
            return None
        kind, bus, dev, endpoint = parts[3].split(":")
        if kind != "Zo":
            return None
        ts, bus, dev, nd = map(int, (parts[1], bus, dev, parts[5]))
        # Only URBs that completed normally. One cancelled when the stream stops or the device is
        # unplugged (-2, -108 ...) carries -18 in every descriptor without any stall behind it.
        if nd <= 0 or parts[4].split(":")[0] != "0":
            return None
        bad = []
        for i in range(min(nd, 5)):
            status, _, _length = map(int, parts[6 + i].split(":"))
            # Match usb-drop-count.sh: EXDEV can retain a nonzero descriptor length.
            bad.append(status != 0)
        skipped = sum(bad) + (nd - len(bad) if bad[-1] else 0)
        return (bus, dev), ts, nd, skipped
    except (IndexError, ValueError):
        return None


# usbmon timestamps are microseconds. A device whose isochronous OUT stream has been silent for
# STREAM_GAP_US starts a new stream; skips in its first WARMUP_US are counted separately because a
# stream that is just starting often misses its first slots without any chipset stall.
STREAM_GAP_US = 2_000_000
WARMUP_US = 1_000_000
# The text interface prints only the low 12 bits of the seconds: the timestamp starts over every
# 4096 s (about 68 minutes), in the middle of a stream.
TS_WRAP_US = 4096 * 1_000_000


class UsbCounts:
    """One writer and one sampler. Keep stall grouping across interval boundaries."""
    def __init__(self):
        self.interval = defaultdict(lambda: [0, 0, 0])
        self.warmup = defaultdict(int)
        self.last_bad = {}
        self.last_ts = {}
        self.stream_start = {}
        self.seen_at = {}
        self.raw_ts = None
        self.wrapped = 0
        self.active_at = -math.inf

    def add(self, packet, now):
        device, ts, count, skipped = packet
        # Undo the 4096 s wrap, so a stream that plays across it is not taken for a new one (whose
        # first second of skips would be discounted as warm-up). Events arrive in time order; a
        # timestamp half a period behind the previous one can only be the wrap.
        if self.raw_ts is not None and ts < self.raw_ts - TS_WRAP_US // 2:
            self.wrapped += TS_WRAP_US
        self.raw_ts = ts
        ts += self.wrapped
        last = self.last_ts.get(device)
        # A long gap starts a new stream. The caller's clock also decides: after silence of a whole
        # number of wraps, or a suspend, the timestamps alone can look continuous.
        if (last is None or abs(ts - last) > STREAM_GAP_US
                or now - self.seen_at[device] > STREAM_GAP_US / 1e6):
            self.stream_start[device] = ts
        self.last_ts[device] = ts
        self.seen_at[device] = now
        row = self.interval[device]
        row[0] += count
        row[1] += skipped
        if skipped:
            if 0 <= ts - self.stream_start[device] < WARMUP_US:
                self.warmup[device] += skipped
            previous = self.last_bad.get(device)
            if previous is None or ts - previous > 1500 or ts < previous:
                row[2] += 1
            self.last_bad[device] = ts
        self.active_at = now

    def resume(self):
        """After a suspend: every stream starts again, and stall grouping with it."""
        self.last_ts.clear()
        self.last_bad.clear()

    def take(self):
        """Return and reset this interval's counts and warm-up skips."""
        interval, warmup = self.interval, self.warmup
        self.interval, self.warmup = defaultdict(lambda: [0, 0, 0]), defaultdict(int)
        return interval, warmup


def usb_names():
    names = {}
    for dev in Path("/sys/bus/usb/devices").glob("*"):
        bus, number = integer(dev / "busnum"), integer(dev / "devnum")
        if bus is not None and number is not None:
            names[bus, number] = (dev.name, read(dev / "product") or dev.name)
    return names


MAX_TOTALS = 16


class UsbMonitor:
    def __init__(self, stop):
        self.stop = stop
        self.lock = threading.Lock()
        self.counts = UsbCounts()
        self.error = "usbmon requires root" if os.geteuid() else "usbmon starting"
        self.names = {}
        self.refresh_at = 0
        self.thread = None
        self.started = False
        self.totals = {}          # per device since the service started: packets, skipped, warm-up
        self.sample_at = time.monotonic()

    def start(self):
        if os.geteuid() == 0:
            self.started = True
            self.thread = threading.Thread(target=self.run, daemon=True, name="usbmon")
            self.thread.start()

    def resume(self):
        with self.lock:
            self.counts.resume()

    def join(self, timeout):
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout)

    def run(self):
        while not self.stop.is_set():
            try:
                # Blocking reads: the reader wakes as soon as an event arrives. Sleeping while the
                # queue is empty let the kernel's small per-reader text buffer overflow under load.
                # The thread is a daemon, so a read blocked at shutdown does not delay exit.
                fd = os.open(USBMON, os.O_RDONLY)
                try:
                    with self.lock:
                        self.error = None
                    pending = b""
                    while not self.stop.is_set():
                        raw = os.read(fd, 65536)
                        if not raw:
                            raise OSError("usbmon closed")
                        # usbmon returns one event per read; still split lines so a partial or
                        # combined read cannot be misparsed.
                        pending += raw
                        *lines, pending = pending.split(b"\n")
                        for line in lines:
                            # Cheap filter before decoding: only isochronous OUT completions count.
                            if b" C Zo:" not in line:
                                continue
                            event = parse_usbmon(line.decode("ascii", errors="replace"))
                            if event:
                                with self.lock:
                                    self.counts.add(event, time.monotonic())
                finally:
                    os.close(fd)
            except OSError as exc:
                with self.lock:
                    self.error = f"usbmon unavailable: {exc.strerror or exc}"
                self.stop.wait(10)

    def snapshot(self, now):
        # run() survives every I/O error; anything else that ends the reader would otherwise leave
        # the service reporting silent, clean audio for good.
        if self.started and not self.thread.is_alive() and not self.stop.is_set():
            with self.lock:
                self.error = "usbmon reader stopped; restarting"
            self.start()
            return dict(audio_active=False, devices=[], error="usbmon reader stopped; restarting",
                        totals=self.total_rows())
        with self.lock:
            counts, warmup = self.counts.take()
            active = now - self.counts.active_at <= 5
            error = self.error
        elapsed = max(now - self.sample_at, 0.001)
        self.sample_at = now
        if counts and (now >= self.refresh_at or not counts.keys() <= self.names.keys()):
            self.names = usb_names()
            self.refresh_at = now + 30
        devices = []
        for (bus, dev), (packets, skipped, events) in sorted(counts.items()):
            path, name = self.names.get((bus, dev), (None, None))
            total = self.totals.pop((bus, dev), None) or dict(bus=bus, dev=dev, packets=0, skipped=0,
                                                              warmup_skipped=0)
            total.update(path=path, name=name, packets=total["packets"] + packets,
                         skipped=total["skipped"] + skipped,
                         warmup_skipped=total["warmup_skipped"] + warmup.get((bus, dev), 0))
            self.totals[bus, dev] = total      # re-inserted: the most recently active come last
            devices.append(dict(bus=bus, dev=dev, path=path, name=name, packets=packets,
                                skipped=skipped, warmup_skipped=warmup.get((bus, dev), 0),
                                events=events, drops_per_s=round(skipped/elapsed, 2),
                                events_per_s=round(events/elapsed, 2)))
        while len(self.totals) > MAX_TOTALS:       # replugged devices get new numbers
            del self.totals[next(iter(self.totals))]
        return dict(audio_active=active and error is None, devices=devices, error=error,
                    totals=self.total_rows())

    def total_rows(self):
        """Counts per device since the service started, so a reader that missed a sample (each
        `devices` entry covers one interval only) can still account for every packet."""
        return [dict(row) for _, row in sorted(self.totals.items())]
