"""Loaded into lldb by 'vphone debug': the phone's libraries, without their files.

lldb off macOS knows the list of loaded libraries but drops those it has no file for.
This loads the debugged program at its address, so its symbols and breakpoints work,
and adds: vimages [TEXT], vbt [all], vwhere ADDRESS.
"""
import bisect
import json
import os
import shlex

import lldb

source = []         # the file it comes from
images = []         # (address, end, path), sorted


def refresh():
    """The list 'vphone debug' keeps from the debug connection."""
    try:
        with open(source[0]) as f:
            images[:] = [(start, start + size, path) for start, size, path in json.load(f)]
    except (IndexError, OSError, ValueError):
        pass
    return len(images)


def where(address):
    n = bisect.bisect_right(images, (address, float("inf"), "")) - 1
    if n >= 0 and address < images[n][1]:
        return f"{os.path.basename(images[n][2])} + {address - images[n][0]:#x}"
    return None


def load_program(debugger, path):
    """Put our copy of the program where the phone has it."""
    target = debugger.GetSelectedTarget()
    name = os.path.basename(path)
    base = next((i[0] for i in images if os.path.basename(i[2]) == name), None)
    if base is None:
        return False
    if any(m.GetFileSpec().GetFilename() == name and
           m.GetObjectFileHeaderAddress().GetLoadAddress(target) == base for m in target.modules):
        return True             # lldb placed it itself
    module = target.AddModule(path, None, None)
    if not module.IsValid():
        return False
    text = module.FindSection("__TEXT")
    return target.SetModuleLoadAddress(module, base - text.GetFileAddress()).Success()


def vimages(debugger, command, result, _):
    refresh()
    for start, _end, path in images:
        if command.strip().lower() in path.lower():
            result.AppendMessage(f"{start:#014x}  {path}")


def vbt(debugger, command, result, _):
    refresh()
    process = debugger.GetSelectedTarget().GetProcess()
    threads = list(process) if command.strip() == "all" else [process.GetSelectedThread()]
    for t in threads:
        result.AppendMessage(f"thread #{t.GetIndexID()} {t.GetName() or t.GetQueueName() or ''}")
        for f in t:
            pc = f.GetPC()
            known = f.GetFunctionName()
            line = f.GetLineEntry()
            at = f" at {line.GetFileSpec().GetFilename()}:{line.GetLine()}" if line.IsValid() else ""
            result.AppendMessage(f"  {f.GetFrameID():>3} {pc:#014x}  {known + at if known else where(pc) or '?'}")


def vwhere(debugger, command, result, _):
    refresh()
    try:
        result.AppendMessage(where(int(command, 0)) or "in no library")
    except ValueError:
        result.SetError("usage: vwhere ADDRESS")


def vprogram(debugger, command, result, _):
    source[:], program = shlex.split(command)[:1], (shlex.split(command) + [""])[1]
    n = refresh()
    ok = load_program(debugger, program) if program else True
    result.AppendMessage(f"{n} libraries in the process (vimages, vbt, vwhere)"
                         + ("" if ok else "; its own binary could not be placed"))


def __lldb_init_module(debugger, _):
    for name in ("vimages", "vbt", "vwhere", "vprogram"):
        debugger.HandleCommand(f"command script add -o -f {__name__}.{name} {name}")
