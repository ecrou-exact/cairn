"""Read Codex's local thread metadata, usage events, and active writers."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
import time
import tomllib
import uuid
from contextlib import closing
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import psutil

from app.features.claude.transcript_core import Usage, epoch, host_of, own_ancestors, tail_lines

CODEX_KINDS = ("codex", "ollama")
NAMES = {"codex", "codex.exe", "codex-app-server", "codex-app-server.exe"}
OLLAMA_NAMES = {"ollama", "ollama.exe"}
INTERACTIVE = {"cli", "vscode", "appServer", "app_server"}
OLLAMA_PROVIDERS = {"ollama", "ollama-launch", "ollama-launch-codex-app", "cairn_ollama"}
THREAD_COLUMNS = {
    "id",
    "cwd",
    "rollout_path",
    "source",
    "model_provider",
    "model",
    "title",
    "name",
    "tokens_used",
    "created_at",
    "updated_at",
    "archived",
}


@dataclass(frozen=True)
class Thread:
    id: uuid.UUID
    cwd: str
    path: Path
    source: str
    kind: str
    model_provider: str
    model: str
    title: str
    total: int
    created: float
    updated: float


@dataclass(frozen=True)
class Writer:
    pid: int
    cwd: str
    started: float
    conversations: frozenset[uuid.UUID]
    kind: str
    model: str = ""
    dedicated: bool = False


def home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def _config() -> dict:
    try:
        with (home() / "config.toml").open("rb") as handle:
            return tomllib.load(handle)
    except (OSError, ValueError):
        return {}


def _db_path(prefix: str) -> Path | None:
    configured = os.environ.get("CODEX_SQLITE_HOME") or _config().get("sqlite_home") or home()
    try:
        paths = (
            path
            for path in Path(configured).expanduser().glob(f"{prefix}_*.sqlite")
            if path.stem.rsplit("_", 1)[-1].isdigit()
        )
        return max(paths, key=lambda p: int(p.stem.split("_")[-1]), default=None)
    except (ValueError, OSError, TypeError):
        return None


def _open(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.15)
    connection.row_factory = sqlite3.Row
    return connection


def _id(raw: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None


def _number(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _kind(provider: str, providers: dict) -> str:
    configured = providers.get(provider)
    ollama = isinstance(configured, dict) and str(configured.get("name", "")).lower() == "ollama"
    return "ollama" if provider in OLLAMA_PROVIDERS or ollama else "codex"


def _thread(row: dict, providers: dict) -> Thread | None:
    thread_id = _id(row.get("id"))
    if not thread_id or not isinstance(row.get("cwd"), str) or not row["cwd"]:
        return None
    path = Path(row.get("rollout_path") or ".").resolve()
    if path.suffix != ".jsonl" or not any(
        path.is_relative_to(home() / name) for name in ("sessions", "archived_sessions")
    ):
        return None
    provider = str(row.get("model_provider") or "")
    return Thread(
        thread_id,
        row["cwd"],
        path,
        str(row.get("source") or ""),
        _kind(provider, providers),
        provider,
        str(row.get("model") or ""),
        str(row.get("name") or row.get("title") or "")[:200],
        _number(row.get("tokens_used")),
        _number(row.get("created_at")),
        _number(row.get("updated_at")),
    )


def threads(ids: set[uuid.UUID] | None = None, limit: int = 0) -> dict[uuid.UUID, Thread]:
    """Look up exact ids, or the latest saved interactive conversations."""
    path = _db_path("state")
    if path is None or ids == set():
        return {}
    try:
        with closing(_open(path)) as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(threads)")}
            wanted = THREAD_COLUMNS & columns
            if not {"id", "cwd", "rollout_path"} <= wanted:
                return {}
            # Only the fixed allowlist above supplies column names.
            select = "SELECT " + ", ".join(sorted(wanted)) + " FROM threads"  # noqa: S608 # nosec B608
            if ids is not None:
                rows = []
                for key in ids:
                    rows.extend(connection.execute(select + " WHERE id = ?", (str(key),)))
            else:
                rows = list(
                    connection.execute(
                        select
                        + " WHERE archived = 0 AND source IN ('cli', 'vscode', 'appServer', 'app_server') "
                        "ORDER BY updated_at DESC LIMIT ?",
                        (limit,),
                    )
                )
    except (OSError, sqlite3.Error):
        return {}
    providers = _config().get("model_providers", {})
    return {thread.id: thread for row in rows if (thread := _thread(dict(row), providers)) is not None}


def _open_ids(process: psutil.Process) -> frozenset[uuid.UUID]:
    root = home()
    found = set()
    try:
        files = process.open_files()
    except (OSError, psutil.Error):
        return frozenset()
    for opened in files:
        path = Path(opened.path)
        if path.parent == root / "thread-writer-locks" and path.suffix == ".lock":
            key = _id(path.stem)
        elif path.suffix == ".jsonl" and path.is_relative_to(root / "sessions"):
            key = _id(path.stem[-36:])
        else:
            continue
        if key:
            found.add(key)
    return frozenset(found)


def _looks_like_ollama(args: list[str]) -> bool:
    flags = args[: args.index("--")] if "--" in args else args
    return any(value.lower() in OLLAMA_PROVIDERS for value in flags[1:]) or any(
        value.startswith("model_provider=") and value.split("=", 1)[1].strip("\"'") in OLLAMA_PROVIDERS
        for value in flags[1:]
    )


def _has_terminal(process: psutil.Process) -> bool:
    if os.name == "nt" or process.terminal():
        return True
    if sys.platform == "linux":
        # psutil's terminal device map can miss PTYs opened after Cairn started.
        try:
            return Path(f"/proc/{process.pid}/fd/0").readlink().parent == Path("/dev/pts")
        except OSError:
            pass
    return False


def writers() -> list[Writer]:
    """Find real Codex processes. A shared daemon can own several threads."""
    found = []
    owner = psutil.Process().username()
    for process in psutil.process_iter(["name", "username", "create_time"]):
        name = (process.info.get("name") or "").lower()
        if name not in NAMES | OLLAMA_NAMES or process.info.get("username") != owner:
            continue
        try:
            args = process.cmdline()
            started = process.info["create_time"] or 0
            terminal = bool(args) and _has_terminal(process)
            if name in OLLAMA_NAMES:
                if terminal and len(args) >= 3 and args[1] == "run" and not args[2].startswith("-"):
                    found.append(
                        Writer(process.pid, process.cwd(), started, frozenset(), "ollama", args[2], True)
                    )
                continue
            keys = _open_ids(process)
            flags = args[1 : args.index("--")] if "--" in args else args[1:]
            server = name not in {"codex", "codex.exe"} or bool(
                {"app-server", "exec-server", "exec", "e"} & set(flags)
            )
            dedicated = bool(terminal and not server and len(keys) == 1)
            # Old clients expose the exact id in the resume command even when handles are unavailable.
            if not keys and "resume" in flags and not server:
                keys = frozenset(key for arg in args[args.index("resume") + 1 :] if (key := _id(arg)))
            if not keys and (not terminal or server):
                continue
            if not keys and started:
                logged = threads(_log_ids({process.pid}, started, time.time()))
                interactive = frozenset(key for key, thread in logged.items() if thread.source in INTERACTIVE)
                if len(interactive) == 1:
                    keys = interactive
            found.append(
                Writer(
                    process.pid,
                    process.cwd(),
                    started,
                    keys,
                    "ollama" if _looks_like_ollama(args) else "codex",
                    dedicated=dedicated,
                )
            )
        except (OSError, psutil.Error):
            continue
    return found


def can_stop(writer: Writer, active: list[Writer]) -> bool:
    """Only a dedicated terminal with exclusive ownership can be closed from Cairn."""
    if not writer.dedicated or writer.pid in own_ancestors():
        return False
    family = process_ids(writer.pid, writer.started)
    return bool(family) and all(
        other.pid not in family and not (writer.conversations & other.conversations)
        for other in active
        if other.pid != writer.pid
    )


def process_ids(pid: int | None, started: float) -> set[int]:
    if not pid:
        return set()
    try:
        process = psutil.Process(pid)
        if abs(process.create_time() - started) > 30:
            return set()  # a reused pid is not this terminal
        return {pid, *(child.pid for child in process.children(recursive=True))}
    except psutil.Error:
        return set()


def open_threads(pid: int, started: float) -> set[uuid.UUID]:
    keys = set()
    for candidate in process_ids(pid, started):
        try:
            process = psutil.Process(candidate)
            if process.name().lower() in NAMES:
                keys.update(_open_ids(process))
        except (OSError, psutil.Error):
            continue
    return keys


def _log_ids(pids: set[int], started: float, ended: float) -> set[uuid.UUID]:
    path = _db_path("logs")
    if path is None:
        return set()
    try:
        with closing(_open(path)) as connection:
            found = set()
            for pid in pids:
                rows = connection.execute(
                    "SELECT DISTINCT thread_id FROM logs WHERE process_uuid GLOB ? "
                    "AND ts BETWEEN ? AND ? AND thread_id IS NOT NULL LIMIT 32",
                    (f"pid:{pid}:*", math.floor(started), math.ceil(ended)),
                )
                found.update(key for row in rows if (key := _id(row[0])))
            return found
    except (OSError, sqlite3.Error):
        return set()


def match(
    pid: int | None,
    started: float,
    ended: float | None,
    cwd: str,
    kind: str,
    active: list[Writer] | None = None,
    observed: set[uuid.UUID] | None = None,
) -> Thread | None:
    """Match only evidence from the launched process, never the latest thread in its folder."""
    pids = process_ids(pid, started) if ended is None else set()
    ids = (
        {
            key
            for writer in (writers() if active is None else active)
            if writer.pid in pids
            for key in writer.conversations
        }
        if pids
        else set()
    )
    ids.update(observed or ())
    if not ids and pid:
        ids = _log_ids(pids or {pid}, started, ended or time.time())
    options = [
        item
        for item in threads(ids).values()
        if item.kind == kind
        and item.source in INTERACTIVE
        and item.created >= started - 1
        and os.path.normcase(os.path.realpath(item.cwd)) == os.path.normcase(os.path.realpath(cwd))
    ]
    return options[0] if len(options) == 1 else None


def usage(thread: Thread) -> Usage:
    try:
        modified = thread.path.stat().st_mtime_ns
    except OSError:
        modified = 0
    report = _usage(thread, modified)
    now = time.time()
    return replace(
        report, rate_limits=[window for window in report.rate_limits if window["expires_at"] > now]
    )


@lru_cache(maxsize=256)
def _usage(thread: Thread, _modified: int) -> Usage:
    facts = Usage(model=thread.model, title=thread.title, last_activity=thread.updated)
    facts.total_tokens = thread.total
    try:
        if thread.path.suffix != ".jsonl":
            return facts
        lines = tail_lines(thread.path)
        facts.transcript = True
    except OSError:
        return facts
    for line in reversed(lines):
        try:
            entry = json.loads(line)
            payload = entry["payload"]
            if entry["type"] != "event_msg" or payload.get("type") != "token_count":
                continue
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        info = payload.get("info")
        if isinstance(info, dict) and not facts.context_tokens:
            last = info.get("last_token_usage")
            total = info.get("total_token_usage")
            if isinstance(last, dict):
                facts.context_tokens = _number(last.get("total_tokens"))
            facts.window = _number(info.get("model_context_window"))
            if isinstance(total, dict):
                facts.total_tokens = max(facts.total_tokens, _number(total.get("total_tokens")))
        if thread.kind == "codex" and not facts.rate_limits:
            facts.rate_limits = _limits(payload.get("rate_limits"), epoch(entry.get("timestamp", "")))
        if facts.context_tokens and (facts.rate_limits or thread.kind == "ollama"):
            break
    if facts.window:
        facts.percent = round(facts.context_tokens * 100 / facts.window, 1)
    return facts


def _limits(payload: object, recorded: float) -> list:
    if not isinstance(payload, dict) or payload.get("limit_id") not in (None, "codex"):
        return []
    windows = []
    for key in ("primary", "secondary"):
        window = payload.get(key)
        if not isinstance(window, dict):
            continue
        percent = window.get("used_percent")
        resets = _number(window.get("resets_at"))
        if type(percent) not in (float, int) or not math.isfinite(percent):
            continue
        if not resets and not recorded:
            continue
        minutes = _number(window.get("window_minutes"))
        label = (
            f"{minutes // 1440}d"
            if minutes and minutes % 1440 == 0
            else (f"{minutes // 60}h" if minutes and minutes % 60 == 0 else f"{minutes}m")
        )
        windows.append(
            {
                "key": key,
                "label": label if minutes else key.title(),
                "left": 100 - round(min(100, max(0, percent))),
                "resets_at": resets or None,
                "expires_at": resets or recorded + 300,
            }
        )
    return windows


def location(writer: Writer) -> str:
    return host_of(writer.pid)
