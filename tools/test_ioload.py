"""ioload tests: fake /proc and /sys trees and a few MiB in temporary directories; no real disks."""
import argparse
import contextlib
import errno
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ioload", HERE / "ioload.py")
il = importlib.util.module_from_spec(spec)
spec.loader.exec_module(il)

MIB = 1 << 20
FAST = SimpleNamespace(rate=1e12)      # the shared rate (bytes/s) a read loop follows


class Tree:
    """A fake /sys/class/block, mount table and mount points under one temporary directory."""

    def __init__(self, root):
        self.root = Path(root)
        self.block = self.root / "sys" / "class" / "block"
        self.devices = self.root / "sys" / "devices"
        self.block.mkdir(parents=True)
        self.mountinfo = self.root / "mountinfo"
        self.lines = []

    def device(self, name, parent=None, slaves=()):
        node = (self.devices / parent / name) if parent else self.devices / name
        (node / "slaves").mkdir(parents=True)
        if parent:
            (node / "partition").write_text("1\n")
        for slave in slaves:
            (node / "slaves" / slave).symlink_to(self.block / slave)
        (self.block / name).symlink_to(node)

    def mount(self, point, source, options="rw,relatime", fstype="ext4", make=True):
        path = self.root / "mnt" / point
        if make:
            path.mkdir(parents=True, exist_ok=True)
        escaped = str(path).replace(" ", "\\040")
        self.lines.append("%d 1 0:%d / %s %s shared:1 - %s %s rw" % (
            30 + len(self.lines), 40 + len(self.lines), escaped, options, fstype, source))
        self.mountinfo.write_text("\n".join(self.lines) + "\n")
        return path


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = Tree(tmp.name)
        t = self.tree
        t.device("nvme0n1")
        t.device("nvme0n1p3", "nvme0n1")
        t.device("nvme1n1")
        t.device("nvme1n1p1", "nvme1n1")
        t.device("dm-0", slaves=["nvme0n1p3"])     # an encrypted volume on the first disk
        t.device("sda")
        t.device("sda1", "sda")

    def discover(self, cache, **kw):
        return il.discover(cache, self.tree.mountinfo, self.tree.block, **kw)

    def test_mount_table_and_disks(self):
        t = self.tree
        spaced = t.mount("my data", "/dev/nvme1n1p1")
        t.mount("proc", "proc", fstype="proc")
        self.assertEqual(il.mounts(t.mountinfo), [(str(spaced), "/dev/nvme1n1p1", ["rw", "relatime"]),
                                                  (str(t.root / "mnt" / "proc"), "proc", ["rw", "relatime"])])
        self.assertEqual(il.mounts(t.root / "missing"), [])
        self.assertEqual(il.whole_disks("/dev/nvme1n1p1", t.block), {"nvme1n1"})
        self.assertEqual(il.whole_disks("/dev/dm-0", t.block), {"nvme0n1"}, "through device-mapper")
        self.assertEqual(il.whole_disks("/dev/nvme0n1", t.block), {"nvme0n1"})
        self.assertEqual(il.whole_disks("/dev/sda1", t.block), set(), "NVMe disks only")
        self.assertEqual(il.whole_disks("tmpfs", t.block), set())

    def test_cache_directory_on_its_disk_and_hidden_directory_elsewhere(self):
        t = self.tree
        t.mount("root", "/dev/dm-0")
        home = t.mount("root/home", "/dev/dm-0")
        data = t.mount("data", "/dev/nvme1n1p1")
        t.mount("usb", "/dev/sda1")
        t.mount("tmp", "tmpfs", fstype="tmpfs")
        cache = home / "user" / ".cache"
        cache.mkdir(parents=True)
        found = self.discover(cache, min_free=1)
        self.assertEqual(found, [("nvme0n1", cache / "rog-fand"), ("nvme1n1", data / il.HIDDEN)])
        self.assertFalse((cache / "rog-fand").exists() or (data / il.HIDDEN).exists(), "discovery creates nothing")
        # Not enough free space anywhere: no targets.
        self.assertEqual(self.discover(cache, min_free=1 << 60), [])
        # A cache directory on another filesystem is not used for either disk.
        other = t.root / "mnt" / "tmp" / "cache"
        other.mkdir()
        self.assertEqual(self.discover(other, min_free=1),
                         [("nvme0n1", t.root / "mnt" / "root" / il.HIDDEN), ("nvme1n1", data / il.HIDDEN)])

    def test_read_only_unwritable_and_shared_filesystems(self):
        t = self.tree
        t.mount("ro", "/dev/nvme1n1p1", options="ro,relatime")
        locked = t.mount("locked", "/dev/dm-0")
        cache = t.root / "nowhere" / ".cache"
        with patch.object(il.os, "access", side_effect=lambda path, mode: Path(path) != locked):
            self.assertEqual(self.discover(cache, min_free=1), [], "read-only or not writable: skipped")
        # One filesystem on both disks (a mirror, a span) is one target, not two files in one place.
        t.device("md0", slaves=["nvme0n1p3", "nvme1n1p1"])
        both = t.mount("both", "/dev/md0")
        with patch.object(il.os, "access", side_effect=lambda path, mode: Path(path) != locked):
            self.assertEqual(self.discover(cache, min_free=1), [("nvme0n1", both / il.HIDDEN)])


class BucketTest(unittest.TestCase):
    def test_rate_and_burst(self):
        b = il.Bucket(8 * MIB, burst=8 * MIB)
        self.assertEqual(b.take(4 * MIB, 0.0), 0.5, "starts empty: half a second for 4 MiB at 8 MiB/s")
        self.assertEqual(b.take(4 * MIB, 0.5), 0.0)
        self.assertEqual(b.take(4 * MIB, 0.5), 0.5)
        # A long gap earns at most the burst, so a stall is not followed by a flood.
        self.assertEqual([b.take(4 * MIB, 100.0), b.take(4 * MIB, 100.0)], [0.0, 0.0])
        self.assertGreater(b.take(4 * MIB, 100.0), 0)
        b.skip(200.0)
        self.assertGreater(b.take(4 * MIB, 200.0), 0, "paused time earns nothing")
        # Over ten simulated seconds the granted bytes match the rate.
        b, granted, now = il.Bucket(100e6), 0, 0.0
        while now < 10:
            wait = b.take(il.BLOCK, now)
            granted += 0 if wait else il.BLOCK
            now += max(wait, 0.001)     # a real clock always moves on
        self.assertAlmostEqual(granted / 10 / 1e6, 100, delta=2)


class TargetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.stop = threading.Event()

    def read_some(self, target, size, blocks=3):
        """Run the read loop until `blocks` have been read."""
        real = os.preadv
        seen = []

        def preadv(fd, buffers, offset):
            count = real(fd, buffers, offset)
            seen.append((offset, count))
            if len(seen) >= blocks:
                self.stop.set()
            return count
        with patch.object(il.os, "preadv", side_effect=preadv):
            target.read_loop(FAST, size, self.stop, threading.Event())
        return seen

    def test_writes_real_data_once_unlinks_and_reads_round(self):
        directory = self.tmp / "cache" / "rog-fand"
        (self.tmp / "cache").mkdir()
        target = il.Target(directory, "nvme0n1")
        self.addCleanup(target.close)
        size = 2 * il.BLOCK
        with patch.object(il.os, "fsync", wraps=os.fsync) as fsync, contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(target.prepare(size, self.stop))
        fsync.assert_called_once()
        info = os.fstat(target.fd)
        self.assertEqual((info.st_size, info.st_nlink), (size, 0), "the file exists only as an open descriptor")
        self.assertGreaterEqual(info.st_blocks * 512, size, "written, not a hole")
        self.assertFalse(directory.exists(), "the directory it created is gone as well")
        self.assertTrue((self.tmp / "cache").is_dir())
        first = os.pread(target.fd, 4096, 0) if not target.direct else None
        if first is not None:
            self.assertNotEqual(first, bytes(4096), "random data, not zeros")
        with patch.object(il.os, "write", side_effect=AssertionError("the loop never writes")), \
                contextlib.redirect_stderr(io.StringIO()):
            seen = self.read_some(target, size)
        self.assertEqual(seen, [(0, il.BLOCK), (il.BLOCK, il.BLOCK), (0, il.BLOCK)], "wraps to the start")
        self.assertEqual((target.done, target.error), (3 * il.BLOCK, None))
        target.close()
        self.assertIsNone(target.fd)

    def test_stale_file_is_replaced_and_an_existing_directory_is_kept(self):
        (self.tmp / il.NAME).write_bytes(b"left by a run that died")
        (self.tmp / "other").write_text("someone else's file")
        target = il.Target(self.tmp)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(target.prepare(il.BLOCK, self.stop))
        self.assertEqual(os.fstat(target.fd).st_size, il.BLOCK)
        target.close()
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["other"])

    def test_stop_while_writing_leaves_nothing(self):
        directory = self.tmp / il.HIDDEN
        target = il.Target(directory)
        real = os.write

        def write(fd, data):
            self.stop.set()
            return real(fd, data)
        with patch.object(il.os, "write", side_effect=write):
            self.assertFalse(target.prepare(4 * il.BLOCK, self.stop))
        target.close()
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_falls_back_without_o_direct(self):
        real = os.open

        def no_direct(path, flags, *mode):
            if flags & os.O_DIRECT:
                raise OSError(errno.EINVAL, "Invalid argument")
            return real(path, flags, *mode)
        target = il.Target(self.tmp)
        self.addCleanup(target.close)
        err = io.StringIO()
        with patch.object(il.os, "open", side_effect=no_direct), contextlib.redirect_stderr(err), \
                patch.object(il.os, "posix_fadvise", wraps=os.posix_fadvise) as advise:
            self.assertTrue(target.prepare(il.BLOCK, self.stop))
            self.assertFalse(target.direct)
            self.assertIn("O_DIRECT is not supported", err.getvalue())
            self.assertEqual(self.read_some(target, il.BLOCK, blocks=2), [(0, il.BLOCK)] * 2)
        # The page cache is dropped after every block, so the next read comes from the device again.
        self.assertEqual([c.args[1:] for c in advise.call_args_list][-2:],
                         [(0, il.BLOCK, os.POSIX_FADV_DONTNEED)] * 2)

    def test_read_refused_after_open_falls_back_too(self):
        target = il.Target(self.tmp)
        self.addCleanup(target.close)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(target.prepare(il.BLOCK, self.stop))
        target.direct = True
        real, calls = os.preadv, []

        def preadv(fd, buffers, offset):
            calls.append(offset)
            if len(calls) == 1:
                raise OSError(errno.EINVAL, "Invalid argument")
            self.stop.set()
            return real(fd, buffers, offset)
        with patch.object(il.os, "preadv", side_effect=preadv), contextlib.redirect_stderr(io.StringIO()):
            target.read_loop(FAST, il.BLOCK, self.stop, threading.Event())
        self.assertEqual((target.direct, target.done, target.error), (False, il.BLOCK, None))
        self.assertFalse(il.fcntl.fcntl(target.fd, il.fcntl.F_GETFL) & os.O_DIRECT)

    def test_read_error_stops_the_run(self):
        target = il.Target(self.tmp)
        self.addCleanup(target.close)
        with contextlib.redirect_stderr(io.StringIO()):
            target.prepare(il.BLOCK, self.stop)
        with patch.object(il.os, "preadv", side_effect=OSError(errno.EIO, "Input/output error")):
            target.read_loop(FAST, il.BLOCK, self.stop, threading.Event())
        self.assertEqual(target.error.errno, errno.EIO)
        self.assertTrue(self.stop.is_set())


class RunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.stop = threading.Event()
        self.events = []

    def args(self, **kw):
        return argparse.Namespace(**dict(dict(mbps=64.0, seconds=30.0, path=[str(self.tmp / "a"), str(self.tmp / "b")],
                                              max_ssd_c=None, file_mb=4, json=True), **kw))

    def emit(self, **event):
        self.events.append(event)

    def test_reads_at_the_rate_then_cleans_up(self):
        def temps():
            if len([e for e in self.events if e["kind"] == "sample"]) >= 2:
                self.stop.set()
            return []           # no SSD sensor at all: ignored
        with patch.object(il, "PERIOD", 0.25), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(il.run(self.args(max_ssd_c=75.0), self.stop, self.emit, temps), 0)
        start, *samples = self.events
        self.assertEqual((start["kind"], start["target_mbps"], len(start["targets"])), ("start", 64.0, 2))
        self.assertEqual({t["directory"] for t in start["targets"]}, {str(self.tmp / "a"), str(self.tmp / "b")})
        self.assertEqual(len(samples), 3)
        self.assertFalse(any(s["paused"] for s in samples))
        # 64 MB/s over two targets in 4 MiB blocks; short samples only see whole blocks.
        rates = [s["mbps"] for s in samples]
        self.assertTrue(25 <= sum(rates) / len(rates) <= 90, rates)
        self.assertEqual(list(self.tmp.iterdir()), [], "files and the directories it made are gone")

    def test_pauses_while_an_ssd_is_hot_and_resumes_five_degrees_lower(self):
        readings = iter([[40.0, 60.0], [75.0, 50.0], [72.0], [70.5, None], [70.0, 41.0], [60.0]])

        def temps():
            values = next(readings, None)
            if values is None:
                self.stop.set()
                return []
            return [v for v in values if v is not None]
        with patch.object(il, "PERIOD", 0.05), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(il.run(self.args(max_ssd_c=75.0, path=[str(self.tmp)]), self.stop, self.emit, temps), 0)
        samples = [e for e in self.events if e["kind"] == "sample"]
        self.assertEqual([s["paused"] for s in samples[:6]], [False, True, True, True, False, False])
        self.assertEqual(samples[1]["ssd_c"], 75.0)
        self.assertIn("paused", samples[1]["message"])

    def test_no_target_is_its_own_exit_code(self):
        err = io.StringIO()
        with patch.object(il, "discover", return_value=[]), contextlib.redirect_stderr(err):
            self.assertEqual(il.run(self.args(path=None), self.stop, self.emit), il.NO_TARGET)
        self.assertIn("No SSD target", err.getvalue())
        self.assertEqual(self.events, [])
        # A named directory that cannot be used is skipped; with none left the result is the same.
        blocked = self.tmp / "file"
        blocked.write_text("not a directory")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(il.run(self.args(path=[str(blocked / "x")]), self.stop, self.emit), il.NO_TARGET)
        self.assertIn("Skipping", err.getvalue())
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["file"])
        with patch.object(il, "free_bytes", return_value=MIB), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(il.run(self.args(path=[str(self.tmp)]), self.stop, self.emit), il.NO_TARGET)

    def test_rate_follows_the_control_input_and_its_end_stops_the_run(self):
        self.assertEqual(il.new_rates(b"250\n"), (250.0, b""))
        self.assertEqual(il.new_rates(b"0\nx\n9999\n-1\n12"), (0.0, b"12"), "bad or out-of-range lines are ignored")
        self.assertEqual(il.new_rates(b".5\n", b"12"), (12.5, b""), "a number split over two reads")
        self.assertEqual(il.new_rates(b"\n"), (None, b""))
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        done = []

        def control():
            """Idle at first; then a rate; then idle again; then the controlling side goes away."""
            def wait_for(condition):
                until = time.monotonic() + 10
                while not condition() and time.monotonic() < until:
                    time.sleep(0.01)
                return condition()
            try:
                started = wait_for(lambda: self.events)
                time.sleep(0.3)
                idle = sum(e.get("mbps", 0) for e in self.events)
                sent = time.monotonic()
                os.write(write_end, b"64\n")
                reading = wait_for(lambda: any(e.get("mbps") for e in self.events))
                took = time.monotonic() - sent
                os.write(write_end, b"0\n")
                time.sleep(0.5)
                seen = len(self.events)
                quiet = wait_for(lambda: len(self.events) >= seen + 3) and not any(
                    e["mbps"] for e in self.events[seen + 1:])
                done.append((started, idle, reading, took, quiet, self.events[-1]["target_mbps"]))
            finally:
                os.close(write_end)
        thread = threading.Thread(target=control)
        with patch.object(il, "PERIOD", 0.1), contextlib.redirect_stderr(io.StringIO()):
            thread.start()
            code = il.run(self.args(mbps=0.0, path=[str(self.tmp / "a")]), self.stop, self.emit, control=read_end)
            thread.join()
        self.assertEqual(code, 0, "the input closing ends the run cleanly")
        started, idle, reading, took, quiet, target = done[0]
        self.assertTrue(started and reading and quiet)
        self.assertEqual((idle, target), (0, 0.0), "rate 0 reads nothing, and the file stays for later")
        self.assertLess(took, 1.5, "a new rate takes effect within about a second")
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_parent_gone_ends_the_run(self):
        with patch.object(il, "PERIOD", 0.05), patch.object(il.os, "getppid", side_effect=[100, 100, 1, 1, 1]), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(il.run(self.args(path=[str(self.tmp)]), self.stop, self.emit), 0)
        self.assertEqual(len([e for e in self.events if e["kind"] == "sample"]), 1)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_arguments(self):
        for bad in (["--mbps", "0"], ["--mbps", "3001"], ["--seconds", "0"], ["--file-mb", "1"],
                    ["--control", "--mbps", "-1"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                il.main(bad)
        self.assertEqual(il.cache_dir(), Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"))
        with patch.dict(os.environ, {"XDG_CACHE_HOME": "/somewhere/cache"}):
            self.assertEqual(il.cache_dir(), Path("/somewhere/cache"))


if __name__ == "__main__":
    unittest.main()
