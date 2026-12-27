#!/usr/bin/env python3
"""Unified non-interactive controller for driving Cursor, GitHub Copilot, Claude Code, and Codex.

Design invariants:
- Zero third-party dependencies (Python 3.11+ stdlib only).
- Strict stream separation: stdout is always valid JSON; diagnostics go to stderr.
- Zero interactive blocking: subprocess stdin is always DEVNULL; --no-ask-user / --trust applied.
- Externalized build artifacts: compiled Swift GUI driver lives in ~/.cache/agent-controller/bin/.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

TARGETS = ("cursor", "copilot", "claude", "codex")
DEFAULT_TIMEOUT_SEC = 240
DEFAULT_MAX_REPLY_CHARS = 24000

SCRIPT_DIR = Path(__file__).resolve().parent
SWIFT_SOURCE = SCRIPT_DIR / "cursor-ax-driver.swift"


def cache_dir() -> Path:
    override = os.environ.get("AGENT_CONTROLLER_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "agent-controller"


def gui_binary_path() -> Path:
    return cache_dir() / "bin" / "cursor-ax-driver"


def emit_json(payload: dict[str, Any], *, compact: bool = False) -> None:
    if compact:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))


def emit_error(
    error: str,
    *,
    hint: str | None = None,
    code: int = 1,
    compact: bool = False,
    extra: dict[str, Any] | None = None,
) -> int:
    print(f"ERROR: {error}", file=sys.stderr)
    if hint:
        print(f"HINT: {hint}", file=sys.stderr)
    obj: dict[str, Any] = {"ok": False, "error": error}
    if hint:
        obj["hint"] = hint
    if extra:
        obj.update(extra)
    emit_json(obj, compact=compact)
    return code


def find_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")):
        candidate = Path(prefix) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def target_binary_name(target: str) -> str:
    return {
        "cursor": "cursor-agent",
        "copilot": "copilot",
        "claude": "claude",
        "codex": "codex",
    }[target]


def probe_version(binary: str) -> str | None:
    try:
        proc = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        text = (proc.stdout or proc.stderr or "").strip()
        return text.splitlines()[0].strip() if text else None
    except Exception:
        return None


def ensure_gui_driver(*, force_rebuild: bool = False) -> tuple[Path | None, str | None]:
    if platform.system() != "Darwin":
        return None, "macOS Accessibility GUI driver is only supported on Darwin (macOS)."
    if not SWIFT_SOURCE.is_file():
        return None, f"Missing Swift source at {SWIFT_SOURCE}"

    bin_path = gui_binary_path()
    needs_build = force_rebuild or not bin_path.is_file()
    if not needs_build:
        try:
            needs_build = SWIFT_SOURCE.stat().st_mtime > bin_path.stat().st_mtime
        except OSError:
            needs_build = True

    if not needs_build:
        return bin_path, None

    swiftc = find_binary("swiftc")
    if not swiftc:
        return None, "swiftc not found; install Xcode Command Line Tools (xcode-select --install)."

    bin_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = bin_path.with_suffix(".tmp")
    print(f"Compiling cursor-ax-driver -> {bin_path}", file=sys.stderr)
    proc = subprocess.run(
        [swiftc, "-O", str(SWIFT_SOURCE), "-o", str(tmp_out)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        tmp_out.unlink(missing_ok=True)
        return None, f"swiftc failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"

    os.chmod(tmp_out, 0o755)
    tmp_out.replace(bin_path)
    return bin_path, None


def run_json_objects(raw: str) -> list[dict[str, Any]]:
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

    objects: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                objects.append(item)
        except json.JSONDecodeError:
            continue
    return objects


def parse_cursor_output(raw: str, fallback_session: str | None) -> dict[str, Any]:
    objs = run_json_objects(raw)
    result_obj = next((o for o in reversed(objs) if o.get("type") == "result"), None)
    if result_obj is None and objs:
        result_obj = objs[-1]
    if result_obj is None:
        return {
            "session_id": fallback_session,
            "reply": raw.strip(),
            "is_error": False,
            "parse_warning": "Expected JSON output from cursor-agent; fell back to raw text.",
        }
    return {
        "session_id": result_obj.get("session_id") or fallback_session,
        "reply": str(result_obj.get("result") or ""),
        "is_error": bool(result_obj.get("is_error", False)),
        "duration_ms": result_obj.get("duration_ms"),
        "usage": result_obj.get("usage"),
    }


def parse_copilot_output(raw: str, fallback_session: str | None) -> dict[str, Any]:
    objs = run_json_objects(raw)
    if not objs:
        return {
            "session_id": fallback_session,
            "reply": raw.strip(),
            "is_error": False,
            "parse_warning": "Expected JSONL output from copilot; fell back to raw text.",
        }

    session_id = fallback_session
    model = None
    usage = None
    exit_code_event = None
    final_messages: list[str] = []
    all_messages: list[str] = []
    deltas: list[str] = []

    for obj in objs:
        etype = obj.get("type")
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        if etype == "session.start" and data.get("sessionId"):
            session_id = str(data["sessionId"])
        elif etype == "result":
            if obj.get("sessionId"):
                session_id = str(obj["sessionId"])
            if obj.get("usage") is not None:
                usage = obj.get("usage")
            if obj.get("exitCode") is not None:
                exit_code_event = obj.get("exitCode")
        elif etype == "assistant.message":
            content = data.get("content")
            if data.get("model"):
                model = str(data["model"])
            if isinstance(content, str) and content.strip():
                all_messages.append(content)
                if data.get("phase") == "final_answer":
                    final_messages.append(content)
        elif etype == "assistant.message_delta":
            delta = data.get("deltaContent")
            if isinstance(delta, str):
                deltas.append(delta)

    if final_messages:
        reply = final_messages[-1]
    elif all_messages:
        reply = all_messages[-1]
    else:
        reply = "".join(deltas).strip()

    return {
        "session_id": session_id,
        "reply": reply,
        "model": model,
        "usage": usage,
        "is_error": exit_code_event not in (None, 0),
    }


def parse_claude_output(raw: str, fallback_session: str | None) -> dict[str, Any]:
    objs = run_json_objects(raw)
    result_obj = next((o for o in reversed(objs) if o.get("type") == "result"), None)
    if result_obj is None and objs:
        result_obj = objs[-1]
    if result_obj is None:
        return {
            "session_id": fallback_session,
            "reply": raw.strip(),
            "is_error": False,
            "parse_warning": "Expected JSON output from claude; fell back to raw text.",
        }
    return {
        "session_id": result_obj.get("session_id") or fallback_session,
        "reply": str(result_obj.get("result") or ""),
        "is_error": bool(result_obj.get("is_error", False)),
        "duration_ms": result_obj.get("duration_ms"),
        "usage": result_obj.get("usage"),
    }


def parse_codex_output(raw: str, fallback_session: str | None) -> dict[str, Any]:
    objs = run_json_objects(raw)
    if not objs:
        return {
            "session_id": fallback_session,
            "reply": raw.strip(),
            "is_error": False,
            "parse_warning": "Expected JSONL output from codex; fell back to raw text.",
        }

    session_id = fallback_session
    messages: list[str] = []
    usage = None
    is_error = False

    for obj in objs:
        etype = obj.get("type")
        if etype == "thread.started" and obj.get("thread_id"):
            session_id = str(obj["thread_id"])
        elif etype == "item.completed":
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                messages.append(item["text"])
        elif etype == "turn.completed" and obj.get("usage") is not None:
            usage = obj.get("usage")
        elif etype in ("error", "turn.failed"):
            is_error = True

    return {
        "session_id": session_id,
        "reply": messages[-1] if messages else "",
        "usage": usage,
        "is_error": is_error,
    }


def build_headless_command(
    *,
    target: str,
    binary: str,
    workspace: str,
    prompt: str,
    session_id: str | None,
    session_name: str | None,
    read_only: bool,
    allow_all: bool,
    approve_mcps: bool,
    disable_builtin_mcps: bool,
    disable_mcp_servers: list[str],
    deny_tools: list[str],
    add_dirs: list[str],
    model: str | None,
    agent: str | None,
    mode: str | None,
) -> tuple[list[str], list[str]]:
    """Build exact argv for a target CLI and return (argv, warnings)."""
    warnings: list[str] = []

    if target == "cursor":
        cmd = [binary, "-p", "--output-format", "json", "--workspace", workspace, "--trust"]
        if session_id:
            cmd += ["--resume", session_id]
        if mode:
            cmd += ["--mode", mode]
        elif read_only:
            cmd += ["--mode", "ask"]
        if allow_all and not read_only:
            cmd.append("--force")
        if approve_mcps:
            cmd.append("--approve-mcps")
        if model:
            cmd += ["--model", model]
        for d in add_dirs:
            cmd += ["--add-dir", d]
        if deny_tools:
            warnings.append("cursor-agent does not support CLI --deny-tool; enforce write guards via hooks or --read-only.")
        if agent:
            warnings.append("cursor-agent does not accept --agent; invoke custom agents via prompt instructions.")
        cmd.append(prompt)
        return cmd, warnings

    if target == "copilot":
        cmd = [binary, "-C", workspace, "--output-format", "json", "--no-ask-user"]
        if session_id:
            cmd += ["--resume", session_id]
        elif session_name:
            cmd += ["-n", session_name]
        if read_only:
            cmd += ["--deny-tool", "shell", "--deny-tool", "write"]
        elif allow_all:
            cmd.append("--allow-all-tools")
        if disable_builtin_mcps:
            cmd.append("--disable-builtin-mcps")
        for srv in disable_mcp_servers:
            cmd += ["--disable-mcp-server", srv]
        for rule in deny_tools:
            cmd += ["--deny-tool", rule]
        if model:
            cmd += ["--model", model]
        if agent:
            cmd += ["--agent", agent]
        for d in add_dirs:
            cmd += ["--add-dir", d]
        cmd += ["-p", prompt]
        return cmd, warnings

    if target == "claude":
        cmd = [binary, "-p", prompt, "--output-format", "json"]
        if session_id:
            cmd += ["--resume", session_id]
        if read_only:
            cmd += ["--permission-mode", "plan"]
        elif allow_all:
            cmd.append("--dangerously-skip-permissions")
        if model:
            cmd += ["--model", model]
        if agent:
            cmd += ["--agent", agent]
        for d in add_dirs:
            cmd += ["--add-dir", d]
        if deny_tools:
            cmd += ["--disallowedTools", ",".join(deny_tools)]
        return cmd, warnings

    if target == "codex":
        if session_id:
            cmd = [binary, "exec", "resume", session_id, "--json"]
        else:
            cmd = [binary, "exec", "--json", "-C", workspace]
        if read_only:
            cmd += ["--sandbox", "read-only"]
        elif allow_all:
            cmd.append("--full-auto")
        if model:
            cmd += ["-m", model]
        for d in add_dirs:
            cmd += ["--add-dir", d]
        if deny_tools:
            warnings.append("codex exec does not accept --deny-tool; use --read-only sandbox or workspace hooks.")
        cmd.append(prompt)
        return cmd, warnings

    raise ValueError(f"Unsupported target: {target}")


def cmd_discover(args: argparse.Namespace) -> int:
    targets_info: dict[str, Any] = {}
    available_headless: list[str] = []

    for target in TARGETS:
        bin_name = target_binary_name(target)
        bin_path = find_binary(bin_name)
        version = probe_version(bin_path) if bin_path else None
        available = bin_path is not None
        if available:
            available_headless.append(target)
        targets_info[target] = {
            "available": available,
            "binary": bin_path,
            "expected_command": bin_name,
            "version": version,
            "recommended_transport": "headless" if available else None,
        }

    gui_info: dict[str, Any] = {
        "supported_os": platform.system() == "Darwin",
        "swift_source": str(SWIFT_SOURCE),
        "binary_cache_path": str(gui_binary_path()),
        "compiled": gui_binary_path().is_file(),
        "swiftc": find_binary("swiftc"),
        "windows": [],
    }
    if platform.system() == "Darwin" and (gui_binary_path().is_file() or args.probe_gui):
        bin_path, err = ensure_gui_driver()
        if bin_path:
            gui_info["compiled"] = True
            proc = subprocess.run(
                [str(bin_path), "list-windows"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            objs = run_json_objects(proc.stdout)
            if objs and objs[-1].get("ok"):
                gui_info["windows"] = objs[-1].get("windows", [])
                gui_info["cursor_running"] = True
            else:
                gui_info["cursor_running"] = False
                gui_info["probe_note"] = (proc.stderr or proc.stdout).strip()[:240]
        elif err:
            gui_info["compile_error"] = err

    emit_json(
        {
            "ok": True,
            "platform": platform.system(),
            "available_headless_targets": available_headless,
            "targets": targets_info,
            "cursor_gui_fallback": gui_info,
            "vscode_cli": {
                "available": find_binary("code") is not None,
                "binary": find_binary("code"),
                "note": "code chat is fire-and-forget only; prefer headless copilot CLI for multi-turn control.",
            },
        },
        compact=args.compact,
    )
    return 0


def load_prompt_text(args: argparse.Namespace) -> tuple[str | None, str | None]:
    if args.prompt and args.prompt_file:
        return None, "Provide either --prompt or --prompt-file, not both."
    if args.prompt_file:
        p = Path(args.prompt_file).expanduser()
        if not p.is_file():
            return None, f"Prompt file not found: {p}"
        text = p.read_text(encoding="utf-8").strip()
        if not text:
            return None, f"Prompt file is empty: {p}"
        return text, None
    if args.prompt:
        text = args.prompt.strip()
        if not text:
            return None, "--prompt must be non-empty."
        return text, None
    return None, "Missing prompt. Pass --prompt <text> or --prompt-file <path>."


def append_ledger(ledger_path: str, entry: dict[str, Any]) -> None:
    p = Path(ledger_path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def cmd_send(args: argparse.Namespace) -> int:
    prompt, err = load_prompt_text(args)
    if err or prompt is None:
        return emit_error(err or "Invalid prompt", hint="Use --prompt '...' or --prompt-file /tmp/prompt.txt", compact=args.compact)

    workspace = str(Path(args.workspace).expanduser().resolve())
    if not Path(workspace).is_dir():
        return emit_error(
            f"Workspace directory does not exist: {workspace}",
            hint="Pass an existing directory with --workspace <dir>.",
            compact=args.compact,
        )

    if args.read_only and args.allow_all:
        return emit_error(
            "Conflicting flags: --read-only and --allow-all cannot be combined.",
            hint="Use --read-only for analysis/Q&A, or --allow-all when write/tool execution is intentionally authorized.",
            compact=args.compact,
        )

    bin_name = target_binary_name(args.target)
    binary = find_binary(bin_name)
    if not binary and not args.dry_run:
        return emit_error(
            f"Target CLI '{bin_name}' not found on PATH.",
            hint="Run 'python3 scripts/agent_controller.py discover' to see available targets on this machine.",
            compact=args.compact,
            extra={"target": args.target, "expected_command": bin_name},
        )
    binary = binary or bin_name

    session_id = args.session
    created_session = False

    if args.target == "cursor" and not session_id and not args.dry_run:
        create_proc = subprocess.run(
            [binary, "create-chat"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        candidate_id = (create_proc.stdout or "").strip().splitlines()
        if create_proc.returncode == 0 and candidate_id:
            session_id = candidate_id[-1].strip()
            created_session = True
        else:
            print(
                f"WARN: cursor-agent create-chat returned exit {create_proc.returncode}; continuing without pre-created chatId.",
                file=sys.stderr,
            )

    argv, warnings = build_headless_command(
        target=args.target,
        binary=binary,
        workspace=workspace,
        prompt=prompt,
        session_id=session_id,
        session_name=args.session_name,
        read_only=args.read_only,
        allow_all=args.allow_all,
        approve_mcps=args.approve_mcps,
        disable_builtin_mcps=args.disable_builtin_mcps,
        disable_mcp_servers=args.disable_mcp_server or [],
        deny_tools=args.deny_tool or [],
        add_dirs=args.add_dir or [],
        model=args.model,
        agent=args.agent,
        mode=args.mode,
    )
    for w in warnings:
        print(f"WARN: {w}", file=sys.stderr)

    if args.dry_run:
        emit_json(
            {
                "ok": True,
                "dry_run": True,
                "target": args.target,
                "transport": "headless",
                "workspace": workspace,
                "session_id": session_id,
                "argv": argv,
                "warnings": warnings,
            },
            compact=args.compact,
        )
        return 0

    started = time.monotonic()
    cwd = workspace if args.target == "claude" else None
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=args.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        partial = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        return emit_error(
            f"Target '{args.target}' timed out after {args.timeout}s",
            hint="Increase --timeout (e.g. 240-360), disable unused MCPs (--disable-builtin-mcps for copilot), or inspect target auth.",
            code=2,
            compact=args.compact,
            extra={
                "target": args.target,
                "transport": "headless",
                "session_id": session_id,
                "duration_ms": elapsed_ms,
                "partial_stdout_tail": partial[-1000:],
            },
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)

    parser = {
        "cursor": parse_cursor_output,
        "copilot": parse_copilot_output,
        "claude": parse_claude_output,
        "codex": parse_codex_output,
    }[args.target]
    parsed = parser(proc.stdout, session_id)

    reply = str(parsed.get("reply") or "")
    truncated = False
    saved_reply_path = None
    if args.output_file:
        out_path = Path(args.output_file).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(reply, encoding="utf-8")
        saved_reply_path = str(out_path)
    elif args.max_reply_chars > 0 and len(reply) > args.max_reply_chars:
        truncated = True
        overflow_dir = cache_dir() / "replies"
        overflow_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_path = overflow_dir / f"{args.target}-{stamp}.txt"
        out_path.write_text(reply, encoding="utf-8")
        saved_reply_path = str(out_path)
        reply = reply[: args.max_reply_chars] + f"\n... [TRUNCATED; full reply saved to {saved_reply_path}]"

    ok = proc.returncode == 0 and not parsed.get("is_error", False)
    result: dict[str, Any] = {
        "ok": ok,
        "target": args.target,
        "transport": "headless",
        "workspace": workspace,
        "session_id": parsed.get("session_id"),
        "created_session": created_session,
        "reply": reply,
        "truncated": truncated,
        "duration_ms": parsed.get("duration_ms") or elapsed_ms,
        "exit_code": proc.returncode,
    }
    if parsed.get("model"):
        result["model"] = parsed["model"]
    if parsed.get("usage") is not None:
        result["usage"] = parsed["usage"]
    if saved_reply_path:
        result["reply_file"] = saved_reply_path
    if warnings:
        result["warnings"] = warnings
    if parsed.get("parse_warning"):
        result["parse_warning"] = parsed["parse_warning"]
    if not ok:
        result["stderr_tail"] = proc.stderr.strip()[-1000:]

    if args.ledger:
        append_ledger(
            args.ledger,
            {
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "target": args.target,
                "transport": "headless",
                "session_id": result["session_id"],
                "ok": ok,
                "duration_ms": result["duration_ms"],
                "prompt_preview": prompt[:200],
                "reply_preview": reply[:300],
            },
        )

    emit_json(result, compact=args.compact)
    return 0 if ok else (proc.returncode if proc.returncode != 0 else 1)


def cmd_gui(args: argparse.Namespace) -> int:
    bin_path, err = ensure_gui_driver(force_rebuild=args.action == "compile")
    if err or bin_path is None:
        return emit_error(err or "GUI driver unavailable", compact=args.compact)

    if args.action == "compile":
        emit_json({"ok": True, "binary": str(bin_path), "source": str(SWIFT_SOURCE)}, compact=args.compact)
        return 0

    driver_args: list[str] = [str(bin_path), args.action]
    if args.window and args.action in ("status", "read", "send"):
        driver_args += ["--window", args.window]

    tmp_prompt_file: str | None = None
    if args.action == "read":
        driver_args += ["--tail", str(args.tail), "--format", "json"]
    elif args.action == "send":
        prompt, perr = load_prompt_text(args)
        if perr or prompt is None:
            return emit_error(perr or "Missing prompt", hint="Pass --prompt or --prompt-file for gui send.", compact=args.compact)
        fd, tmp_prompt_file = tempfile.mkstemp(prefix="agent_controller_gui_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        driver_args += ["--file", tmp_prompt_file, "--wait", str(args.wait)]
        if args.verify:
            driver_args += ["--verify", args.verify]

    try:
        proc = subprocess.run(
            driver_args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(args.wait + 30, 60) if args.action == "send" else 30,
            check=False,
        )
    finally:
        if tmp_prompt_file:
            Path(tmp_prompt_file).unlink(missing_ok=True)

    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)

    objs = run_json_objects(proc.stdout)
    if objs:
        emit_json(objs[-1], compact=args.compact)
    else:
        emit_json({"ok": proc.returncode == 0, "raw_output": proc.stdout.strip()}, compact=args.compact)
    return proc.returncode


def cmd_self_test(args: argparse.Namespace) -> int:
    results: list[dict[str, Any]] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        results.append({"name": name, "passed": bool(condition), "detail": detail})

    # 1. Cursor JSON parser
    c_raw = json.dumps({"type": "result", "is_error": False, "result": "CURSOR_OK", "session_id": "cid-1", "duration_ms": 123})
    c_parsed = parse_cursor_output(c_raw, None)
    check("parse_cursor_output", c_parsed["session_id"] == "cid-1" and c_parsed["reply"] == "CURSOR_OK" and not c_parsed["is_error"])

    # 2. Copilot JSONL parser (matches verified v1.0.129 schema)
    cop_raw = "\n".join(
        [
            json.dumps({"type": "session.start", "data": {"sessionId": "uuid-cop-1"}}),
            json.dumps({"type": "assistant.message", "data": {"content": "thinking...", "phase": "commentary", "model": "m1"}}),
            json.dumps({"type": "assistant.message", "data": {"content": "FINAL_OK", "phase": "final_answer", "model": "m1"}}),
            json.dumps({"type": "result", "sessionId": "uuid-cop-1", "exitCode": 0, "usage": {"premiumRequests": 1}}),
        ]
    )
    cop_parsed = parse_copilot_output(cop_raw, None)
    check(
        "parse_copilot_output",
        cop_parsed["session_id"] == "uuid-cop-1" and cop_parsed["reply"] == "FINAL_OK" and cop_parsed["model"] == "m1" and not cop_parsed["is_error"],
    )

    # 3. Claude JSON parser
    cl_raw = json.dumps({"type": "result", "is_error": False, "result": "CLAUDE_OK", "session_id": "cl-1"})
    cl_parsed = parse_claude_output(cl_raw, None)
    check("parse_claude_output", cl_parsed["session_id"] == "cl-1" and cl_parsed["reply"] == "CLAUDE_OK")

    # 4. Codex JSONL parser
    cx_raw = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-99"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "CODEX_OK"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}),
        ]
    )
    cx_parsed = parse_codex_output(cx_raw, None)
    check("parse_codex_output", cx_parsed["session_id"] == "th-99" and cx_parsed["reply"] == "CODEX_OK")

    # 5. Command builders & read-only invariants
    argv_cop, warns_cop = build_headless_command(
        target="copilot",
        binary="/opt/homebrew/bin/copilot",
        workspace="/tmp",
        prompt="hello",
        session_id="uuid-1",
        session_name=None,
        read_only=True,
        allow_all=False,
        approve_mcps=False,
        disable_builtin_mcps=True,
        disable_mcp_servers=["runlayer-plugin"],
        deny_tools=["mcp:confluence*"],
        add_dirs=[],
        model=None,
        agent=None,
        mode=None,
    )
    check(
        "build_copilot_readonly_argv",
        "--no-ask-user" in argv_cop
        and "--resume" in argv_cop
        and "uuid-1" in argv_cop
        and "--disable-builtin-mcps" in argv_cop
        and "--disable-mcp-server" in argv_cop
        and "runlayer-plugin" in argv_cop
        and argv_cop.count("--deny-tool") == 3
        and not warns_cop,
    )

    argv_cur, warns_cur = build_headless_command(
        target="cursor",
        binary="cursor-agent",
        workspace="/tmp",
        prompt="hello",
        session_id="chat-1",
        session_name=None,
        read_only=True,
        allow_all=False,
        approve_mcps=True,
        disable_builtin_mcps=False,
        disable_mcp_servers=[],
        deny_tools=[],
        add_dirs=["/extra"],
        model="gpt-5",
        agent=None,
        mode=None,
    )
    check(
        "build_cursor_readonly_argv",
        "--trust" in argv_cur
        and "--mode" in argv_cur
        and "ask" in argv_cur
        and "--approve-mcps" in argv_cur
        and "--resume" in argv_cur
        and "chat-1" in argv_cur
        and not warns_cur,
    )

    # 6. Swift source presence
    check("swift_source_present", SWIFT_SOURCE.is_file(), str(SWIFT_SOURCE))

    passed = sum(1 for r in results if r["passed"])
    ok = passed == len(results)
    emit_json({"ok": ok, "passed": passed, "total": len(results), "checks": results}, compact=args.compact)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent_controller.py",
        description="Unified non-interactive controller for driving Cursor, GitHub Copilot, Claude Code, and Codex.",
        epilog="Exit codes: 0=success, 1=usage/config/target error, 2=timeout.",
    )
    p.add_argument("--compact", action="store_true", help="Emit single-line JSON on stdout.")
    sub = p.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", help="Detect installed coding-agent CLIs and optional macOS Cursor GUI windows.")
    p_disc.add_argument("--probe-gui", action="store_true", help="Compile/run cursor-ax-driver to inspect open Cursor windows on macOS.")
    p_disc.set_defaults(func=cmd_discover)

    p_send = sub.add_parser("send", help="Send a single non-interactive turn to a target agent CLI and return normalized JSON.")
    p_send.add_argument("--target", required=True, choices=TARGETS, help="Target coding agent CLI.")
    p_send.add_argument("--workspace", default=".", help="Target workspace directory (default: current directory).")
    p_send.add_argument("--prompt", help="Prompt text to send (mutually exclusive with --prompt-file).")
    p_send.add_argument("--prompt-file", help="Path to UTF-8 text file containing the prompt.")
    p_send.add_argument("--session", help="Existing session_id / chat_id to resume multi-turn context.")
    p_send.add_argument("--session-name", help="Optional human name for a new Copilot session.")
    p_send.add_argument("--read-only", action="store_true", help="Restrict target to read-only/Q&A mode (recommended default for probes).")
    p_send.add_argument("--allow-all", action="store_true", help="Auto-approve target tool executions (mutually exclusive with --read-only).")
    p_send.add_argument("--approve-mcps", action="store_true", help="Auto-approve MCP servers (Cursor).")
    p_send.add_argument("--disable-builtin-mcps", action="store_true", help="Disable built-in MCPs for faster cold start (Copilot).")
    p_send.add_argument("--disable-mcp-server", action="append", default=[], help="Disable a named MCP server for faster cold start (repeatable; Copilot).")
    p_send.add_argument("--deny-tool", action="append", default=[], help="Tool deny rule (repeatable; enforced natively by Copilot/Claude).")
    p_send.add_argument("--add-dir", action="append", default=[], help="Additional workspace directory (repeatable).")
    p_send.add_argument("--model", help="Override target model ID.")
    p_send.add_argument("--agent", help="Custom agent name (Copilot / Claude).")
    p_send.add_argument("--mode", choices=("plan", "ask"), help="Execution mode override (Cursor).")
    p_send.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC, help=f"Per-turn timeout in seconds (default: {DEFAULT_TIMEOUT_SEC}).")
    p_send.add_argument("--max-reply-chars", type=int, default=DEFAULT_MAX_REPLY_CHARS, help=f"Truncate stdout reply above N chars and spill to cache file (0=unlimited, default: {DEFAULT_MAX_REPLY_CHARS}).")
    p_send.add_argument("--output-file", help="Write full reply text to this file in addition to JSON stdout.")
    p_send.add_argument("--ledger", help="Append structured per-turn JSONL audit record to this path.")
    p_send.add_argument("--dry-run", action="store_true", help="Print the exact argv that would be executed without invoking the target.")
    p_send.set_defaults(func=cmd_send)

    p_gui = sub.add_parser("gui", help="macOS Accessibility fallback for live Cursor / Grok Build Desktop windows.")
    p_gui.add_argument("action", choices=("compile", "list-windows", "status", "read", "send"), help="GUI action to run.")
    p_gui.add_argument("--window", help="Case-insensitive window title substring filter.")
    p_gui.add_argument("--tail", type=int, default=120, help="Number of trailing AX lines to read (default: 120).")
    p_gui.add_argument("--prompt", help="Prompt text for gui send.")
    p_gui.add_argument("--prompt-file", help="UTF-8 prompt file for gui send.")
    p_gui.add_argument("--verify", help="Substring verified in Prompt field before pressing Return.")
    p_gui.add_argument("--wait", type=int, default=180, help="Seconds to wait for Worked-for completion marker (default: 180; 0=no wait).")
    p_gui.set_defaults(func=cmd_gui)

    p_test = sub.add_parser("self-test", help="Run offline deterministic unit checks for parsers and command builders.")
    p_test.set_defaults(func=cmd_self_test)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
