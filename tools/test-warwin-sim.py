#!/usr/bin/env python3
"""Test the simulator's opt-in retry policy without a guest."""
import importlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
sim = importlib.import_module("warwin-sim")
from vphoned_client import VphonedError


def ax_error(code):
    return VphonedError("/v1/rpc", 400, {"code": "failed", "message": f"AX element query failed ({code})"})


class AXRetryTest(unittest.TestCase):
    def setUp(self):
        self.elapsed = 0.0
        self.sleeps, self.calls = [], []
        self.enterContext(patch.dict(os.environ, WARWIN_AX_RETRY="1"))
        self.enterContext(patch.object(sim, "time", SimpleNamespace(monotonic=lambda: self.elapsed,
                                                                   sleep=self.sleep)))

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds

    def rpc(self, method, **params):
        self.calls.append((method, params))
        result = next(self.replies)
        if isinstance(result, Exception):
            raise result
        return result

    def test_zero_turns_retry_off(self):
        os.environ["WARWIN_AX_RETRY"] = "0"
        self.replies = iter([ax_error(-25215)])
        with self.assertRaises(VphonedError):
            sim.describe_ui(self)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_describe_retries_two_explicit_ax_errors(self):
        self.replies = iter([ax_error(-25215), ax_error(-25216), {"pid": 4, "count": 1,
                                                                 "elements": [{"label": "Settings"}]}])
        result = sim.describe_ui(self, True, 60)
        self.assertEqual(result["elements"], [{"label": "Settings"}])
        self.assertEqual(self.sleeps, [0.25, 0.5])
        self.assertTrue(all(method == "ui.tree" and p["clickable_only"] and p["max_elements"] == 60
                            for method, p in self.calls))

    def test_tap_does_not_retry_ambiguous_transport_error(self):
        self.replies = iter([TimeoutError("lost reply")])
        with self.assertRaises(TimeoutError):
            sim.tap_element(self, identifier="target")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_tap_retries_lookup_only(self):
        reply = {"tapped": True, "element": {"identifier": "target"}}
        self.replies = iter([ax_error(-25216), reply])
        self.assertIs(sim.tap_element(self, identifier="target", index=2), reply)
        self.assertEqual(self.sleeps, [0.25])
        self.assertTrue(all(method == "ui.tap_element" and p["identifier"] == "target" and p["index"] == 2
                            for method, p in self.calls))

    def test_wait_retains_total_budget_and_elapsed_time(self):
        self.replies = iter([ax_error(-25215), {"disappeared": True, "found": False, "waited_ms": 125}])
        result = sim.wait_element(self, text="Search", gone=True, timeout=1)
        self.assertEqual(result["waited_ms"], 375)
        self.assertEqual([(m, p["timeout_ms"]) for m, p in self.calls],
                         [("ui.wait_gone", 1000), ("ui.wait_gone", 750)])

    def test_failed_query_does_not_mean_gone(self):
        self.replies = iter([ax_error(-25216), ax_error(-25215)])
        with self.assertRaisesRegex(VphonedError, "-25215"):
            sim.wait_element(self, text="Search", gone=True, timeout=0.5)
        self.assertEqual(self.sleeps, [0.25])

    def test_non_ax_guest_errors_are_not_retried(self):
        self.replies = iter([VphonedError("/v1/rpc", 400, {"code": "failed", "message": "element not found"})])
        with self.assertRaisesRegex(VphonedError, "element not found"):
            sim.tap_element(self, identifier="target")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sleeps, [])


if __name__ == "__main__":
    unittest.main()
