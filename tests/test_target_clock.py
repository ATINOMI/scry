import sys
from pathlib import Path
import csv
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_cli import MockDAP
from cli import parse
from cmsis_dap import word
from target_clock import TargetClock, configure, validate, SYSTICK_LOAD, SYSTICK_VAL
from backend import TargetStateError
from service import run


class ClockTests(unittest.TestCase):
    def test_down_and_metrics(self):
        clock = TargetClock(1000000, 1000, True, False)
        self.assertEqual(clock.observe([9], 0, 0), 0)
        self.assertAlmostEqual(clock.observe([989], 0, 1), .00002)
        self.assertAlmostEqual(clock.observe([889], .00312, 0), .00312)
        r = clock.report()
        self.assertEqual(r["intra_burst_gap_us"]["50"], 20)
        self.assertEqual(r["inter_burst_gap_us"]["50"], 3100)
        self.assertEqual(r["host_assisted_boundaries"], 1)
        self.assertIsNone(r["clock_drift_ppm"])

    def test_up_and_mask(self):
        clock = TargetClock(1000000, 65536, False, False)
        clock.observe([65530], 0, 0)
        self.assertAlmostEqual(clock.observe([65539], 0, 1), .000009)
        clock.observe([3], 0, 2)
        self.assertEqual(clock.report()["zero_gaps"], 1)

    def test_guard_rollover_and_usb_jitter(self):
        c = TargetClock(1000000, 1000, True, True)
        c.observe([0xffffffff, 19, 0], 0, 0)
        self.assertAlmostEqual(c.observe([0xffffffff, 979, 0], 0, 1), .00004)
        self.assertAlmostEqual(c.observe([6, 879, 6], .002, 0), .00614)
        self.assertEqual(c.report()["tick_edges"], 2)
        self.assertEqual(c.report()["host_assisted_boundaries"], 0)
        with self.assertRaises(TargetStateError):
            c.observe([6, 55, 9], .003, 0)

    def test_drift(self):
        c = TargetClock(1000000, 1000, True, True)
        c.observe([5, 999, 5], 10, 0)
        c.observe([2005, 799, 2005], 12, 0)
        self.assertAlmostEqual(c.report()["clock_drift_ppm"], 100)

    def test_disabled_dwt(self):
        backend = Mock()
        backend.read.return_value = word(0)
        args = parse(["capture", "--timestamp", "dwt"])
        with self.assertRaisesRegex(TargetStateError, "disabled"):
            configure(args, backend)
        backend.read.assert_called_once_with(0xE000EDFC, 4)

    def test_systick_configuration(self):
        b = Mock()
        b.read.side_effect = map(word, [167999, 700, 600, 500])
        c, addresses = configure(parse(["capture", "--timestamp", "systick"]), b)
        self.assertEqual((c.hz, c.period, addresses), (168000000, 168000, [SYSTICK_VAL]))
        self.assertEqual([x.args[0] for x in b.read.call_args_list],
                         [SYSTICK_LOAD] + [SYSTICK_VAL]*3)

    def test_bad_inputs(self):
        for extra in (["--timer-hz", "10"], ["--timestamp", "timer"],
                      ["--timestamp", "systick", "--tick-address", "3"],
                      ["--timestamp", "dwt", "--retries", "1"],
                      ["--timestamp", "timer", "--timer-address", "0xE000E010",
                       "--timer-hz", "1"]):
            with self.assertRaises(ValueError):
                validate(parse(["capture", "--backend", "cmsis-dap", *extra]))

    def test_native_capture(self):
        dev = MockDAP()
        dev.capacity = 256
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"t.csv"
            args = parse(["capture", "--backend", "cmsis-dap", "--burst", "auto",
                          "--timestamp", "timer", "--timer-address", "0x20001000",
                          "--timer-hz", "1000", "--metrics", "--metadata", "--count", "17",
                          "--csv", str(path), "0x20000000:u32"])
            stats = {}
            with patch("cmsis_dap.WindowsHID", return_value=dev):
                run(args, stats)
            with path.open() as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 17)
            self.assertEqual(stats["burst"], 15)
            self.assertEqual(stats["metrics"]["packets"], 2)
            self.assertEqual(rows[15]["batch_offset"], "0")
            self.assertEqual(float(rows[-1]["Time (s)"]), .016)
            self.assertEqual(stats["metrics"]["intra_burst_gap_us"]["50"], 1000)
