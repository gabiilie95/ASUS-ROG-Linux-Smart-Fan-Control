#!/usr/bin/env python3
"""Sustained SSD reads at a set rate, for auto-tune: real data moving across the chipset.

    python3 tools/ioload.py --mbps 400 --seconds 60          # one target per NVMe disk
    python3 tools/ioload.py --mbps 200 --path /some/dir --json

On the G814JZ both SSDs sit behind the chipset, beside the USB controller, so disk traffic is
chipset traffic. GPU and CPU load alone create almost none; games and file work do.
- Targets: one directory per NVMe disk, on a mounted filesystem the user can write to with at least
  4 GiB free. The user's cache directory ($XDG_CACHE_HOME or ~/.cache, then rog-fand/) when it is on
  that disk, else a hidden .rog-fand-ioload directory at the mount's root. Or name them: --path DIR.
- Each target gets one 1 GiB file, written once with random data (unwritten or compressible blocks
  would never be read from the device). After that the tool only reads: no SSD wear in the loop.
- Reads are O_DIRECT in 4 MiB blocks, so every block comes from the device, not the page cache. A
  token bucket per target holds the total rate (MB = 10^6 bytes), split evenly. Where O_DIRECT is
  not supported it reads normally and drops the page cache after each block, and says so.
- Nothing is left behind: the file is unlinked as soon as it is open for reading (the descriptor
  keeps the data), so it is gone however the process ends. A directory the tool created goes too.
  A file left by a run that died while writing is removed at the next start.
- Stops on SIGTERM, SIGINT, SIGHUP, after --seconds, or when its parent process is gone.
- --control reads new rates from standard input, one MB/s number per line (0 = idle, file kept),
  and stops when the input closes. Auto-tune runs one ioload per run this way, so each SSD's file
  is written once per run and only the rate changes from level to level.
- --max-ssd-c pauses reading while an SSD is that hot and resumes 5 C lower.

Exit 4: no usable target (auto-tune then continues without SSD reads).
"""
import argparse
import errno
import fcntl
import json
import mmap
import os
from pathlib import Path
import re
import select
import signal
import sys
import threading
import time
from types import SimpleNamespace

# rog_sensors.py is in service/ in a checkout and beside tools/ once installed.
_BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BASE / "service" if (_BASE / "service").is_dir() else _BASE))
from rog_sensors import NVME_DISK, board_temps  # noqa: E402

BLOCK = 4 << 20             # bytes per read
FILE_MB = 1024              # MiB per target file
MIN_FREE = 4 << 30          # a discovered filesystem needs this much free space
NAME = ".rog-fand-ioload.bin"   # distinctive: a file of this name in a --path directory is replaced
HIDDEN = ".rog-fand-ioload"
RESUME_BELOW_C = 5          # a paused run resumes this far below --max-ssd-c
PERIOD = 2                  # seconds between progress samples
MAX_MBPS = 3000
REACT = 0.5                 # longest wait before a new rate, a pause or a stop is noticed
NO_TARGET = 4


def mounts(path=Path("/proc/self/mountinfo")):
    """[(mount point, source, options)] in mount order."""
    def plain(text):        # the kernel writes space, tab, newline and backslash as \\ooo
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)
    out = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields, tail = left.split(), right.split()
        if sep and len(fields) >= 6 and len(tail) >= 2:
            out.append((plain(fields[4]), plain(tail[1]), fields[5].split(",")))
    return out


def whole_disks(source, sys_block=Path("/sys/class/block")):
    """The NVMe disks under a mount source: a partition's disk, or the disks below a device-mapper
    or md device (LUKS, LVM, RAID)."""
    found, seen, todo = set(), set(), [os.path.basename(os.path.realpath(source))]
    while todo:
        name = todo.pop()
        node = Path(os.path.realpath(sys_block / name))
        if name in seen or not node.is_dir():
            continue
        seen.add(name)
        below = [p.name for p in (node / "slaves").glob("*")]
        if (node / "partition").exists():
            below.append(node.parent.name)
        todo += below
        if not below and NVME_DISK.match(name):
            found.add(name)
    return found


def cache_dir():
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def free_bytes(directory):
    usage = os.statvfs(directory)
    return usage.f_bavail * usage.f_frsize


def usable(directory, min_free):
    try:
        return (os.path.isdir(directory) and os.access(directory, os.W_OK | os.X_OK)
                and free_bytes(directory) >= min_free)
    except OSError:
        return False


def discover(cache=None, mountinfo=Path("/proc/self/mountinfo"), sys_block=Path("/sys/class/block"),
             min_free=MIN_FREE):
    """[(disk, directory)]: at most one directory per NVMe disk, see the module text."""
    cache = Path(cache or cache_dir())
    table = mounts(mountinfo)
    by_disk = {}
    for point, source, options in table:
        if source.startswith("/dev/") and "rw" in options:
            for disk in whole_disks(source, sys_block):
                by_disk.setdefault(disk, []).append(point)
    # The mount the cache directory is on: the longest mount point above it (the latest of equals).
    real, home = os.path.realpath(cache), None
    for point, _, _ in table:
        if (real == point or real.startswith(point.rstrip("/") + "/")) and len(point) >= len(home or ""):
            home = point
    targets = []
    for disk, points in sorted(by_disk.items()):
        choices = [cache / "rog-fand"] if home in points and usable(cache, min_free) else []
        choices += [Path(point) / HIDDEN for point in points if usable(point, min_free)]
        # A filesystem that spans both disks still gets one file per directory.
        choice = next((c for c in choices if c not in [d for _, d in targets]), None)
        if choice is not None:
            targets.append((disk, choice))
    return targets


class Bucket:
    """Token bucket in bytes. take() returns 0 when `size` may be read now, else the wait in seconds."""
    def __init__(self, rate, burst=2 * BLOCK):
        self.rate, self.burst = rate, burst
        self.tokens, self.last = 0.0, None

    def take(self, size, now):
        if self.last is not None:
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now
        if self.tokens >= size:
            self.tokens -= size
            return 0.0
        return (size - self.tokens) / self.rate

    def skip(self, now):
        """Time spent paused earns nothing."""
        self.last = now


class Target:
    def __init__(self, directory, disk=None):
        self.directory, self.disk = Path(directory), disk
        self.path = self.directory / NAME
        self.made = []          # directories this run created, outermost first
        self.fd = None
        self.direct = True
        self.done = 0           # bytes read
        self.error = None

    def prepare(self, size, stop):
        """Write the file once, open it for reading and unlink it. False when stopped meanwhile."""
        missing = [d for d in (self.directory, *self.directory.parents) if not d.exists()]
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
            self.made.append(directory)
        self.path.unlink(missing_ok=True)       # left by a run that died while writing
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            written = 0
            while written < size and not stop.is_set():
                written += os.write(fd, os.urandom(min(BLOCK, size - written)))
            os.fsync(fd)
        finally:
            os.close(fd)
        if stop.is_set():
            return False
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECT)
        except OSError as exc:
            if exc.errno != errno.EINVAL:
                raise
            self.buffered()
            self.fd = os.open(self.path, os.O_RDONLY)
        os.posix_fadvise(self.fd, 0, 0, os.POSIX_FADV_DONTNEED)
        self.remove()           # the open descriptor keeps the data until the process ends
        return True

    def buffered(self):
        self.direct = False
        print("O_DIRECT is not supported in %s: reading normally and dropping the page cache after "
              "each block" % self.directory, file=sys.stderr, flush=True)

    def read_loop(self, shared, size, stop, pause):
        """Read the file round and round at `shared.rate` bytes/s (it may change at any time) until
        stopped; idle while paused or at rate 0."""
        buffer = mmap.mmap(-1, BLOCK)           # page-aligned, as O_DIRECT needs
        bucket = Bucket(0)
        offset = 0
        try:
            while not stop.is_set():
                bucket.rate = shared.rate
                if pause.is_set() or bucket.rate <= 0:
                    stop.wait(0.2)
                    bucket.skip(time.monotonic())
                    continue
                wait = bucket.take(BLOCK, time.monotonic())
                if wait:
                    stop.wait(min(wait, REACT))
                    continue
                try:
                    count = os.preadv(self.fd, [buffer], offset)
                except OSError as exc:
                    if exc.errno != errno.EINVAL or not self.direct:
                        raise
                    # Accepted at open, refused for the read: the same fallback.
                    fcntl.fcntl(self.fd, fcntl.F_SETFL, fcntl.fcntl(self.fd, fcntl.F_GETFL) & ~os.O_DIRECT)
                    self.buffered()
                    continue
                if count <= 0 and offset == 0:
                    raise OSError("the load file is empty")
                if not self.direct and count > 0:
                    os.posix_fadvise(self.fd, offset, count, os.POSIX_FADV_DONTNEED)
                self.done += max(0, count)
                offset = offset + count if count > 0 and offset + count < size else 0
        except OSError as exc:
            self.error = exc
            stop.set()
        finally:
            buffer.close()

    def remove(self):
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass
        while self.made:
            try:
                self.made.pop().rmdir()         # only ever an empty directory of our own
            except OSError:
                pass

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.remove()


def ssd_temps():
    temps = board_temps()
    return [temps[k] for k in ("ssd1_c", "ssd2_c") if temps.get(k) is not None]


def new_rates(data, pending=b""):
    """(last valid MB/s or None, unfinished rest) from control input: one number per line."""
    *lines, rest = (pending + data).split(b"\n")
    rate = None
    for line in lines:
        try:
            value = float(line)
        except ValueError:
            continue
        if 0 <= value <= MAX_MBPS:
            rate = value
    return rate, rest[-64:]


def run(a, stop, emit, temps=ssd_temps, control=None):
    """`control`: a file descriptor to read new rates from (see --control), or None."""
    size = -(-a.file_mb * (1 << 20) // BLOCK) * BLOCK
    found = [(None, Path(d)) for d in a.path] if a.path else discover()
    targets = []
    pause = threading.Event()
    parent = os.getppid()
    threads = []
    try:
        for disk, directory in found:
            target = Target(directory, disk)
            targets.append(target)
            try:
                if a.path and free_bytes(next(d for d in (directory, *directory.parents) if d.exists())) < size:
                    raise OSError("not enough free space")
                if not target.prepare(size, stop):
                    return 0
            except OSError as exc:
                print("Skipping %s: %s" % (directory, exc.strerror or exc), file=sys.stderr, flush=True)
                target.close()
                targets.pop()
        if not targets:
            print("No SSD target: no NVMe filesystem that is writable with %d GiB free; use --path DIR"
                  % (MIN_FREE >> 30), file=sys.stderr)
            return NO_TARGET
        mbps = a.mbps
        shared = SimpleNamespace(rate=mbps * 1e6 / len(targets))        # bytes/s per target
        emit(kind="start", message="Reading %g MB/s from %d target%s (%s)" % (
            a.mbps, len(targets), "" if len(targets) == 1 else "s",
            ", ".join(str(t.directory) for t in targets)), target_mbps=a.mbps,
            targets=[dict(disk=t.disk, directory=str(t.directory), direct=t.direct) for t in targets])
        threads = [threading.Thread(target=t.read_loop, args=(shared, size, stop, pause), daemon=True)
                   for t in targets]
        for thread in threads:
            thread.start()
        start = last_t = time.monotonic()
        last_done = 0
        sample_at, pending = start + PERIOD, b""
        while not stop.is_set() and time.monotonic() - start < a.seconds:
            wait = max(0, min(sample_at, start + a.seconds) - time.monotonic())
            if control is None:
                stop.wait(wait)
            elif select.select([control], [], [], min(wait, REACT))[0]:
                data = os.read(control, 4096)
                if not data:                    # the controlling process closed it or is gone
                    break
                rate, pending = new_rates(data, pending)
                if rate is not None:
                    mbps = rate
                    shared.rate = mbps * 1e6 / len(targets)
            if os.getppid() != parent:          # the parent died: do not outlive it
                break
            if time.monotonic() < sample_at and not stop.is_set():
                continue
            sample_at += PERIOD
            hot = max(temps(), default=None)    # missing sensors are ignored
            if a.max_ssd_c is not None and hot is not None:
                if hot >= a.max_ssd_c:
                    pause.set()
                elif hot <= a.max_ssd_c - RESUME_BELOW_C:
                    pause.clear()
            now, done = time.monotonic(), sum(t.done for t in targets)
            read = round((done - last_done) / max(now - last_t, 1e-6) / 1e6, 1)
            last_t, last_done = now, done
            emit(kind="sample", message="%.0f MB/s%s" % (read, " (paused: SSD %.0f C)" % hot
                                                         if pause.is_set() else ""),
                 mbps=read, target_mbps=mbps, paused=pause.is_set(), ssd_c=hot,
                 elapsed=round(now - start, 1))
        failed = next((t for t in targets if t.error), None)
        if failed:
            print("Reading in %s failed: %s" % (failed.directory, failed.error), file=sys.stderr)
            return 1
        return 0
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=10)
        for target in targets:
            target.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mbps", type=float, default=400,
                    help="total read rate over all targets (default 400); with --control the first rate")
    ap.add_argument("--control", action="store_true",
                    help="read new rates from standard input, one MB/s number per line (0 = idle); stop "
                         "when it closes")
    ap.add_argument("--seconds", type=float, default=60, help="how long to read (default 60)")
    ap.add_argument("--path", action="append", metavar="DIR",
                    help="read in this directory instead of one per NVMe disk (repeatable)")
    ap.add_argument("--max-ssd-c", type=float, metavar="C",
                    help="pause while any SSD is at or above this temperature; resume 5 C lower")
    ap.add_argument("--file-mb", type=int, default=FILE_MB, help="size of each target's file in MiB (default 1024)")
    ap.add_argument("--json", action="store_true", help="emit progress as JSON lines")
    a = ap.parse_args(argv)
    if (not 0 <= a.mbps <= MAX_MBPS or not (a.mbps or a.control) or a.seconds <= 0
            or not 4 <= a.file_mb <= 16384):
        ap.error("need 0 < --mbps <= 3000 (0 only with --control), a positive --seconds and --file-mb 4-16384")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())

    def emit(**event):
        print(json.dumps(event) if a.json else event["message"], flush=True)
    return run(a, stop, emit, control=sys.stdin.fileno() if a.control else None)


if __name__ == "__main__":
    sys.exit(main())
