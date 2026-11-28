#!/usr/bin/env python3
"""Check Windows latency analysis without booting a phone or capturing the display."""
import importlib
import io
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

MS = 1_000_000
START = 1_000 * MS


def event(ms, kind, args=""):
    return START + ms * MS, kind, args.split()


@unittest.skipUnless(sys.platform == "win32", "requires Windows input tooling")
class WindowLatencyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = importlib.import_module("window-touch-to-display")

    def setUp(self):
        self.trace = [event(2, "touch-cb", "1 224 699"),
                      event(9, "touch-cb", "1 224 698"),  # Superseded by the next move.
                      event(10, "touch-sync", "1 16383 24540 queued 1"),
                      event(11, "touch-cb", "1 224 697"),
                      event(12, "touch-sync", "1 16383 24504 queued 2 coalesce"),
                      event(13, "touch-rep", "1 16383 24504 0 0 left 0"),
                      event(81, "frame"), event(120, "frame")]
        self.frames = [(START - 400 * MS, 0, "base"), (START + 30 * MS, 1, "base"),
                       (START + 96 * MS, 1, "changed"), (START + 130 * MS, 1, "changed-again")]

    def trial(self):
        return self.tool.trial_result(self.trace, self.frames, "drag", START, START + 8 * MS,
                                      START + 600 * MS, (448, 932))

    def test_first_change_and_coalesced_callback_use_shared_clock(self):
        trial = self.trial()
        self.assertEqual(trial["status"], "ok")
        self.assertEqual(trial["max_touch_queue"], 2)
        summary = self.tool.aggregate([trial])
        for label, value in (("post_to_first_changed_desktop_ms", 88), ("post_to_first_callback_ms", 1),
                             ("post_to_matched_callback_ms", 3), ("callback_to_hid_enqueue_ms", 1),
                             ("hid_enqueue_to_report_ms", 1), ("first_guest_frame_before_desktop_delta_ms", 15),
                             ("per_trial_max_changed_desktop_gap_ms", 34)):
            self.assertEqual(summary[label]["p95"], value, label)

    def test_missed_desktop_update_censors_end_to_end_but_not_hid(self):
        self.frames[2] = (START + 96 * MS, 2, "changed")
        trial = self.trial()
        self.assertEqual(trial["status"], "accumulated_desktop_frames")
        summary = self.tool.aggregate([trial])
        self.assertIsNone(summary["post_to_first_changed_desktop_ms"])
        self.assertEqual(summary["callback_to_report_ms"]["p95"], 2)

    def test_out_of_order_trace_and_partial_tail(self):
        trace = io.StringIO("1 frame\n7 touch-cb 1 2 3\n3 frame\n10 frame")
        self.assertEqual(self.tool.trace_window(trace, 2, 8), [(3, "frame", []), (7, "touch-cb", ["1", "2", "3"])])
        self.assertEqual(trace.read(), "10 frame")

    def test_key_burst_does_not_count_a_repeated_unchanged_report(self):
        trace = [event(1, "key-cb", "1b 1"), event(2, "kbd-rep", "0 1b 0 left 0"),
                 event(3, "key-cb", "1b 0"), event(4, "key-cb", "1b 1"),
                 event(5, "kbd-rep", "0 1b 0 left 0"), event(8, "kbd-rep", "0 0 0 left 0"),
                 event(10, "kbd-rep", "0 1b 0 left 0")]
        result = self.tool.key_burst_stats(trace)
        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["unmatched"], 0)
        self.assertEqual(result["press_callback_to_report_ms"], {"n": 2, "median": 3.5, "p95": 6.0, "max": 6.0})

    def test_touch_trace_matches_both_slots_and_counts_duplicates_separately(self):
        trace = [
            event(1, "touch-cb", "3 10 20 50 60"),
            event(2, "touch-sync", "3 3276 6553 queued 1 append"),
            event(3, "touch-rep", "3 3276 6553 16383 19660 left 0"),
            event(4, "touch-cb", "3 10 20 60 60"),
            event(5, "touch-cb", "3 10 20 70 60"),
            event(6, "touch-sync", "3 3276 6553 queued 1 coalesce"),
            event(7, "touch-rep", "3 3276 6553 22936 19660 left 0"),
            event(8, "touch-rep", "3 3276 6553 22936 19660 left 0"),
            event(10, "frame"), event(25, "frame"), event(50, "frame"),
            event(51, "touch-cb", "0 10 20 70 60"),
            event(53, "touch-rep", "0 3276 6553 22936 19660 left 0"),
        ]
        posts = [(START, 0x201, ("down", (10, 20)))]
        result = self.tool.il.analyze(trace, posts, (100, 100))
        self.assertEqual(result["touch_cb_not_reported"], 1)
        self.assertEqual(result["touch_rep_duplicate"], 1)
        self.assertEqual(result["touch_sync_dispositions"], {"append": 1, "coalesce": 1})
        self.assertEqual(result["first_move_rep_after_start_ms"], 7)
        self.assertEqual(result["frames_touch_active"]["fps"], 50)
        self.assertEqual([x["mask"] for x in result["contact_transitions"]], [3, 0])

    def test_visible_tail_is_measured_from_hid_lift_and_censored_if_still_moving(self):
        trace = sorted(self.trace + [event(80, "touch-rep", "0 16383 24504 0 0 left 0")])
        for cutoff, settled in ((600, True), (160, False)):
            trial = self.tool.trial_result(trace, self.frames, "drag", START, START + 8 * MS,
                                           START + cutoff * MS, (448, 932), last_post=START + 75 * MS)
            self.assertEqual(trial["settled_at_cutoff"], settled)
            summary = self.tool.aggregate([trial])
            self.assertEqual(summary["last_post_to_touch_lift_ms"]["median"], 5)
            if settled:
                self.assertEqual(trial["changed_frames_after_touch_lift"], 2)
                self.assertEqual(summary["touch_lift_to_last_changed_desktop_ms"]["median"], 50)
            else:
                self.assertIsNone(trial["changed_frames_after_touch_lift"])
                self.assertIsNone(summary["touch_lift_to_last_changed_desktop_ms"])
        trace = sorted(self.trace + [event(145, "touch-rep", "0 16383 24504 0 0 left 0")])
        active = self.tool.trial_result(trace, self.frames, "drag", START, START + 8 * MS,
                                        START + 600 * MS, (448, 932))["changed_desktop_during_touch"]
        self.assertEqual(active["n"], 2)
        self.assertEqual(active["interval_ms"]["p95"], 34)


if __name__ == "__main__":
    unittest.main()
