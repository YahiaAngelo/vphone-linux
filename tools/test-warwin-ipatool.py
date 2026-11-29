#!/usr/bin/env python3
"""Test the host IPA handoff without upstream ipatool, an account, or a VM."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import warnings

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


class StoreSetupTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="warwin tool test ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.destination = self.root / "tools/ipatool" / ipatool.EXE_NAME
        self.payload = b"official executable stand-in"
        self.fetch = self.enterContext(patch.object(ipatool, "urlopen"))
        self.enterContext(patch.multiple(
            ipatool, APP=self.root, STORE_EXE_SHA256=hashlib.sha256(self.payload).hexdigest()))
        self.enterContext(patch.object(ipatool, "can_install_store_ipatool", return_value=True))
        self.enterContext(redirect_stdout(io.StringIO()))

    def serve_archive(self, member_name=ipatool.STORE_ARCHIVE_MEMBER, member_type=tarfile.REGTYPE):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as release:
            member = tarfile.TarInfo(member_name)
            member.type = member_type
            if member.isreg():
                member.size = len(self.payload)
                release.addfile(member, io.BytesIO(self.payload))
            else:
                member.linkname = str(self.root / "escaped")
                release.addfile(member)
        data = archive.getvalue()
        self.fetch.return_value = io.BytesIO(data)
        return hashlib.sha256(data).hexdigest()

    def test_store_setup_requires_consent_and_reuses_verified_canonical_tool(self):
        digest = self.serve_archive()
        with patch.object(ipatool, "STORE_ARCHIVE_SHA256", digest), \
                patch("builtins.input", side_effect=["n", "y"]) as answer:
            self.assertIsNone(ipatool.find_store_ipatool(None))
            self.fetch.assert_not_called()
            self.assertEqual(ipatool.find_store_ipatool(None), self.destination)
            self.destination.chmod(0o700)
            self.assertEqual(ipatool.find_store_ipatool(None), self.destination)
            self.assertEqual(answer.call_count, 2)
        self.fetch.assert_called_once_with(ipatool.STORE_URL, timeout=30)
        self.assertEqual(self.destination.read_bytes(), self.payload)
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    def test_store_does_not_use_path_or_overwrite_a_different_existing_tool(self):
        self.destination.parent.mkdir(parents=True)
        self.destination.write_bytes(b"keep existing executable")
        with patch.object(ipatool.os, "get_exec_path") as path, \
                patch("builtins.input") as answer, \
                self.assertRaisesRegex(RuntimeError, "Move the unverified file"):
            ipatool.find_store_ipatool(None)
        path.assert_not_called()
        answer.assert_not_called()
        self.fetch.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), b"keep existing executable")

    def test_archive_hash_must_match_before_parsing(self):
        self.serve_archive()
        with patch.object(ipatool.tarfile, "open") as parse, \
                self.assertRaisesRegex(RuntimeError, "archive did not pass its SHA-256 check"):
            ipatool.install_store_ipatool(self.destination)
        parse.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_archive_must_contain_only_the_expected_regular_file(self):
        for name, kind in (("../escaped", tarfile.REGTYPE), (ipatool.STORE_ARCHIVE_MEMBER, tarfile.SYMTYPE)):
            with self.subTest(name=name, kind=kind):
                digest = self.serve_archive(name, kind)
                with patch.object(ipatool, "STORE_ARCHIVE_SHA256", digest), \
                        self.assertRaisesRegex(RuntimeError, "unexpected layout"):
                    ipatool.install_store_ipatool(self.destination)
                self.assertFalse(self.destination.exists())
                self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_verified_setup_does_not_overwrite_a_concurrent_file(self):
        digest = self.serve_archive()
        self.destination.parent.mkdir(parents=True)
        self.destination.write_bytes(b"concurrent installation")
        with patch.object(ipatool, "STORE_ARCHIVE_SHA256", digest), self.assertRaises(FileExistsError):
            ipatool.install_store_ipatool(self.destination)
        self.assertEqual(self.destination.read_bytes(), b"concurrent installation")
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])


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
        self.private_run = Mock()
        self.credentials = Mock()
        self.credentials.load.return_value = None
        self.hidden = self.enterContext(patch.object(ipatool.getpass, "getpass"))
        self.pause = self.enterContext(patch.object(ipatool, "wait_to_return"))
        self.enterContext(patch.object(ipatool, "store_credentials", return_value=self.credentials))
        self.enterContext(patch.object(ipatool, "STORE_EXE_SHA256", hashlib.sha256(b"").hexdigest()))
        self.enterContext(patch.dict(sys.modules, {"ipatool_terminal": SimpleNamespace(run=self.private_run)}))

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
        side_effect = answers[0] if len(answers) == 1 and callable(answers[0]) else answers
        with patch("builtins.input", side_effect=side_effect) as answer, \
                patch.object(ipatool.sys, "stdin", Mock(**{"isatty.return_value": True})):
            self.invoke("store", "--output-dir", str(self.downloads),
                        "--install-request", str(self.request))
        return answer

    def write_upstream_ipa(self, args):
        self.assertFalse(self.request.exists())
        Path(args[-1]).write_bytes(b"original IPA")
        return 0, [{"success": True, "purchased": False, "output": args[-1]}]

    def store_upstream(self, *apps):
        def upstream(tool, args, prompt):
            if args[:2] == ("auth", "info"):
                return 0, [{"success": True, "email": "private@example.test"}]
            if args[0] == "search":
                return 0, [{"apps": [{"name": name, "bundleID": bundle_id} for name, bundle_id in apps]}]
            self.assertEqual(args[0], "download")
            return self.write_upstream_ipa(args)

        self.private_run.side_effect = upstream

    def commands(self):
        return [call.args[1] for call in self.private_run.call_args_list]

    def test_store_downloads_the_indexed_app_and_submits_only_after_confirmation(self):
        self.store_upstream(("First", "example.first"), ("Second\nApp", "example.second"))
        self.invoke_store("Second App", "0", "2", "yes")

        info, search, download = self.commands()
        self.assertEqual(info, ("auth", "info", "--format", "json"))
        self.assertEqual(search, ("search", "--platform", "iphone", "--format", "json", "--", "Second App"))
        self.assertEqual(download[:-1], ("download", "--platform", "iphone", "--format", "json",
                                         "--bundle-identifier=example.second", "--output"))
        self.assertTrue(all(call.args[0] == self.tool for call in self.private_run.call_args_list))
        self.run.assert_not_called()
        self.hidden.assert_not_called()
        self.assertNotIn("private@example.test", self.stdout.getvalue() + self.stderr.getvalue())
        ipa = self.downloads / "example.second.ipa"
        self.assertEqual(ipa.read_bytes(), b"original IPA")
        self.assertEqual(json.loads(self.request.read_text(encoding="utf-8")), str(ipa))
        self.assertIn("2. Second App (example.second)", self.stdout.getvalue())
        self.assertIn(f"Saved IPA: {ipa}", self.stdout.getvalue())
        self.assertIn("submitted for this run", self.stdout.getvalue())
        self.assertEqual(set(self.root.iterdir()), {self.tool, self.root / "Downloads", self.request})

    def test_store_can_cancel_without_downloading(self):
        self.invoke_store("")
        self.private_run.assert_not_called()
        self.store_upstream(("Example", "example.app"))
        self.invoke_store("Example", EOFError)
        self.assertEqual(self.private_run.call_count, 2)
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
                self.private_run.reset_mock()
                with self.assertRaises(SystemExit) as error:
                    self.invoke_store("Example", "1")
                self.assertEqual(error.exception.code, 1)
                self.assertEqual(self.private_run.call_count, 2)
                self.assertFalse(self.downloads.exists())
                self.assertFalse(self.request.exists())

    def test_store_log_in_when_no_saved_session_and_remember_only_the_local_passphrase(self):
        replies = ("private@example.test", "private-password", "123456", "local-only-passphrase")
        self.hidden.side_effect = replies
        account_missing = ("failed to get account: failed to get item: "
                           "The specified item could not be found in the keyring")
        info_checks = 0

        def upstream(tool, args, prompt):
            nonlocal info_checks
            if args[:2] == ("auth", "info"):
                info_checks += 1
                if info_checks == 1:
                    return 1, [{"success": False, "error": account_missing}]
                self.credentials.save.assert_not_called()
                self.assertEqual(prompt("keyring"), replies[-1])
                return 0, [{"success": True, "email": replies[0]}]
            if args[:2] == ("auth", "login"):
                self.assertEqual(tuple(prompt(kind) for kind in ("account", "password", "code", "keyring")), replies)
                return 0, [{"success": True, "email": replies[0]}]
            self.assertEqual(prompt("keyring"), replies[-1])
            if args[0] == "search":
                return 0, [{"apps": [{"name": "Example", "bundleID": "example.app"}]}]
            return self.write_upstream_ipa(args)

        self.private_run.side_effect = upstream
        self.invoke_store("Example", "yes", "yes", "1", "")
        self.assertEqual([args[:2] for args in self.commands()[:3]],
                         [("auth", "info"), ("auth", "login"), ("auth", "info")])
        self.credentials.save.assert_called_once_with(replies[-1])
        for secret in replies:
            self.assertNotIn(secret, self.stdout.getvalue() + self.stderr.getvalue() + repr(self.commands()))
        self.assertEqual(self.hidden.call_count, 4)
        self.assertFalse(self.request.exists())

    def test_store_reuses_local_passphrase_without_saving_if_not_opted_in(self):
        self.hidden.return_value = "local-only-passphrase"

        def upstream(tool, args, prompt):
            self.assertEqual(prompt("keyring"), "local-only-passphrase")
            if args[:2] == ("auth", "info"):
                return 0, [{"success": True}]
            if args[0] == "search":
                return 0, [{"apps": [{"name": "Example", "bundleID": "example.app"}]}]
            return self.write_upstream_ipa(args)

        self.private_run.side_effect = upstream
        self.invoke_store("Example", "", "1", "")
        self.hidden.assert_called_once()
        self.credentials.save.assert_not_called()
        self.assertFalse(self.request.exists())

    def test_store_retries_verified_keyring_error_manually_without_deleting_saved_value(self):
        self.credentials.load.return_value = "stale-passphrase"
        self.hidden.return_value = "local-only-passphrase"
        unlock_error = "failed to get account: failed to get item: aes.KeyUnwrap(): integrity check failed."

        def upstream(tool, args, prompt):
            if args[:2] == ("auth", "info"):
                if prompt("keyring") == "stale-passphrase":
                    return 1, [{"success": False, "error": unlock_error}]
                return 0, [{"success": True}]
            return 0, [{"apps": []}]

        self.private_run.side_effect = upstream
        self.invoke_store("Example", "n", "")
        self.assertEqual(self.commands()[:2], [("auth", "info", "--format", "json")] * 2)
        self.hidden.assert_called_once()
        self.credentials.forget.assert_not_called()
        self.credentials.save.assert_not_called()
        self.assertIn("remembered passphrase did not unlock", self.stdout.getvalue())

    def test_store_uses_a_valid_remembered_passphrase_without_resaving_it(self):
        self.credentials.load.return_value = "remembered-passphrase"

        def upstream(tool, args, prompt):
            self.assertEqual(prompt("keyring"), "remembered-passphrase")
            if args[:2] == ("auth", "info"):
                return 0, [{"success": True}]
            return 0, [{"apps": []}]

        self.private_run.side_effect = upstream
        self.invoke_store("Example", "")
        self.assertEqual(len(self.commands()), 2)
        self.hidden.assert_not_called()
        self.credentials.save.assert_not_called()
        self.credentials.forget.assert_not_called()

    def test_store_unknown_session_error_does_not_sign_in_or_remove_credentials(self):
        self.credentials.load.return_value = "remembered-passphrase"
        self.private_run.return_value = (1, [{"success": False, "error": "unable to read file: private diagnostic"}])
        with self.assertRaises(SystemExit) as error:
            self.invoke_store("Example")
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(self.commands(), [("auth", "info", "--format", "json")])
        self.assertIn("/forget", self.stderr.getvalue())
        self.assertNotIn("private diagnostic", self.stderr.getvalue())
        self.hidden.assert_not_called()
        self.credentials.forget.assert_not_called()
        self.credentials.save.assert_not_called()
        self.pause.assert_called_once()

    def test_store_failed_login_cannot_save_a_new_passphrase(self):
        self.hidden.return_value = "unverified-passphrase"

        def upstream(tool, args, prompt):
            if args[:2] == ("auth", "info"):
                return 1, [{"success": False, "error": ipatool.ACCOUNT_MISSING}]
            self.assertEqual(prompt("keyring"), "unverified-passphrase")
            return 1, [{"success": False, "error": "network failure: private diagnostic"}]

        self.private_run.side_effect = upstream
        with self.assertRaises(SystemExit):
            self.invoke_store("Example", "yes")
        self.assertIn("sign-in did not complete", self.stderr.getvalue())
        self.credentials.save.assert_not_called()
        self.credentials.forget.assert_not_called()
        self.assertNotIn("private diagnostic", self.stderr.getvalue())

    def test_store_can_forget_without_starting_ipatool(self):
        self.invoke_store("/forget")
        self.credentials.forget.assert_called_once_with()
        self.credentials.load.assert_not_called()
        self.private_run.assert_not_called()
        self.assertIn("not signed out", self.stdout.getvalue())

    def set_license_response(self, pricing, *, refusal=None):
        steps = []

        def upstream(tool, args, prompt):
            steps.append(args[0])
            if args[:2] == ("auth", "info"):
                return 0, [{"success": True, "name": "private name"}]
            if args[0] == "search":
                return 0, [{"apps": [{"name": "Example", "bundleID": "example.app", **pricing}]}]
            if args[0] == "purchase":
                if refusal is not None:
                    return 1, [{"success": False, "error": refusal,
                                "metadata": {"Headers": {"Set-Cookie": "private_cookie"}}}]
                return 0, [{"success": True, "alreadyOwned": False}]
            if steps.count("download") == 1:
                return 1, [{"success": False, "error": "license is required", "metadata": "private name"}]
            return self.write_upstream_ipa(args)

        self.private_run.side_effect = upstream
        return steps

    def test_store_license_required_for_paid_or_unknown_apps_points_to_apples_store_not_signin(self):
        for pricing in ({"price": 1.99}, {}, {"price": False}, {"price": "0"}):
            with self.subTest(pricing=pricing):
                steps = self.set_license_response(pricing)
                with self.assertRaises(SystemExit):
                    self.invoke_store("Example", "1")
                self.assertEqual(steps, ["auth", "search", "download"])
        message = self.stderr.getvalue()
        self.assertIn("requires an App Store license", message)
        self.assertIn("same Apple Account", message)
        self.assertIn("tap Get if it is free", message)
        self.assertNotIn("sign-in", message.lower())
        self.assertNotIn("private name", self.stdout.getvalue() + message)
        self.assertFalse(self.request.exists())
        self.hidden.assert_not_called()

    def test_store_declines_free_license_by_default(self):
        steps = self.set_license_response({"price": 0})
        with self.assertRaises(SystemExit):
            self.invoke_store("Example", "1", "")
        self.assertEqual(steps, ["auth", "search", "download"])
        self.assertIn("another Apple device", self.stderr.getvalue())
        self.assertFalse(self.request.exists())
        self.hidden.assert_not_called()

    def test_store_gets_free_license_by_exact_bundle_only_with_consent_then_downloads(self):
        steps = self.set_license_response({"price": 0.0})
        answer = self.invoke_store("Example", "1", "yes", "")
        self.assertIn("Get a free license and download?", answer.call_args_list[2].args[0])
        self.assertEqual(steps, ["auth", "search", "download", "purchase", "download"])
        purchase = self.commands()[3]
        self.assertEqual(purchase, ("purchase", "--platform", "iphone", "--format", "json",
                                    "--bundle-identifier=example.app"))
        self.assertNotIn("--purchase", self.commands()[4])
        self.assertEqual((self.downloads / "example.app.ipa").read_bytes(), b"original IPA")
        self.assertFalse(self.request.exists())
        self.pause.assert_called_once_with()
        self.hidden.assert_not_called()
        self.credentials.save.assert_not_called()

    def test_store_refused_free_license_does_not_redownload_or_suggest_signin(self):
        cases = [
            ("purchasing paid apps is not supported", "STORE-PAID:"),
            ("failed to purchase item with param 'STDQ': Account Not In This Store", "STORE-REGION:"),
            ("store request: unsupported import dyld_lazy_load; recent=[AMSOpenURL]", "STORE-REVIEW:"),
            ("failed to purchase item with param 'GAME': subscription required", "STORE-SUBSCRIPTION:"),
            ("https://example.invalid/private_token", "STORE-UNKNOWN:"),
        ]
        for error, code in cases:
            with self.subTest(code=code):
                self.stderr.truncate(0)
                self.stderr.seek(0)
                steps = self.set_license_response({"price": 0}, refusal=error)
                with self.assertRaises(SystemExit):
                    self.invoke_store("Example", "1", "yes")
                self.assertEqual(steps, ["auth", "search", "download", "purchase"])
                message = self.stderr.getvalue()
                self.assertIn(code, message)
                self.assertIn("No free license was confirmed", message)
                self.assertNotIn("private_", message)
                self.assertNotIn("sign-in", message)
                self.assertFalse(self.request.exists())
        self.hidden.assert_not_called()

    def test_store_terms_requires_explicit_acceptance_before_download(self):
        for consent, sent in (("", ""), ("yes", ""), ("ACCEPT", "ACCEPT")):
            with self.subTest(consent=consent), patch.object(ipatool, "APP", self.root):
                preview = self.root / "tools/ipatool" / ipatool.STORE_TERMS_EXE
                preview.parent.mkdir(parents=True, exist_ok=True)
                preview.write_bytes(b"verified preview fixture")
                steps = self.set_license_response({"price": 0})
                upstream = self.private_run.side_effect

                def request_terms(tool, args, prompt):
                    self.assertEqual(tool, preview)
                    if args[0] == "purchase":
                        self.assertEqual(prompt("terms:US:123"), sent)
                        if not sent:
                            steps.append("purchase")
                            return 1, [{"success": False, "error": "failed to accept App Store terms: "
                                                                "App Store terms were not accepted"}]
                    return upstream(tool, args, prompt)

                self.private_run.side_effect = request_terms
                answers = ("Example", "1", "yes", consent, "") if sent else ("Example", "1", "yes", consent)
                with patch.object(ipatool, "STORE_TERMS_SHA256", hashlib.sha256(preview.read_bytes()).hexdigest()), \
                        patch("builtins.input", side_effect=answers) as answer, \
                        patch.object(ipatool.sys, "stdin", Mock(**{"isatty.return_value": True})):
                    args = ["store", "--output-dir", str(self.downloads), "--install-request", str(self.request)]
                    if sent:
                        ipatool.main(args)
                    else:
                        with self.assertRaises(SystemExit):
                            ipatool.main(args)
                        self.assertIn("STORE-TERMS:", self.stderr.getvalue())
                self.assertIn("submit acceptance to Apple", answer.call_args_list[3].args[0])
                self.assertIn(ipatool.APPLE_TERMS_INDEX, self.stdout.getvalue())
                self.assertEqual(steps, ["auth", "search", "download", "purchase"] + (["download"] if sent else []))
                self.assertEqual((self.downloads / "example.app.ipa").is_file(), bool(sent))
                self.assertFalse(self.request.exists())

    def test_store_rejects_terms_prompt_outside_purchase(self):
        def unexpected(_, args, prompt):
            if args[0] == "search":
                prompt("terms:US:123")
            return 0, [{"success": True}]

        self.private_run.side_effect = unexpected
        with self.assertRaises(SystemExit):
            self.invoke_store("Example")
        self.assertIn("unexpectedly requested App Store terms acceptance", self.stderr.getvalue())
        self.assertNotIn(ipatool.APPLE_TERMS_INDEX, self.stdout.getvalue())

    def test_store_rejects_unverified_preview_before_starting_it(self):
        preview = self.root / "tools/ipatool" / ipatool.STORE_TERMS_EXE
        preview.parent.mkdir(parents=True)
        preview.write_bytes(b"unknown executable")
        with patch.object(ipatool, "APP", self.root), self.assertRaisesRegex(RuntimeError, "SHA-256"):
            ipatool.find_store_ipatool(None)
        self.private_run.assert_not_called()

    def test_store_never_prompts_for_an_apple_password_outside_login(self):
        def upstream(tool, args, prompt):
            self.assertEqual(args[:2], ("auth", "info"))
            prompt("password")

        self.private_run.side_effect = upstream
        with self.assertRaises(SystemExit):
            self.invoke_store("Example")
        self.assertIn("unexpectedly requested Apple Account credentials", self.stderr.getvalue())
        self.hidden.assert_not_called()

    def test_hidden_input_refuses_noninteractive_stdin(self):
        with patch.object(ipatool.sys, "stdin", io.StringIO()), \
                self.assertRaisesRegex(RuntimeError, "requires an interactive terminal"):
            ipatool.hidden_input("Password: ")
        self.hidden.assert_not_called()

    def test_hidden_input_refuses_getpass_echo_fallback(self):
        def warn(label):
            warnings.warn("could not hide input", ipatool.getpass.GetPassWarning)
            self.fail("getpass echo fallback was not stopped")

        self.hidden.side_effect = warn
        with patch.object(ipatool.sys, "stdin", Mock(**{"isatty.return_value": True})), \
                self.assertRaisesRegex(RuntimeError, "Hidden input is unavailable"):
            ipatool.hidden_input("Password: ")

    def test_store_does_not_replace_a_concurrent_install_request(self):
        self.store_upstream(("Example", "example.app"))

        def input_answer(prompt):
            if prompt.startswith("Search"):
                return "Example"
            if prompt.startswith("Choose"):
                return "1"
            self.request.write_text('"/previous.ipa"', encoding="utf-8")
            return "yes"

        with self.assertRaises(SystemExit) as error:
            self.invoke_store(input_answer)
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(self.request.read_text(encoding="utf-8"), '"/previous.ipa"')
        self.assertEqual((self.downloads / "example.app.ipa").read_bytes(), b"original IPA")
        self.assertEqual(set(self.root.iterdir()), {self.tool, self.root / "Downloads", self.request})


if __name__ == "__main__":
    unittest.main()
