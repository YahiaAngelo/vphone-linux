#!/usr/bin/env python3
"""Test the host IPA handoff without upstream ipatool, an account, or a VM."""
from contextlib import redirect_stderr, redirect_stdout
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

ipatool = importlib.import_module("warwin-ipatool")


class LookupTest(unittest.TestCase):
    def test_lookup_precedence_and_explicit_path(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            script, app, on_path = (root / name for name in ("tools", "app", "on path"))
            choices = [directory / ipatool.EXE_NAME for directory in (script, app / "tools/ipatool", on_path)]
            for candidate in choices:
                candidate.parent.mkdir(parents=True)
                candidate.touch(mode=0o700)

            with patch.multiple(ipatool, TOOLS=script, APP=app, PACKAGED=True), \
                    patch.object(ipatool.os, "get_exec_path", return_value=[str(on_path)]):
                self.assertEqual(ipatool.find_ipatool(choices[2]), choices[2])
                with self.assertRaises(FileNotFoundError):
                    ipatool.find_ipatool(root / ipatool.EXE_NAME)
                for candidate in choices:
                    self.assertEqual(ipatool.find_ipatool(None), candidate)
                    candidate.unlink()
                with self.assertRaises(FileNotFoundError):
                    ipatool.find_ipatool(None)

    @unittest.skipUnless(os.name == "nt", "Windows shell launcher policy")
    def test_windows_rejects_batch_launcher(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "ipatool.cmd"
            path.touch()
            with self.assertRaises(FileNotFoundError):
                ipatool.find_ipatool(path)


class CliTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="warwin host test ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tool = self.root / ipatool.EXE_NAME
        self.tool.touch(mode=0o700)
        self.output = self.root / "Example app.ipa"
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.run = self.enterContext(patch.object(ipatool.subprocess, "run"))
        self.enterContext(redirect_stdout(self.stdout))
        self.enterContext(redirect_stderr(self.stderr))
        self.downloads = self.root / "Downloads" / "Apps é"
        self.request = self.root / "install-request.json"

    def invoke(self, *args):
        ipatool.main(["--ipatool", str(self.tool), *args])

    def fetch(self):
        self.invoke("download", "com.example.app", "--output", str(self.output))

    def test_search_forwards_only_fixed_options_and_returns_public_fields(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=(
            'upstream private diagnostic\n'
            '{"apps":[{"name":"Example App","bundleID":"com.example.app","other":"ignored"}]}\n'
        ))
        self.invoke("search", "--", "--purchase")
        argv, = self.run.call_args.args
        self.assertEqual(argv, [str(self.tool), "search", "--platform", "iphone",
                                "--format", "json", "--", "--purchase"])
        # Upstream must be able to use the console for its masked keyring prompt.
        self.assertIsNone(self.run.call_args.kwargs.get("stdin"))
        self.assertIsNone(self.run.call_args.kwargs.get("stderr"))
        self.assertEqual(self.run.call_args.kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(json.loads(self.stdout.getvalue()), [{"name": "Example App", "bundleID": "com.example.app"}])

    def test_search_failure_does_not_echo_upstream_output(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, stdout="upstream private diagnostic")
        with self.assertRaises(SystemExit) as error:
            self.invoke("search", "Example App")
        self.assertEqual(error.exception.code, 1)
        self.assertIn("ipatool search failed", self.stderr.getvalue())
        self.assertNotIn("private diagnostic", self.stderr.getvalue() + self.stdout.getvalue())

    def test_credential_options_and_login_are_not_supported(self):
        for args in (("auth", "login"), ("search", "Example App", "--password", "private-value")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.invoke(*args)
            self.assertEqual(error.exception.code, 2)
        self.run.assert_not_called()
        self.assertNotIn("private-value", self.stderr.getvalue())

    def test_download_handoff_preserves_upstream_bytes(self):
        payload = b"upstream bytes\x00\xff"

        def upstream(argv, **kwargs):
            self.assertEqual(argv[:-1], [str(self.tool), "download", "--platform", "iphone",
                                        "--bundle-identifier=com.example.app", "--output"])
            self.assertIsNone(kwargs.get("stdin"))
            self.assertIsNone(kwargs.get("stderr"))
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            staged = Path(argv[-1])
            self.assertEqual(staged.parent.parent, self.root)
            self.assertEqual(staged.name, self.output.name)
            self.assertFalse(self.output.exists())
            staged.write_bytes(payload)
            return subprocess.CompletedProcess(argv, 0)

        self.run.side_effect = upstream
        self.fetch()
        self.assertEqual(self.output.read_bytes(), payload)
        self.assertEqual(self.stdout.getvalue().strip(), f"IPA ready for explicit installation: {self.output}")
        self.assertEqual(set(self.root.iterdir()), {self.tool, self.output})

    def test_download_does_not_replace_existing_output(self):
        self.output.write_bytes(b"keep me")
        with self.assertRaises(SystemExit):
            self.fetch()
        self.run.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"keep me")

    def test_download_does_not_publish_partial_or_missing_files(self):
        def upstream(argv, **kwargs):
            if returncode:
                Path(argv[-1]).write_bytes(b"partial")
            return subprocess.CompletedProcess(argv, returncode)

        self.run.side_effect = upstream
        for returncode in (1, 0):
            with self.subTest(returncode=returncode), self.assertRaises(SystemExit) as error:
                self.fetch()
            self.assertEqual(error.exception.code, 1)
            self.assertFalse(self.output.exists())
            self.assertEqual(set(self.root.iterdir()), {self.tool})
        self.assertEqual(self.stdout.getvalue(), "")


    def invoke_store(self, *answers):
        with patch("builtins.input", side_effect=answers), patch.object(ipatool.sys, "stdin", io.StringIO()):
            self.invoke("store", "--output-dir", str(self.downloads),
                        "--install-request", str(self.request))

    def store_upstream(self, *apps):
        def upstream(argv, **kwargs):
            if argv[1] == "search":
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({
                    "apps": [{"name": name, "bundleID": bundle_id} for name, bundle_id in apps],
                }))
            self.assertEqual(argv[1], "download")
            self.assertFalse(self.request.exists())
            Path(argv[-1]).write_bytes(b"original IPA")
            return subprocess.CompletedProcess(argv, 0)

        self.run.side_effect = upstream

    def test_store_downloads_the_indexed_app_and_submits_only_after_confirmation(self):
        self.store_upstream(("First", "example.first"), ("Second\nApp", "example.second"))
        self.invoke_store("Second App", "0", "2", "yes")

        search_call, download_call = self.run.call_args_list
        self.assertEqual(search_call.args[0], [str(self.tool), "search", "--platform", "iphone",
                                               "--format", "json", "--", "Second App"])
        argv, = download_call.args
        self.assertEqual(argv[:-1], [str(self.tool), "download", "--platform", "iphone",
                                     "--bundle-identifier=example.second", "--output"])
        for call in (search_call, download_call):
            self.assertIsNone(call.kwargs.get("stdin"))
            self.assertIsNone(call.kwargs.get("stderr"))
        ipa = self.downloads / "example.second.ipa"
        self.assertEqual(ipa.read_bytes(), b"original IPA")
        self.assertEqual(json.loads(self.request.read_text(encoding="utf-8")), str(ipa))
        self.assertIn("2. Second App (example.second)", self.stdout.getvalue())
        self.assertIn(f"Saved IPA: {ipa}", self.stdout.getvalue())
        self.assertIn("submitted for this run", self.stdout.getvalue())
        self.assertEqual(set(self.root.iterdir()), {self.tool, self.root / "Downloads", self.request})

    def test_store_can_cancel_without_downloading(self):
        self.invoke_store("")
        self.run.assert_not_called()
        self.store_upstream(("Example", "example.app"))
        self.invoke_store("Example", EOFError)
        self.assertEqual(self.run.call_count, 1)
        self.assertFalse(self.downloads.exists())
        self.assertFalse(self.request.exists())

    def test_store_keeps_download_without_explicit_install_confirmation(self):
        self.store_upstream(("Example", "example.app"))
        ipa = self.downloads / "example.app.ipa"
        for answer in ("", "y", KeyboardInterrupt):
            with self.subTest(answer=answer):
                self.invoke_store("Example", "1", answer)
                self.assertEqual(ipa.read_bytes(), b"original IPA")
                self.assertFalse(self.request.exists())
                ipa.unlink()

    def test_store_rejects_bundle_ids_that_are_unsafe_as_windows_filenames(self):
        for bundle_id in ("../escape", "con.example"):
            with self.subTest(bundle_id=bundle_id):
                self.store_upstream(("Example", bundle_id))
                self.run.reset_mock()
                with self.assertRaises(SystemExit) as error:
                    self.invoke_store("Example", "1")
                self.assertEqual(error.exception.code, 1)
                self.assertEqual(self.run.call_count, 1)
                self.assertFalse(self.downloads.exists())
                self.assertFalse(self.request.exists())

    def test_store_session_failure_points_to_direct_upstream_login(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, stdout=(
            '{"error":"failed to get account: failed to get item: The specified item could not be found",'
            '"success":false,"private":"do not echo"}'
        ))
        with self.assertRaises(SystemExit) as error:
            self.invoke_store("Example")
        self.assertEqual(error.exception.code, 1)
        self.assertIn(f"& '{self.tool}' auth login", self.stderr.getvalue())
        self.assertNotIn("do not echo", self.stderr.getvalue())
        self.assertEqual(self.run.call_count, 1)
        self.assertFalse(self.request.exists())

    def test_store_does_not_replace_a_concurrent_install_request(self):
        self.store_upstream(("Example", "example.app"))

        def input_answer(prompt):
            if prompt.startswith("Search"):
                return "Example"
            if prompt.startswith("Choose"):
                return "1"
            self.request.write_text('"/previous.ipa"', encoding="utf-8")
            return "yes"

        with patch("builtins.input", side_effect=input_answer), patch.object(ipatool.sys, "stdin", io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                self.invoke("store", "--output-dir", str(self.downloads),
                            "--install-request", str(self.request))
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(self.request.read_text(encoding="utf-8"), '"/previous.ipa"')
        self.assertEqual((self.downloads / "example.app.ipa").read_bytes(), b"original IPA")
        self.assertEqual(set(self.root.iterdir()), {self.tool, self.root / "Downloads", self.request})


if __name__ == "__main__":
    unittest.main()
