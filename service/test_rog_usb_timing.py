"""The opt-in timing check never opens real input devices or usbmon in tests."""
import gzip
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rog_usb_timing as timing

MOUSE = (1, 7, 2, "Mouse")
AUDIO = (1, 12, 1, "Audio")
DEVICES = {MOUSE: timing.Endpoint("Mouse", "1-6", "00:14.0", 2),
           AUDIO: timing.Endpoint("Audio", "1-1.4.3", "00:14.0", 1)}


def mouse(t, ep=2, status=0):
    return f"a {t} C Ii:1:007:{ep} {status}:1 8 = deadbeef".encode()


def audio(t, status=-18):
    return f"a {t} C Zo:1:012:1 0:1:1:0 1 {status}:0:0 48 >".encode()


class TimingTest(unittest.TestCase):
    def test_active_interfaces_only_and_keyboard_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host = root / "00:14.0" / "usb1"
            host.mkdir(parents=True)
            (root / "usb1").symlink_to(host)
            for port, dev in (("1-6", 7), ("1-1.4.3", 12)):
                (root / port).mkdir()
                (root / port / "busnum").write_text("1")
                (root / port / "devnum").write_text(str(dev))
            for name, klass, sub, protocol, address, direction, transfer in [
                    ("1-6:1.0", "03", "01", "01", "81", "in", "Interrupt"),
                    ("1-6:1.1", "03", "01", "02", "82", "in", "Interrupt"),
                    ("1-1.4.3:1.1", "01", "02", "20", "01", "out", "Isoc"),
                    ("1-1.4.3:1.1", "01", "02", "20", "81", "in", "Isoc")]:
                interface = root / name
                ep = interface / ("ep_" + address)
                ep.mkdir(parents=True)
                (interface / "bInterfaceClass").write_text(klass)
                (interface / "bInterfaceSubClass").write_text(sub)
                (interface / "bInterfaceProtocol").write_text(protocol)
                (ep / "type").write_text(transfer)
                (ep / "direction").write_text(direction)
            self.assertEqual(timing.routes(root), DEVICES)

    def test_one_clock_wrap_warmup_and_restart(self):
        trace = timing.Trace(DEVICES)
        wrap = timing.TS_WRAP_US
        for line in [audio(wrap-1100000), audio(wrap-150000), mouse(wrap-1000), mouse(0),
                     audio(50), audio(900), audio(3000), audio(3000000)]:
            trace.feed(line)
        self.assertEqual(list(trace.mouse[MOUSE]), [wrap-1000, wrap])
        self.assertEqual(list(trace.audio[AUDIO].bursts), [wrap+50, wrap+3000])
        self.assertEqual(trace.audio[AUDIO].skips, 3)

    def test_cadence_gap_and_control_intervals(self):
        trace = timing.Trace(DEVICES)
        trace.feed(audio(0, 0))
        for i in range(26):
            t = 1000000 + 1000*i
            if i != 12:
                trace.feed(mouse(t))
            if i in (6, 12, 19):
                trace.feed(audio(t+50, -18 if i == 12 else 0))
        trace.feed(mouse(1026100, ep=1))  # keyboard
        trace.feed(mouse(1026200, status=-2))
        trace.feed(b"a 1026300 C Ii:1:007:2 0:1 0")
        trace.feed(b"bad data C Ii:")
        self.assertEqual(len(trace.mouse[MOUSE]), 25)
        self.assertEqual(trace.errors[MOUSE], 1)
        result = "\n".join(timing.summary(DEVICES, trace))
        self.assertIn("1/1 burst starts vs 0/2 normal audio completions", result)
        self.assertNotIn("deadbeef", result)
        self.assertEqual(timing.compare(trace.mouse[MOUSE], trace.audio[AUDIO])["gaps"], 1)

    def test_idle_pauses_and_slow_regular_mouse_are_not_gaps(self):
        times = [i*8000 for i in range(20)] + [1000000+i*8000 for i in range(20)]
        intervals = list(timing.intervals(times))
        self.assertTrue(intervals)
        self.assertFalse(any(delayed or b-a > 8000 for a,b,delayed in intervals))
        self.assertEqual(list(timing.intervals([0, 100000, 200000])), [])

    def test_real_audio_trace_needs_steady_motion_to_compare(self):
        trace = timing.Trace(DEVICES)
        with gzip.open(HERE.parent / "data/fixtures/usbmon-volt-isoc-out-completions-30s.txt.gz") as src:
            for line in src:
                trace.feed(line)
        playback = trace.audio[AUDIO]
        self.assertTrue(231900 <= playback.packets <= 232010)
        self.assertTrue(2400 <= len(playback.bursts) < 2522)
        self.assertIn("No steady movement", "\n".join(timing.summary(DEVICES, trace)))

    def test_capture_closes_reader_on_error(self):
        with patch.object(timing.os, "open", return_value=123), patch.object(timing.os, "close") as close, \
                patch.object(timing.os, "read", side_effect=[BlockingIOError(), mouse(42), b""]):
            trace = timing.Trace(DEVICES)
            with self.assertRaisesRegex(OSError, "usbmon closed"):
                timing.capture(trace, 5)
            self.assertEqual(list(trace.mouse[MOUSE]), [42])
            close.assert_called_once_with(123)
