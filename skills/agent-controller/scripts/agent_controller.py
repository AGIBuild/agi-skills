#!/usr/bin/env python3
"""Desktop-First unified controller for Cursor Desktop and VS Code (GitHub Copilot) Desktop,
with an optional hardened Headless CLI fallback (--transport cli).

Slim CLI entrypoint delegating command execution to `controller.commands`,
transport strategies to `controller.transports`, and native disk reads to
`controller.stores` (via `controller.session_reader`).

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
import sys
from pathlib import Path
from typing import Any

# Ensure local sibling package `controller` resolves regardless of caller cwd
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from controller import commands
from controller.commands import (
    cmd_act,
    cmd_answer,
    cmd_cancel,
    cmd_chats,
    cmd_check_version,
    cmd_click,
    cmd_discover,
    cmd_gc,
    cmd_grant_accessibility,
    cmd_inspect,
    cmd_list,
    cmd_read,
    cmd_rebind,
    cmd_send,
    cmd_sessions,
    cmd_start,
    cmd_status,
    cmd_stop,
    cmd_subagents,
    cmd_update,
    cmd_verify_matrix,
    cmd_wait,
    resolve_read_target as _resolve_read_target,
)
from controller.models import (
    DEFAULT_CLI_TIMEOUT_SEC,
    DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    DEFAULT_DESKTOP_TIMEOUT_SEC,
    DEFAULT_MAX_REPLY_CHARS,
    DEFAULT_MAX_TURNS,
    EXIT_ERROR,
    PERMISSIONS,
    driver_error_class as _driver_error_class,
    emit_error,
    is_placeholder_chat_title as _is_placeholder_chat_title,
)
from controller.transports import DEFAULT_RECONCILER, is_pretty as _is_pretty


class _JsonArgumentParser(argparse.ArgumentParser):
    """AI-native ArgumentParser: emits structured JSON with error_class='config' and exits 1 (never 2/timeout)."""

    def error(self, message: str) -> None:  # type: ignore[override]
        pretty = "--pretty" in sys.argv and "--compact" not in sys.argv
        code = emit_error(
            message,
            hint=f"Run '{self.prog} --help' to inspect valid flags and values.",
            error_class="config",
            code=EXIT_ERROR,
            pretty=pretty,
        )
        self.exit(code)


def _reconcile_with_store(rec: dict[str, Any], res: dict[str, Any], rc: int) -> tuple[int, str, str, list[dict[str, Any]], str]:
    return DEFAULT_RECONCILER.reconcile_with_store(rec, res, rc).as_store_tuple()


def _recover_from_wait_drift(
    rec: dict[str, Any],
    res: dict[str, Any],
) -> tuple[int, str, str, list[dict[str, Any]], str, dict[str, Any]]:
    return DEFAULT_RECONCILER.recover_from_wait_drift(rec, res).as_drift_tuple()


def cmd_self_test(args: argparse.Namespace) -> int:
    return commands.make_self_test_handler(build_parser)(args)


def build_parser() -> argparse.ArgumentParser:
    common = _JsonArgumentParser(add_help=False)
    common.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS, help="Pretty-print JSON output (default is compact single-line JSON to minimize tokens).")
    common.add_argument("--compact", action="store_true", default=argparse.SUPPRESS, help="Force compact single-line JSON (default).")

    p = _JsonArgumentParser(
        prog="agent_controller.py",
        description="Desktop-First unified controller for Cursor Desktop & VS Code Copilot Desktop (with optional hardened CLI fallback).",
        epilog=(
            "Exit codes: 0=ok, 1=config/target error, 2=timeout, "
            "3=circuit breaker (max_turns), 4=waiting for interactive approval/question card."
        ),
    )
    p.add_argument("--pretty", action="store_true", help="Pretty-print JSON output (default is compact single-line JSON to minimize tokens).")
    p.add_argument("--compact", action="store_true", help="Force compact single-line JSON (default).")
    sub = p.add_subparsers(dest="command", required=True, parser_class=_JsonArgumentParser)

    p_disc = sub.add_parser("discover", parents=[common], help="Inspect running Desktop windows (add --include-cli for CLI fallback probe).")
    p_disc.add_argument("--target", help="Filter desktop discovery to one adapter key or alias (e.g. cursor, grok, vscode, copilot).")
    p_disc.add_argument("--include-cli", action="store_true", help="Also probe headless CLI binaries (omitted by default to minimize tokens).")
    p_disc.set_defaults(func=cmd_discover)

    p_grant = sub.add_parser("grant-accessibility", parents=[common], help="Open macOS Accessibility & Input Monitoring settings and wait until AgentControllerDriver.app is granted (one-time).")
    p_grant.add_argument("--wait", type=int, default=120, help="Seconds to wait for the user to grant permission (default: 120).")
    p_grant.set_defaults(func=cmd_grant_accessibility)

    p_chats = sub.add_parser("chats", parents=[common], help="List existing chats visible in a desktop app's sidebar (use a title with 'start --chat-title').")
    p_chats.add_argument("--target", required=True, help="Desktop adapter key or alias (e.g. cursor, grok, vscode, copilot).")
    p_chats.add_argument("--window", help="Window title substring or 0-based index.")
    p_chats.add_argument("--limit", type=int, default=50, help="Max sidebar chats to return (default: 50; 0=all).")
    p_chats.set_defaults(func=cmd_chats)

    p_start = sub.add_parser("start", parents=[common], help="Create a persistent controller session (defaults to --transport desktop; optional --prompt sends Turn 1 immediately).")
    p_start.add_argument("--target", required=True, help="Target desktop adapter/alias (cursor, grok, vscode, copilot, code) or CLI target (cursor, copilot, claude, codex).")
    p_start.add_argument("--transport", default="desktop", choices=("desktop", "cli"), help="Transport mode (default: desktop).")
    g_desk = p_start.add_argument_group("Desktop transport options (--transport desktop)")
    g_desk.add_argument("--window", help="Desktop window title substring or 0-based index.")
    g_desk.add_argument("--session-id", help="Attach to an existing native target session_id (Copilot sdkSessionId / Cursor session_id); desktop transport opens that chat in the window by its stored title.")
    g_desk.add_argument("--new-chat", action="store_true", help="Click New Chat / New Session before attaching.")
    g_desk.add_argument("--chat-title", help="Open the EXISTING sidebar chat whose title matches (exact, else unique substring) before attaching. See 'chats'.")
    g_desk.add_argument("--workspace-name", help="Cursor: workspace name for 'New Agent in <workspace>' when used with --new-chat.")
    g_desk.add_argument("--no-restore-focus", action="store_true", help="Do not restore caller frontmost app/window state after focus-fallback send.")
    g_desk.add_argument("--no-focus-fallback", action="store_true", help="Fail instead of activating window if pure background AX send does not sync.")
    g_desk.add_argument("--allow-self-control", action="store_true", help="Bypass self-control deadlock guard (use with caution).")
    g_cli = p_start.add_argument_group("CLI fallback options (--transport cli)")
    g_cli.add_argument("--workspace", default=".", help="Workspace directory (default: current directory).")
    g_cli.add_argument("--permission", default="read-only", choices=PERMISSIONS, help="Permission tier (default: read-only).")
    g_cli.add_argument("--mcp-profile", default="none", choices=("none", "default"), help="MCP loading profile (default: none for fast cold start).")
    g_cli.add_argument("--deny-tool", action="append", default=[], help="Tool deny rule (repeatable; Copilot syntax: 'shell', 'write', '<server>(<tool>)').")
    g_cli.add_argument("--add-dir", action="append", default=[], help="Additional workspace root (repeatable).")
    g_cli.add_argument("--model", help="Model override.")
    g_cli.add_argument("--agent", help="Custom agent name.")
    g_turn = p_start.add_argument_group("Session guardrails & optional Turn 1 dispatch")
    g_turn.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS, help=f"Session circuit breaker turn cap (default: {DEFAULT_MAX_TURNS}; 0=unlimited).")
    g_turn.add_argument("--max-reply-chars", type=int, default=DEFAULT_MAX_REPLY_CHARS, help=f"Always cap stdout reply at N chars (default: {DEFAULT_MAX_REPLY_CHARS}; 0=unlimited).")
    g_turn.add_argument("--ledger", help="Optional JSONL audit ledger path bound to this session.")
    g_turn.add_argument("--prompt", help="Optional Turn 1 prompt (or '-' for stdin) to start & send in a single tool call.")
    g_turn.add_argument("--prompt-file", help="Optional Turn 1 prompt file path.")
    g_turn.add_argument("--verify", help="Optional custom substring verified before submitting Turn 1.")
    g_turn.add_argument("--timeout", type=int, help=f"Optional Turn 1 hard timeout in seconds (default: {DEFAULT_DESKTOP_TIMEOUT_SEC} desktop / {DEFAULT_CLI_TIMEOUT_SEC} cli).")
    g_turn.add_argument("--stall-timeout", type=int, help=f"Desktop: abort if no DOM or disk activity for N seconds (default: {DEFAULT_DESKTOP_STALL_TIMEOUT_SEC}; 0=disable).")
    g_turn.add_argument("--output-file", help="Optional Turn 1 full reply file path.")
    g_turn.add_argument("--reply-only", action="store_true", help="With --prompt, output raw reply text only on exit 0.")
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

    p_ans = sub.add_parser("answer", parents=[common], help="Answer an active desktop AskQuestion / question carousel dialog (single/multi-select, Other freeform text, or skip).")
    p_ans.add_argument("--session", required=True, help="Desktop session handle.")
    p_ans.add_argument("--option", action="append", default=[], help="Option id (e.g. opt-1), 1-based index, or unique label substring (repeatable for multi-select).")
    p_ans.add_argument("--text", help="Custom freeform / 'Other' answer text, or '-' to read UTF-8 text from stdin.")
    p_ans.add_argument("--text-file", help="Path to UTF-8 text file containing custom freeform / 'Other' answer text.")
    p_ans.add_argument("--skip", action="store_true", help="Explicitly click the question card's Skip button.")
    p_ans.add_argument("--no-submit", action="store_true", help="Select options / fill text without clicking Continue/Next/Submit (forces --wait 0).")
    p_ans.add_argument("--wait", type=int, help=f"Hard wait ceiling in seconds after answering (default: {DEFAULT_DESKTOP_TIMEOUT_SEC}; 0=return immediately).")
    p_ans.add_argument("--stall-timeout", type=int, help=f"Abort wait if no activity for N seconds (default: {DEFAULT_DESKTOP_STALL_TIMEOUT_SEC}; 0=disable).")
    p_ans.add_argument("--max-reply-chars", type=int, help="Override session stdout reply cap.")
    p_ans.add_argument("--output-file", help="Write full untruncated reply to file.")
    p_ans.add_argument("--reply-only", action="store_true", help="Output only the bounded reply text on exit 0.")
    p_ans.set_defaults(func=cmd_answer)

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
    p_ver.add_argument("--timeout", type=int, default=20, help="Remote version probe timeout in seconds (1..120, default: 20).")
    p_ver.add_argument("--no-cache", action="store_true", help="Bypass the 30-minute local remote-head cache and query GitHub live.")
    p_ver.set_defaults(func=cmd_check_version)

    p_upd = sub.add_parser("update", parents=[common], help="Update agent-controller in one call (delegates to git pull --ff-only or skills CLI, then pre-builds macOS driver).")
    p_upd.add_argument("--check", action="store_true", help="Read-only check (detects install mode, writability, and remote HEAD without modifying files).")
    p_upd.add_argument("--no-cache", action="store_true", help="Bypass the 30-minute local remote-head cache when used with --check.")
    p_upd.add_argument("--force", action="store_true", help="Run upstream update even when already at remote HEAD.")
    p_upd.add_argument("--no-rebuild", action="store_true", help="Skip pre-compiling macOS AgentControllerDriver.app after update.")
    p_upd.add_argument("--self-test", action="store_true", help="Run fresh-process offline self-test after update.")
    p_upd.add_argument("--timeout", type=int, default=180, help="Subprocess timeout in seconds (10..600, default: 180).")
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
