"""Shared constants, value objects, exit codes, cache paths, JSON emitters, and bounded-output helpers."""

from __future__ import annotations

import datetime
import json
import os
import re
from dataclasses import dataclass, field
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

DRIVER_DIAGNOSTIC_KEYS: tuple[str, ...] = (
    "expectedChat",
    "expectedWorkspace",
    "actualChat",
    "available",
    "candidates",
    "fingerprintMismatch",
)

_PLACEHOLDER_TITLES = frozenset(("", "new agent", "new chat", "new session"))
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def norm_alnum(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def extract_reply_fingerprints(text: str | None, *, max_needles: int = 3) -> tuple[str, ...]:
    """Extract distinctive bottom-of-viewport reply tail fingerprints compatible with AX DOM text.

    Samples up to `max_needles` non-table trailing paragraphs (bottom-up) so Grok Build's trailing
    collapsed thinking summaries in JSONL transcripts never mask the visible bottom DOM paragraph.
    """
    raw = str(text or "").strip()
    if not raw:
        return ()
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", raw) if p.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for para in reversed(paragraphs):
        lines = [ln.strip() for ln in para.splitlines() if ln.strip() and not ln.strip().startswith("|")]
        if not lines:
            continue
        cleaned = " ".join(_MD_LINK_RE.sub(r"\1", " ".join(lines)).split())
        if not cleaned:
            continue
        tail = cleaned[-96:].strip()
        norm = norm_alnum(tail)
        if len(norm) < 12:
            continue
        key = norm[-48:]
        if key in seen:
            continue
        seen.add(key)
        out.append(tail)
        if len(out) >= max_needles:
            break
    if out:
        return tuple(out)
    cleaned_all = " ".join(_MD_LINK_RE.sub(r"\1", raw).split())
    tail_all = cleaned_all[-96:].strip()
    return (tail_all,) if len(norm_alnum(tail_all)) >= 12 else ()


@dataclass(frozen=True)
class ChatGuard:
    """Immutable session-anchoring guard passed to the desktop AX driver."""

    expected_chat: str | None = None
    expected_workspace: str | None = None
    chat_rank: int | None = None
    verify_turn: str | None = None
    verify_replies: tuple[str, ...] = ()

    def to_driver_args(self, *, for_open_chat: bool = False) -> list[str]:
        args: list[str] = []
        if not for_open_chat and self.expected_chat:
            args += ["--expected-chat", self.expected_chat]
        if self.expected_workspace:
            args += ["--workspace" if for_open_chat else "--expected-workspace", self.expected_workspace]
        if self.chat_rank is not None:
            args += ["--rank" if for_open_chat else "--chat-rank", str(self.chat_rank)]
        if self.verify_turn:
            args += ["--verify-turn", self.verify_turn]
        for needle in self.verify_replies:
            if needle:
                args += ["--verify-reply", needle]
        return args


@dataclass(frozen=True)
class BaselineSignal:
    """Pre-send DOM turn baseline preventing wait() from mistaking 'not started' for 'done'."""

    assistant_count: int = 0
    completion_anchors: int = 0
    tail_signature: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> BaselineSignal | None:
        if not isinstance(raw, dict) or not raw:
            return None
        return cls(
            assistant_count=int(raw.get("assistantCount", 0) or 0),
            completion_anchors=int(raw.get("completionAnchors", 0) or 0),
            tail_signature=str(raw.get("tailSignature", "") or ""),
        )

    def to_driver_args(self) -> list[str]:
        return [
            "--baseline-count",
            str(self.assistant_count),
            "--baseline-anchors",
            str(self.completion_anchors),
            "--baseline-tail",
            self.tail_signature,
        ]


@dataclass(frozen=True)
class PendingTurn:
    """Pre-send context stored on a desktop session so wait/click enforce the same freshness gate."""

    needle: str = ""
    since: float | None = None
    before_turns: int | None = None
    before_subagents: tuple[str, ...] = ()
    baseline: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> PendingTurn:
        if not isinstance(raw, dict):
            return cls()
        before_subs = raw.get("before_subagents") or []
        return cls(
            needle=str(raw.get("needle") or ""),
            since=float(raw["since"]) if raw.get("since") is not None else None,
            before_turns=int(raw["before_turns"]) if raw.get("before_turns") is not None else None,
            before_subagents=tuple(str(s) for s in before_subs if s),
            baseline=raw.get("baseline") if isinstance(raw.get("baseline"), dict) else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "needle": self.needle,
            "since": self.since,
            "before_turns": self.before_turns,
            "before_subagents": sorted(self.before_subagents),
            "baseline": self.baseline,
        }


@dataclass
class ReconciledTurn:
    """Structured result of reconciling a desktop DOM wait/send/click with the native disk store."""

    exit_code: int
    reply: str
    reply_source: str = "dom"
    subagents_spawned: list[dict[str, Any]] = field(default_factory=list)
    turn_error: str = ""
    driver_res: dict[str, Any] = field(default_factory=dict)

    def as_store_tuple(self) -> tuple[int, str, str, list[dict[str, Any]], str]:
        return (self.exit_code, self.reply, self.reply_source, self.subagents_spawned, self.turn_error)

    def as_drift_tuple(self) -> tuple[int, str, str, list[dict[str, Any]], str, dict[str, Any]]:
        return (self.exit_code, self.reply, self.reply_source, self.subagents_spawned, self.turn_error, self.driver_res)


def is_placeholder_chat_title(title: str | None) -> bool:
    clean = str(title or "").strip().lower()
    if clean.startswith("chat:"):
        clean = clean[5:].strip()
    return clean in _PLACEHOLDER_TITLES


def driver_error_class(res: dict[str, Any] | None, *, default: str | None = None) -> str | None:
    if isinstance(res, dict):
        ec = res.get("errorClass") or res.get("error_class")
        if ec:
            return str(ec)
        err = str(res.get("error") or "")
        if "AXIsProcessTrusted=false" in err or "CGPreflightPostEventAccess=false" in err:
            return "permission"
    return default


def copy_diagnostic_fields(res: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(res, dict):
        return {}
    return {k: res[k] for k in DRIVER_DIAGNOSTIC_KEYS if k in res}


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
