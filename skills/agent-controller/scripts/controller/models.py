"""Shared constants, exit codes, cache paths, JSON emitters, and bounded-output helpers."""

from __future__ import annotations

import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any

# Deterministic exit codes
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_TIMEOUT = 2
EXIT_CIRCUIT_BREAKER = 3
EXIT_WAITING_FOR_ACTION = 4

DEFAULT_MAX_TURNS = 25
DEFAULT_MAX_REPLY_CHARS = 16000
DEFAULT_DESKTOP_TIMEOUT_SEC = 1800
DEFAULT_DESKTOP_STALL_TIMEOUT_SEC = 120
DEFAULT_CLI_TIMEOUT_SEC = 240

DESKTOP_TARGETS = ("cursor", "vscode")
DESKTOP_ALIASES = {"copilot": "vscode", "code": "vscode", "grok": "cursor", "grok-build": "cursor"}
CLI_TIER1_TARGETS = ("cursor", "copilot")
CLI_TIER2_TARGETS = ("claude", "codex")
ALL_CLI_TARGETS = CLI_TIER1_TARGETS + CLI_TIER2_TARGETS
PERMISSIONS = ("read-only", "workspace-write", "full")


def scripts_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def cache_dir() -> Path:
    override = os.environ.get("AGENT_CONTROLLER_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "agent-controller"


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def emit_json(payload: dict[str, Any], *, pretty: bool = False, compact: bool | None = None) -> None:
    use_pretty = pretty if compact is None else (not compact)
    if use_pretty:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))


def prune_empty(obj: dict[str, Any], *, keep_keys: tuple[str, ...] = ()) -> dict[str, Any]:
    """Drop empty strings, empty lists, None values, and optional false noise for minimum-token JSON."""
    out: dict[str, Any] = {}
    for k, v in obj.items():
        if k in keep_keys:
            out[k] = v
            continue
        if v is None or v == "" or v == []:
            continue
        out[k] = v
    return out


def emit_error(
    error: str,
    *,
    hint: str | None = None,
    error_class: str | None = None,
    code: int = EXIT_ERROR,
    pretty: bool = False,
    compact: bool | None = None,
    extra: dict[str, Any] | None = None,
) -> int:
    obj: dict[str, Any] = {"ok": False, "error": error}
    if error_class:
        obj["error_class"] = error_class
    if hint:
        obj["hint"] = hint
    if extra:
        obj.update(extra)
    emit_json(obj, pretty=pretty, compact=compact)
    return code


def bound_reply_output(
    reply: str,
    *,
    tag: str,
    max_reply_chars: int,
    output_file: str | None,
) -> tuple[str, bool, str | None]:
    """Write full reply if --output-file is set, AND always bound stdout text by max_reply_chars."""
    saved_path: str | None = None
    if output_file:
        out_path = Path(output_file).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(reply, encoding="utf-8")
        saved_path = str(out_path)

    if max_reply_chars > 0 and len(reply) > max_reply_chars:
        if saved_path is None:
            overflow_dir = cache_dir() / "replies"
            overflow_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            out_path = overflow_dir / f"{tag}-{stamp}.txt"
            out_path.write_text(reply, encoding="utf-8")
            saved_path = str(out_path)
        bounded = reply[:max_reply_chars] + f"\n... [TRUNCATED to {max_reply_chars} chars; full reply saved to {saved_path}]"
        return bounded, True, saved_path

    return reply, False, saved_path


def parse_json_stream(raw: str) -> list[dict[str, Any]]:
    text = raw.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    except json.JSONDecodeError:
        pass

    objs: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                objs.append(item)
        except json.JSONDecodeError:
            continue
    return objs
