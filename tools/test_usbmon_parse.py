"""Check the diagnostic report against the saved playback fixture and a short two-way trace."""
from pathlib import Path
import gzip
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


def report(path):
    return subprocess.check_output([sys.executable, "-I", str(HERE / "usbmon-parse.py"), str(path)], text=True)


class CaptureReportTest(unittest.TestCase):
    def test_on_demand_counter_ignores_cancelled_transfers(self):
        # Run only the unprivileged parser from the panel helper against saved data.
        helper = (HERE.parent / "root-tests/usb-drop-count.sh").read_text()
        parser = helper.split("<<'EOF'\n", 1)[1].split("\nEOF", 1)[0]
        with tempfile.TemporaryDirectory() as folder:
            trace = Path(folder) / "volt.txt"
            with gzip.open(HERE.parent / "data/fixtures/usbmon-volt-isoc-out-completions-30s.txt.gz", "rt") as src:
                trace.write_text(src.read() + "a 3500000000 C Zo:1:012:1 -2:1:4:1 1 -18:0:0 0 >\n")
            result = subprocess.check_output([sys.executable, "-I", "-c", parser, str(trace), "30"], text=True)
        self.assertIn("packets=239990 skipped=22718 pct=9.47 events=2522 events_per_s=84.07", result)

    def test_playback_fixture(self):
        result = report(HERE.parent / "data/fixtures/usbmon-volt-isoc-out-completions-30s.txt.gz")
        self.assertIn("URB error_count sum=0", result)
        self.assertIn("visible descriptors=182800 statuses={-18: 17256, 0: 165544}", result)
        self.assertIn("errors_with_nonzero_length=1928", result)
        self.assertIn("packets=239990 estimated_errors=22718 (9.47%) bursts=2522", result)
        self.assertIn("estimated median packets per burst=9", result)
        self.assertNotIn("submit-to-completion latency", result)

    def test_wrap_cancelled_urb_and_feedback_coincidence(self):
        with tempfile.TemporaryDirectory() as folder:
            trace = Path(folder) / "volt.txt"
            trace.write_text("""a 4095999000 S Zo:1:012:1 -115:1:1 1 -18:0:48 48 =
a 4095999800 C Zo:1:012:1 0:1:1:0 1 -18:0:0 48 >
b 300 C Zi:1:012:1 0:8:2:0 1 -18:0:4 4 =
c 3300 C Zi:1:012:1 0:8:3:0 1 0:0:4 4 =
d 3400 C Zo:1:012:1 -2:1:4:1 1 -18:0:0 0 >
""")
            result = report(trace)
        self.assertIn("failed=1/1 good=0/1", result)
        self.assertIn("packets=1 estimated_errors=1", result)
        self.assertIn("submit-to-completion latency (us) median=800", result)
