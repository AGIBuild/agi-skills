"""Thin CLI Command handlers delegating to TransportRegistry, StoreRegistry, SessionRepository, and Updater."""

from __future__ import annotations

import argparse
import platform
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import cli_fallback, desktop_transport, matrix_verify, session_reader, session_store, updater
from .models import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TIMEOUT,
    bound_reply_output,
    driver_error_class,
    emit_error,
    emit_json,
    is_placeholder_chat_title,
    prune_empty,
)
from .transports import DEFAULT_TRANSPORT_REGISTRY, is_pretty
from .transports.base import resolve_max_reply_chars

_PERMISSION_PANES = {
    "accessibilityTrusted": ("Accessibility", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"),
    "postEventTrusted": ("Input Monitoring", "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"),
}


def read_prompt(args: argparse.Namespace) -> tuple[str | None, str | None]:
    prompt_arg = getattr(args, "prompt", None)
    file_arg = getattr(args, "prompt_file", None)
    if prompt_arg is not None and file_arg is not None:
        return None, "Provide either --prompt or --prompt-file, not both."
    if file_arg is not None:
        path = Path(file_arg).expanduser()
        if not path.is_file():
            return None, f"Prompt file not found: {path}"
        text = path.read_text(encoding="utf-8").strip()
        return (text, None) if text else (None, f"Prompt file is empty: {path}")
    if prompt_arg == "-":
        text = sys.stdin.read().strip()
        return (text, None) if text else (None, "Stdin prompt ('--prompt -') was empty.")
    if prompt_arg is not None:
        text = prompt_arg.strip()
        return (text, None) if text else (None, "--prompt must be non-empty.")
    return None, "Missing prompt. Pass --prompt <text>, --prompt - (stdin), or --prompt-file <path>."


def require_session(session_id: str, *, pretty: bool) -> tuple[dict[str, Any] | None, int]:
    rec = session_store.load_session(session_id)
    if rec is None:
        code = emit_error(
            f"Unknown session '{session_id}'.",
            hint="Run 'python3 scripts/agent_controller.py list' or create a new session with 'start'.",
            error_class="config",
            pretty=pretty,
        )
        return None, code
    if rec.get("status") == "stopped":
        code = emit_error(
            f"Session '{session_id}' is stopped.",
            hint="Start a new session with 'python3 scripts/agent_controller.py start ...'.",
            error_class="config",
            pretty=pretty,
        )
        return None, code
    return rec, EXIT_OK


def lean_window_summary(w: dict[str, Any]) -> dict[str, Any]:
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
    if w.get("hasQuestion"):
        out["hasQuestion"] = True
    return prune_empty(out, keep_keys=("index", "hasPrompt"))


def resolve_read_target(args: argparse.Namespace, *, pretty: bool) -> tuple[dict[str, Any] | None, str | None, str | None, int]:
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


def _bound_tools(tools_list: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    if budget <= 0 or not tools_list:
        return list(tools_list)
    out: list[dict[str, Any]] = []
    used = 0
    for tool in tools_list:
        entry: dict[str, Any] = {"tool": tool.get("tool")}
        if tool.get("id"):
            entry["id"] = tool["id"]
        if "ok" in tool:
            entry["ok"] = tool["ok"]
        if tool.get("title"):
            entry["title"] = str(tool["title"])[:80]
        rem = budget - used
        if rem <= 48:
            out.append({"tool": f"... +{len(tools_list) - len(out)} more tool call(s) [truncated]"})
            break
        per_field = max(40, min(160, rem // 3))
        if tool.get("args_preview"):
            ap = str(tool["args_preview"])
            entry["args_preview"] = ap[:per_field] + ("..." if len(ap) > per_field else "")
        if tool.get("result_preview"):
            rp = str(tool["result_preview"])
            entry["result_preview"] = rp[:per_field] + ("..." if len(rp) > per_field else "")
        used += sum(len(str(v)) for v in entry.values()) + 24
        out.append(entry)
    return out


def bound_turns(turns_list: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    """Enforce a true total stdout character budget across turns and tool traces (newest turns preserved)."""
    if not turns_list:
        return []
    if max_chars <= 0:
        return [
            {k: v for k, v in (("role", t.get("role")), ("text", str(t.get("text") or "")), ("tools", t.get("tools"))) if v or k in ("role", "text")}
            for t in turns_list
        ]

    # Allocate total budget from newest turn backward so recent replies are never starved by old history.
    n = len(turns_list)
    min_slot = 120
    remaining = max(max_chars, min_slot)
    rev_out: list[dict[str, Any]] = []
    for idx_from_end, turn in enumerate(reversed(turns_list)):
        turns_left = n - idx_from_end
        if remaining < min_slot and rev_out:
            omitted = turns_left
            rev_out.append({"role": "system", "text": f"... [{omitted} earlier turn(s) omitted to honor --max-reply-chars {max_chars}]", "truncated": True})
            break
        fair_share = max(min_slot, remaining // max(turns_left, 1))
        txt = str(turn.get("text") or "")
        tools = turn.get("tools") or []
        tool_budget = min(fair_share // 3, max(0, remaining - min_slot)) if tools else 0
        text_cap = max(min_slot, fair_share - tool_budget)
        item: dict[str, Any] = {"role": turn.get("role"), "text": txt}
        if len(txt) > text_cap:
            item["text"] = txt[:text_cap] + "... [truncated]"
            item["truncated"] = True
        used = len(item["text"]) + 32
        if tools:
            bounded_t = _bound_tools(tools, max(64, min(tool_budget, remaining - used)))
            item["tools"] = bounded_t
            used += sum(sum(len(str(v)) for v in te.values()) + 24 for te in bounded_t)
        remaining = max(0, remaining - used)
        rev_out.append(item)
    rev_out.reverse()
    return rev_out


def _bound_subagents_list(subs: list[dict[str, Any]], max_chars: int) -> list[dict[str, Any]]:
    if max_chars <= 0 or not subs:
        return list(subs)
    per_sub_budget = max(400, max_chars // max(len(subs), 1))
    out: list[dict[str, Any]] = []
    for sub in subs:
        item = dict(sub)
        if item.get("prompt") and len(str(item["prompt"])) > per_sub_budget // 2:
            item["prompt"] = str(item["prompt"])[: per_sub_budget // 2] + "... [truncated]"
            item["truncated"] = True
        if item.get("turns"):
            item["turns"] = bound_turns(item["turns"], per_sub_budget // 2)
        if item.get("tools"):
            item["tools"] = _bound_tools(item["tools"], per_sub_budget // 3)
        out.append(item)
    return out


# MARK: - Discovery & Permissions

def cmd_discover(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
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
                    entry["windows"] = [lean_window_summary(w) for w in app.get("windows", [])]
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
    pretty = is_pretty(args)
    rc, res = desktop_transport.desktop_chats(target=args.target, window=args.window)
    if rc != 0 or not res.get("ok"):
        return emit_error(
            str(res.get("error") or "Failed to list chats."),
            hint=res.get("hint"),
            error_class=driver_error_class(res, default="target_error"),
            code=rc or EXIT_ERROR,
            pretty=pretty,
        )
    all_chats = [("* " if c.get("selected") else "") + c["title"] for c in res.get("chats", [])]
    limit = int(getattr(args, "limit", 50) or 0)
    truncated = limit > 0 and len(all_chats) > limit
    shown = all_chats[:limit] if truncated else all_chats
    payload: dict[str, Any] = {
        "ok": True,
        "window": res.get("window"),
        "current": res.get("currentChat"),
        "chats": shown,
    }
    if truncated:
        payload["total"] = len(all_chats)
        payload["truncated"] = True
    emit_json(prune_empty(payload, keep_keys=("ok", "chats")), pretty=pretty)
    return EXIT_OK


def cmd_grant_accessibility(args: argparse.Namespace) -> int:
    """Build the driver if needed, guide one-time macOS Accessibility + Input Monitoring consent, and poll until granted."""
    pretty = is_pretty(args)
    if platform.system() != "Darwin":
        return emit_error("Accessibility permission only applies to macOS.", hint="Use --transport cli.", error_class="config", pretty=pretty)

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
            error_class=driver_error_class(err_res, default="target_error"),
            pretty=pretty,
        )
    if missing is None:
        emit_json({"ok": True, "accessibilityTrusted": True, "postEventTrusted": True}, pretty=pretty)
        return EXIT_OK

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
                error_class=driver_error_class(err_res, default="target_error"),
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


# MARK: - Polymorphic Transport Commands

def _resolve_transport(name: str | None, *, pretty: bool) -> tuple[Any, int]:
    try:
        return DEFAULT_TRANSPORT_REGISTRY.get(str(name or "")), EXIT_OK
    except ValueError as exc:
        return None, emit_error(str(exc), error_class="config", pretty=pretty)


def cmd_start(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    has_initial_prompt = (getattr(args, "prompt", None) is not None) or (getattr(args, "prompt_file", None) is not None)
    initial_prompt: str | None = None
    if has_initial_prompt:
        initial_prompt, perr = read_prompt(args)
        if perr or initial_prompt is None:
            return emit_error(perr or "Invalid prompt", pretty=pretty)
    transport, err = _resolve_transport(args.transport, pretty=pretty)
    if transport is None:
        return err
    return transport.start(args, initial_prompt=initial_prompt, pretty=pretty)


def cmd_send(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, err_code = require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    prompt, perr = read_prompt(args)
    if perr or prompt is None:
        return emit_error(perr or "Invalid prompt", pretty=pretty)
    transport, err = _resolve_transport(rec.get("transport"), pretty=pretty)
    if transport is None:
        return err
    return transport.send(rec, prompt, args)


def cmd_rebind(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec = session_store.load_session(args.session)
    if rec is None:
        return emit_error(
            f"Unknown session '{args.session}'.",
            hint="Run 'python3 scripts/agent_controller.py list --all' to see existing session handles.",
            pretty=pretty,
        )
    transport, err = _resolve_transport(rec.get("transport"), pretty=pretty)
    if transport is None:
        return err
    return transport.rebind(rec, args, pretty=pretty)


def cmd_status(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, err_code = require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    transport, err = _resolve_transport(rec.get("transport"), pretty=pretty)
    if transport is None:
        return err
    return transport.status(rec, pretty=pretty)


def cmd_wait(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, err_code = require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    transport, err = _resolve_transport(rec.get("transport"), pretty=pretty)
    if transport is None:
        return err
    return transport.wait(rec, args, pretty=pretty)


def cmd_click(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, err_code = require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    transport, err = _resolve_transport(rec.get("transport"), pretty=pretty)
    if transport is None:
        return err
    return transport.click(rec, args, pretty=pretty)


def cmd_answer(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, err_code = require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    transport, err = _resolve_transport(rec.get("transport"), pretty=pretty)
    if transport is None:
        return err
    return transport.answer(rec, args, pretty=pretty)


def cmd_cancel(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, err_code = require_session(args.session, pretty=pretty)
    if rec is None:
        return err_code
    transport, err = _resolve_transport(rec.get("transport"), pretty=pretty)
    if transport is None:
        return err
    return transport.cancel(rec, pretty=pretty)


# MARK: - Data Plane (Read / Sessions / Subagents)

def cmd_read(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, target, native_sid, err_code = resolve_read_target(args, pretty=pretty)
    if err_code != EXIT_OK or target is None:
        return err_code

    max_chars = resolve_max_reply_chars(rec, args)
    source_pref = args.source  # auto | store | ui
    expected_ui_title = str((rec or {}).get("chat_title") or "").strip()

    if source_pref in ("auto", "store"):
        if not native_sid and rec and rec.get("transport") == "desktop":
            native_sid = session_reader.resolve_native_session_id(
                target=target,
                chat_title=rec.get("chat_title"),
                workspace_name=rec.get("workspace"),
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
            if native.get("title") and not is_placeholder_chat_title(native.get("title")):
                expected_ui_title = str(native["title"]).strip()
            # Grok daemon session.sqlite only carries Turn 0 user metadata (never assistant replies).
            # Only fall back to live Desktop UI when this is an attached desktop session; never read an
            # arbitrary desktop window for CLI sessions or unattached --target --session-id queries.
            can_fallback_to_bound_ui = rec is not None and rec.get("transport") == "desktop"
            is_partial_daemon = (
                can_fallback_to_bound_ui
                and native.get("source") == "store:cursor-daemon-sqlite"
                and not native.get("latest_reply")
            )
            native_has_data = bool(native.get("ok")) and (
                source_pref == "store"
                or (
                    not is_partial_daemon
                    and (bool(native.get("turns")) or int((rec or {}).get("turns_completed") or 0) == 0)
                )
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
                    "turns": bound_turns(native.get("turns", []), max_chars),
                }
                if native.get("subagent_count"):
                    out["subagent_count"] = native["subagent_count"]
                    if args.include_subagents:
                        out["subagents"] = _bound_subagents_list(native.get("subagents", []), max_chars // 2 if max_chars > 0 else 0)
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
                error_class="config",
                pretty=pretty,
            )

    if rec is not None and rec.get("transport") != "desktop":
        msg = (
            "UI read (--source ui) is only supported for desktop sessions, not CLI transport."
            if source_pref == "ui"
            else "Native store read failed and this session uses CLI transport (no Desktop UI window attached)."
        )
        return emit_error(
            msg,
            hint="Pass --source store or verify the native --session-id via 'sessions'.",
            error_class="config",
            pretty=pretty,
        )

    try:
        ui_target = desktop_transport.normalize_desktop_target(target)
    except ValueError as exc:
        return emit_error(str(exc), error_class="config", pretty=pretty)

    ui_window = getattr(args, "window", None) or (rec.get("window") if rec else None)
    rc, res = desktop_transport.desktop_read(target=ui_target, window=ui_window, turns=args.turns)
    if rc == 0 and res.get("ok"):
        if native_sid and expected_ui_title and not is_placeholder_chat_title(expected_ui_title):
            actual_ui = str(res.get("chatTitle") or "").strip()
            exp_norm = expected_ui_title.lower().removeprefix("chat:").strip()
            act_norm = actual_ui.lower().removeprefix("chat:").strip()
            ui_matches = (
                not act_norm
                or act_norm == exp_norm
                or (act_norm.endswith(("...", "…")) and exp_norm.startswith(act_norm.rstrip(".…")))
                or (exp_norm.endswith(("...", "…")) and act_norm.startswith(exp_norm.rstrip(".…")))
            )
            if not ui_matches:
                return emit_error(
                    f"Desktop window is showing '{actual_ui}' instead of bound chat '{expected_ui_title}'.",
                    hint="Run 'rebind --session <handle>' or switch back to the original chat before reading from UI.",
                    error_class="session_drifted",
                    extra={"expectedChat": expected_ui_title, "actualChat": actual_ui},
                    pretty=pretty,
                )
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
            "turns": bound_turns(res.get("turns", []), max_chars),
            "pendingQuestion": res.get("pendingQuestion"),
            "pendingActions": [a for a in res.get("pendingActions", []) if a.get("category") != "stop"],
        }
        if truncated:
            out["truncated"] = True
        if reply_file:
            out["reply_file"] = reply_file
        emit_json(prune_empty(out, keep_keys=("ok", "turns")), pretty=pretty)
        return rc

    return emit_error(
        str(res.get("error") or "Desktop UI read failed."),
        hint=res.get("hint"),
        error_class=driver_error_class(res, default="target_error"),
        code=rc or EXIT_ERROR,
        pretty=pretty,
    )


def cmd_sessions(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    items = session_reader.list_native_sessions(target=args.target, limit=args.limit, query=args.query)
    emit_json({"ok": True, "count": len(items), "sessions": items}, pretty=pretty)
    return EXIT_OK


def cmd_subagents(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    rec, target, native_sid, err_code = resolve_read_target(args, pretty=pretty)
    if err_code != EXIT_OK or target is None:
        return err_code

    if not native_sid and rec and rec.get("transport") == "desktop":
        native_sid = session_reader.resolve_native_session_id(
            target=target,
            chat_title=rec.get("chat_title"),
            workspace_name=rec.get("workspace"),
        )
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
    max_chars = resolve_max_reply_chars(rec, args)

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
        if max_chars > 0 and sub.get("prompt") and len(str(sub["prompt"])) > max_chars // 2:
            sub["prompt"] = str(sub["prompt"])[: max_chars // 2] + "... [truncated]"
            sub["truncated"] = True
        if sub.get("turns"):
            sub["turns"] = bound_turns(sub["turns"], max_chars)
        if max_chars > 0 and sub.get("tools"):
            sub["tools"] = _bound_tools(sub["tools"], max(256, max_chars // 3))
        if truncated:
            sub["truncated"] = True
        if reply_file:
            sub["reply_file"] = reply_file
        emit_json(
            {
                "ok": True,
                "session_id": native_sid,
                "source": native.get("source"),
                "subagent": prune_empty(sub, keep_keys=("id", "name", "status")),
            },
            pretty=pretty,
        )
        return EXIT_OK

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


# MARK: - Session Registry, L2 Escape Hatch, Matrix & Updater Commands

def cmd_stop(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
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
    pretty = is_pretty(args)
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
    emit_json(res, pretty=is_pretty(args))
    return EXIT_OK


def cmd_inspect(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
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
            error_class=driver_error_class(res, default="target_error"),
            code=rc or EXIT_ERROR,
            pretty=pretty,
        )
    emit_json(res, pretty=pretty)
    return EXIT_OK


def cmd_act(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    text: str | None = None
    if args.op == "focus-paste":
        text, err = read_prompt(args)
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
            error_class=driver_error_class(res, default="target_error"),
            code=rc or EXIT_ERROR,
            pretty=pretty,
        )
    emit_json(res, pretty=pretty)
    return EXIT_OK


def cmd_verify_matrix(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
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


def cmd_check_version(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    if args.timeout < updater.CHECK_VERSION_MIN_TIMEOUT or args.timeout > updater.CHECK_VERSION_MAX_TIMEOUT:
        return emit_error(
            f"--timeout must be between {updater.CHECK_VERSION_MIN_TIMEOUT} and {updater.CHECK_VERSION_MAX_TIMEOUT} seconds (got {args.timeout}).",
            error_class="config",
            code=EXIT_ERROR,
            pretty=pretty,
        )
    emit_json(updater.build_version_report(args.timeout, use_cache=not getattr(args, "no_cache", False)), pretty=pretty)
    return EXIT_OK


def cmd_update(args: argparse.Namespace) -> int:
    pretty = is_pretty(args)
    if args.timeout < updater.UPDATE_MIN_TIMEOUT or args.timeout > updater.UPDATE_MAX_TIMEOUT:
        return emit_error(
            f"--timeout must be between {updater.UPDATE_MIN_TIMEOUT} and {updater.UPDATE_MAX_TIMEOUT} seconds (got {args.timeout}).",
            error_class="config",
            code=EXIT_ERROR,
            pretty=pretty,
        )
    code, payload = updater.execute_update(
        check_only=args.check,
        force=args.force,
        rebuild_driver=not args.no_rebuild,
        run_self_test=args.self_test,
        timeout=args.timeout,
        use_cache=not getattr(args, "no_cache", False),
    )
    emit_json(payload, pretty=pretty)
    return code


def make_self_test_handler(parser_factory: Callable[[], argparse.ArgumentParser]) -> Callable[[argparse.Namespace], int]:
    from . import self_test

    def _cmd_self_test(args: argparse.Namespace) -> int:
        return self_test.run_self_test(
            live=bool(args.live),
            pretty=is_pretty(args),
            parser_factory=parser_factory,
        )

    return _cmd_self_test
