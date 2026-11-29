"""Run a verified ipatool build with a private Windows console for its stdin."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
from threading import Thread
from typing import BinaryIO
from uuid import uuid4


_PROMPTS = {
    b"enter Apple ID (email address or phone number): ": "account",
    b"enter password: ": "password",
    b"enter 2FA code: ": "code",
}
# The file backend quotes the state directory with Go's %q. Its basename is
# .ipatool (legacy) or ipatool (XDG); neither the path nor stderr leaves here.
_KEYRING_PROMPT = re.compile(
    rb'enter passphrase to unlock "(?:\.ipatool|(?:[^"\\\x00-\x1f\x7f]'
    rb'|\\(?:[\\"abfnrtv]|x[0-9a-f]{2}|u[0-9a-f]{4}|U[0-9a-f]{8}))*'
    rb'\\\\\.?ipatool)" \(this is separate from your Apple ID password\): '
)
_TERMS_PROMPT = re.compile(
    rb"App Store terms \[([A-Z]{2})/([1-9][0-9]{0,19})\]\. Type ACCEPT to submit, or Enter to cancel: "
)
_MAX_PROMPT = 4096
_CHUNK = 8192
_PROXY_ERROR = 125  # v2.8.1 Execute returns only 0 or 1


def _prompt_kind(message: bytes) -> str | None:
    if len(message) > _MAX_PROMPT:
        return None
    if message.startswith(b"enter passphrase to unlock ") and _KEYRING_PROMPT.fullmatch(message):
        return "keyring"
    if message.startswith(b"App Store terms [") and (terms := _TERMS_PROMPT.fullmatch(message)):
        return "terms:" + ":".join(part.decode("ascii") for part in terms.groups())
    return _PROMPTS.get(message)


def _read_prompt_kinds(handle: int) -> Iterator[str]:
    # v2.8.1 writes each entire prompt in one WriteFile call. A message-mode
    # pipe lets us require an exact write: no partial prefixes, suffixes,
    # terminal controls, or lines extracted out of diagnostics.
    oversized = False
    while True:
        try:
            data, status = _winapi.ReadFile(handle, _MAX_PROMPT)
        except OSError as exc:
            if exc.winerror == _winapi.ERROR_BROKEN_PIPE:
                return
            raise
        if status == _winapi.ERROR_MORE_DATA:
            oversized = True
            continue
        if not oversized and (kind := _prompt_kind(data)) is not None:
            yield kind
        oversized = False


def _records(stream: BinaryIO, records: list[dict]) -> None:
    def append(line):
        line = line.lstrip(b" \t")
        if line.startswith(b"\x1b[2K"):  # Optional progress-line clear.
            line = line[4:].lstrip(b" \t")
        # Interactive download progress writes CR-delimited frames to stdout;
        # a log record can immediately follow a frame, e.g. on download error.
        if line.startswith(b"downloading ") or b" downloading " in line[:40]:
            start = line.find(b"{")
            if start < 0:
                return
            line = line[start:]
        if not line.startswith(b"{"):
            return
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            return
        if isinstance(record, dict):
            records.append(record)

    pending = bytearray()
    while chunk := stream.read(_CHUNK):
        lines = chunk.replace(b"\r", b"\n").split(b"\n")
        pending.extend(lines[0])
        if len(lines) > 1:
            append(pending)
            for line in lines[1:-1]:
                append(line)
            pending = bytearray(lines[-1])
    if pending:
        append(pending)


def _answer_bytes(answer: str | None) -> bytes:
    if answer is None:
        raise EOFError
    if answer and not answer.isprintable():
        raise ValueError("The App Store answer must be printable text on one line.")
    data = answer.encode("utf-8")
    if len(data) >= 4096:
        raise ValueError("The App Store answer is too long for the private console.")
    return data + b"\r"


if os.name == "nt":
    import _winapi
    import ctypes as ct
    from ctypes import wintypes as w
    import msvcrt

    class _Coord(ct.Structure):
        _fields_ = [("X", ct.c_short), ("Y", ct.c_short)]

    class _StartupInfo(ct.Structure):
        _fields_ = [
            ("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR),
            ("lpTitle", w.LPWSTR), ("dwX", w.DWORD), ("dwY", w.DWORD),
            ("dwXSize", w.DWORD), ("dwYSize", w.DWORD), ("dwXCountChars", w.DWORD),
            ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD), ("dwFlags", w.DWORD),
            ("wShowWindow", w.WORD), ("cbReserved2", w.WORD), ("lpReserved2", ct.c_void_p),
            ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE), ("hStdError", w.HANDLE),
        ]

    class _StartupInfoEx(ct.Structure):
        _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", ct.c_void_p)]

    class _ProcessInfo(ct.Structure):
        _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE),
                    ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]

    class _JobBasicLimits(ct.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ct.c_longlong), ("PerJobUserTimeLimit", ct.c_longlong),
            ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ct.c_size_t),
            ("MaximumWorkingSetSize", ct.c_size_t), ("ActiveProcessLimit", w.DWORD),
            ("Affinity", ct.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD),
        ]

    class _JobLimits(ct.Structure):
        _fields_ = [("BasicLimitInformation", _JobBasicLimits), ("IoInfo", ct.c_ulonglong * 6),
                    ("ProcessMemoryLimit", ct.c_size_t), ("JobMemoryLimit", ct.c_size_t),
                    ("PeakProcessMemoryUsed", ct.c_size_t), ("PeakJobMemoryUsed", ct.c_size_t)]

    _kernel32 = ct.WinDLL("kernel32", use_last_error=True)

    def _bind(name, result, *params):
        fn = getattr(_kernel32, name)
        fn.restype = result
        fn.argtypes = params
        return fn

    _create_console = _bind("CreatePseudoConsole", ct.c_long, _Coord, w.HANDLE, w.HANDLE,
                            w.DWORD, ct.POINTER(w.HANDLE))
    _close_console = _bind("ClosePseudoConsole", None, w.HANDLE)
    _init_attributes = _bind("InitializeProcThreadAttributeList", w.BOOL, ct.c_void_p,
                             w.DWORD, w.DWORD, ct.POINTER(ct.c_size_t))
    _update_attribute = _bind("UpdateProcThreadAttribute", w.BOOL, ct.c_void_p, w.DWORD,
                              ct.c_size_t, ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_void_p)
    _delete_attributes = _bind("DeleteProcThreadAttributeList", None, ct.c_void_p)
    _create_process = _bind("CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, ct.c_void_p,
                            ct.c_void_p, w.BOOL, w.DWORD, ct.c_void_p, w.LPCWSTR,
                            ct.POINTER(_StartupInfoEx), ct.POINTER(_ProcessInfo))
    _create_job = _bind("CreateJobObjectW", w.HANDLE, ct.c_void_p, w.LPCWSTR)
    _set_job = _bind("SetInformationJobObject", w.BOOL, w.HANDLE, ct.c_int, ct.c_void_p, w.DWORD)
    _terminate_job = _bind("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
    _get_mode = _bind("GetConsoleMode", w.BOOL, w.HANDLE, ct.POINTER(w.DWORD))
    _set_mode = _bind("SetConsoleMode", w.BOOL, w.HANDLE, w.DWORD)


def _require(result) -> None:
    if not result:
        raise ct.WinError(ct.get_last_error())


def _handle(stream: BinaryIO) -> int:
    return msvcrt.get_osfhandle(stream.fileno())


def _pipe(stack: ExitStack) -> tuple[BinaryIO, BinaryIO]:
    reader, writer = os.pipe()
    return (stack.enter_context(os.fdopen(reader, "rb", buffering=0)),
            stack.enter_context(os.fdopen(writer, "wb", buffering=0)))


def _stderr_pipe(stack: ExitStack) -> tuple[int, BinaryIO]:
    name = rf"\\.\pipe\Warwin-ipatool-{uuid4().hex}"
    reader = _winapi.CreateNamedPipe(
        name, _winapi.PIPE_ACCESS_INBOUND | _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE,
        _winapi.PIPE_TYPE_MESSAGE | _winapi.PIPE_READMODE_MESSAGE | 0x8,  # PIPE_REJECT_REMOTE_CLIENTS
        1, 0, _CHUNK, 0, _winapi.NULL,
    )
    stack.callback(_winapi.CloseHandle, reader)
    # The client connects before the server waits: ConnectNamedPipe then
    # reports ERROR_PIPE_CONNECTED, which is a successful connection.
    writer = _winapi.CreateFile(name, _winapi.GENERIC_WRITE, 0, _winapi.NULL,
                                _winapi.OPEN_EXISTING, 0, _winapi.NULL)
    output = stack.enter_context(os.fdopen(msvcrt.open_osfhandle(writer, os.O_WRONLY | os.O_BINARY),
                                          "wb", buffering=0))
    try:
        _winapi.ConnectNamedPipe(reader)
    except OSError as exc:
        if exc.winerror != _winapi.ERROR_PIPE_CONNECTED:
            raise
    return reader, output


@contextmanager
def _process(console, stdout, stderr, argv):
    # Only the two capture writers are inherited. The console itself supplies
    # stdin to the proxy, and the job owns both it and its child from creation.
    writers = (w.HANDLE * 2)(_handle(stdout), _handle(stderr))
    for writer in writers:
        os.set_handle_inheritable(writer, True)
    with ExitStack() as stack:
        job = _create_job(None, None)
        _require(job)
        stack.callback(_winapi.CloseHandle, job)
        limits = _JobLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _require(_set_job(job, 9, ct.byref(limits), ct.sizeof(limits)))  # JobObjectExtendedLimitInformation
        jobs = (w.HANDLE * 1)(job)

        needed = ct.c_size_t()
        _init_attributes(None, 3, 0, ct.byref(needed))
        attributes = ct.create_string_buffer(needed.value)
        _require(_init_attributes(attributes, 3, 0, ct.byref(needed)))
        try:
            _require(_update_attribute(attributes, 0, 0x20016, console, ct.sizeof(console), None, None))  # PSEUDOCONSOLE
            _require(_update_attribute(attributes, 0, 0x20002, writers, ct.sizeof(writers), None, None))  # HANDLE_LIST
            _require(_update_attribute(attributes, 0, 0x2000D, jobs, ct.sizeof(jobs), None, None))  # JOB_LIST
            startup = _StartupInfoEx()
            startup.StartupInfo.cb = ct.sizeof(startup)
            startup.lpAttributeList = ct.addressof(attributes)
            exe = sys.executable
            command = ct.create_unicode_buffer(subprocess.list2cmdline([
                exe, "-I", "-B", str(Path(__file__).resolve()), "--console-child",
                *(str(writer) for writer in writers), *argv,
            ]))
            info = _ProcessInfo()
            _require(_create_process(exe, command, None, None, True, 0x80000, None, None,
                                     ct.byref(startup), ct.byref(info)))  # EXTENDED_STARTUPINFO_PRESENT
            stack.callback(_winapi.CloseHandle, info.hProcess)
            _winapi.CloseHandle(info.hThread)
        finally:
            _delete_attributes(attributes)
        try:
            yield info.hProcess
        finally:
            # Kill both processes before joining pipe readers, even if upstream
            # is blocked on console input or still writing to captured streams.
            if _terminate_job(job, _PROXY_ERROR):
                _winapi.WaitForSingleObject(info.hProcess, _winapi.INFINITE)


def _console_child(stdout_handle: str, stderr_handle: str, *argv: str) -> int:
    """Proxy inside ConPTY: preserve console stdin, redirect only output."""
    stage = "console input"
    try:
        # HANDLE_LIST whitelists the capture writers; no parent stdin is inherited.
        # Open the new pseudoconsole's input explicitly.
        handle = _winapi.CreateFile("CONIN$", _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 3,
                                    _winapi.NULL, _winapi.OPEN_EXISTING, 0, _winapi.NULL)
        with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY),
                       "rb", buffering=0) as stdin:
            mode = w.DWORD()
            _require(_get_mode(handle, ct.byref(mode)))
            _require(_set_mode(handle, mode.value & ~0x4))  # Don't echo even cooked input.
            stage = "console output"
            with ExitStack() as stack:
                stdout, stderr = (
                    stack.enter_context(os.fdopen(msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_BINARY),
                                                  "wb", buffering=0))
                    for handle in (stdout_handle, stderr_handle)
                )
                stage = "start executable"
                child = subprocess.Popen(argv, executable=argv[0], stdin=stdin, stdout=stdout, stderr=stderr)
        stage = "wait for executable"
        return child.wait()
    except (OSError, RuntimeError, ValueError) as exc:
        # No argv, paths, or raw exception messages are emitted.
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        try:
            stdout = int(stdout_handle)
            _winapi.WriteFile(stdout, json.dumps({"proxyStage": stage, "code": code}).encode() + b"\n")
        except OSError:
            pass
        return _PROXY_ERROR


def _drain(stream: BinaryIO) -> None:
    # Never interpret terminal output (including echoes or diagnostic frames).
    with stream:
        try:
            while stream.read(_CHUNK):
                pass
        except OSError:
            pass


def _wait_for_readers(events: Queue, console_input: BinaryIO, prompt: Callable[[str], str | None]) -> None:
    readers = 2
    while readers:
        try:
            event, value = events.get(timeout=0.1)  # Ctrl+C interruptible on Windows.
        except Empty:
            continue
        if event == "done":
            readers -= 1
        elif event == "failed":
            raise OSError("Could not read ipatool's private output.")
        else:
            reply = _answer_bytes(prompt(value))
            if console_input.write(reply) != len(reply):
                raise OSError("Could not write to ipatool's private console.")
            del reply


def run(tool: Path, args: Sequence[str], prompt: Callable[[str], str | None]) -> tuple[int, list[dict]]:
    """Return JSON object records; pass only a trusted prompt kind to the caller.

    The caller must not print raw records (they can contain account metadata).
    Supply non-secret arguments only. Returning None from the callback cancels,
    as do EOFError and KeyboardInterrupt.
    """
    if os.name != "nt":
        raise OSError("ipatool's private console requires Windows.")
    records: list[dict] = []
    events: Queue = Queue()

    def read_records():
        try:
            _records(out, records)
        except OSError:
            events.put(("failed", None))
        finally:
            events.put(("done", None))

    def read_prompts():
        try:
            for kind in _read_prompt_kinds(err):
                events.put(("prompt", kind))
        except OSError:
            events.put(("failed", None))
        finally:
            events.put(("done", None))

    def join_started(thread):
        if thread.ident is not None:
            thread.join()

    with ExitStack() as stack:
        console_read, input_writer = _pipe(stack)
        terminal, console_write = _pipe(stack)
        out, out_writer = _pipe(stack)
        err, err_writer = _stderr_pipe(stack)
        console = w.HANDLE()
        result = _create_console(_Coord(80, 25), _handle(console_read), _handle(console_write), 0, ct.byref(console))
        if result < 0:
            raise OSError(f"Could not create ipatool's private console (0x{result & 0xffffffff:08x}).")
        drain = Thread(target=_drain, args=(terminal,), daemon=True)

        def close_console():
            input_writer.close()
            console_read.close()
            console_write.close()
            if drain.ident is None:
                terminal.close()
            # Older Windows can block here while writing its final VT frame.
            _close_console(console)
            join_started(drain)

        stack.callback(close_console)
        drain.start()
        stdout_reader = Thread(target=read_records, daemon=True)
        stderr_reader = Thread(target=read_prompts, daemon=True)
        stack.callback(join_started, stdout_reader)
        stack.callback(join_started, stderr_reader)
        with _process(console, out_writer, err_writer, [str(tool.absolute()), *args]) as process:
            console_read.close()
            console_write.close()
            out_writer.close()
            err_writer.close()
            stdout_reader.start()
            stderr_reader.start()
            _wait_for_readers(events, input_writer, prompt)
            while _winapi.WaitForSingleObject(process, 100) == _winapi.WAIT_TIMEOUT:
                pass
            status = _winapi.GetExitCodeProcess(process)
    if status == _PROXY_ERROR:
        detail = next((r for r in records if r.get("proxyStage") in
                      ("console input", "console output", "start executable", "wait for executable")), {})
        stage = detail.get("proxyStage", "unknown stage")
        code = detail.get("code")
        raise OSError(f"Could not start ipatool in its private console ({stage}, code {code if type(code) is int else 'unknown'}).")
    return status, records


if __name__ == "__main__" and sys.argv[1:2] == ["--console-child"]:
    raise SystemExit(_console_child(*sys.argv[2:]))
