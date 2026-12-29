#!/usr/bin/env python3
"""Desktop-First unified controller for Cursor Desktop and VS Code (GitHub Copilot) Desktop,
with an optional hardened Headless CLI fallback (--transport cli).

Design invariants:
- Zero third-party dependencies (Python 3.11+ stdlib + native macOS Swift AX engine).
- Session-centric cohesion: target, window/workspace, permission, circuit breakers,
  and audit ledger are bound once in `start` and enforced deterministically by the tool.
- Strict stream separation: stdout is always valid JSON; diagnostics stream to stderr.
- Bounded context protection: stdout replies are always capped by --max-reply-chars even
  when --output-file is provided.
- Exit codes: 0=ok, 1=config/target error, 2=timeout, 3=circuit breaker, 4=waiting for card/action.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Ensure local sibling package `controller` resolves regardless of caller cwd
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from controller import cli_fallback, desktop_transport, matrix_verify, session_reader, session_store
from controller.models import (
    ALL_CLI_TARGETS,
    DEFAULT_CLI_TIMEOUT_SEC,
    DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    DEFAULT_DESKTOP_TIMEOUT_SEC,
    DEFAULT_MAX_REPLY_CHARS,
    DEFAULT_MAX_TURNS,
    EXIT_CIRCUIT_BREAKER,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TIMEOUT,
    EXIT_WAITING_FOR_ACTION,
    PERMISSIONS,
    bound_reply_output,
    emit_error,
    emit_json,
    prune_empty,
)


def _driver_error_class(res: dict[str, Any] | None, *, default: str | None = None) -> str | None:
    if isinstance(res, dict):
        ec = res.get("errorClass") or res.get("error_class")
        if ec:
            return str(ec)
        err = str(res.get("error") or "")
        if "AXIsProcessTrusted=false" in err or "CGPreflightPostEventAccess=false" in err:
            return "permission"
    return default


def _is_pretty(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "pretty", False)) and not bool(getattr(args, "compact", False))


def _read_prompt(args: argparse.Namespace) -> tuple[str | None, str | None]:
    prompt_arg = getattr(args, "prompt", None)
    file_arg = getattr(args, "prompt_file", None)
    if prompt_arg is not None and file_arg is not None:
        return None, "Provide either --prompt or --prompt-file, not both."
    if file_arg is not None:
        p = Path(file_arg).expanduser()
        if not p.is_file():
            return None, f"Prompt file not found: {p}"
        text = p.read_text(encoding="utf-8").strip()
        return (text, None) if text else (None, f"Prompt file is empty: {p}")
    if prompt_arg == "-":
        text = sys.stdin.read().strip()
        return (text, None) if text else (None, "Stdin prompt ('--prompt -') was empty.")
    if prompt_arg is not None:
        text = prompt_arg.strip()
        return (text, None) if text else (None, "--prompt must be non-empty.")
    return None, "Missing prompt. Pass --prompt <text>, --prompt - (stdin), or --prompt-file <path>."


def _require_session(session_id: str, *, pretty: bool) -> tuple[dict[str, Any] | None, int]:
    rec = session_store.load_session(session_id)
    if rec is None:
        code = emit_error(
            f"Unknown session '{session_id}'.",
            hint="Run 'python3 scripts/agent_controller.py list' or create a new session with 'start'.",
            pretty=pretty,
        )
        return None, code
    if rec.get("status") == "stopped":
        code = emit_error(
            f"Session '{session_id}' is stopped.",
            hint="Start a new session with 'python3 scripts/agent_controller.py start ...'.",
            pretty=pretty,
        )
        return None, code
    return rec, EXIT_OK


def _lean_window_summary(w: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "index": w.get("index"),
        "title": w.get("title"),
        "hasPrompt": bool(w.get("hasPrompt")),
        "state": w.get("windowState"),
    }
    if w.get("chatTitle") and w.get("chatTitle") != w.get("title"):
        out["chatTitle"] = w["chatTitle"]
    if w.get("mode"):
        out["mode"] = w["mode"]
    if w.get("model"):
        out["model"] = w["model"]
    if w.get("busy"):
        out["busy"] = True
    if w.get("minimized"):
        out["minimized"] = True
    if w.get("turnCount"):
        out["turns"] = w["turnCount"]
    if w.get("pendingActionCount"):
        out["pendingActions"] = w["pendingActionCount"]
    return prune_empty(out, keep_keys=("index", "hasPrompt"))


def cmd_discover(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    desktop_apps: list[dict[str, Any]] = []
    desktop_err: dict[str, Any] = {}
    ax_trusted: bool | None = None
    post_trusted: bool | None = None
    ax_hint: str | None = None
    if platform.system() == "Darwin":
        rc, res = desktop_transport.desktop_discover(target=args.target)
        if rc == 0 and res.get("ok"):
            if "accessibilityTrusted" in res:
                ax_trusted = bool(res["accessibilityTrusted"])
            post_trusted = res.get("postEventTrusted")
            if res.get("hint"):
                ax_hint = str(res["hint"])
            for app in res.get("apps", []):
                entry: dict[str, Any] = {"app": app.get("app"), "running": bool(app.get("running"))}
                if entry["running"]:
                    entry["windows"] = [_lean_window_summary(w) for w in app.get("windows", [])]
                desktop_apps.append(entry)
        else:
            desktop_err["error"] = res.get("error")
            if res.get("hint"):
                desktop_err["hint"] = res["hint"]

    payload: dict[str, Any] = {
        "ok": True,
        "caller": desktop_transport.detect_caller_desktop_host(),
        "apps": desktop_apps,
    }
    if ax_trusted is False or post_trusted is False:
        if ax_trusted is False:
            payload["accessibilityTrusted"] = False
        if post_trusted is False:
            payload["postEventTrusted"] = False
        if ax_hint:
            payload["hint"] = ax_hint
    if desktop_err:
        payload["desktop_error"] = desktop_err
    if args.include_cli or platform.system() != "Darwin":
        payload["cli"] = {
            k: prune_empty({"available": v["available"], "version": v["version"], "tier": v["tier"]}, keep_keys=("available",))
            for k, v in cli_fallback.discover_cli_targets().items()
        }
    emit_json(prune_empty(payload, keep_keys=("ok", "apps")), pretty=pretty)
    return EXIT_OK


def cmd_chats(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rc, res = desktop_transport.desktop_chats(target=args.target, window=args.window)
    if rc != 0 or not res.get("ok"):
        return emit_error(str(res.get("error") or "Failed to list chats."), hint=res.get("hint"), code=rc or EXIT_ERROR, pretty=pretty)
    emit_json(
        prune_empty(
            {
                "ok": True,
                "window": res.get("window"),
                "current": res.get("currentChat"),
                "chats": [("* " if c.get("selected") else "") + c["title"] for c in res.get("chats", [])],
            },
            keep_keys=("ok", "chats"),
        ),
        pretty=pretty,
    )
    return EXIT_OK


# discover flag -> (Settings pane name, deep link). Order matters: Accessibility first.
_PERMISSION_PANES = {
    "accessibilityTrusted": ("Accessibility", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"),
    "postEventTrusted": ("Input Monitoring", "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"),
}


def cmd_grant_accessibility(args: argparse.Namespace) -> int:
    """Build the driver if needed, guide one-time macOS Accessibility + Input Monitoring consent, and poll until granted."""
    pretty = _is_pretty(args)
    if platform.system() != "Darwin":
        return emit_error("Accessibility permission only applies to macOS.", hint="Use --transport cli.", error_class="config", pretty=pretty)

    # Pre-build explicitly so missing Xcode CLT / compile errors fail fast instead of opening System Settings.
    _, build_err = desktop_transport.ensure_desktop_driver()
    if build_err:
        return emit_error(build_err, error_class="config", pretty=pretty)

    def check_missing(prompt: bool = False) -> tuple[str | None, dict[str, Any] | None]:
        _, res = desktop_transport.desktop_discover(prompt_permissions=prompt)
        if not res.get("ok"):
            return None, res
        return next((k for k in _PERMISSION_PANES if res.get(k) is False), None), None

    missing, err_res = check_missing(prompt=True)
    if err_res is not None:
        return emit_error(
            str(err_res.get("error") or "Desktop driver probe failed."),
            hint=err_res.get("hint"),
            error_class=_driver_error_class(err_res, default="target_error"),
            pretty=pretty,
        )
    if missing is None:
        emit_json({"ok": True, "accessibilityTrusted": True, "postEventTrusted": True}, pretty=pretty)
        return EXIT_OK

    # Reveal AgentControllerDriver.app in Finder behind System Settings so if macOS did not auto-list it,
    # the user can drag-and-drop it into the list in one motion (no typing or Cmd+Shift+G needed).
    exe = str(desktop_transport.driver_app_path())
    subprocess.run(["open", "-R", exe], check=False)

    pane_keys = list(_PERMISSION_PANES.keys())
    deadline = time.monotonic() + args.wait
    announced: str | None = None
    while missing is not None and time.monotonic() < deadline:
        if missing != announced:
            if announced is not None:
                print(f"Granted: {_PERMISSION_PANES[announced][0]}!", file=sys.stderr, flush=True)
            pane, url = _PERMISSION_PANES[missing]
            step = pane_keys.index(missing) + 1
            print(
                f"[{step}/{len(pane_keys)}] ACTION REQUIRED (one-time): in System Settings -> Privacy & Security -> {pane}, "
                f"switch ON 'AgentControllerDriver' (if not listed yet, drag 'AgentControllerDriver.app' from the open Finder window into the list; path: {exe}).\n"
                f"Waiting up to {int(max(1, deadline - time.monotonic()))}s...",
                file=sys.stderr,
                flush=True,
            )
            subprocess.run(["open", url], check=False)
            announced = missing
        time.sleep(2)
        missing, err_res = check_missing()
        if err_res is not None:
            return emit_error(
                str(err_res.get("error") or "Desktop driver probe failed."),
                hint=err_res.get("hint"),
                error_class=_driver_error_class(err_res, default="target_error"),
                pretty=pretty,
            )
    if missing is None:
        print("All required permissions granted (one-time; survives future skill updates).", file=sys.stderr, flush=True)
        emit_json({"ok": True, "accessibilityTrusted": True, "postEventTrusted": True}, pretty=pretty)
        return EXIT_OK
    pane = _PERMISSION_PANES[missing][0]
    return emit_error(
        f"{pane} permission still not granted after {args.wait}s.",
        hint=f"Grant {pane} to '{exe}' (drag it from Finder into System Settings -> Privacy & Security -> {pane}), then re-run 'grant-accessibility' — or use --transport cli.",
        error_class="permission",
        code=EXIT_TIMEOUT,
        pretty=pretty,
    )


def _is_placeholder_chat_title(title: str | None) -> bool:
    clean = str(title or "").strip().lower()
    if clean.startswith("chat:"):
        clean = clean[5:].strip()
    return clean in ("", "new agent", "new chat", "new session")


def _reconcile_with_store(rec: dict[str, Any], res: dict[str, Any], rc: int) -> tuple[int, str, str, list[dict[str, Any]], str]:
    """After the DOM trigger, make the native session store authoritative.

    Returns (exit_code, reply, reply_source, subagents_spawned, turn_error). Uses rec["pending"],
    the pre-send context saved by 'send' so that 'wait'/'click' apply the same freshness gate.
    """
    pending = rec.get("pending") or {}
    reply = str(res.get("latestReply") or "")
    needle = pending.get("needle")

    def resolve() -> str | None:
        return session_reader.resolve_native_session_id(
            target=rec["target"], prompt_needle=needle, since_ts=pending.get("since"), chat_title=res.get("chatTitle")
        )

    native_sid = rec.get("target_session_id")
    if not native_sid:
        native_sid = resolve()
        if native_sid:
            rec["target_session_id"] = native_sid
    if rc not in (EXIT_OK, EXIT_TIMEOUT):
        return rc, reply, "dom", [], ""

    fetched: dict[str, Any] = {}
    if native_sid:
        fetched = session_reader.fetch_fresh_turn_from_store(
            target=rec["target"],
            session_id=native_sid,
            prompt_needle=needle,
            before_store_turns=pending.get("before_turns"),
            before_subagent_ids=set(pending.get("before_subagents") or []),
            dom_reply=reply if rc == EXIT_OK else None,
        )
    if not fetched.get("fresh") and fetched.get("stale_reason") != "dom_newer_than_store" and needle:
        # The bound id may be wrong (pre-bound by title, or the chat was switched in the UI)
        other = resolve()
        if other and other != native_sid:
            rec["target_session_id"] = other
            fetched = session_reader.fetch_fresh_turn_from_store(
                target=rec["target"],
                session_id=other,
                prompt_needle=needle,
                dom_reply=reply if rc == EXIT_OK else None,
            )

    if not fetched.get("fresh"):
        if fetched.get("stale_reason") == "dom_newer_than_store":
            return rc, reply, "dom_newer_than_store", [], ""
        return rc, reply, "dom_pending_store", [], ""

    store_title = str(fetched.get("title") or "").strip()
    if store_title and not _is_placeholder_chat_title(store_title) and _is_placeholder_chat_title(rec.get("chat_title")):
        rec["chat_title"] = store_title

    error = str(fetched.get("error") or "")
    if rc == EXIT_TIMEOUT and not error:
        return rc, reply, "dom", [], ""
    return (
        EXIT_ERROR if error else rc,
        str(fetched.get("reply") or ("" if error else reply)),
        str(fetched.get("source") or "store"),
        list(fetched.get("subagents_spawned") or []),
        error,
    )


def _execute_send(rec: dict[str, Any], prompt: str, args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    reply_only = bool(getattr(args, "reply_only", False))
    turns_done = int(rec.get("turns_completed") or 0)
    max_turns = int(rec.get("max_turns") or DEFAULT_MAX_TURNS)
    if max_turns > 0 and turns_done >= max_turns:
        return emit_error(
            f"Circuit breaker tripped: session '{rec['session']}' reached max_turns ({turns_done}/{max_turns}).",
            hint="Inspect progress, stop this session, or start a fresh session with a higher --max-turns if intended.",
            code=EXIT_CIRCUIT_BREAKER,
            pretty=pretty,
            extra={"circuit_breaker": "max_turns_exceeded", "turns": turns_done, "max_turns": max_turns},
        )

    max_chars_arg = getattr(args, "max_reply_chars", None)
    max_chars = max_chars_arg if max_chars_arg is not None else int(rec.get("max_reply_chars") or DEFAULT_MAX_REPLY_CHARS)
    output_file = getattr(args, "output_file", None)
    transport = rec["transport"]

    if transport == "desktop":
        timeout_arg = getattr(args, "timeout", None)
        wait_sec = timeout_arg if timeout_arg is not None else DEFAULT_DESKTOP_TIMEOUT_SEC
        stall_arg = getattr(args, "stall_timeout", None)
        stall_sec = stall_arg if stall_arg is not None else DEFAULT_DESKTOP_STALL_TIMEOUT_SEC
        send_started_at = time.time()

        # Snapshot pre-turn native store baseline (when already bound) for freshness, subagent delta & real chat title
        existing_sid = rec.get("target_session_id")
        watch_path = session_reader.native_watch_path(rec["target"], existing_sid)
        before_store_turns: int | None = None
        before_subagent_ids: set[str] = set()
        if existing_sid:
            pre_snap = session_reader.read_native_session(
                target=rec["target"],
                session_id=existing_sid,
                turns_limit=1,
                include_subagents=True,
            )
            if pre_snap.get("ok"):
                before_store_turns = int(pre_snap.get("turn_count") or 0)
                before_subagent_ids = {str(s.get("id")) for s in (pre_snap.get("subagents") or []) if s.get("id")}
                store_title = str(pre_snap.get("title") or "").strip()
                if store_title and not _is_placeholder_chat_title(store_title) and _is_placeholder_chat_title(rec.get("chat_title")):
                    rec["chat_title"] = store_title

        expected_chat = str(rec.get("chat_title") or "").strip()
        if _is_placeholder_chat_title(expected_chat):
            expected_chat = ""

        # Step 1+2: Send via Desktop AX (with atomic Chat Title Guard) and track DOM + per-session disk activity
        rc, res = desktop_transport.desktop_send(
            target=rec["target"],
            prompt=prompt,
            window=rec.get("window"),
            expected_chat=expected_chat or None,
            verify=getattr(args, "verify", None),
            wait_sec=wait_sec,
            stall_timeout_sec=stall_sec,
            watch_file=str(watch_path) if watch_path else None,
            restore_focus=bool(rec.get("restore_focus", True)),
            allow_focus_fallback=bool(rec.get("allow_focus_fallback", True)),
        )

        # If the chat was renamed in the IDE, refresh its latest title from the native store and retry once
        if rc != EXIT_OK and _driver_error_class(res) == "session_drifted" and existing_sid:
            refreshed = session_reader.read_native_session(target=rec["target"], session_id=existing_sid, turns_limit=1)
            new_title = str(refreshed.get("title") or "").strip() if refreshed.get("ok") else ""
            if new_title and not _is_placeholder_chat_title(new_title) and new_title.lower() != expected_chat.lower():
                rec["chat_title"] = new_title
                rc, res = desktop_transport.desktop_send(
                    target=rec["target"],
                    prompt=prompt,
                    window=rec.get("window"),
                    expected_chat=new_title,
                    verify=getattr(args, "verify", None),
                    wait_sec=wait_sec,
                    stall_timeout_sec=stall_sec,
                    watch_file=str(watch_path) if watch_path else None,
                    restore_focus=bool(rec.get("restore_focus", True)),
                    allow_focus_fallback=bool(rec.get("allow_focus_fallback", True)),
                )

        # Step 3: Bind native target_session_id and read the authoritative reply + subagent delta from native store
        native_sid = existing_sid
        reply = str(res.get("latestReply") or "")
        reply_source = "dom"
        subagents_spawned: list[dict[str, Any]] = []
        turn_error = ""
        if res.get("sent"):
            rec["pending"] = {
                "needle": prompt[:80],
                "since": send_started_at,
                "before_turns": before_store_turns,
                "before_subagents": sorted(before_subagent_ids),
                "baseline": res.get("baseline"),
            }
            if wait_sec > 0:
                rc, reply, reply_source, subagents_spawned, turn_error = _reconcile_with_store(rec, res, rc)
                if rc in (EXIT_OK, EXIT_ERROR):
                    rec.pop("pending", None)
            elif not native_sid:
                rec["target_session_id"] = session_reader.resolve_native_session_id(
                    target=rec["target"], prompt_needle=prompt[:80], since_ts=send_started_at
                )
            native_sid = rec.get("target_session_id")

        bounded, truncated, reply_file = bound_reply_output(
            reply,
            tag=f"desktop-{rec['target']}",
            max_reply_chars=max_chars,
            output_file=output_file,
        )

        next_turn = turns_done + 1 if res.get("sent") else turns_done
        rec["turns_completed"] = next_turn
        if res.get("chatTitle") and not _is_placeholder_chat_title(res.get("chatTitle")):
            rec["chat_title"] = res["chatTitle"]
        session_store.save_session(rec)

        session_store.append_ledger(
            rec.get("ledger"),
            {
                "session": rec["session"],
                "transport": "desktop",
                "target": rec["target"],
                "target_session_id": native_sid,
                "turn": next_turn,
                "ok": bool(res.get("ok")) and not turn_error,
                "exit_code": rc,
                "waiting_for_action": bool(res.get("waitingForAction", False)),
                "chat_rebound": bool(res.get("chatRebound", False)),
                "sticky_stop": bool(res.get("stickyStop", False)),
                "send_method": res.get("sendMethod"),
                "reply_source": reply_source,
                "subagents_spawned": len(subagents_spawned),
                "window_state_before": res.get("windowStateBefore"),
                "window_state_after": res.get("windowStateAfter"),
                "prompt_preview": prompt[:200],
                "reply_preview": bounded[:300],
            },
        )

        if reply_only and rc == EXIT_OK:
            print(bounded)
            return rc

        store_file = session_reader.native_store_path(rec["target"], native_sid)
        out: dict[str, Any] = {
            "ok": bool(res.get("ok")) and not turn_error,
            "session": rec["session"],
            "target_session_id": native_sid,
            "store_path": str(store_file) if store_file else None,
            "turn": next_turn,
            "send_method": res.get("sendMethod"),
            "reply_source": reply_source if wait_sec > 0 else None,
            "reply": bounded,
        }
        if res.get("chatRebound"):
            out["chat_rebound"] = True
        if res.get("stickyStop"):
            out["sticky_stop"] = True
        if res.get("domTruncated") and reply_source.startswith("dom"):
            out["dom_truncated"] = True
        if subagents_spawned:
            out["subagents_spawned"] = subagents_spawned
        if res.get("windowStateBefore") and res.get("windowStateBefore") != "foreground_top":
            out["state"] = res["windowStateBefore"]
        if res.get("waitingForAction"):
            out["waiting_for_action"] = True
            out["pendingActions"] = res.get("pendingActions", [])
        elif res.get("pendingActions"):
            # Only surface non-stop blocking actions if present
            non_stop = [a for a in res["pendingActions"] if a.get("category") != "stop"]
            if non_stop:
                out["pendingActions"] = non_stop
        if truncated:
            out["truncated"] = True
        if reply_file:
            out["reply_file"] = reply_file
        if rc != EXIT_OK:
            out["exit_code"] = rc
            if res.get("stalled"):
                out["stalled"] = True
                out["idle_sec"] = res.get("idleSec")
            ec = "target_error" if turn_error else _driver_error_class(res)
            if ec:
                out["error_class"] = ec
            for k in ("expectedChat", "actualChat", "available", "candidates"):
                if k in res:
                    out[k] = res[k]
        if turn_error:
            out["error"] = f"Target turn failed: {turn_error}"
        elif res.get("error"):
            out["error"] = res["error"]
        if res.get("hint"):
            out["hint"] = res["hint"]
        emit_json(prune_empty(out, keep_keys=("ok", "session", "turn", "reply")), pretty=pretty)
        return rc

    # CLI fallback send
    timeout_arg = getattr(args, "timeout", None)
    timeout_sec = timeout_arg if timeout_arg is not None else DEFAULT_CLI_TIMEOUT_SEC
    dry_run = bool(getattr(args, "dry_run", False))
    is_new = rec.get("target_session_id") is None
    rc, res = cli_fallback.cli_send_turn(
        target=rec["target"],
        workspace=rec["workspace"],
        prompt=prompt,
        target_session_id=rec.get("target_session_id"),
        is_new_session=is_new,
        permission=rec.get("permission", "read-only"),
        mcp_profile=rec.get("mcp_profile", "none"),
        deny_tools=rec.get("deny_tools", []),
        add_dirs=rec.get("add_dirs", []),
        model=rec.get("model"),
        agent=rec.get("agent"),
        timeout=timeout_sec,
        dry_run=dry_run,
    )
    if dry_run:
        res["session"] = rec["session"]
        emit_json(res, pretty=pretty)
        return rc

    if res.get("target_session_id"):
        rec["target_session_id"] = res["target_session_id"]
    next_turn = turns_done + 1
    rec["turns_completed"] = next_turn
    session_store.save_session(rec)

    raw_reply = str(res.get("reply") or res.get("partial_reply") or "")
    bounded, truncated, reply_file = bound_reply_output(
        raw_reply,
        tag=f"cli-{rec['target']}",
        max_reply_chars=max_chars,
        output_file=output_file,
    )
    session_store.append_ledger(
        rec.get("ledger"),
        {
            "session": rec["session"],
            "transport": "cli",
            "target": rec["target"],
            "target_session_id": rec.get("target_session_id"),
            "turn": next_turn,
            "ok": bool(res.get("ok")),
            "exit_code": rc,
            "duration_ms": res.get("duration_ms"),
            "prompt_preview": prompt[:200],
            "reply_preview": bounded[:300],
        },
    )

    if reply_only and rc == EXIT_OK:
        print(bounded)
        return rc

    out = {
        "ok": bool(res.get("ok")),
        "session": rec["session"],
        "target_session_id": rec.get("target_session_id"),
        "turn": next_turn,
        "reply": bounded,
    }
    if truncated:
        out["truncated"] = True
    if reply_file:
        out["reply_file"] = reply_file
    if rc != EXIT_OK:
        out["exit_code"] = rc
    if res.get("error"):
        out["error"] = res["error"]
    if res.get("hint"):
        out["hint"] = res["hint"]
    if res.get("warnings"):
        out["warnings"] = res["warnings"]
    emit_json(prune_empty(out, keep_keys=("ok", "session", "turn", "reply")), pretty=pretty)
    return rc


def cmd_start(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    has_initial_prompt = (getattr(args, "prompt", None) is not None) or (getattr(args, "prompt_file", None) is not None)
    initial_prompt: str | None = None
    if has_initial_prompt:
        initial_prompt, perr = _read_prompt(args)
        if perr or initial_prompt is None:
            return emit_error(perr or "Invalid prompt", pretty=pretty)

    transport = args.transport
    if transport == "desktop":
        try:
            desktop_target = desktop_transport.normalize_desktop_target(args.target)
        except ValueError as exc:
            return emit_error(str(exc), pretty=pretty)

        caller_host = desktop_transport.detect_caller_desktop_host()
        if caller_host == desktop_target and not args.allow_self_control:
            return emit_error(
                f"Self-control guard blocked targeting '{desktop_target}' from inside '{caller_host}'.",
                hint=(
                    "Control the OTHER desktop IDE (e.g. VS Code -> cursor, or Cursor -> vscode), "
                    "pass --allow-self-control to target an isolated separate window, or use --transport cli."
                ),
                pretty=pretty,
                extra={"caller_host": caller_host, "target": desktop_target},
            )

        if args.new_chat and (args.chat_title or args.session_id):
            return emit_error("--new-chat cannot be combined with --chat-title/--session-id.", pretty=pretty)

        # Attach to an EXISTING conversation: by native --session-id (title looked up in the store) or by --chat-title.
        chat_title = args.chat_title
        if args.session_id and not chat_title:
            meta = session_reader.read_native_session(target=desktop_target, session_id=args.session_id, turns_limit=1)
            if not meta.get("ok"):
                return emit_error(
                    f"Native session '{args.session_id}' not found for {desktop_target}.",
                    hint="Run 'sessions' to list valid native session ids.",
                    pretty=pretty,
                )
            chat_title = str(meta.get("title") or "").strip() or None
            if not chat_title:
                return emit_error(
                    f"Native session '{args.session_id}' has no title to locate in the UI.",
                    hint="Open that chat manually or pass --chat-title '<sidebar title>'.",
                    pretty=pretty,
                )

        if chat_title:
            rc, snap = desktop_transport.desktop_open_chat(
                target=desktop_target,
                title=chat_title,
                window=args.window,
                restore_focus=not args.no_restore_focus,
            )
        elif args.new_chat:
            rc, snap = desktop_transport.desktop_new_chat(
                target=desktop_target,
                window=args.window,
                workspace_name=args.workspace_name,
                restore_focus=not args.no_restore_focus,
            )
        else:
            rc, snap = desktop_transport.desktop_status(target=desktop_target, window=args.window)

        if rc != 0 or not snap.get("ok"):
            return emit_error(
                str(snap.get("error") or f"Failed to attach to {desktop_target} desktop window."),
                hint=snap.get("hint"),
                code=rc if rc != 0 else EXIT_ERROR,
                pretty=pretty,
                extra={k: snap[k] for k in ("candidates", "available") if k in snap},
            )

        if not snap.get("hasChatPanel") or not snap.get("hasPrompt"):
            return emit_error(
                f"Desktop window '{snap.get('window')}' does not expose an active Chat prompt.",
                hint=f"Open the Chat/Agent sidebar in {snap.get('appName') or desktop_target} and retry.",
                pretty=pretty,
                extra={"window": snap.get("window"), "hasChatPanel": snap.get("hasChatPanel"), "hasPrompt": snap.get("hasPrompt")},
            )

        native_sid = args.session_id
        if not native_sid and not args.new_chat:
            native_sid = session_reader.resolve_native_session_id(
                target=desktop_target,
                chat_title=snap.get("chatTitle"),
            )

        rec = session_store.create_session(
            {
                "transport": "desktop",
                "target": desktop_target,
                "target_session_id": native_sid,
                "window": args.window or snap.get("window"),
                "window_index": snap.get("windowIndex"),
                "chat_title": snap.get("chatTitle", ""),
                "max_turns": args.max_turns,
                "max_reply_chars": args.max_reply_chars,
                "restore_focus": not args.no_restore_focus,
                "allow_focus_fallback": not args.no_focus_fallback,
                "ledger": str(Path(args.ledger).expanduser()) if args.ledger else None,
            }
        )
        if initial_prompt is not None:
            return _execute_send(rec, initial_prompt, args)

        emit_json(
            prune_empty(
                {
                    "ok": True,
                    "session": rec["session"],
                    "target": desktop_target,
                    "target_session_id": native_sid,
                    "window": snap.get("window"),
                    "state": snap.get("windowState"),
                    "mode": snap.get("mode"),
                    "model": snap.get("model"),
                    "busy": True if snap.get("busy") else None,
                    "pendingActions": snap.get("pendingActions"),
                },
                keep_keys=("ok", "session", "target", "window"),
            ),
            pretty=pretty,
        )
        return EXIT_OK

    # Optional CLI fallback session
    cli_target = args.target.lower()
    if cli_target == "vscode":
        cli_target = "copilot"
    if cli_target not in ALL_CLI_TARGETS:
        return emit_error(
            f"Unsupported CLI target '{args.target}'.",
            hint=f"Choose from: {', '.join(ALL_CLI_TARGETS)}.",
            pretty=pretty,
        )
    workspace = str(Path(args.workspace).expanduser().resolve())
    if not Path(workspace).is_dir():
        return emit_error(f"Workspace directory does not exist: {workspace}", pretty=pretty)

    if cli_target == "copilot":
        for rule in args.deny_tool or []:
            ok_rule, err = cli_fallback.validate_copilot_deny_rule(rule)
            if not ok_rule:
                return emit_error(err or f"Invalid rule: {rule}", pretty=pretty)

    bname = cli_fallback.target_binary_name(cli_target)
    if not cli_fallback.find_binary(bname):
        return emit_error(
            f"Target CLI '{bname}' not found on PATH.",
            hint="Use --transport desktop (default on macOS) or install the target CLI.",
            pretty=pretty,
        )

    rec = session_store.create_session(
        {
            "transport": "cli",
            "target": cli_target,
            "workspace": workspace,
            "target_session_id": args.session_id,
            "permission": args.permission,
            "mcp_profile": args.mcp_profile,
            "deny_tools": list(args.deny_tool or []),
            "add_dirs": list(args.add_dir or []),
            "model": args.model,
            "agent": args.agent,
            "max_turns": args.max_turns,
            "max_reply_chars": args.max_reply_chars,
            "ledger": str(Path(args.ledger).expanduser()) if args.ledger else None,
        }
    )
    if initial_prompt is not None:
        return _execute_send(rec, initial_prompt, args)

    emit_json(
        {
            "ok": True,
            "session": rec["session"],
            "transport": "cli",
            "target": cli_target,
            "permission": rec["permission"],
        },
        pretty=pretty,
    )
    return EXIT_OK


def cmd_send(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rec, err_code = _require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code

    prompt, perr = _read_prompt(args)
    if perr or prompt is None:
        return emit_error(perr or "Invalid prompt", pretty=pretty)

    return _execute_send(rec, prompt, args)


def cmd_rebind(args: argparse.Namespace) -> int:
    """Re-attach an existing desktop controller session to its chat/window while preserving turn count & ledger."""
    pretty = _is_pretty(args)
    rec = session_store.load_session(args.session)
    if rec is None:
        return emit_error(
            f"Unknown session '{args.session}'.",
            hint="Run 'python3 scripts/agent_controller.py list --all' to see existing session handles.",
            pretty=pretty,
        )
    if rec.get("transport") != "desktop":
        return emit_error("rebind is only applicable to desktop sessions.", error_class="config", pretty=pretty)

    desktop_target = rec["target"]
    target_window = args.window or rec.get("window")
    native_sid = args.session_id or rec.get("target_session_id")
    chat_title = args.chat_title

    if not chat_title and native_sid:
        meta = session_reader.read_native_session(target=desktop_target, session_id=native_sid, turns_limit=1)
        if meta.get("ok"):
            store_title = str(meta.get("title") or "").strip()
            if store_title and not _is_placeholder_chat_title(store_title):
                chat_title = store_title
    if not chat_title and not _is_placeholder_chat_title(rec.get("chat_title")):
        chat_title = str(rec.get("chat_title") or "").strip()

    restore_focus = not bool(args.no_restore_focus) if args.no_restore_focus else bool(rec.get("restore_focus", True))
    if chat_title:
        rc, snap = desktop_transport.desktop_open_chat(
            target=desktop_target,
            title=chat_title,
            window=target_window,
            restore_focus=restore_focus,
        )
    else:
        rc, snap = desktop_transport.desktop_status(target=desktop_target, window=target_window)

    if rc != 0 or not snap.get("ok"):
        return emit_error(
            str(snap.get("error") or f"Failed to rebind session '{rec['session']}'."),
            hint=snap.get("hint"),
            error_class=_driver_error_class(snap, default="session_drifted"),
            code=rc if rc != 0 else EXIT_ERROR,
            pretty=pretty,
            extra={k: snap[k] for k in ("candidates", "available") if k in snap},
        )

    if not snap.get("hasChatPanel") or not snap.get("hasPrompt"):
        return emit_error(
            f"Desktop window '{snap.get('window')}' does not expose an active Chat prompt.",
            hint=f"Open the Chat/Agent sidebar in {snap.get('appName') or desktop_target} and retry.",
            pretty=pretty,
        )

    rec["status"] = "active"
    rec["window"] = args.window or snap.get("window") or rec.get("window")
    if snap.get("windowIndex") is not None:
        rec["window_index"] = snap["windowIndex"]
    if snap.get("chatTitle") and not _is_placeholder_chat_title(snap.get("chatTitle")):
        rec["chat_title"] = snap["chatTitle"]
    elif chat_title:
        rec["chat_title"] = chat_title
    if native_sid:
        rec["target_session_id"] = native_sid
    session_store.save_session(rec)

    emit_json(
        prune_empty(
            {
                "ok": True,
                "rebound": True,
                "session": rec["session"],
                "target": desktop_target,
                "target_session_id": rec.get("target_session_id"),
                "window": rec.get("window"),
                "chat_title": rec.get("chat_title"),
                "turns": rec.get("turns_completed", 0),
                "max_turns": rec.get("max_turns", DEFAULT_MAX_TURNS),
                "ledger": rec.get("ledger"),
                "busy": True if snap.get("busy") else None,
            },
            keep_keys=("ok", "rebound", "session", "turns"),
        ),
        pretty=pretty,
    )
    return EXIT_OK


def _resolve_read_target(args: argparse.Namespace, *, pretty: bool) -> tuple[dict[str, Any] | None, str | None, str | None, int]:
    """Resolve (controller_session_rec_or_None, target_name, native_session_id, err_code)."""
    sess_arg = getattr(args, "session", None)
    target_arg = getattr(args, "target", None)
    native_id_arg = getattr(args, "session_id", None)
    source_pref = getattr(args, "source", "auto")

    if sess_arg:
        rec = session_store.load_session(sess_arg)
        if rec is None:
            code = emit_error(
                f"Unknown session '{sess_arg}'.",
                hint="Run 'list' for controller handles, or pass '--target copilot|cursor --session-id <uuid>'.",
                pretty=pretty,
            )
            return None, None, None, code
        return rec, str(rec["target"]), native_id_arg or rec.get("target_session_id"), EXIT_OK

    if target_arg and native_id_arg:
        return None, str(target_arg), str(native_id_arg), EXIT_OK

    if target_arg and source_pref == "ui":
        return None, str(target_arg), None, EXIT_OK

    code = emit_error(
        "Provide --session <controller-handle>, --target <app> --session-id <native-uuid>, or --target <app> --source ui.",
        hint="Run 'sessions' to discover native target session IDs on disk.",
        pretty=pretty,
    )
    return None, None, None, code


def _bound_turns(turns_list: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    per_turn_cap = max(2000, max_chars // max(len(turns_list), 1)) if max_chars > 0 else 0
    out: list[dict[str, Any]] = []
    for t in turns_list:
        txt = str(t.get("text") or "")
        item: dict[str, Any] = {"role": t.get("role"), "text": txt}
        if per_turn_cap > 0 and len(txt) > per_turn_cap:
            item["text"] = txt[:per_turn_cap] + "... [truncated]"
            item["truncated"] = True
        if t.get("tools"):
            item["tools"] = t["tools"]
        out.append(item)
    return out


def cmd_read(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rec, target, native_sid, err_code = _resolve_read_target(args, pretty=pretty)
    if err_code != EXIT_OK or target is None:
        return err_code

    max_chars = (
        args.max_reply_chars
        if args.max_reply_chars is not None
        else int((rec or {}).get("max_reply_chars") or DEFAULT_MAX_REPLY_CHARS)
    )
    source_pref = args.source  # auto | store | ui

    # 1. Native session-store data plane FIRST (zero UI scraping, complete history + subagents)
    if source_pref in ("auto", "store"):
        if not native_sid and rec and rec.get("transport") == "desktop":
            native_sid = session_reader.resolve_native_session_id(
                target=target,
                chat_title=rec.get("chat_title"),
            )
            if native_sid:
                rec["target_session_id"] = native_sid
                session_store.save_session(rec)

        if native_sid:
            native = session_reader.read_native_session(
                target=target,
                session_id=native_sid,
                turns_limit=args.turns,
                include_tools=args.include_tools,
                include_subagents=args.include_subagents,
            )
            native_has_data = bool(native.get("ok")) and (
                source_pref == "store"
                or bool(native.get("turns"))
                or int((rec or {}).get("turns_completed") or 0) == 0
            )
            if native_has_data:
                bounded_latest, truncated, reply_file = bound_reply_output(
                    str(native.get("latest_reply") or ""),
                    tag=f"read-{target}",
                    max_reply_chars=max_chars,
                    output_file=args.output_file,
                )
                if args.reply_only:
                    print(bounded_latest)
                    return EXIT_OK

                out: dict[str, Any] = {
                    "ok": True,
                    "session": rec["session"] if rec else None,
                    "target": native.get("target"),
                    "session_id": native_sid,
                    "source": native.get("source"),
                    "store_path": native.get("store_path"),
                    "title": native.get("title"),
                    "model": native.get("model"),
                    "busy": True if native.get("busy") else None,
                    "error": native.get("last_error"),
                    "total_turns": native.get("turn_count"),
                    "turns": _bound_turns(native.get("turns", []), max_chars),
                }
                if native.get("subagent_count"):
                    out["subagent_count"] = native["subagent_count"]
                    if args.include_subagents:
                        out["subagents"] = native.get("subagents", [])
                if truncated:
                    out["truncated"] = True
                if reply_file:
                    out["reply_file"] = reply_file
                emit_json(prune_empty(out, keep_keys=("ok", "session_id", "turns")), pretty=pretty)
                return EXIT_OK
            if native.get("error_class") == "schema_unsupported" or source_pref == "store":
                extra = {"store_path": native["store_path"]} if native.get("store_path") else None
                return emit_error(
                    str(native.get("error") or "Session not found in native store."),
                    hint=native.get("hint"),
                    error_class=native.get("error_class") or "target_error",
                    extra=extra,
                    pretty=pretty,
                )
        elif source_pref == "store":
            return emit_error(
                "No native target session_id bound to this session yet.",
                hint="Pass '--target copilot|cursor --session-id <uuid>' (from 'sessions') or send at least one turn first.",
                pretty=pretty,
            )

    # 2. Desktop UI AX reader (explicit --source ui, or fallback when native store is unavailable)
    if rec is not None and rec.get("transport") != "desktop":
        msg = (
            "UI read (--source ui) is only supported for desktop sessions, not CLI transport."
            if source_pref == "ui"
            else "Native store read failed and this session uses CLI transport (no Desktop UI window attached)."
        )
        return emit_error(msg, hint="Pass --source store or verify the native --session-id via 'sessions'.", pretty=pretty)

    try:
        ui_target = desktop_transport.normalize_desktop_target(target)
    except ValueError as exc:
        return emit_error(str(exc), error_class="config", pretty=pretty)

    ui_window = getattr(args, "window", None) or (rec.get("window") if rec else None)
    rc, res = desktop_transport.desktop_read(target=ui_target, window=ui_window, turns=args.turns)
    if rc == 0 and res.get("ok"):
        bounded_latest, truncated, reply_file = bound_reply_output(
            str(res.get("latestReply") or ""),
            tag=f"read-{ui_target}",
            max_reply_chars=max_chars,
            output_file=args.output_file,
        )
        if args.reply_only:
            print(bounded_latest)
            return rc

        out = {
            "ok": True,
            "session": rec["session"] if rec else None,
            "target": ui_target,
            "session_id": native_sid,
            "window": res.get("window"),
            "chat_title": res.get("chatTitle"),
            "source": "ui:desktop-ax",
            "busy": True if res.get("busy") else None,
            "dom_truncated": True if res.get("domTruncated") else None,
            "turns": _bound_turns(res.get("turns", []), max_chars),
            "pendingActions": [a for a in res.get("pendingActions", []) if a.get("category") != "stop"],
        }
        if truncated:
            out["truncated"] = True
        if reply_file:
            out["reply_file"] = reply_file
        emit_json(prune_empty(out, keep_keys=("ok", "turns")), pretty=pretty)
        return rc

    emit_json(res, pretty=pretty)
    return rc


def cmd_sessions(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    items = session_reader.list_native_sessions(target=args.target, limit=args.limit, query=args.query)
    emit_json({"ok": True, "count": len(items), "sessions": items}, pretty=pretty)
    return EXIT_OK


def cmd_subagents(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rec, target, native_sid, err_code = _resolve_read_target(args, pretty=pretty)
    if err_code != EXIT_OK or target is None:
        return err_code

    if not native_sid and rec and rec.get("transport") == "desktop":
        native_sid = session_reader.resolve_native_session_id(target=target, chat_title=rec.get("chat_title"))
    if not native_sid:
        return emit_error(
            "No native target session_id found for subagent inspection.",
            hint="Pass '--target copilot|cursor --session-id <uuid>' (discoverable via 'sessions').",
            pretty=pretty,
        )

    native = session_reader.read_native_session(
        target=target,
        session_id=native_sid,
        turns_limit=1,
        include_tools=args.include_tools,
        include_subagents=not bool(args.agent_id),
        subagent_filter=args.agent_id,
    )
    if not native.get("ok"):
        return emit_error(str(native.get("error") or "Failed to read native session."), hint=native.get("hint"), pretty=pretty)

    subs = native.get("subagents", [])
    max_chars = args.max_reply_chars if args.max_reply_chars is not None else int((rec or {}).get("max_reply_chars") or DEFAULT_MAX_REPLY_CHARS)

    if args.agent_id:
        if not subs:
            return emit_error(
                f"No subagent matching '--agent-id {args.agent_id}' in session '{native_sid}'.",
                hint="Omit --agent-id to list all subagents in this session.",
                pretty=pretty,
            )
        sub = dict(subs[0])
        bounded_res, truncated, reply_file = bound_reply_output(
            str(sub.get("result") or ""),
            tag=f"subagent-{sub.get('id', 'sub')}",
            max_reply_chars=max_chars,
            output_file=args.output_file,
        )
        if args.reply_only:
            print(bounded_res)
            return EXIT_OK
        sub["result"] = bounded_res
        if sub.get("turns"):
            sub["turns"] = _bound_turns(sub["turns"], max_chars)
        if truncated:
            sub["truncated"] = True
        if reply_file:
            sub["reply_file"] = reply_file
        out = {
            "ok": True,
            "session_id": native_sid,
            "source": native.get("source"),
            "subagent": prune_empty(sub, keep_keys=("id", "name", "status")),
        }
        emit_json(out, pretty=pretty)
        return EXIT_OK

    # Compact listing of all subagents in this session
    lean_subs = [
        prune_empty(
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "agent_type": s.get("agent_type"),
                "model": s.get("model"),
                "status": s.get("status"),
                "inner_turns": s.get("inner_turns"),
                "tool_calls": s.get("tool_calls"),
                "tokens": s.get("tokens"),
                "duration_ms": s.get("duration_ms"),
                "description": s.get("description"),
            },
            keep_keys=("id", "name", "status"),
        )
        for s in subs
    ]
    out_list: dict[str, Any] = {
        "ok": True,
        "session_id": native_sid,
        "source": native.get("source"),
        "count": len(lean_subs),
        "subagents": lean_subs,
    }
    if native.get("subagent_note"):
        out_list["note"] = native["subagent_note"]
    emit_json(out_list, pretty=pretty)
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rec, err_code = _require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    if rec["transport"] == "desktop":
        rc, res = desktop_transport.desktop_status(target=rec["target"], window=rec.get("window"))
        if rc != 0 or not res.get("ok"):
            emit_json(res, pretty=pretty)
            return rc
        out: dict[str, Any] = {
            "ok": True,
            "session": rec["session"],
            "target": rec["target"],
            "window": res.get("window"),
            "state": res.get("windowState"),
            "busy": bool(res.get("busy")),
            "turns": rec.get("turns_completed", 0),
            "max_turns": rec.get("max_turns", DEFAULT_MAX_TURNS),
            "mode": res.get("mode"),
            "model": res.get("model"),
            "pendingActions": res.get("pendingActions"),
        }
        emit_json(prune_empty(out, keep_keys=("ok", "session", "busy", "turns")), pretty=pretty)
        return rc
    emit_json(prune_empty({"ok": True, **rec}, keep_keys=("ok", "session")), pretty=pretty)
    return EXIT_OK


def cmd_wait(args: argparse.Namespace) -> int:
    """Wait for an in-flight desktop turn via pure tool-level DOM tracking (0 LLM tokens),
    then immediately read the authoritative reply + subagents from the native session store."""
    pretty = _is_pretty(args)
    rec, err_code = _require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    if rec["transport"] != "desktop":
        return emit_error("wait is only applicable to desktop sessions.", pretty=pretty)

    wait_sec = args.timeout if args.timeout is not None else DEFAULT_DESKTOP_TIMEOUT_SEC
    stall_sec = args.stall_timeout if args.stall_timeout is not None else DEFAULT_DESKTOP_STALL_TIMEOUT_SEC
    watch_path = session_reader.native_watch_path(rec["target"], rec.get("target_session_id"))
    pending = rec.get("pending") or {}
    res: dict[str, Any] = {}
    rc, reply, reply_source, subagents_spawned, turn_error = EXIT_OK, "", "dom", [], ""

    # A turn that already failed on disk needs no DOM wait
    if pending and rec.get("target_session_id"):
        early = session_reader.fetch_fresh_turn_from_store(
            target=rec["target"],
            session_id=rec["target_session_id"],
            prompt_needle=pending.get("needle"),
            before_store_turns=pending.get("before_turns"),
            sync_wait_sec=0.0,
        )
        if early.get("fresh") and early.get("error"):
            rc, reply, reply_source, turn_error = EXIT_ERROR, str(early.get("reply") or ""), str(early.get("source")), str(early["error"])

    if not turn_error:
        rc, res = desktop_transport.desktop_wait(
            target=rec["target"],
            window=rec.get("window"),
            wait_sec=wait_sec,
            stall_timeout_sec=stall_sec,
            watch_file=str(watch_path) if watch_path else None,
            restore_focus=bool(rec.get("restore_focus", True)),
            baseline=pending.get("baseline"),
        )
        rc, reply, reply_source, subagents_spawned, turn_error = _reconcile_with_store(rec, res, rc)

    if rc in (EXIT_OK, EXIT_ERROR):
        rec.pop("pending", None)
    session_store.save_session(rec)

    max_chars = args.max_reply_chars if args.max_reply_chars is not None else int(rec.get("max_reply_chars") or DEFAULT_MAX_REPLY_CHARS)
    bounded, truncated, reply_file = bound_reply_output(
        reply,
        tag=f"wait-{rec['target']}",
        max_reply_chars=max_chars,
        output_file=args.output_file,
    )
    if args.reply_only and rc == EXIT_OK:
        print(bounded)
        return rc

    store_file = session_reader.native_store_path(rec["target"], rec.get("target_session_id"))
    out: dict[str, Any] = {
        "ok": rc in (EXIT_OK, EXIT_WAITING_FOR_ACTION),
        "session": rec["session"],
        "target_session_id": rec.get("target_session_id"),
        "store_path": str(store_file) if store_file else None,
        "reply_source": reply_source,
        "reply": bounded,
    }
    if res.get("alreadyIdle"):
        out["already_idle"] = True
    if res.get("stickyStop"):
        out["sticky_stop"] = True
    if res.get("domTruncated") and reply_source.startswith("dom"):
        out["dom_truncated"] = True
    if subagents_spawned:
        out["subagents_spawned"] = subagents_spawned
    if res.get("waitingForAction"):
        out["waiting_for_action"] = True
        out["pendingActions"] = res.get("pendingActions", [])
    if truncated:
        out["truncated"] = True
    if reply_file:
        out["reply_file"] = reply_file
    if rc != EXIT_OK:
        out["exit_code"] = rc
        if res.get("stalled"):
            out["stalled"] = True
            out["idle_sec"] = res.get("idleSec")
        ec = "target_error" if turn_error else _driver_error_class(res)
        if ec:
            out["error_class"] = ec
    if turn_error or res.get("error"):
        out["error"] = f"Target turn failed: {turn_error}" if turn_error else res["error"]
    if res.get("hint"):
        out["hint"] = res["hint"]
    emit_json(prune_empty(out, keep_keys=("ok", "session", "reply")), pretty=pretty)
    return rc


def cmd_click(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rec, err_code = _require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    if rec["transport"] != "desktop":
        return emit_error("click is only supported for desktop sessions.", error_class="config", pretty=pretty)
    if not args.action_id and not args.label:
        return emit_error("click requires --action-id <id> or --label <substring>.", error_class="config", pretty=pretty)

    stall_sec = args.stall_timeout if args.stall_timeout is not None else DEFAULT_DESKTOP_STALL_TIMEOUT_SEC
    watch_path = session_reader.native_watch_path(rec["target"], rec.get("target_session_id"))
    rc, res = desktop_transport.desktop_click(
        target=rec["target"],
        window=rec.get("window"),
        action_id=args.action_id,
        label=args.label,
        wait_sec=args.wait,
        stall_timeout_sec=stall_sec,
        watch_file=str(watch_path) if watch_path else None,
        restore_focus=bool(rec.get("restore_focus", True)),
    )
    out: dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "session": rec["session"],
        "clicked": res.get("clicked"),
    }
    turn_error = ""
    if "latestReply" in res:
        rc, reply, reply_source, subagents_spawned, turn_error = _reconcile_with_store(rec, res, rc)
        if rc in (EXIT_OK, EXIT_ERROR):
            rec.pop("pending", None)
        session_store.save_session(rec)
        max_chars = int(rec.get("max_reply_chars") or DEFAULT_MAX_REPLY_CHARS)
        bounded, truncated, reply_file = bound_reply_output(
            reply,
            tag=f"click-{rec['target']}",
            max_reply_chars=max_chars,
            output_file=None,
        )
        out["reply"] = bounded
        out["reply_source"] = reply_source
        if subagents_spawned:
            out["subagents_spawned"] = subagents_spawned
        if truncated:
            out["truncated"] = True
        if reply_file:
            out["reply_file"] = reply_file
    out["target_session_id"] = rec.get("target_session_id")
    if res.get("stickyStop"):
        out["sticky_stop"] = True
    if res.get("waitingForAction"):
        out["waiting_for_action"] = True
        out["pendingActions"] = res.get("pendingActions", [])
    if rc != EXIT_OK:
        out["exit_code"] = rc
    if turn_error:
        out["ok"] = False
        out["error"] = f"Target turn failed: {turn_error}"
    elif res.get("error"):
        out["error"] = res["error"]
    if res.get("hint"):
        out["hint"] = res["hint"]
    emit_json(prune_empty(out, keep_keys=("ok", "session")), pretty=pretty)
    return rc


def cmd_cancel(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rec, err_code = _require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    if rec["transport"] != "desktop":
        return emit_error("cancel is only supported for active desktop sessions.", pretty=pretty)
    rc, res = desktop_transport.desktop_cancel(target=rec["target"], window=rec.get("window"))
    out = prune_empty({"ok": bool(res.get("ok")), "session": rec["session"], "cancelled": bool(res.get("cancelled")), "reason": res.get("reason")}, keep_keys=("ok", "session", "cancelled"))
    emit_json(out, pretty=pretty)
    return rc


def cmd_stop(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    rec = session_store.load_session(args.session)
    if rec is None:
        return emit_error(f"Unknown session '{args.session}'.", pretty=pretty)
    rec["status"] = "stopped"
    session_store.save_session(rec)
    emit_json(
        {"ok": True, "session": rec["session"], "status": "stopped", "turns": rec.get("turns_completed", 0)},
        pretty=pretty,
    )
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    items = session_store.list_sessions(include_stopped=args.all)
    lean = [
        prune_empty(
            {
                "session": r.get("session"),
                "target": r.get("target"),
                "transport": r.get("transport"),
                "window": r.get("window"),
                "status": r.get("status"),
                "turns": r.get("turns_completed", 0),
            },
            keep_keys=("session", "turns"),
        )
        for r in items
    ]
    emit_json({"ok": True, "count": len(lean), "sessions": lean}, pretty=pretty)
    return EXIT_OK


def cmd_gc(args: argparse.Namespace) -> int:
    res = session_store.gc_sessions(max_age_hours=args.max_age_hours)
    emit_json(res, pretty=_is_pretty(args))
    return EXIT_OK


def cmd_inspect(args: argparse.Namespace) -> int:
    """L2 escape hatch: dump bounded AX tree nodes with stable dot-paths (for UI drift diagnosis / recovery)."""
    pretty = _is_pretty(args)
    try:
        rc, res = desktop_transport.desktop_inspect(
            target=args.target,
            window=args.window,
            query=args.query,
            max_depth=args.max_depth,
            max_nodes=args.max_nodes,
        )
    except ValueError as exc:
        return emit_error(str(exc), error_class="config", pretty=pretty)
    if rc != EXIT_OK or not res.get("ok"):
        return emit_error(
            str(res.get("error") or "inspect failed"),
            hint=res.get("hint"),
            error_class=_driver_error_class(res, default="target_error"),
            code=rc or EXIT_ERROR,
            pretty=pretty,
        )
    emit_json(res, pretty=pretty)
    return EXIT_OK


def cmd_act(args: argparse.Namespace) -> int:
    """L2 escape hatch: execute an atomic press, click, or focus-guarded paste on an inspected AX node path."""
    pretty = _is_pretty(args)
    text: str | None = None
    if args.op == "focus-paste":
        text, err = _read_prompt(args)
        if err or not text:
            return emit_error(err or "focus-paste requires --prompt or --prompt-file.", error_class="config", pretty=pretty)
    try:
        rc, res = desktop_transport.desktop_act(
            target=args.target,
            path=args.path,
            op=args.op,
            window=args.window,
            text=text,
            replace=bool(args.replace),
            restore_focus=not bool(args.no_restore_focus),
        )
    except ValueError as exc:
        return emit_error(str(exc), error_class="config", pretty=pretty)
    if rc != EXIT_OK or not res.get("ok"):
        return emit_error(
            str(res.get("error") or "act failed"),
            hint=res.get("hint"),
            error_class=_driver_error_class(res, default="target_error"),
            code=rc or EXIT_ERROR,
            pretty=pretty,
        )
    emit_json(res, pretty=pretty)
    return EXIT_OK


def cmd_verify_matrix(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()] if args.scenarios else None
    ok, report = matrix_verify.run_desktop_matrix(
        target=args.target,
        window=args.window,
        other_app=args.other_app,
        other_window=args.other_window,
        scenarios=scenarios,
        new_chat=not args.no_new_chat,
        timeout_sec=args.timeout,
    )
    emit_json(report, pretty=pretty)
    return EXIT_OK if ok else EXIT_ERROR


_SKILL_NAME = "agent-controller"
_UPSTREAM_REPO = "AGIBuild/agi-skills"
_UPSTREAM_GIT_URL = f"https://github.com/{_UPSTREAM_REPO}.git"
_UPSTREAM_BRANCH = "main"
_UPDATE_COMMAND = f"npx -y skills add {_UPSTREAM_REPO} --skill {_SKILL_NAME} -g -y"
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_CHECK_VERSION_MIN_TIMEOUT = 1
_CHECK_VERSION_MAX_TIMEOUT = 30
_UPDATE_MIN_TIMEOUT = 10
_UPDATE_MAX_TIMEOUT = 600


def _read_installed_skill_info(lock_path: Path | None = None) -> dict[str, Any]:
    path = lock_path if lock_path is not None else (Path.home() / ".agents" / ".skill-lock.json")
    empty: dict[str, Any] = {"commit": None, "commit_short": None, "updated_at": None, "source": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(data, dict):
        return empty
    skills = data.get("skills")
    if not isinstance(skills, dict):
        return empty
    entry = skills.get(_SKILL_NAME)
    if not isinstance(entry, dict):
        return empty

    raw_commit = str(entry.get("commit") or "").strip().lower()
    commit = raw_commit if _COMMIT_SHA_RE.match(raw_commit) else None
    raw_updated = entry.get("updatedAt") or entry.get("installedAt")
    updated_at = raw_updated.strip() if isinstance(raw_updated, str) and raw_updated.strip() else None
    raw_source = entry.get("source")
    source = raw_source.strip() if isinstance(raw_source, str) and raw_source.strip() else None
    return {
        "commit": commit,
        "commit_short": commit[:7] if commit else None,
        "updated_at": updated_at,
        "source": source,
    }


def _find_git() -> str | None:
    candidates: list[str] = []
    found = shutil.which("git")
    if found:
        candidates.append(found)
    if platform.system() == "Darwin":
        for c in ("/opt/homebrew/bin/git", "/usr/local/bin/git"):
            if c not in candidates:
                candidates.append(c)
    for candidate in candidates:
        p = Path(candidate)
        if not (p.is_file() and os.access(candidate, os.X_OK)):
            continue
        # /usr/bin/git on macOS is an xcrun shim that opens a GUI popup when Xcode CLT is missing.
        if platform.system() == "Darwin" and str(p.resolve()) == "/usr/bin/git" and not desktop_transport._has_xcode_clt():
            continue
        return candidate
    return None


def _fetch_remote_head(timeout: int) -> dict[str, Any]:
    git_bin = _find_git()
    if not git_bin:
        return {
            "status": "unavailable",
            "branch": _UPSTREAM_BRANCH,
            "commit": None,
            "commit_short": None,
            "error": "git binary not available",
        }

    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "echo"
    expected_ref = f"refs/heads/{_UPSTREAM_BRANCH}"
    try:
        proc = subprocess.run(
            [git_bin, "-c", "credential.helper=", "ls-remote", "--heads", _UPSTREAM_GIT_URL, expected_ref],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "timeout",
            "branch": _UPSTREAM_BRANCH,
            "commit": None,
            "commit_short": None,
            "error": f"git ls-remote timed out after {timeout}s",
        }
    except OSError as exc:
        return {
            "status": "unreachable",
            "branch": _UPSTREAM_BRANCH,
            "commit": None,
            "commit_short": None,
            "error": f"git ls-remote failed ({exc.__class__.__name__})",
        }

    if proc.returncode != 0:
        return {
            "status": "unreachable",
            "branch": _UPSTREAM_BRANCH,
            "commit": None,
            "commit_short": None,
            "error": f"git ls-remote exited with {proc.returncode}",
        }

    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == expected_ref and _COMMIT_SHA_RE.match(parts[0].lower()):
            sha = parts[0].lower()
            return {
                "status": "checked",
                "branch": _UPSTREAM_BRANCH,
                "commit": sha,
                "commit_short": sha[:7],
            }

    return {
        "status": "unreachable",
        "branch": _UPSTREAM_BRANCH,
        "commit": None,
        "commit_short": None,
        "error": f"branch '{_UPSTREAM_BRANCH}' not found on remote",
    }


def _resolve_version_status(installed_commit: str | None, remote_commit: str | None) -> str:
    if not installed_commit or not remote_commit:
        return "unverified"
    return "up_to_date" if installed_commit == remote_commit else "update_available"


def _build_version_report(
    timeout: int,
    *,
    lock_path: Path | None = None,
    remote_fetcher: Callable[[int], dict[str, Any]] | None = None,
    driver_probe: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    installed = _read_installed_skill_info(lock_path)
    remote = (remote_fetcher or _fetch_remote_head)(timeout)
    driver = (driver_probe or desktop_transport.driver_build_status)()
    status = _resolve_version_status(installed.get("commit"), remote.get("commit"))
    return {
        "ok": True,
        "skill": _SKILL_NAME,
        "installed": installed,
        "remote": remote,
        "status": status,
        "driver": driver,
        "update_command": _UPDATE_COMMAND,
    }


def cmd_check_version(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    if args.timeout < _CHECK_VERSION_MIN_TIMEOUT or args.timeout > _CHECK_VERSION_MAX_TIMEOUT:
        return emit_error(
            f"--timeout must be between {_CHECK_VERSION_MIN_TIMEOUT} and {_CHECK_VERSION_MAX_TIMEOUT} seconds (got {args.timeout}).",
            error_class="config",
            code=EXIT_ERROR,
            pretty=pretty,
        )
    # ponytail: compares lockfile repo commit against upstream main HEAD (lightweight, zero GitHub API rate limit).
    # Ceiling: commits to unrelated skills in AGIBuild/agi-skills also advance main. Upgrade path: compare tree SHA via GitHub Trees API if needed.
    report = _build_version_report(args.timeout)
    emit_json(report, pretty=pretty)
    return EXIT_OK


def _find_skills_runner() -> list[str] | None:
    """Locate an executable `skills` CLI or `npx` without invoking a shell."""
    extra_dirs = ("/opt/homebrew/bin", "/usr/local/bin") if platform.system() == "Darwin" else ()
    for bin_name, prefix in (("skills", []), ("npx", ["-y", "skills"])):
        candidates: list[str] = []
        found = shutil.which(bin_name)
        if found:
            candidates.append(found)
        for d in extra_dirs:
            c = str(Path(d) / bin_name)
            if c not in candidates:
                candidates.append(c)
        for candidate in candidates:
            p = Path(candidate)
            if p.is_file() and os.access(candidate, os.X_OK):
                return [candidate, *prefix]
    return None


def _detect_install_mode(
    script_path: Path | None = None,
    lock_path: Path | None = None,
) -> dict[str, Any]:
    """Identify whether this skill runs from a git checkout or a skills-CLI managed install."""
    resolved_script = (script_path or Path(__file__)).resolve()
    skill_dir = resolved_script.parent.parent
    resolved_lock = lock_path if lock_path is not None else (Path.home() / ".agents" / ".skill-lock.json")

    cur = skill_dir
    for _ in range(4):
        if (cur / ".git").exists():
            return {
                "mode": "git",
                "skill_dir": str(skill_dir),
                "repo_root": str(cur),
                "lock_path": str(resolved_lock),
            }
        if cur.parent == cur:
            break
        cur = cur.parent

    expected_cli_dir = (resolved_lock.parent / "skills" / _SKILL_NAME).resolve()
    lock_info = _read_installed_skill_info(resolved_lock)
    if skill_dir == expected_cli_dir and (lock_info.get("commit") or lock_info.get("source")):
        return {
            "mode": "skills_cli",
            "skill_dir": str(skill_dir),
            "repo_root": None,
            "lock_path": str(resolved_lock),
        }

    return {
        "mode": "unmanaged",
        "skill_dir": str(skill_dir),
        "repo_root": None,
        "lock_path": str(resolved_lock),
    }


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "echo"
    return env


def _read_git_repo_state(repo_root: Path, git_bin: str | None = None) -> dict[str, Any]:
    """Read-only probe of local git HEAD commit, branch name, and clean worktree status."""
    gbin = git_bin or _find_git()
    empty: dict[str, Any] = {"commit": None, "commit_short": None, "branch": None, "dirty": False, "error": None}
    if not gbin:
        empty["error"] = "git binary not available"
        return empty
    env = _git_env()
    try:
        head_p = subprocess.run([gbin, "-C", str(repo_root), "rev-parse", "HEAD"], shell=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, env=env, check=False)
        br_p = subprocess.run([gbin, "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"], shell=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, env=env, check=False)
        st_p = subprocess.run([gbin, "-C", str(repo_root), "status", "--porcelain"], shell=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, env=env, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        empty["error"] = f"git probe failed ({exc.__class__.__name__})"
        return empty
    raw_sha = (head_p.stdout or "").strip().lower() if head_p.returncode == 0 else ""
    commit = raw_sha if _COMMIT_SHA_RE.match(raw_sha) else None
    branch = (br_p.stdout or "").strip() if br_p.returncode == 0 else None
    dirty = bool((st_p.stdout or "").strip()) if st_p.returncode == 0 else False
    return {
        "commit": commit,
        "commit_short": commit[:7] if commit else None,
        "branch": branch or None,
        "dirty": dirty,
        "error": None if commit else "unable to resolve git HEAD",
    }


def _unwritable_paths(paths: list[Path]) -> list[str]:
    bad: list[str] = []
    for p in paths:
        target = p if p.exists() else p.parent
        if target.exists() and not os.access(target, os.W_OK):
            bad.append(str(p))
    return bad


def _run_subprocess_bounded(argv: list[str], *, timeout: int, env: dict[str, str] | None = None, max_chars: int = 16384) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        return proc.returncode, (proc.stdout or "")[-max_chars:], (proc.stderr or "")[-max_chars:]
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s"
    except OSError as exc:
        return 1, "", f"command failed to launch ({exc.__class__.__name__})"


def _run_fresh_driver_rebuild(script_path: Path, timeout: int) -> dict[str, Any]:
    """Build macOS desktop-ax-driver in a fresh Python process so newly updated code on disk is used."""
    if platform.system() != "Darwin":
        return {"attempted": False, "ok": True, "rebuilt": False, "detail": "non-macOS platform"}
    scripts_dir = str(script_path.resolve().parent)
    rc, out, err = _run_subprocess_bounded(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from controller.desktop_transport import ensure_desktop_driver; "
            "p, e = ensure_desktop_driver(); "
            "print(str(p) if p else (e or 'driver build failed')); "
            "sys.exit(0 if p else 1)",
            scripts_dir,
        ],
        timeout=min(timeout, 180),
    )
    msg = (out.strip() or err.strip())[:400]
    return {"attempted": True, "ok": rc == 0, "rebuilt": rc == 0, "detail": msg}


def _run_fresh_self_test(script_path: Path, timeout: int) -> dict[str, Any]:
    """Run self-test in a fresh Python process so tests verify the newly updated files on disk."""
    rc, out, err = _run_subprocess_bounded(
        [sys.executable, str(script_path.resolve()), "self-test"],
        timeout=min(timeout, 120),
    )
    parsed: dict[str, Any] = {}
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                parsed = {}
            break
    if parsed and "passed" in parsed and "total" in parsed:
        return {"ok": rc == 0 and bool(parsed.get("ok")), "passed": parsed["passed"], "total": parsed["total"]}
    return {"ok": False, "error": (err.strip() or out.strip() or f"self-test exited with {rc}")[:400]}


def _execute_update(
    *,
    check_only: bool = False,
    force: bool = False,
    rebuild_driver: bool = True,
    run_self_test: bool = False,
    timeout: int = 120,
    script_path: Path | None = None,
    lock_path: Path | None = None,
    remote_fetcher: Callable[[int], dict[str, Any]] | None = None,
    driver_probe: Callable[[], dict[str, Any]] | None = None,
    git_probe: Callable[[Path], dict[str, Any]] | None = None,
    command_runner: Callable[[list[str], int, dict[str, str] | None], tuple[int, str, str]] | None = None,
    driver_rebuilder: Callable[[Path, int], dict[str, Any]] | None = None,
    self_tester: Callable[[Path, int], dict[str, Any]] | None = None,
    skills_runner_finder: Callable[[], list[str] | None] | None = None,
    git_finder: Callable[[], str | None] | None = None,
) -> tuple[int, dict[str, Any]]:
    resolved_script = (script_path or Path(__file__)).resolve()
    resolved_lock = lock_path if lock_path is not None else (Path.home() / ".agents" / ".skill-lock.json")
    install = _detect_install_mode(resolved_script, resolved_lock)
    mode = install["mode"]
    skill_dir = Path(install["skill_dir"])
    repo_root = Path(install["repo_root"]) if install.get("repo_root") else None

    probe_timeout = min(timeout, _CHECK_VERSION_MAX_TIMEOUT)
    remote = (remote_fetcher or _fetch_remote_head)(probe_timeout)
    driver_before = (driver_probe or desktop_transport.driver_build_status)()

    git_state: dict[str, Any] | None = None
    if mode == "git" and repo_root is not None:
        git_state = (git_probe or _read_git_repo_state)(repo_root)
        installed: dict[str, Any] = {
            "commit": git_state.get("commit"),
            "commit_short": git_state.get("commit_short"),
            "branch": git_state.get("branch"),
            "dirty": git_state.get("dirty"),
            "source": _UPSTREAM_REPO,
        }
        write_targets = [repo_root / ".git", skill_dir]
    elif mode == "skills_cli":
        installed = _read_installed_skill_info(resolved_lock)
        write_targets = [skill_dir, skill_dir / "scripts", resolved_lock]
    else:
        installed = {"commit": None, "commit_short": None, "source": None}
        write_targets = [skill_dir]

    unwritable = _unwritable_paths(write_targets)
    status = _resolve_version_status(installed.get("commit"), remote.get("commit"))

    if check_only:
        return EXIT_OK, {
            "ok": True,
            "action": "check",
            "skill": _SKILL_NAME,
            "install_mode": mode,
            "skill_dir": str(skill_dir),
            "writable": not unwritable,
            "unwritable_paths": unwritable or None,
            "installed": installed,
            "remote": remote,
            "status": status,
            "driver": driver_before,
            "update_command": _UPDATE_COMMAND,
        }

    if mode == "unmanaged":
        return EXIT_ERROR, {
            "ok": False,
            "error": f"Skill directory '{skill_dir}' is neither a git checkout nor tracked in '{resolved_lock}'.",
            "error_class": "config",
            "install_mode": mode,
            "hint": f"Reinstall via: {_UPDATE_COMMAND}",
        }

    if unwritable:
        fix_paths = " ".join(shlex.quote(p) for p in dict.fromkeys([str(skill_dir), str(resolved_lock)] if mode == "skills_cli" else [str(repo_root or skill_dir)]))
        return EXIT_ERROR, {
            "ok": False,
            "error": f"Skill path is not writable by current user: {', '.join(unwritable)}",
            "error_class": "permission",
            "install_mode": mode,
            "unwritable_paths": unwritable,
            "hint": f"Fix ownership first: sudo chown -R \"$(whoami):staff\" {fix_paths}",
        }

    runner = command_runner or (lambda argv, t, env: _run_subprocess_bounded(argv, timeout=t, env=env))
    before_commit = installed.get("commit")
    after_commit = before_commit
    updated = False
    update_method = "skipped_up_to_date"

    need_pull = force or status != "up_to_date"
    if need_pull:
        if mode == "git" and repo_root is not None:
            gbin = (git_finder or _find_git)()
            if not gbin:
                return EXIT_ERROR, {
                    "ok": False,
                    "error": "git binary not available for updating git-managed skill.",
                    "error_class": "config",
                    "install_mode": mode,
                }
            if git_state and git_state.get("dirty"):
                return EXIT_ERROR, {
                    "ok": False,
                    "error": f"Git working tree at '{repo_root}' has uncommitted changes; refusing to auto-pull.",
                    "error_class": "dirty_worktree",
                    "install_mode": mode,
                    "hint": "Commit or clean local changes before running update.",
                }
            cur_branch = (git_state or {}).get("branch")
            if cur_branch and cur_branch != _UPSTREAM_BRANCH:
                return EXIT_ERROR, {
                    "ok": False,
                    "error": f"Git checkout at '{repo_root}' is on branch '{cur_branch}' (expected '{_UPSTREAM_BRANCH}').",
                    "error_class": "config",
                    "install_mode": mode,
                    "hint": f"Switch to '{_UPSTREAM_BRANCH}' before running update.",
                }
            argv = [gbin, "-C", str(repo_root), "pull", "--ff-only", "origin", _UPSTREAM_BRANCH]
            rc, out, err = runner(argv, timeout, _git_env())
            if rc != 0:
                return EXIT_ERROR, {
                    "ok": False,
                    "error": f"git pull --ff-only failed (exit {rc}): {(err or out).strip()[:300]}",
                    "error_class": "update_failed",
                    "install_mode": mode,
                    "hint": "Check network access or resolve diverged history manually.",
                }
            after_state = (git_probe or _read_git_repo_state)(repo_root)
            after_commit = after_state.get("commit")
            updated = (after_commit != before_commit) if (before_commit and after_commit) else True
            update_method = "git_pull_ff_only"
        elif mode == "skills_cli":
            srun = (skills_runner_finder or _find_skills_runner)()
            if not srun:
                return EXIT_ERROR, {
                    "ok": False,
                    "error": "Neither 'skills' nor 'npx' was found in PATH.",
                    "error_class": "config",
                    "install_mode": mode,
                    "hint": f"Install Node.js/npm or update manually via: {_UPDATE_COMMAND}",
                }
            if force:
                argv = [*srun, "add", _UPSTREAM_REPO, "--skill", _SKILL_NAME, "-g", "-y", "--force"]
                update_method = "skills_add_force"
            else:
                argv = [*srun, "update", _SKILL_NAME, "-g", "-y"]
                update_method = "skills_update"
            rc, out, err = runner(argv, timeout, None)
            if rc != 0:
                return EXIT_ERROR, {
                    "ok": False,
                    "error": f"skills CLI update failed (exit {rc}): {(err or out).strip()[:300]}",
                    "error_class": "update_failed",
                    "install_mode": mode,
                    "hint": f"Retry manually: {_UPDATE_COMMAND}",
                }
            after_info = _read_installed_skill_info(resolved_lock)
            after_commit = after_info.get("commit")
            updated = (after_commit != before_commit) if (before_commit and after_commit) else True

    driver_result: dict[str, Any] = {"attempted": False, "ok": True, "rebuilt": False}
    should_rebuild = rebuild_driver and (updated or bool(driver_before.get("needs_rebuild")))
    if should_rebuild:
        driver_result = (driver_rebuilder or _run_fresh_driver_rebuild)(resolved_script, timeout)
        if not driver_result.get("ok"):
            return EXIT_ERROR, {
                "ok": False,
                "error": f"Skill updated but driver rebuild failed: {driver_result.get('detail', '')}",
                "error_class": "driver_build_failed",
                "install_mode": mode,
                "updated": updated,
                "before_commit": before_commit,
                "after_commit": after_commit,
                "driver_rebuild": driver_result,
            }

    self_test_result: dict[str, Any] | None = None
    if run_self_test:
        self_test_result = (self_tester or _run_fresh_self_test)(resolved_script, timeout)
        if not self_test_result.get("ok"):
            return EXIT_ERROR, {
                "ok": False,
                "error": "Post-update self-test failed.",
                "error_class": "self_test_failed",
                "install_mode": mode,
                "updated": updated,
                "before_commit": before_commit,
                "after_commit": after_commit,
                "self_test": self_test_result,
            }

    final_status = _resolve_version_status(after_commit, remote.get("commit"))
    result: dict[str, Any] = {
        "ok": True,
        "skill": _SKILL_NAME,
        "install_mode": mode,
        "skill_dir": str(skill_dir),
        "method": update_method,
        "updated": updated,
        "status": "up_to_date" if (updated and final_status == "unverified") else final_status,
        "before_commit": before_commit,
        "before_commit_short": before_commit[:7] if before_commit else None,
        "after_commit": after_commit,
        "after_commit_short": after_commit[:7] if after_commit else None,
        "remote_commit": remote.get("commit"),
        "driver_rebuilt": bool(driver_result.get("rebuilt")),
    }
    if self_test_result is not None:
        result["self_test"] = self_test_result
    return EXIT_OK, result


def cmd_update(args: argparse.Namespace) -> int:
    pretty = _is_pretty(args)
    if args.timeout < _UPDATE_MIN_TIMEOUT or args.timeout > _UPDATE_MAX_TIMEOUT:
        return emit_error(
            f"--timeout must be between {_UPDATE_MIN_TIMEOUT} and {_UPDATE_MAX_TIMEOUT} seconds (got {args.timeout}).",
            error_class="config",
            code=EXIT_ERROR,
            pretty=pretty,
        )
    code, payload = _execute_update(
        check_only=args.check,
        force=args.force,
        rebuild_driver=not args.no_rebuild,
        run_self_test=args.self_test,
        timeout=args.timeout,
    )
    emit_json(payload, pretty=pretty)
    return code


def cmd_self_test(args: argparse.Namespace) -> int:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(ok), "detail": detail})

    # 1. Swift engine presence
    check("desktop_swift_source_present", desktop_transport.swift_source_path().is_file(), str(desktop_transport.swift_source_path()))

    # 2. Desktop target alias normalization
    check(
        "desktop_target_aliases",
        desktop_transport.normalize_desktop_target("copilot") == "vscode"
        and desktop_transport.normalize_desktop_target("grok") == "cursor",
    )

    # 3. Copilot deny rule validation (rejects broken mcp: prefix, accepts valid server(tool))
    bad_ok, _ = cli_fallback.validate_copilot_deny_rule("mcp:confluence*")
    good_ok, _ = cli_fallback.validate_copilot_deny_rule("runlayer-plugin(execute_tool)")
    shell_ok, _ = cli_fallback.validate_copilot_deny_rule("shell(git push)")
    check("copilot_deny_rule_validation", (not bad_ok) and good_ok and shell_ok)

    # 4. CLI default read-only + Cursor '--' dash guard + Copilot '--session-id' pre-assignment
    cur_argv, _, _ = cli_fallback.build_cli_command(
        target="cursor",
        binary="cursor-agent",
        workspace="/tmp",
        prompt="- list item",
        target_session_id=None,
        is_new_session=True,
        permission="read-only",
        mcp_profile="none",
        deny_tools=[],
        add_dirs=[],
        model=None,
        agent=None,
    )
    check(
        "cursor_cli_readonly_and_dash_guard",
        "--mode" in cur_argv and "ask" in cur_argv and cur_argv[-2:] == ["--", "- list item"],
    )

    cop_argv, _, cop_sid = cli_fallback.build_cli_command(
        target="copilot",
        binary="copilot",
        workspace="/tmp",
        prompt="hi",
        target_session_id=None,
        is_new_session=True,
        permission="read-only",
        mcp_profile="none",
        deny_tools=["runlayer-plugin(execute_tool)"],
        add_dirs=[],
        model=None,
        agent=None,
    )
    check(
        "copilot_cli_readonly_and_preassigned_sid",
        bool(cop_sid)
        and "--session-id" in cop_argv
        and "--no-ask-user" in cop_argv
        and "--disable-builtin-mcps" in cop_argv
        and cop_argv.count("--deny-tool") == 3,
    )

    # 5. Output bounding ALWAYS caps stdout even when --output-file is specified
    with tempfile.TemporaryDirectory(prefix="ac_test_") as td:
        out_f = str(Path(td) / "full.txt")
        bounded, trunc, rfile = bound_reply_output("A" * 500, tag="test", max_reply_chars=100, output_file=out_f)
        check(
            "output_file_still_bounds_stdout",
            trunc and len(bounded) < 260 and rfile == out_f and len(Path(out_f).read_text(encoding="utf-8")) == 500,
        )

    # 6. Session store lifecycle + circuit breaker check
    old_cache = os.environ.get("AGENT_CONTROLLER_CACHE_DIR")
    with tempfile.TemporaryDirectory(prefix="ac_sess_") as td:
        os.environ["AGENT_CONTROLLER_CACHE_DIR"] = td
        try:
            s = session_store.create_session({"transport": "desktop", "target": "cursor", "max_turns": 2})
            loaded = session_store.load_session(s["session"])
            check("session_store_roundtrip", loaded is not None and loaded["max_turns"] == 2)
        finally:
            if old_cache is None:
                os.environ.pop("AGENT_CONTROLLER_CACHE_DIR", None)
            else:
                os.environ["AGENT_CONTROLLER_CACHE_DIR"] = old_cache

    # 7. Sparse pruning minimizes token overhead
    pruned = prune_empty({"ok": True, "a": "", "b": [], "c": None, "d": "val"}, keep_keys=("ok",))
    check("sparse_json_pruning", pruned == {"ok": True, "d": "val"})

    # 8. Native session_reader parses Copilot events.jsonl with TWO PARALLEL subagents (zero cross-talk)
    old_cop_dir = os.environ.get("COPILOT_SESSION_STATE_DIR")
    with tempfile.TemporaryDirectory(prefix="ac_cop_store_") as td:
        os.environ["COPILOT_SESSION_STATE_DIR"] = td
        try:
            sid = "11111111-2222-3333-4444-555555555555"
            sdir = Path(td) / sid
            sdir.mkdir(parents=True)
            events = [
                {"id": "e1", "type": "user.message", "data": {"messageId": "m-main", "content": "Audit X and Y", "parentAgentTaskId": "main-task-uuid-0"}},
                {"id": "e2", "parentId": "e1", "type": "tool.execution_start", "data": {"toolCallId": "call_sub_A", "toolName": "task", "arguments": {"name": "sec-A", "agent_type": "security-review", "prompt": "Scan X"}}},
                {"id": "e3", "parentId": "e2", "type": "tool.execution_start", "data": {"toolCallId": "call_sub_B", "toolName": "task", "arguments": {"name": "perf-B", "agent_type": "explore", "prompt": "Profile Y"}}},
                {"id": "e4", "type": "subagent.started", "data": {"toolCallId": "call_sub_A", "agentName": "security-review", "agentDisplayName": "sec-A", "model": "gpt-6-luna", "interactionId": "int-shared"}},
                {"id": "e5", "type": "subagent.started", "data": {"toolCallId": "call_sub_B", "agentName": "explore", "agentDisplayName": "perf-B", "model": "gpt-6-luna", "interactionId": "int-shared"}},
                {"id": "e6", "type": "user.message", "data": {"messageId": "m-sub-A", "content": "Scan X", "parentAgentTaskId": "task-uuid-A", "turnId": "0"}},
                {"id": "e7", "parentId": "e6", "type": "system.message", "data": {"content": "sys A"}},
                {"id": "e8", "parentId": "e7", "type": "assistant.turn_start", "data": {"turnId": "0", "parentToolCallId": "call_sub_A"}},
                {"id": "e9", "type": "user.message", "data": {"messageId": "m-sub-B", "content": "Profile Y", "parentAgentTaskId": "task-uuid-B", "turnId": "0"}},
                {"id": "e10", "parentId": "e9", "type": "system.message", "data": {"content": "sys B"}},
                {"id": "e11", "parentId": "e10", "type": "assistant.turn_start", "data": {"turnId": "0", "parentToolCallId": "call_sub_B"}},
                {"id": "e12", "type": "assistant.message", "data": {"originatingMessageId": "m-sub-A", "content": "Sub A found SQLi", "toolRequests": [{"toolCallId": "tc_inner_A"}]}},
                {"id": "e13", "type": "tool.execution_start", "data": {"toolCallId": "tc_inner_A", "toolName": "grep", "ownerNativeSessionId": "own-A"}},
                {"id": "e14", "type": "assistant.message", "data": {"originatingMessageId": "m-sub-B", "content": "Sub B found 2x alloc", "toolRequests": [{"toolCallId": "tc_inner_B"}]}},
                {"id": "e15", "type": "tool.execution_start", "data": {"toolCallId": "tc_inner_B", "toolName": "bash", "ownerNativeSessionId": "own-B"}},
                {"id": "e16", "type": "subagent.completed", "data": {"toolCallId": "call_sub_A", "totalToolCalls": 1, "totalTokens": 500, "durationMs": 800}},
                {"id": "e17", "type": "subagent.completed", "data": {"toolCallId": "call_sub_B", "totalToolCalls": 1, "totalTokens": 600, "durationMs": 900}},
                {"id": "e18", "type": "tool.execution_complete", "data": {"toolCallId": "call_sub_A", "success": True, "result": {"content": "Report A"}}},
                {"id": "e19", "type": "tool.execution_complete", "data": {"toolCallId": "call_sub_B", "success": True, "result": {"content": "Report B"}}},
                {"id": "e20", "type": "assistant.message", "data": {"originatingMessageId": "m-main", "content": "Main summary done."}},
            ]
            (sdir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            parsed_a = session_reader.read_native_session(target="copilot", session_id=sid, include_tools=True, subagent_filter="sec-A")
            parsed_b = session_reader.read_native_session(target="copilot", session_id=sid, include_tools=True, subagent_filter="perf-B")
            sub_ok = (
                parsed_a.get("ok")
                and parsed_a.get("latest_reply") == "Main summary done."
                and parsed_a.get("subagent_count") == 2
                and [t["text"] for t in parsed_a["subagents"][0]["turns"]] == ["Scan X", "Sub A found SQLi"]
                and [t["tool"] for t in parsed_a["subagents"][0]["tools"]] == ["grep"]
                and [t["text"] for t in parsed_b["subagents"][0]["turns"]] == ["Profile Y", "Sub B found 2x alloc"]
                and [t["tool"] for t in parsed_b["subagents"][0]["tools"]] == ["bash"]
            )
            check("native_copilot_store_and_parallel_subagents", bool(sub_ok))
            # Freshness gate: rejects stale turn when before_store_turns equals current count and prompt mismatches, accepts fresh prompt+subagent delta
            stale = session_reader.fetch_fresh_turn_from_store(
                target="copilot", session_id=sid, prompt_needle="Unflushed Turn 2", before_store_turns=2, sync_wait_sec=0.0
            )
            fresh = session_reader.fetch_fresh_turn_from_store(
                target="copilot", session_id=sid, prompt_needle="Audit X and Y", before_store_turns=0, before_subagent_ids={"call_sub_A"}, sync_wait_sec=0.0
            )
            check(
                "store_freshness_gate_and_subagent_delta",
                (not stale.get("fresh"))
                and fresh.get("fresh")
                and fresh.get("reply") == "Main summary done."
                and [s["id"] for s in fresh.get("subagents_spawned", [])] == ["call_sub_B"],
            )
            repeated = session_reader.fetch_fresh_turn_from_store(
                target="copilot", session_id=sid, prompt_needle="Audit X and Y", before_store_turns=2, sync_wait_sec=0.0
            )
            check("repeated_prompt_is_not_stale_match", not repeated.get("fresh"))

            prompt = 'Say "hi"\nthen stop'
            target_sid, caller_sid = "22222222-target", "33333333-caller"
            rows = {
                target_sid: [
                    {"type": "user.message", "timestamp": "2026-01-01T00:00:00Z", "data": {"content": prompt}},
                    {"type": "session.error", "data": {"message": "ETIMEDOUT"}},
                ],
                caller_sid: [
                    {"type": "tool.execution_start", "data": {"toolName": "bash", "arguments": {"command": prompt}}},
                ],
            }
            for name, evs in rows.items():
                (Path(td) / name).mkdir()
                (Path(td) / name / "events.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")
            check(
                "resolve_escaped_prompt_skips_caller_session",
                session_reader.resolve_native_session_id(target="copilot", prompt_needle=prompt) == target_sid,
            )
            failed = session_reader.fetch_fresh_turn_from_store(
                target="copilot", session_id=target_sid, prompt_needle=prompt, sync_wait_sec=0.0
            )
            check("errored_turn_surfaces_error", failed.get("fresh") and failed.get("error") == "ETIMEDOUT" and failed.get("reply") == "")
            rec = {"target": "vscode", "target_session_id": target_sid, "pending": {"needle": prompt}}
            outcome = _reconcile_with_store(rec, {"latestReply": "placeholder"}, EXIT_TIMEOUT)
            check("dom_timeout_on_failed_turn_reports_error", outcome[0] == EXIT_ERROR and outcome[4] == "ETIMEDOUT" and outcome[1] == "")
        finally:
            if old_cop_dir is None:
                os.environ.pop("COPILOT_SESSION_STATE_DIR", None)
            else:
                os.environ["COPILOT_SESSION_STATE_DIR"] = old_cop_dir

    # 9. Native session_reader parses Cursor agent-transcripts + subagents JSONL
    old_cur_proj = os.environ.get("CURSOR_PROJECTS_DIR")
    with tempfile.TemporaryDirectory(prefix="ac_cur_store_") as td:
        os.environ["CURSOR_PROJECTS_DIR"] = td
        try:
            csid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            tdir = Path(td) / "demo-proj" / "agent-transcripts" / csid
            (tdir / "subagents").mkdir(parents=True)
            (tdir / f"{csid}.jsonl").write_text(
                json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nCheck API\n</user_query>"}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "API checked OK."}]}}) + "\n",
                encoding="utf-8",
            )
            (tdir / "subagents" / "sub-explore-1.jsonl").write_text(
                json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "Find routes"}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "3 routes found"}]}}) + "\n",
                encoding="utf-8",
            )
            cparsed = session_reader.read_native_session(target="cursor", session_id=csid, subagent_filter="sub-explore-1")
            cur_sub_ok = (
                cparsed.get("ok")
                and cparsed.get("latest_reply") == "API checked OK."
                and cparsed.get("subagent_count") == 1
                and cparsed["subagents"][0].get("result") == "3 routes found"
            )
            check("native_cursor_store_and_subagents", bool(cur_sub_ok))
        finally:
            if old_cur_proj is None:
                os.environ.pop("CURSOR_PROJECTS_DIR", None)
            else:
                os.environ["CURSOR_PROJECTS_DIR"] = old_cur_proj

    # 10. Spec-driven adapters, AX path validation, SHA-256 rebuild gate, and schema_unsupported error taxonomy
    keys, aliases = desktop_transport.load_adapter_keys()
    check("declarative_adapter_specs_loaded", "cursor" in keys and "vscode" in keys and aliases.get("copilot") == "vscode", f"keys={sorted(keys)}")
    check(
        "ax_path_validation",
        desktop_transport.validate_ax_path("0.2.1.4")
        and desktop_transport.validate_ax_path("0")
        and not desktop_transport.validate_ax_path("1.2")
        and not desktop_transport.validate_ax_path("../etc")
        and not desktop_transport.validate_ax_path("0.-1"),
    )
    with tempfile.TemporaryDirectory(prefix="ac_hash_gate_") as td:
        fake_bin = Path(td) / "bin"
        fake_bin.write_bytes(b"bin")
        fake_hash = Path(td) / "driver.sha256"
        fake_hash.write_text("old_hash\n", encoding="utf-8")
        check(
            "sha256_rebuild_ignores_preserved_mtime",
            desktop_transport._driver_needs_build("new_hash", fake_bin, fake_hash, Path(td)),
        )
    old_cop_bad = os.environ.get("COPILOT_SESSION_STATE_DIR")
    with tempfile.TemporaryDirectory(prefix="ac_bad_store_") as td:
        os.environ["COPILOT_SESSION_STATE_DIR"] = td
        try:
            bad_sid = "99999999-9999-9999-9999-999999999999"
            sdir = Path(td) / bad_sid
            sdir.mkdir(parents=True)
            (sdir / "events.jsonl").write_text("NOT_JSON_SCHEMA_V2\n{broken\n", encoding="utf-8")
            bad_res = session_reader.read_native_session(target="copilot", session_id=bad_sid)
            check(
                "schema_unsupported_explicit",
                not bad_res.get("ok") and bad_res.get("error_class") == "schema_unsupported" and bool(bad_res.get("store_path")),
            )
        finally:
            if old_cop_bad is None:
                os.environ.pop("COPILOT_SESSION_STATE_DIR", None)
            else:
                os.environ["COPILOT_SESSION_STATE_DIR"] = old_cop_bad

    # 11. AC-1..AC-6 regression checks (freshness + DOM completeness, watch-path isolation, Molten final-idx, Grok subagents, CLI flags)
    # 11a. AC-1: stale before_store_turns baseline MUST NOT bypass prompt_needle; DOM-vs-store rejects lagging transitional bubbles
    stale_baseline_snap = {
        "ok": True,
        "turn_count": 2,
        "turns": [
            {"role": "user", "text": "Turn 4 prompt"},
            {"role": "assistant", "text": "[BLOCK & REDIRECT] old reply"},
        ],
    }
    check(
        "ac1_stale_baseline_still_checks_prompt_needle",
        not session_reader._is_turn_fresh(stale_baseline_snap, prompt_needle="Turn 5 prompt", before_store_turns=0),
    )
    check(
        "ac1_store_covers_dom_markdown_and_rejects_partial",
        session_reader.store_covers_dom_reply(
            "D2 is closed locally. Saved `prototypes/a2a.html` and **PRD**.",
            "D2 is closed locally. Saved prototypes/a2a.html and PRD.",
        )
        and session_reader.store_covers_dom_reply(
            "First section complete. Second section with trailing questions.",
            "First section complete.",  # truncated DOM still covered by full store
        )
        and not session_reader.store_covers_dom_reply(
            "The ledger is bound. I'll run the read-only search directly.",
            "Snowflake findings: 42 rows matched. Which option should we take?",
        ),
    )

    # 11b. AC-1 + AC-2 + AC-6: Molten SQLite takes final idx only; native_watch_path never returns shared SQLite; Grok daemon JSONL + subagent-links.json
    old_molten = os.environ.get("CURSOR_MOLTEN_DIR")
    old_grok = os.environ.get("GROK_DAEMON_DIR")
    old_cproj = os.environ.get("CURSOR_PROJECTS_DIR")
    with tempfile.TemporaryDirectory(prefix="ac_molten_grok_") as td:
        import sqlite3
        td_path = Path(td)
        molten_dir = td_path / "molten"
        molten_dir.mkdir()
        grok_dir = td_path / "grok_daemon"
        cproj_dir = td_path / "empty_cursor_proj"
        cproj_dir.mkdir()
        os.environ["CURSOR_MOLTEN_DIR"] = str(molten_dir)
        os.environ["GROK_DAEMON_DIR"] = str(grok_dir)
        os.environ["CURSOR_PROJECTS_DIR"] = str(cproj_dir)
        try:
            msid = "bbbbbbbb-1111-2222-3333-444444444444"
            db_path = molten_dir / "molten-search-index.sqlite"
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, session_id TEXT, title TEXT, updated_at INTEGER, workspace TEXT)")
            con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session INTEGER, turn INTEGER, idx INTEGER)")
            con.execute("CREATE TABLE bodies (rowid INTEGER PRIMARY KEY, body TEXT)")
            con.execute("INSERT INTO sessions VALUES (1, ?, 'Molten Test', 1700000000000, '/ws')", (msid,))
            con.execute("INSERT INTO messages VALUES (1, 1, 0, 0), (2, 1, 0, 2), (3, 1, 0, 9)")
            con.execute("INSERT INTO bodies VALUES (1, 'Run audit'), (2, 'I will check files...'), (3, 'Final audit report complete.')")
            con.commit()
            con.close()

            mres = session_reader.read_native_session(target="cursor", session_id=msid)
            check(
                "ac1_molten_sqlite_keeps_final_idx_only",
                bool(mres.get("ok")) and mres.get("latest_reply") == "Final audit report complete.",
            )
            check(
                "ac2_watch_path_never_returns_shared_molten_sqlite",
                session_reader.native_watch_path("cursor", msid) is None,
            )

            # Now simulate Grok Build per-session WAL + JSONL + subagents + subagent-links.json
            gsid = "cccccccc-1111-2222-3333-555555555555"
            sub_uuid = "dddddddd-1111-2222-3333-666666666666"
            sdir = grok_dir / "sessions" / gsid
            sdir.mkdir(parents=True)
            (sdir / "meta.json").write_text(json.dumps({"sessionId": gsid, "title": "Product Harness run", "workspacePaths": ["/ws"]}), encoding="utf-8")
            (sdir / "session.sqlite-wal").write_bytes(b"wal")
            tdir = grok_dir / "projects" / "ws-proj" / "agent-transcripts" / gsid
            (tdir / "subagents").mkdir(parents=True)
            (tdir / f"{gsid}.jsonl").write_text(
                json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nRun Stage 3\n</user_query>"}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "I'll launch reviewers."}, {"type": "tool_use", "id": "t1", "name": "Task", "input": {"prompt": "review"}}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "Stage 3 complete with verdict."}]}}) + "\n",
                encoding="utf-8",
            )
            (tdir / "subagents" / f"{sub_uuid}.jsonl").write_text(
                json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "Review evidence"}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "Evidence verified."}]}}) + "\n"
                + json.dumps({"type": "turn_ended", "status": "success"}) + "\n",
                encoding="utf-8",
            )
            (molten_dir / "subagent-links.json").write_text(
                json.dumps({sub_uuid: {"parentId": gsid, "title": "Evidence reviewer"}}),
                encoding="utf-8",
            )
            gres = session_reader.read_native_session(target="cursor", session_id=gsid, include_tools=True, include_subagents=True)
            wpath = session_reader.native_watch_path("cursor", gsid)
            check(
                "ac6_grok_jsonl_subagents_and_per_session_watch",
                bool(gres.get("ok"))
                and gres.get("title") == "Product Harness run"
                and gres.get("latest_reply") == "Stage 3 complete with verdict."
                and gres.get("turn_count") == 2
                and gres.get("subagent_count") == 1
                and gres["subagents"][0]["name"] == "Evidence reviewer"
                and gres["subagents"][0]["status"] == "completed"
                and wpath is not None
                and wpath.name == "session.sqlite-wal",
            )
        finally:
            for env_k, old_v in (("CURSOR_MOLTEN_DIR", old_molten), ("GROK_DAEMON_DIR", old_grok), ("CURSOR_PROJECTS_DIR", old_cproj)):
                if old_v is None:
                    os.environ.pop(env_k, None)
                else:
                    os.environ[env_k] = old_v

    # 11c. AC-4 & AC-5: global --pretty/--compact accepted after subcommand; read --target cursor --source ui resolves cleanly
    p_test_parser = build_parser()
    a_after = p_test_parser.parse_args(["discover", "--include-cli", "--pretty"])
    a_before = p_test_parser.parse_args(["--pretty", "discover"])
    a_read_ui = p_test_parser.parse_args(["read", "--target", "cursor", "--source", "ui"])
    a_rebind = p_test_parser.parse_args(["rebind", "--session", "sess-1234", "--chat-title", "Product Harness run"])
    _, ui_tgt, ui_sid, ui_rc = _resolve_read_target(a_read_ui, pretty=False)
    check(
        "ac4_ac5_ac3_cli_surface",
        _is_pretty(a_after)
        and _is_pretty(a_before)
        and ui_rc == EXIT_OK
        and ui_tgt == "cursor"
        and ui_sid is None
        and a_rebind.command == "rebind"
        and a_rebind.chat_title == "Product Harness run",
    )

    # 11d. check-version status classification, lockfile handling, timeout bounds, and read-only driver_build_status
    sha_a = "7060f845c930c138626ee569fe37a5dde0718c5a"
    sha_b = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    fake_driver = {"platform": "darwin", "built": True, "needs_rebuild": False, "swiftc_available": True, "app_path": "/tmp/fake.app"}
    with tempfile.TemporaryDirectory(prefix="ac_ver_test_") as td:
        td_path = Path(td)
        lock_ok = td_path / "lock_ok.json"
        lock_ok.write_text(
            json.dumps({
                "skills": {
                    "agent-controller": {
                        "commit": sha_a,
                        "updatedAt": "2026-12-28T14:13:56.117Z",
                        "source": "AGIBuild/agi-skills",
                    }
                }
            }),
            encoding="utf-8",
        )
        lock_no_entry = td_path / "lock_empty.json"
        lock_no_entry.write_text(json.dumps({"skills": {}}), encoding="utf-8")
        lock_missing = td_path / "does_not_exist.json"

        rep_up = _build_version_report(
            10,
            lock_path=lock_ok,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a, "commit_short": sha_a[:7]},
            driver_probe=lambda: fake_driver,
        )
        rep_upd = _build_version_report(
            10,
            lock_path=lock_ok,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b, "commit_short": sha_b[:7]},
            driver_probe=lambda: fake_driver,
        )
        rep_net_fail = _build_version_report(
            10,
            lock_path=lock_ok,
            remote_fetcher=lambda _t: {"status": "timeout", "branch": "main", "commit": None, "commit_short": None, "error": "timed out"},
            driver_probe=lambda: fake_driver,
        )
        rep_no_lock = _build_version_report(
            10,
            lock_path=lock_missing,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b, "commit_short": sha_b[:7]},
            driver_probe=lambda: fake_driver,
        )
        rep_no_entry = _build_version_report(
            10,
            lock_path=lock_no_entry,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b, "commit_short": sha_b[:7]},
            driver_probe=lambda: fake_driver,
        )
        check(
            "check_version_status_matrix",
            rep_up["status"] == "up_to_date"
            and rep_up["installed"]["commit_short"] == "7060f84"
            and rep_up["update_command"] == _UPDATE_COMMAND
            and rep_upd["status"] == "update_available"
            and rep_net_fail["status"] == "unverified"
            and rep_no_lock["status"] == "unverified"
            and rep_no_entry["status"] == "unverified",
        )

    old_cache_env = os.environ.get("AGENT_CONTROLLER_CACHE_DIR")
    with tempfile.TemporaryDirectory(prefix="ac_drv_status_") as td:
        os.environ["AGENT_CONTROLLER_CACHE_DIR"] = td
        try:
            drv_st = desktop_transport.driver_build_status()
            is_darwin = platform.system() == "Darwin"
            check(
                "driver_build_status_readonly_probe",
                drv_st["platform"] == platform.system().lower()
                and drv_st["built"] is False
                and drv_st["needs_rebuild"] is is_darwin
                and isinstance(drv_st["swiftc_available"], bool)
                and not list(Path(td).iterdir()),
            )
        finally:
            if old_cache_env is None:
                os.environ.pop("AGENT_CONTROLLER_CACHE_DIR", None)
            else:
                os.environ["AGENT_CONTROLLER_CACHE_DIR"] = old_cache_env

    a_chk = p_test_parser.parse_args(["check-version", "--timeout", "15", "--pretty"])
    check(
        "check_version_cli_surface_and_bounds",
        a_chk.command == "check-version"
        and a_chk.timeout == 15
        and _is_pretty(a_chk),
    )

    # 11b. update command: install-mode detection, fail-closed guards, skip-when-current, and delegated update
    with tempfile.TemporaryDirectory(prefix="ac_upd_") as td:
        base = Path(td)
        sha_old = "7060f845c930c138626ee569fe37a5dde0718c5a"
        sha_new = "9999999999999999999999999999999999999999"
        fake_drv_ok = {"platform": "darwin", "built": True, "needs_rebuild": False, "swiftc_available": True, "app_path": "/tmp/fake.app"}

        # Mode A: git checkout
        git_repo = base / "repo"
        (git_repo / ".git").mkdir(parents=True)
        git_script = git_repo / "skills" / "agent-controller" / "scripts" / "agent_controller.py"
        git_script.parent.mkdir(parents=True)
        git_script.write_text("# stub", encoding="utf-8")
        no_lock = base / "missing.json"

        # Mode B: skills_cli managed
        cli_skill = base / "agents" / "skills" / "agent-controller" / "scripts" / "agent_controller.py"
        cli_skill.parent.mkdir(parents=True)
        cli_skill.write_text("# stub", encoding="utf-8")
        cli_lock = base / "agents" / ".skill-lock.json"
        cli_lock.write_text(json.dumps({"skills": {"agent-controller": {"commit": sha_old, "source": _UPSTREAM_REPO}}}), encoding="utf-8")

        # Mode C: unmanaged copy
        unm_script = base / "random" / "agent-controller" / "scripts" / "agent_controller.py"
        unm_script.parent.mkdir(parents=True)
        unm_script.write_text("# stub", encoding="utf-8")

        m_git = _detect_install_mode(git_script, no_lock)
        m_cli = _detect_install_mode(cli_skill, cli_lock)
        # Unmanaged copy outside .agents/skills must stay unmanaged even when a global lockfile exists
        m_unm = _detect_install_mode(unm_script, cli_lock)

        # Up-to-date fast path must NOT invoke command_runner
        runner_calls: list[list[str]] = []
        rc_skip, res_skip = _execute_update(
            script_path=cli_skill,
            lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_old, "commit_short": sha_old[:7]},
            driver_probe=lambda: fake_drv_ok,
            command_runner=lambda argv, _t, _e: (runner_calls.append(argv) or (0, "", "")),
        )

        # Git dirty worktree must fail closed
        rc_dirty, res_dirty = _execute_update(
            script_path=git_script,
            lock_path=no_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_new, "commit_short": sha_new[:7]},
            driver_probe=lambda: fake_drv_ok,
            git_probe=lambda _r: {"commit": sha_old, "commit_short": sha_old[:7], "branch": "main", "dirty": True, "error": None},
            git_finder=lambda: "/usr/bin/git",
        )

        # Git non-main branch must fail closed
        rc_branch, res_branch = _execute_update(
            script_path=git_script,
            lock_path=no_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_new, "commit_short": sha_new[:7]},
            driver_probe=lambda: fake_drv_ok,
            git_probe=lambda _r: {"commit": sha_old, "commit_short": sha_old[:7], "branch": "feat/x", "dirty": False, "error": None},
            git_finder=lambda: "/usr/bin/git",
        )

        # Unmanaged must fail closed
        rc_unm, res_unm = _execute_update(
            script_path=unm_script,
            lock_path=no_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_new, "commit_short": sha_new[:7]},
            driver_probe=lambda: fake_drv_ok,
        )

        # Skills CLI update advances lockfile commit + triggers driver rebuild & self-test
        def _fake_skills_runner(argv: list[str], _t: int, _e: dict[str, str] | None) -> tuple[int, str, str]:
            runner_calls.append(argv)
            cli_lock.write_text(json.dumps({"skills": {"agent-controller": {"commit": sha_new, "source": _UPSTREAM_REPO}}}), encoding="utf-8")
            return 0, "updated", ""

        rc_upd, res_upd = _execute_update(
            script_path=cli_skill,
            lock_path=cli_lock,
            run_self_test=True,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_new, "commit_short": sha_new[:7]},
            driver_probe=lambda: fake_drv_ok,
            skills_runner_finder=lambda: ["/usr/local/bin/skills"],
            command_runner=_fake_skills_runner,
            driver_rebuilder=lambda _p, _t: {"attempted": True, "ok": True, "rebuilt": True, "detail": "ok"},
            self_tester=lambda _p, _t: {"ok": True, "passed": 29, "total": 29},
        )

        a_upd = p_test_parser.parse_args(["update", "--check", "--force", "--no-rebuild", "--self-test", "--timeout", "90", "--pretty"])
        check(
            "update_modes_guards_and_delegation",
            m_git["mode"] == "git"
            and m_cli["mode"] == "skills_cli"
            and m_unm["mode"] == "unmanaged"
            and rc_skip == EXIT_OK
            and res_skip["updated"] is False
            and res_skip["method"] == "skipped_up_to_date"
            and rc_dirty == EXIT_ERROR
            and res_dirty.get("error_class") == "dirty_worktree"
            and rc_branch == EXIT_ERROR
            and res_branch.get("error_class") == "config"
            and rc_unm == EXIT_ERROR
            and res_unm.get("error_class") == "config"
            and rc_upd == EXIT_OK
            and res_upd["updated"] is True
            and res_upd["before_commit_short"] == sha_old[:7]
            and res_upd["after_commit_short"] == sha_new[:7]
            and res_upd["driver_rebuilt"] is True
            and res_upd["self_test"]["ok"] is True
            and runner_calls == [["/usr/local/bin/skills", "update", "agent-controller", "-g", "-y"]]
            and a_upd.command == "update"
            and a_upd.check is True
            and a_upd.force is True
            and a_upd.no_rebuild is True
            and a_upd.self_test is True
            and a_upd.timeout == 90
            and _is_pretty(a_upd),
        )

    # 12. Optional live macOS desktop engine check
    if args.live and platform.system() == "Darwin":
        rc, res = desktop_transport.desktop_discover()
        apps = res.get("apps", []) if isinstance(res, dict) else []
        running = [a["app"] for a in apps if a.get("running")]
        check("live_desktop_discover", rc == 0 and bool(res.get("ok")), f"running={running}")

    passed = sum(1 for c in checks if c["passed"])
    ok = passed == len(checks)
    emit_json({"ok": ok, "passed": passed, "total": len(checks), "checks": checks}, pretty=_is_pretty(args))
    return EXIT_OK if ok else EXIT_ERROR


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS, help="Pretty-print JSON output (default is compact single-line JSON to minimize tokens).")
    common.add_argument("--compact", action="store_true", default=argparse.SUPPRESS, help="Force compact single-line JSON (default).")

    p = argparse.ArgumentParser(
        prog="agent_controller.py",
        description="Desktop-First unified controller for Cursor Desktop & VS Code Copilot Desktop (with optional hardened CLI fallback).",
        epilog=(
            "Exit codes: 0=ok, 1=config/target error, 2=timeout, "
            "3=circuit breaker (max_turns), 4=waiting for interactive approval/question card."
        ),
    )
    p.add_argument("--pretty", action="store_true", help="Pretty-print JSON output (default is compact single-line JSON to minimize tokens).")
    p.add_argument("--compact", action="store_true", help="Force compact single-line JSON (default).")
    sub = p.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", parents=[common], help="Inspect running Desktop windows (add --include-cli for CLI fallback probe).")
    p_disc.add_argument("--target", help="Filter desktop discovery to one adapter key or alias (e.g. cursor, vscode, copilot).")
    p_disc.add_argument("--include-cli", action="store_true", help="Also probe headless CLI binaries (omitted by default to minimize tokens).")
    p_disc.set_defaults(func=cmd_discover)

    p_grant = sub.add_parser("grant-accessibility", parents=[common], help="Open macOS Accessibility & Input Monitoring settings and wait until AgentControllerDriver.app is granted (one-time).")
    p_grant.add_argument("--wait", type=int, default=120, help="Seconds to wait for the user to grant permission (default: 120).")
    p_grant.set_defaults(func=cmd_grant_accessibility)

    p_chats = sub.add_parser("chats", parents=[common], help="List existing chats visible in a desktop app's sidebar (use a title with 'start --chat-title').")
    p_chats.add_argument("--target", required=True, help="Desktop adapter key or alias (e.g. cursor, vscode, copilot).")
    p_chats.add_argument("--window", help="Window title substring or 0-based index.")
    p_chats.set_defaults(func=cmd_chats)

    p_start = sub.add_parser("start", parents=[common], help="Create a persistent controller session (defaults to --transport desktop; optional --prompt sends Turn 1 immediately).")
    p_start.add_argument("--target", required=True, choices=("cursor", "vscode", "copilot", "claude", "codex"), help="Target desktop app (cursor, vscode/copilot) or CLI target.")
    p_start.add_argument("--transport", default="desktop", choices=("desktop", "cli"), help="Transport mode (default: desktop).")
    p_start.add_argument("--window", help="Desktop window title substring or 0-based index.")
    p_start.add_argument("--session-id", help="Attach to an existing native target session_id (Copilot sdkSessionId / Cursor session_id); desktop transport opens that chat in the window by its stored title.")
    p_start.add_argument("--new-chat", action="store_true", help="Desktop: click New Chat / New Session before attaching.")
    p_start.add_argument("--chat-title", help="Desktop: open the EXISTING sidebar chat whose title matches (exact, else unique substring) before attaching. See 'chats'.")
    p_start.add_argument("--workspace-name", help="Desktop (Cursor): workspace name for 'New Agent in <workspace>' when used with --new-chat.")
    p_start.add_argument("--no-restore-focus", action="store_true", help="Desktop: do not restore caller frontmost app/window state after focus-fallback send.")
    p_start.add_argument("--no-focus-fallback", action="store_true", help="Desktop: fail instead of activating window if pure background AX send does not sync.")
    p_start.add_argument("--allow-self-control", action="store_true", help="Desktop: bypass self-control deadlock guard (use with caution).")
    p_start.add_argument("--workspace", default=".", help="CLI fallback: workspace directory (default: current directory).")
    p_start.add_argument("--permission", default="read-only", choices=PERMISSIONS, help="CLI fallback permission tier (default: read-only).")
    p_start.add_argument("--mcp-profile", default="none", choices=("none", "default"), help="CLI fallback MCP loading profile (default: none for fast cold start).")
    p_start.add_argument("--deny-tool", action="append", default=[], help="CLI fallback tool deny rule (repeatable; Copilot syntax: 'shell', 'write', '<server>(<tool>)').")
    p_start.add_argument("--add-dir", action="append", default=[], help="CLI fallback additional workspace root (repeatable).")
    p_start.add_argument("--model", help="CLI fallback model override.")
    p_start.add_argument("--agent", help="CLI fallback custom agent name.")
    p_start.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS, help=f"Session circuit breaker turn cap (default: {DEFAULT_MAX_TURNS}).")
    p_start.add_argument("--max-reply-chars", type=int, default=DEFAULT_MAX_REPLY_CHARS, help=f"Always cap stdout reply at N chars (default: {DEFAULT_MAX_REPLY_CHARS}; 0=unlimited).")
    p_start.add_argument("--ledger", help="Optional JSONL audit ledger path bound to this session.")
    p_start.add_argument("--prompt", help="Optional Turn 1 prompt (or '-' for stdin) to start & send in a single tool call.")
    p_start.add_argument("--prompt-file", help="Optional Turn 1 prompt file path.")
    p_start.add_argument("--verify", help="Optional custom substring verified before submitting Turn 1.")
    p_start.add_argument("--timeout", type=int, help=f"Optional Turn 1 hard timeout in seconds (default: {DEFAULT_DESKTOP_TIMEOUT_SEC} desktop / {DEFAULT_CLI_TIMEOUT_SEC} cli).")
    p_start.add_argument("--stall-timeout", type=int, help=f"Desktop: abort if no DOM or disk activity for N seconds (default: {DEFAULT_DESKTOP_STALL_TIMEOUT_SEC}; 0=disable).")
    p_start.add_argument("--output-file", help="Optional Turn 1 full reply file path.")
    p_start.add_argument("--reply-only", action="store_true", help="With --prompt, output raw reply text only on exit 0.")
    p_start.set_defaults(func=cmd_start)

    p_rebind = sub.add_parser("rebind", parents=[common], help="Re-attach an existing desktop session handle to its chat/window while preserving turn counter & ledger.")
    p_rebind.add_argument("--session", required=True, help="Existing controller session handle to rebind.")
    p_rebind.add_argument("--window", help="Optional new window title substring or 0-based index.")
    p_rebind.add_argument("--chat-title", help="Optional sidebar chat title to open (defaults to stored title / native session title).")
    p_rebind.add_argument("--session-id", help="Optional native target session_id to re-associate.")
    p_rebind.add_argument("--no-restore-focus", action="store_true", help="Do not restore caller focus after switching chats.")
    p_rebind.set_defaults(func=cmd_rebind)

    p_send = sub.add_parser("send", parents=[common], help="Send one turn to an active session (enforces circuit breakers, chat-title guard & bounded output).")
    p_send.add_argument("--session", required=True, help="Session handle returned by 'start'.")
    p_send.add_argument("--prompt", help="Prompt text, or '-' to read UTF-8 text from stdin.")
    p_send.add_argument("--prompt-file", help="Path to UTF-8 text file containing the prompt.")
    p_send.add_argument("--verify", help="Desktop: custom substring verified in prompt input before submitting.")
    p_send.add_argument("--timeout", type=int, help=f"Hard wait ceiling in seconds (default: {DEFAULT_DESKTOP_TIMEOUT_SEC} desktop / {DEFAULT_CLI_TIMEOUT_SEC} cli; 0=fire without wait on desktop).")
    p_send.add_argument("--stall-timeout", type=int, help=f"Desktop: abort if no DOM or disk activity for N seconds (default: {DEFAULT_DESKTOP_STALL_TIMEOUT_SEC}; 0=disable).")
    p_send.add_argument("--max-reply-chars", type=int, help="Override session stdout reply cap for this turn.")
    p_send.add_argument("--output-file", help="Write full untruncated reply to this path (stdout remains bounded).")
    p_send.add_argument("--reply-only", action="store_true", help="Output only the bounded reply text on exit 0 (zero JSON wrapper overhead).")
    p_send.add_argument("--dry-run", action="store_true", help="CLI fallback: print resolved argv without executing.")
    p_send.set_defaults(func=cmd_send)

    p_wait = sub.add_parser("wait", parents=[common], help="Wait for an in-flight desktop turn using tool-level DOM + disk activity signals (0 LLM tokens), then read authoritative result from native session store.")
    p_wait.add_argument("--session", required=True, help="Desktop session handle.")
    p_wait.add_argument("--timeout", type=int, help=f"Hard wait ceiling in seconds (default: {DEFAULT_DESKTOP_TIMEOUT_SEC}).")
    p_wait.add_argument("--stall-timeout", type=int, help=f"Abort if no DOM or disk activity for N seconds (default: {DEFAULT_DESKTOP_STALL_TIMEOUT_SEC}; 0=disable).")
    p_wait.add_argument("--max-reply-chars", type=int, help="Override stdout cap.")
    p_wait.add_argument("--output-file", help="Write full untruncated reply to file.")
    p_wait.add_argument("--reply-only", action="store_true", help="Output only the bounded reply text on exit 0.")
    p_wait.set_defaults(func=cmd_wait)

    p_read = sub.add_parser("read", parents=[common], help="Read structured conversation history by native session_id (native store first, UI fallback).")
    p_read.add_argument("--session", help="Controller session handle (from 'start').")
    p_read.add_argument("--target", choices=("cursor", "vscode", "copilot"), help="Target app when reading directly by native --session-id or --source ui.")
    p_read.add_argument("--window", help="Desktop window title substring or 0-based index (used with --source ui).")
    p_read.add_argument("--session-id", help="Native target session_id / agent_id (from 'sessions' or 'start'/'send').")
    p_read.add_argument("--source", default="auto", choices=("auto", "store", "ui"), help="Data source: auto (native store first, UI fallback), store (native disk store only), or ui (AX DOM).")
    p_read.add_argument("--turns", type=int, default=6, help="Trailing turns to include (default: 6; 0=all).")
    p_read.add_argument("--include-tools", action="store_true", help="Include tool execution summaries inside turns.")
    p_read.add_argument("--include-subagents", action="store_true", help="Include spawned subagent summaries & transcripts.")
    p_read.add_argument("--max-reply-chars", type=int, help="Override stdout cap.")
    p_read.add_argument("--output-file", help="Write full latestReply to file.")
    p_read.add_argument("--reply-only", action="store_true", help="Output only the latest assistant reply text.")
    p_read.set_defaults(func=cmd_read)

    p_sessions = sub.add_parser("sessions", parents=[common], help="List native persisted sessions across Copilot and Cursor directly from disk (no UI scraping).")
    p_sessions.add_argument("--target", default="all", choices=("all", "copilot", "vscode", "cursor"), help="Filter by target (default: all).")
    p_sessions.add_argument("--limit", type=int, default=10, help="Max sessions to return (default: 10).")
    p_sessions.add_argument("--query", help="Filter by session_id, title, or workspace substring.")
    p_sessions.set_defaults(func=cmd_sessions)

    p_sub = sub.add_parser("subagents", parents=[common], help="List subagents spawned by a session or read one subagent's full inner conversation by --agent-id.")
    p_sub.add_argument("--session", help="Controller session handle (from 'start').")
    p_sub.add_argument("--target", choices=("cursor", "vscode", "copilot"), help="Target app when querying directly by native --session-id.")
    p_sub.add_argument("--session-id", help="Native target session_id (discoverable via 'sessions').")
    p_sub.add_argument("--agent-id", help="Filter to one subagent by toolCallId, subagent id, or name substring to inspect its full prompt, inner turns, and result.")
    p_sub.add_argument("--include-tools", action="store_true", help="With --agent-id, also include inner tool calls.")
    p_sub.add_argument("--max-reply-chars", type=int, help="Override stdout cap.")
    p_sub.add_argument("--output-file", help="With --agent-id, write full subagent result to file.")
    p_sub.add_argument("--reply-only", action="store_true", help="With --agent-id, output only the subagent's bounded result text.")
    p_sub.set_defaults(func=cmd_subagents)

    p_status = sub.add_parser("status", parents=[common], help="Inspect live status, window state, busy state, turn counter, and pending actions.")
    p_status.add_argument("--session", required=True, help="Session handle.")
    p_status.set_defaults(func=cmd_status)

    p_click = sub.add_parser("click", parents=[common], help="Click a discovered desktop approval/question/action button.")
    p_click.add_argument("--session", required=True, help="Desktop session handle.")
    p_click.add_argument("--action-id", help="Exact action id from pendingActions (e.g. act-1).")
    p_click.add_argument("--label", help="Case-insensitive button label substring.")
    p_click.add_argument("--wait", type=int, default=0, help="Hard wait ceiling in seconds after clicking (default: 0).")
    p_click.add_argument("--stall-timeout", type=int, help=f"Abort wait if no activity for N seconds (default: {DEFAULT_DESKTOP_STALL_TIMEOUT_SEC}).")
    p_click.set_defaults(func=cmd_click)

    p_insp = sub.add_parser("inspect", parents=[common], help="L2 escape hatch: dump bounded AX tree nodes with dot-paths (for ui_drift diagnosis).")
    p_insp.add_argument("--target", required=True, help="Desktop adapter key or alias (e.g. cursor, vscode, copilot).")
    p_insp.add_argument("--window", help="Window title substring or 0-based index.")
    p_insp.add_argument("--query", help="Case-insensitive filter against role, desc, title, value, or CSS classes.")
    p_insp.add_argument("--max-depth", type=int, default=56, help="Max AX tree depth (default: 56, max: 96).")
    p_insp.add_argument("--max-nodes", type=int, default=400, help="Max matching nodes returned (default: 400, max: 2000).")
    p_insp.set_defaults(func=cmd_inspect)

    p_act = sub.add_parser("act", parents=[common], help="L2 escape hatch: execute press, click, or focus-paste on an inspected AX dot-path.")
    p_act.add_argument("--target", required=True, help="Desktop adapter key or alias.")
    p_act.add_argument("--window", help="Window title substring or 0-based index.")
    p_act.add_argument("--path", required=True, help="Dot-separated AX path from 'inspect' (e.g. '0.2.1.4').")
    p_act.add_argument("--op", required=True, choices=("press", "click", "focus-paste"), help="Atomic operation.")
    p_act.add_argument("--prompt", help="Text for focus-paste (or '-' for stdin).")
    p_act.add_argument("--prompt-file", help="UTF-8 file for focus-paste.")
    p_act.add_argument("--replace", action="store_true", help="With focus-paste, send Cmd+A before Cmd+V.")
    p_act.add_argument("--no-restore-focus", action="store_true", help="Leave focus on target window after action.")
    p_act.set_defaults(func=cmd_act)

    p_cancel = sub.add_parser("cancel", parents=[common], help="Cancel an in-flight desktop generation via its Stop/Cancel button.")
    p_cancel.add_argument("--session", required=True, help="Desktop session handle.")
    p_cancel.set_defaults(func=cmd_cancel)

    p_stop = sub.add_parser("stop", parents=[common], help="Mark a session stopped cleanly.")
    p_stop.add_argument("--session", required=True, help="Session handle.")
    p_stop.set_defaults(func=cmd_stop)

    p_list = sub.add_parser("list", parents=[common], help="List controller sessions.")
    p_list.add_argument("--all", action="store_true", help="Include stopped sessions.")
    p_list.set_defaults(func=cmd_list)

    p_gc = sub.add_parser("gc", parents=[common], help="Garbage-collect stopped and expired sessions from cache.")
    p_gc.add_argument("--max-age-hours", type=int, default=24, help="Expire sessions idle longer than N hours (default: 24).")
    p_gc.set_defaults(func=cmd_gc)

    p_mat = sub.add_parser("verify-matrix", parents=[common], help="Run encapsulated 4-scenario desktop window verification (top, behind, minimized, occluded) and restore original geometry.")
    p_mat.add_argument("--target", required=True, choices=("cursor", "vscode", "copilot"), help="Desktop app under test.")
    p_mat.add_argument("--window", help="Target window title substring or index.")
    p_mat.add_argument("--other-app", choices=("cursor", "vscode", "copilot"), help="Coverer desktop app for behind/occluded scenarios (defaults to the other IDE).")
    p_mat.add_argument("--other-window", help="Coverer window title substring or index.")
    p_mat.add_argument("--scenarios", help="Comma-separated subset of: top,behind,minimized,occluded (default: all four).")
    p_mat.add_argument("--no-new-chat", action="store_true", help="Keep current chat instead of clicking New Chat before matrix.")
    p_mat.add_argument("--timeout", type=int, default=90, help="Per-scenario wait timeout in seconds (default: 90).")
    p_mat.set_defaults(func=cmd_verify_matrix)

    p_ver = sub.add_parser("check-version", parents=[common], help="Read-only check comparing installed skill commit against GitHub main plus macOS driver build status.")
    p_ver.add_argument("--timeout", type=int, default=10, help="Remote git ls-remote timeout in seconds (1..30, default: 10).")
    p_ver.set_defaults(func=cmd_check_version)

    p_upd = sub.add_parser("update", parents=[common], help="Update agent-controller in one call (delegates to git pull --ff-only or skills CLI, then pre-builds macOS driver).")
    p_upd.add_argument("--check", action="store_true", help="Read-only check (detects install mode, writability, and remote HEAD without modifying files).")
    p_upd.add_argument("--force", action="store_true", help="Run upstream update even when already at remote HEAD.")
    p_upd.add_argument("--no-rebuild", action="store_true", help="Skip pre-compiling macOS AgentControllerDriver.app after update.")
    p_upd.add_argument("--self-test", action="store_true", help="Run fresh-process offline self-test after update.")
    p_upd.add_argument("--timeout", type=int, default=120, help="Subprocess timeout in seconds (10..600, default: 120).")
    p_upd.set_defaults(func=cmd_update)

    p_test = sub.add_parser("self-test", parents=[common], help="Run deterministic offline unit checks (add --live to probe macOS desktop apps).")
    p_test.add_argument("--live", action="store_true", help="Also run live read-only desktop discovery on macOS.")
    p_test.set_defaults(func=cmd_self_test)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
