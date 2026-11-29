"""Update user-level Warwin MCP entries without reformatting their surrounding configs."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from urllib.parse import urlsplit

CLIENTS = ("claude", "codex", "omp", "opencode")
SCRIPT = Path(__file__).with_name("warwin-mcp.py").resolve()
JSON_TOKEN = re.compile(r'\s+|//[^\r\n]*|/\*[\s\S]*?\*/|"(?:[^"\\]|\\.)*"|[{}\[\]:,]|[^\s{}\[\]:,"/]+')
TOML_STRING_OR_COMMENT = re.compile(r'''"""(?:\\[\s\S]|(?!""")[\s\S])*?""""{0,2}|'''
                                    r"'''[\s\S]*?'''\'{0,2}|'[^'\n]*'|\"(?:\\.|[^\"\\\n])*\"|\#[^\r\n]*")
TOML_KEY = r'''(?:[\w-]+|"(?:\\.|[^"\\])*"|'[^']*')'''
TOML_HEADER = re.compile(rf"^[ \t]*\[(\[?)[ \t]*({TOML_KEY}(?:[ \t]*\.[ \t]*{TOML_KEY})*)"
                         rf"[ \t]*\]\]?[ \t]*(?:\#.*)?\r?$", re.M)


class JsonSpans:
    """Index object values and separators in JSON or JSONC; edits can splice one member."""

    def __init__(self, text):
        self.text = text
        self.tokens = []
        at = 0
        while at < len(text):
            match = JSON_TOKEN.match(text, at)
            if match is None:
                raise ValueError(f"invalid JSON/JSONC token at offset {at}")
            token = match[0]
            if not (token[0].isspace() or token.startswith("/")):
                self.tokens.append((token, at, match.end()))
            at = match.end()
        self.tokens.append(("", len(text), len(text)))
        self.i = 0
        self.objects = {}
        self.data = self.value(())
        if self.peek() or not isinstance(self.data, dict):
            raise ValueError("expected one configuration object")

    def peek(self):
        return self.tokens[self.i][0]

    def take(self, expected=None):
        token = self.tokens[self.i]
        if not token[0] or (expected is not None and token[0] != expected):
            raise ValueError(f"expected {expected or 'value'} at offset {token[1]}")
        self.i += 1
        return token

    def value(self, path):
        token = self.take()[0]
        if token == "{":
            data = {}
            spans = {}
            while self.peek() != "}":
                raw_key, start, _ = self.take()
                key = json.loads(raw_key)
                if not isinstance(key, str) or key in data:
                    raise ValueError(f"invalid or duplicate object key at offset {start}")
                self.take(":")
                value_start = self.tokens[self.i][1]
                data[key] = self.value((*path, key))
                end = self.tokens[self.i - 1][2]
                comma = self.take(",")[1] if self.peek() == "," else None
                spans[key] = (start, value_start, end, comma)
                if comma is None:
                    break
            self.objects[path] = (spans, self.take("}")[1])
            return data
        if token == "[":
            data = []
            while self.peek() != "]":
                data.append(self.value((*path, len(data))))
                if self.peek() != ",":
                    break
                self.take(",")
            self.take("]")
            return data
        return json.loads(token)

    def edit(self, path, value):
        text = self.text
        for index in range(len(path)):
            parent = path[:index]
            key = path[index]
            spans, close = self.objects[parent]
            if key not in spans:
                if value is None:
                    return text, "not installed (skipped)"
                for suffix in reversed(path[index + 1:]):
                    value = {suffix: value}
                pair = f'{json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}'
                if spans:
                    start, _, end, comma = next(reversed(spans.values()))
                    position = end if comma is None else comma + 1
                    line_start = text.rfind("\n", 0, start) + 1
                    indent = text[line_start:start]
                    newline = "\r\n" if "\r\n" in text else "\n"
                    sep = newline + indent if not indent.strip() and line_start else " "
                    insertion = ("," if comma is None else "") + sep + pair + ("," if comma is not None else "")
                else:
                    position, insertion = close, pair
                return text[:position] + insertion + text[position:], "added"
            if index + 1 < len(path) and (*parent, key) not in self.objects:
                raise ValueError(f"{'.'.join((*parent, key))} must be an object")
        start, value_start, end, comma = spans[key]
        if value is not None:
            current = self.data
            for part in path:
                current = current[part]
            if current == value:
                return text, "updated"
            return text[:value_start] + json.dumps(value, ensure_ascii=False) + text[end:], "updated"
        keys = list(spans)
        index = keys.index(key)
        previous = spans[keys[index - 1]][3] if index else None
        if previous is not None and not text[previous + 1:start].strip():
            start = previous + 1
        if comma is not None:
            return text[:start] + text[end:comma] + text[comma + 1:], "removed"
        if previous is not None:
            text = text[:previous] + text[previous + 1:start] + text[end:]
        else:
            text = text[:start] + text[end:]
        return text, "removed"


def edit_codex(text, value):
    config = tomllib.loads(text)
    current = config.get("mcp_servers", {})
    if not isinstance(current, dict):
        raise ValueError("mcp_servers must be a table")
    current_other = {k: v for k, v in current.items() if k != "warwin"}
    existing = "warwin" in current
    if not existing and value is None:
        return text, "not installed (skipped)"
    if existing and current["warwin"] == value:
        return text, "updated"
    # Only recognize table headers outside multiline values, and leave separator comments intact.
    strings = iter(TOML_STRING_OR_COMMENT.finditer(text))
    span = next(strings, None)
    tables = []
    for match in TOML_HEADER.finditer(text):
        while span and span.end() <= match.start():
            span = next(strings, None)
        if span and span.start() < match.start() < span.end():
            continue
        obj = tomllib.loads(f"{match[2]} = 0")
        keys = tuple(obj)
        while isinstance(obj[keys[-1]], dict):
            obj = obj[keys[-1]]
            keys += tuple(obj)
        tables.append((match.start(), match.end(), keys))
    spans = []
    for i, (start, header_end, keys) in enumerate(tables):
        if keys[:2] != ("mcp_servers", "warwin"):
            continue
        end = tables[i + 1][0] if i + 1 < len(tables) else len(text)
        if text[header_end:header_end + 1] == "\n":
            header_end += 1
        # Preserve blank lines and comments that follow the last Warwin setting.
        lines = text[header_end:end].splitlines(keepends=True)
        while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith("#")):
            lines.pop()
        end = header_end + sum(map(len, lines))
        spans.append((start, end))
    replace_table = bool(spans)
    if existing and not spans:
        # Codex normally writes named tables. Handle an inline Warwin value in [mcp_servers], too.
        for i, (_, start, keys) in enumerate(tables):
            if keys != ("mcp_servers",):
                continue
            end = tables[i + 1][0] if i + 1 < len(tables) else len(text)
            for match in re.finditer(rf"^[ \t]*({TOML_KEY})[ \t]*=.*(?:\n|\Z)", text[start:end], re.M):
                if tuple(tomllib.loads(f"{match[1]} = 0")) != ("warwin",):
                    continue
                a, b = start + match.start(), start + match.end()
                candidate = text[:a] + text[b:]
                try:
                    remaining = tomllib.loads(candidate).get("mcp_servers", {})
                except tomllib.TOMLDecodeError:
                    continue
                if remaining == current_other:
                    spans.append((a, b))
                    break
        if not spans:
            raise ValueError("cannot isolate mcp_servers.warwin; use a separate [mcp_servers.warwin] table")
    newline = "\r\n" if "\r\n" in text else "\n"
    block = ""
    if value is not None:
        block = newline.join(["[mcp_servers.warwin]", *(f"{k} = {json.dumps(v, ensure_ascii=False)}"
                                                        for k, v in value.items()), ""])
    for index, (start, end) in reversed(list(enumerate(spans))):
        text = text[:start] + (block if index == 0 and replace_table else "") + text[end:]
    if block and not replace_table:
        text += (newline if text and not text.endswith("\n") else "") + block
    result = tomllib.loads(text)
    expected = current_other
    if value is not None:
        expected["warwin"] = value
    if result.pop("mcp_servers", {}) != expected or result != {k: v for k, v in config.items() if k != "mcp_servers"}:
        raise ValueError("could not update only mcp_servers.warwin safely")
    return text, ("removed" if value is None else "updated" if existing else "added")


def config_path(client):
    env = os.environ
    home = Path.home()
    if client == "claude":
        directory = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        return (directory / ".claude.json" if env.get("CLAUDE_CONFIG_DIR") else home / ".claude.json"), directory
    if client == "codex":
        directory = Path(env.get("CODEX_HOME") or home / ".codex")
        return directory / "config.toml", directory
    if client == "omp":
        root = Path(env.get("PI_CONFIG_DIR") or home / ".omp")
        profile = env.get("OMP_PROFILE") or env.get("PI_PROFILE")
        directory = (root / "profiles" / profile / "agent" if profile and profile != "default" else
                     Path(env.get("PI_CODING_AGENT_DIR") or root / "agent"))
        return directory / "mcp.json", directory
    directory = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode"
    jsonc = directory / "opencode.jsonc"
    return (jsonc if jsonc.is_file() else directory / "opencode.json"), directory


def opencode_map(parsed, cli):
    mcp = parsed.get("mcp", {})
    if isinstance(mcp, dict) and "servers" in mcp and isinstance(mcp["servers"], dict) and "type" not in mcp["servers"]:
        return ("mcp", "servers")
    if mcp:
        return ("mcp",)
    if cli:
        try:
            done = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=5)
            major = re.search(r"(?m)^v?(\d+)\.\d+\.\d+\b", done.stdout)
            if major and int(major[1]) >= 2:
                return ("mcp", "servers")
        except (OSError, subprocess.SubprocessError):
            pass
    return ("mcp",)


def save_config(path, original, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    if original is not None:
        backup = path.with_name(path.name + ".warwin-bak")
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            pass
        else:
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(original)
            except OSError:
                backup.unlink(missing_ok=True)
                raise
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
        temporary = Path(temp.name)
    try:
        temporary.write_bytes(text)
        if original is not None:
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def register(client, options):
    path, directory = config_path(client)
    if not path.exists() and (options.command == "uninstall" or not (directory.is_dir() or shutil.which(client))):
        return "not installed (skipped)", path
    path = path.resolve()
    original = path.read_bytes() if path.exists() else None
    text = original.decode("utf-8-sig") if original is not None else ("" if client == "codex" else "{}\n")
    value = None
    if options.command == "install":
        args = ["-B", str(SCRIPT)]
        if options.vm:
            args += ["--vm", options.vm]
        if options.headless:
            args.append("--headless")
        if client == "opencode":
            value = ({"type": "remote", "url": options.http, "oauth": False} if options.http else
                     {"type": "local", "command": [sys.executable, *args]})
        elif client == "codex":
            value = {"url": options.http} if options.http else {"command": sys.executable, "args": args}
            value.update(startup_timeout_sec=30, tool_timeout_sec=600)
        else:
            value = ({"type": "http", "url": options.http} if options.http else
                     {"type": "stdio", "command": sys.executable, "args": args})
    if client == "codex":
        updated, action = edit_codex(text, value)
    else:
        parsed = JsonSpans(text)
        mapping = (opencode_map(parsed.data, shutil.which(client) if value is not None else None)
                   if client == "opencode" else ("mcpServers",))
        updated, action = parsed.edit((*mapping, "warwin"), value)
    if updated != text and not getattr(options, "dry_run", False):
        encoding = "utf-8-sig" if original and original.startswith(b"\xef\xbb\xbf") else "utf-8"
        save_config(path, original, updated.encode(encoding))
    return action, path


def registration(argv):
    parser = argparse.ArgumentParser(prog="warwin-mcp.py")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("install", "uninstall"):
        cmd = commands.add_parser(command)
        cmd.add_argument("clients", nargs="+", choices=(*CLIENTS, "all"))
        if command == "install":
            cmd.add_argument("--http", metavar="URL")
            cmd.add_argument("--vm", metavar="NAME")
            cmd.add_argument("--headless", action="store_true")
            cmd.add_argument("--dry-run", action="store_true")
    options = parser.parse_args(argv)
    if options.command == "install" and options.http is not None:
        try:
            url = urlsplit(options.http)
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ValueError
        except ValueError:
            parser.error("--http requires an absolute HTTP or HTTPS URL")
    clients = CLIENTS if "all" in options.clients else dict.fromkeys(options.clients)
    status = 0
    for client in clients:
        try:
            action, path = register(client, options)
        except (OSError, ValueError, RecursionError) as exc:
            print(f"{client}: could not update configuration: {exc}", file=sys.stderr, flush=True)
            status = 1
        else:
            suffix = f" {path}" if action in ("added", "updated", "removed") else ""
            print(f"{client}: {action}{suffix}", flush=True)
    return status
