#!/usr/bin/python3
"""One bounded, read-only comparison of USB mouse and audio completion times.

Use --list to see the routes without root. During the check, play USB audio and
move the mouse continuously. Keep only timestamps and counts, never HID reports
or audio data. Mouse timing is diagnostic only and does not feed the fan policy.
"""
import argparse
from array import array
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rog_sensors import USBMON, STREAM_GAP_US, TS_WRAP_US, WARMUP_US, integer, parse_usbmon, read


@dataclass(frozen=True)
class Endpoint:
    kind: str
    port: str
    controller: str
    number: int

    def label(self):
        return f"{self.kind} {self.port} EP{self.number} ({self.controller})"


def routes(root=Path("/sys/bus/usb/devices")):
    """Use the active USB interfaces. A composite device can also have a keyboard."""
    found = {}
    for interface in sorted(root.glob("*:*")):
        klass = read(interface / "bInterfaceClass")
        if klass == "03" and read(interface / "bInterfaceProtocol") == "02":
            kind, direction, transfer = "Mouse", "in", "Interrupt"
        elif klass == "01" and read(interface / "bInterfaceSubClass") == "02":
            kind, direction, transfer = "Audio", "out", "Isoc"
        else:
            continue
        port = interface.name.split(":")[0]
        bus, device = integer(root / port / "busnum"), integer(root / port / "devnum")
        if bus is None or device is None:
            continue
        controller = (root / f"usb{bus}").resolve().parent.name
        for ep in interface.glob("ep_*"):
            if read(ep / "direction") != direction or read(ep / "type") != transfer:
                continue
            number = int(ep.name[3:], 16) & 15
            found[bus, device, number, kind] = Endpoint(kind, port, controller, number)
    return found


class Playback:
    def __init__(self):
        self.start = self.last = self.last_bad = None
        self.bursts, self.clean = array("q"), array("q")
        self.packets = self.skips = 0

    def add(self, ts, packets, skips):
        if self.last is None or ts - self.last > STREAM_GAP_US:
            self.start, self.last_bad = ts, None
        self.last = ts
        if ts - self.start < WARMUP_US:
            return
        self.packets += packets
        self.skips += skips
        if skips:
            if self.last_bad is None or ts - self.last_bad > 1500:
                self.bursts.append(ts)
            self.last_bad = ts
        else:
            self.clean.append(ts)


class Trace:
    def __init__(self, devices):
        self.mouse = {k: array("q") for k, v in devices.items() if v.kind == "Mouse"}
        self.audio = {k: Playback() for k, v in devices.items() if v.kind == "Audio"}
        self.previous = None
        self.offset = 0
        self.errors = Counter()

    def feed(self, line):
        # Filter on transfer type and address before touching any other fields.
        if b" C Ii:" not in line and b" C Zo:" not in line:
            return
        try:
            _, stamp, event, address, status, length, *_ = line.split(None, 6)
            transfer, bus, dev, ep = address.split(b":")
            if event != b"C" or transfer not in (b"Ii", b"Zo"):
                return
            kind = "Mouse" if transfer == b"Ii" else "Audio"
            key = int(bus), int(dev), int(ep), kind
            if key not in self.mouse and key not in self.audio:
                return
            raw = int(stamp)
            if self.previous is not None and raw < self.previous - TS_WRAP_US // 2:
                self.offset += TS_WRAP_US
            self.previous = raw
            ts = raw + self.offset
            if kind == "Mouse":
                if int(status.split(b":")[0]) != 0:
                    self.errors[key] += 1
                elif int(length) > 0:
                    self.mouse[key].append(ts)
            else:
                packet = parse_usbmon(line.decode("ascii", errors="replace"))
                if packet:
                    self.audio[key].add(ts, *packet[2:])
        except (ValueError, IndexError):
            return


def intervals(times):
    """Classify intervals only within steady movement, with reports on both sides.

    Use the local cadence, not the endpoint's advertised maximum polling rate.
    Exclude long pauses and erratic motion rather than guessing how many events
    a stationary or wireless mouse should have generated.
    """
    gaps = [b - a for a, b in zip(times, times[1:])]
    for i in range(5, len(gaps) - 2):
        around = gaps[i-5:i] + gaps[i+1:i+3]
        period = sorted(around)[3]
        if not 100 <= period <= 10000 or not 0 < gaps[i] <= min(8 * period, 50000):
            continue
        if sum(0.55 * period <= v <= 1.45 * period for v in around) < 6:
            continue
        yield times[i], times[i+1], gaps[i] >= 1.75 * period


def compare(times, audio):
    """Count burst starts and ordinary completions in the same eligible intervals."""
    counts = Counter()
    for start, end, delayed in intervals(times):
        counts["intervals"] += 1
        counts["gaps"] += delayed
        for label, stamps in (("bursts", audio.bursts), ("clean", audio.clean)):
            n = bisect_right(stamps, end) - bisect_right(stamps, start)
            counts[label] += n
            if delayed:
                counts[label + "_in_gap"] += n
    return counts


def summary(devices, trace):
    for key, audio in trace.audio.items():
        if not audio.packets:
            yield f"{devices[key].label()} · no playback after warm-up"
            continue
        yield (f"{devices[key].label()} · {audio.packets} packets, ~{audio.skips} errors, "
               f"{len(audio.bursts)} bursts after warm-up")
        for mouse, times in trace.mouse.items():
            if mouse[0] != key[0]:
                continue
            c = compare(times, audio)
            label = f"  {devices[mouse].label()} · {len(times)} reports, {trace.errors[mouse]} transfer errors"
            if not c["intervals"]:
                yield label + ". No steady movement detected."
                continue
            yield label + f", {c['gaps']} long gaps in {c['intervals']} steady intervals."
            if not c["bursts"] or not c["clean"]:
                yield "    Inconclusive. Need audio error bursts and normal playback during steady movement."
            else:
                yield (f"    Inside gaps: {c['bursts_in_gap']}/{c['bursts']} burst starts vs "
                       f"{c['clean_in_gap']}/{c['clean']} normal audio completions.")
    yield "Timing overlaps cannot establish lost mouse events or the cause of a stall."


def capture(trace, seconds):
    fd = os.open(USBMON, os.O_RDONLY | os.O_NONBLOCK)
    try:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            try:
                line = os.read(fd, 65536)
            except BlockingIOError:
                # The text interface has no poll callback. Bound both idle CPU
                # use and the wait if the device is unplugged during the test.
                time.sleep(0.0005)
                continue
            if not line:
                raise OSError("usbmon closed during the test")
            trace.feed(line)
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="show active USB routes only")
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()
    if not 5 <= args.seconds <= 120:
        parser.error("duration must be 5–120 seconds")
    devices = routes()
    trace = Trace(devices)
    if args.list:
        for endpoint in devices.values():
            print(endpoint.label())
    if not trace.mouse or not trace.audio or not any(m[0] == a[0] for m in trace.mouse for a in trace.audio):
        print("Need a USB mouse interface and active USB playback on the same bus. Bluetooth is excluded.")
        return 0 if args.list else 1
    if args.list:
        return 0
    print(f"Move the USB mouse continuously and keep audio playing for {args.seconds} s.", flush=True)
    try:
        capture(trace, args.seconds)
    except OSError as exc:
        print(f"Cannot read usbmon ({exc}). Run as root with usbmon loaded.")
        return 1
    if devices != routes():
        print("USB routes changed during the check. Repeat with devices connected and playback running.")
        return 1
    print(*summary(devices, trace), sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
