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
            choices = [directory / ipatool.EXE_NAME for directory in (script, app, on_path)]
            for candidate in choices:
                candidate.parent.mkdir()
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


if __name__ == "__main__":
    unittest.main()
