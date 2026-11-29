#!/usr/bin/env python3
"""Exercise the private Windows console without ipatool, Apple, or a phone."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from threading import Thread
import unittest


HERE = Path(__file__).resolve()
# Embedded Windows Python doesn't add the script directory to sys.path.
sys.path.insert(0, str(HERE.parent))
import ipatool_terminal as transport


PROMPTS = {
    "account": b"enter Apple ID (email address or phone number): ",
    "password": b"enter password: ",
    "code": b"enter 2FA code: ",
    "keyring": (rb'enter passphrase to unlock "C:\\users\\A Person\\.ipatool" '
                b"(this is separate from your Apple ID password): "),
    "terms:US:123": b"App Store terms [US/123]. Type ACCEPT to submit, or Enter to cancel: ",
}
ANSWERS = {"account": "fixture@example.invalid", "password": "plain päss 日本 🎈",
           "code": "012345", "keyring": "local passphrase", "terms:US:123": "ACCEPT"}
LONG_NAME = "long\\text 🦊 " * 3500
DIAGNOSTIC = b"not a real credential or account: private diagnostic"


def _console_reader():
    """Match upstream's cooked vs x/term raw Windows console reads."""
    import ctypes as ct
    from ctypes import wintypes as w
    import msvcrt

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    stdin = msvcrt.get_osfhandle(0)
    kernel.GetConsoleMode.argtypes = (w.HANDLE, ct.POINTER(w.DWORD))
    kernel.SetConsoleMode.argtypes = (w.HANDLE, w.DWORD)
    kernel.ReadConsoleW.argtypes = (w.HANDLE, ct.c_void_p, w.DWORD, ct.POINTER(w.DWORD), ct.c_void_p)
    mode = w.DWORD()
    assert kernel.GetConsoleMode(stdin, ct.byref(mode)), "stdin is not a console handle"
    assert mode.value & 2 and not mode.value & 4, "cooked console must not echo"

    def read_answer(kind):
        raw = kind in ("password", "keyring")
        if raw:
            assert kernel.SetConsoleMode(stdin, (mode.value & ~7) | 0x200)  # x/term MakeRaw
        try:
            assert os.write(2, PROMPTS[kind]) == len(PROMPTS[kind])
            buffer = ct.create_unicode_buffer(128)
            count = w.DWORD()
            result = bytearray()
            while True:
                assert kernel.ReadConsoleW(stdin, buffer, len(buffer), ct.byref(count), None)
                assert count.value
                result.extend(ct.string_at(buffer, count.value * 2))
                if result.endswith((b"\r\0", b"\n\0")):
                    break
            if raw:
                os.write(2, b"***\r\n")
            return result.decode("utf-16-le").rstrip("\r\n")
        finally:
            if raw:
                assert kernel.SetConsoleMode(stdin, mode)

    return read_answer


def _fixture(scenario):
    import msvcrt

    assert sys.argv[3:] == ["--format", "json"]
    assert all(answer not in sys.argv and answer not in os.environ.values() for answer in ANSWERS.values())
    msvcrt.setmode(1, os.O_BINARY)
    msvcrt.setmode(2, os.O_BINARY)
    read_answer = _console_reader()

    if scenario != "complete":
        def flood_console():
            with open("CONOUT$", "wb", buffering=0) as console:
                while True:
                    console.write(b"discard this terminal frame\r\n" * 512)

        Thread(target=flood_console, daemon=True).start()
        # The fixture never exits willingly on these paths. The owning job
        # must shut it down before waiting for either capture pipe to drain.
        read_answer("password")
        while True:
            time.sleep(1)

    os.write(1, PROMPTS["password"] + b"\r\n")  # Correct text, wrong stream.
    for message in (
        DIAGNOSTIC,
        b"prefix " + PROMPTS["account"],
        b"\r\n" + PROMPTS["code"],
        PROMPTS["password"] + b"suffix",
        b"\x1b[31m" + PROMPTS["password"] + b"\x1b[0m",
        PROMPTS["password"][:6], PROMPTS["password"][6:],  # Not one upstream write.
        b"x" * 4096 + PROMPTS["password"],  # Too long; its tail is not a new prompt.
    ):
        assert os.write(2, message) == len(message)
    with open("CONOUT$", "wb", buffering=0) as console:
        console.write(PROMPTS["keyring"] + b"\r\n")  # Correct text, terminal only.
    for kind in PROMPTS:
        assert read_answer(kind) == ANSWERS[kind], "incorrect private console input"
    result = json.dumps({"apps": [{"name": LONG_NAME}], "success": True}, ensure_ascii=False).encode("utf-8")
    with os.fdopen(1, "wb") as output:
        output.write(b"\rdownloading 64 KiB\r\x1b[2K\r" + result + b"\r\n")
        output.write(b'\rdownloading 128 KiB {"error":"license required","success":false}\n')
    return 1


def _exercise(scenario):
    asked = []

    def prompt(kind):
        asked.append(kind)
        if scenario == "none":
            return None
        if scenario == "eof":
            raise EOFError
        if scenario == "interrupt":
            raise KeyboardInterrupt
        assert list(PROMPTS)[len(asked) - 1] == kind
        return ANSWERS[kind]

    def run():
        return transport.run(Path(sys.executable),
                             ["-I", "-B", str(HERE), "--fixture", scenario, "--format", "json"], prompt)

    if scenario == "complete":
        assert run() == (1, [{"apps": [{"name": LONG_NAME}], "success": True},
                             {"error": "license required", "success": False}])
        assert asked == list(PROMPTS)
    else:
        expected = KeyboardInterrupt if scenario == "interrupt" else EOFError
        try:
            run()
        except expected:
            assert asked == ["password"]
        else:
            raise AssertionError("cancellation did not propagate")
    return 0


class ParserTests(unittest.TestCase):
    def test_only_exact_complete_prompt_messages(self):
        for kind, text in PROMPTS.items():
            self.assertEqual(transport._prompt_kind(text), kind)
            for malformed in (b"prefix " + text, text + b"suffix", text[:-1], b"\x1b[K" + text,
                              b"\r\n" + text, text + b"\n"):
                self.assertIsNone(transport._prompt_kind(malformed))
        self.assertEqual(transport._prompt_kind(PROMPTS["keyring"].replace(rb'C:\\users\\A Person\\.ipatool',
                                                                       rb'D:\\State\\ipatool')), "keyring")
        self.assertIsNone(transport._prompt_kind(PROMPTS["keyring"].replace(b".ipatool", b"fake.ipatool")))
        self.assertIsNone(transport._prompt_kind(PROMPTS["keyring"].replace(b'"', b"")))
        self.assertIsNone(transport._prompt_kind(PROMPTS["terms:US:123"].replace(b"US", b"../US")))

    def test_records_ignore_progress_text_and_keep_long_json(self):
        record = {"app": LONG_NAME, "escaped": "a\r\nb"}
        raw = json.dumps(record, ensure_ascii=False).encode("utf-8")
        stream = io.BytesIO(b"\rprogress\rdownloading 12 KiB " + raw + b'\nnot JSON\r\x1b[2K{"success":true}')
        records = []
        transport._records(stream, records)
        self.assertEqual(records, [record, {"success": True}])

    def test_answers_cannot_inject_terminal_controls(self):
        self.assertEqual(transport._answer_bytes("päss 🦊"), "päss 🦊\r".encode("utf-8"))
        for text in ("a\nother", "a\r", "a\x1b[31m", "a\x00", "a\x03", "x" * 4096):
            with self.assertRaises(ValueError):
                transport._answer_bytes(text)


@unittest.skipUnless(os.name == "nt", "Windows ConPTY integration")
class ConsoleTests(unittest.TestCase):
    def exercise(self, scenario):
        # A watchdog for transport regressions, with all synthetic output
        # captured so unexpected logging/current-console writes fail the test.
        completed = subprocess.run([sys.executable, "-I", "-B", str(HERE), "--exercise", scenario],
                                   capture_output=True, timeout=12)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode(errors="replace"))
        self.assertEqual((completed.stdout, completed.stderr), (b"", b""))

    def test_private_console_and_lossless_json(self):
        self.exercise("complete")

    def test_cancellation_closes_job_and_drains_terminal(self):
        for scenario in ("none", "eof", "interrupt"):
            with self.subTest(scenario=scenario):
                self.exercise(scenario)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fixture"]:
        raise SystemExit(_fixture(sys.argv[2]))
    if sys.argv[1:2] == ["--exercise"]:
        raise SystemExit(_exercise(sys.argv[2]))
    unittest.main()
