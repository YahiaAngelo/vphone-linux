#!/usr/bin/env python3
"""Test simulator CLI behavior without booting a guest."""
from contextlib import redirect_stdout
import importlib
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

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


class AppStoreStatusTest(unittest.TestCase):
    def report(self, *flags, network):
        def rpc(method, **params):
            if method == "services.disabled":
                return {"disabled": {"com.apple.appstored": True, "com.apple.akd": False,
                                     "com.apple.weatherd": True}}
            if method != "network.resolve":
                self.fail(f"unexpected guest RPC: {method}")
            result = network[params["host"]]
            if isinstance(result, Exception):
                raise result
            return result

        out = io.StringIO()
        with patch.object(sim, "resolve", return_value=SimpleNamespace(rpc=rpc)), \
                patch.object(sys, "argv", ["warwin-sim.py", "app-store-status", *flags]), redirect_stdout(out):
            self.assertEqual(sim.main(), 0)
        return out.getvalue()

    def test_dns_success_does_not_hide_failed_tcp(self):
        output = self.report(network={
            "apps.apple.com": {"status": "resolved", "addresses": [
                {"address": "192.0.2.1", "connect": "error", "connect_error": "Connection refused"},
                {"address": "192.0.2.2"},
            ]},
            "itunes.apple.com": {"status": "timeout"},
            "gsa.apple.com": {"status": "resolved", "addresses": [
                {"address": "192.0.2.3", "connect": "connected"},
            ]},
        })
        self.assertIn("apps.apple.com: 192.0.2.1, TCP error (Connection refused)", output)
        self.assertIn("itunes.apple.com: DNS timeout", output)
        self.assertIn("gsa.apple.com: 192.0.2.3, TCP connected", output)
        self.assertIn("Does not check TLS, Apple Account sign-in, or app downloads.", output)

    def test_probe_failure_preserves_override_and_other_results(self):
        result = json.loads(self.report("--json", network={
            "apps.apple.com": VphonedError("/v1/rpc", 404, {"message": "unknown method"}),
            "itunes.apple.com": {"status": "resolved", "addresses": []},
            "gsa.apple.com": {"status": "error", "message": "Name not resolved"},
        }))
        overrides = result["launchd_disabled_overrides"]
        self.assertIs(overrides["com.apple.appstored"], True)
        self.assertIs(overrides["com.apple.akd"], False)
        self.assertIsNone(overrides["com.apple.itunesstored"])
        self.assertNotIn("com.apple.weatherd", overrides)
        self.assertIn("unknown method", result["ipv4_tcp_443"]["apps.apple.com"]["rpc_error"])
        self.assertEqual(result["ipv4_tcp_443"]["gsa.apple.com"]["status"], "error")


class AppStoreSearchTest(unittest.TestCase):
    def test_search_returns_localized_public_listing_without_guest(self):
        response = io.BytesIO(json.dumps({"results": [
            {"trackId": 123, "trackName": "A&B", "artistName": "Example", "formattedPrice": "$1.29"},
            {"trackName": "No app ID"},
        ]}).encode())
        out = io.StringIO()
        argv = ["warwin-sim.py", "app-store-search", " A&B + ", "--country", "CA", "--limit", "2", "--json"]
        with (patch.object(sim, "resolve", side_effect=AssertionError("search must not connect to a VM")),
              patch.object(sim.urllib.request, "urlopen", return_value=response) as fetch,
              patch.object(sys, "argv", argv), redirect_stdout(out)):
            self.assertEqual(sim.main(), 0)
        url = urlsplit(fetch.call_args.args[0])
        self.assertEqual((url.scheme, url.hostname, url.path), ("https", "itunes.apple.com", "/search"))
        self.assertEqual(parse_qs(url.query), dict(term=["A&B +"], country=["ca"], media=["software"],
                                                 entity=["software"], limit=["2"]))
        self.assertEqual(json.loads(out.getvalue()), {
            "country": "ca",
            "apps": [{"id": 123, "name": "A&B", "developer": "Example", "price": "$1.29",
                      "url": "https://apps.apple.com/ca/app/id123"}],
        })


class InstallTest(unittest.TestCase):
    def test_install_does_not_launch_until_ios_lists_the_exact_app(self):
        calls = []
        def rpc(method, **params):
            calls.append(method)
            self.assertEqual(params["bundle_id"], "example.app")
            if len(calls) == 1:
                raise VphonedError("/v1/rpc", 400, {"message": "app not found"})
            if len(calls) == 2:
                return {"bundle_id": "example.other", "bundle_path": "/Other.app"}
            if method == "apps.info":
                return {"bundle_id": "example.app", "bundle_path": "/Example.app"}
            return {"pid": 42}

        target = SimpleNamespace(rpc=rpc)
        output = io.StringIO()
        with (patch.object(sim, "resolve", return_value=target),
              patch.object(sim, "ipa_app", return_value=("example.app", "Example")),
              patch.object(sim, "install", return_value="installed example.app"),
              patch.object(sim.time, "sleep"), redirect_stdout(output)):
            sim.cmd_install(SimpleNamespace(ipa="example.ipa", launch=True))
        self.assertEqual(calls, ["apps.info", "apps.info", "apps.info", "apps.launch"])
        self.assertIn("registered example.app", output.getvalue())

    def test_local_install_does_not_try_to_launch_a_protected_app(self):
        def rpc(method, **params):
            self.assertEqual(method, "apps.info")
            return {"bundle_id": params["bundle_id"], "bundle_path": "/Example.app", "encrypted": True}

        output = io.StringIO()
        with (patch.object(sim, "resolve", return_value=SimpleNamespace(rpc=rpc)),
              patch.object(sim, "ipa_app", return_value=("example.app", "Example")),
              patch.object(sim, "install", return_value="installed example.app"),
              redirect_stdout(output), self.assertRaisesRegex(RuntimeError, "FairPlay; not opened")):
            sim.cmd_install(SimpleNamespace(ipa="example.ipa", launch=True))
        self.assertIn("protected example.app", output.getvalue())


if __name__ == "__main__":
    unittest.main()
