"""Headless CLI fallback SessionTransport strategy."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .. import cli_fallback
from ..models import (
    ALL_CLI_TARGETS,
    DEFAULT_CLI_TIMEOUT_SEC,
    EXIT_OK,
    emit_error,
    emit_json,
    prune_empty,
)
from .base import SessionTransport


class CliSessionTransport(SessionTransport):
    """Hardened subprocess CLI transport strategy (--transport cli)."""

    name = "cli"

    def start(self, args: argparse.Namespace, *, initial_prompt: str | None, pretty: bool) -> int:
        try:
            adapter = cli_fallback.DEFAULT_CLI_REGISTRY.get(args.target)
        except ValueError:
            return emit_error(
                f"Unsupported CLI target '{args.target}'.",
                hint=f"Choose from: {', '.join(ALL_CLI_TARGETS)}.",
                error_class="config",
                pretty=pretty,
            )

        workspace = str(Path(args.workspace).expanduser().resolve())
        if not Path(workspace).is_dir():
            return emit_error(f"Workspace directory does not exist: {workspace}", error_class="config", pretty=pretty)

        try:
            adapter.validate_deny_rules(list(args.deny_tool or []))
        except ValueError as exc:
            return emit_error(str(exc), error_class="config", pretty=pretty)

        if not cli_fallback.find_binary(adapter.binary_name):
            return emit_error(
                f"Target CLI '{adapter.binary_name}' not found on PATH.",
                hint="Use --transport desktop (default on macOS) or install the target CLI.",
                error_class="config",
                pretty=pretty,
            )

        rec = self._repo.create(
            {
                "transport": "cli",
                "target": adapter.key,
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
            return self.send(rec, initial_prompt, args)

        emit_json(
            {
                "ok": True,
                "session": rec["session"],
                "transport": "cli",
                "target": adapter.key,
                "permission": rec["permission"],
            },
            pretty=pretty,
        )
        return EXIT_OK

    def _send_turn(
        self,
        *,
        rec: dict[str, Any],
        prompt: str,
        args: argparse.Namespace,
        turns_done: int,
        max_chars: int,
        output_file: str | None,
        reply_only: bool,
        pretty: bool,
    ) -> int:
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
        self._repo.save(rec)

        raw_reply = str(res.get("reply") or res.get("partial_reply") or "")
        bounded, truncated, reply_file = self.bound_reply(
            raw_reply,
            tag=f"cli-{rec['target']}",
            max_chars=max_chars,
            output_file=output_file,
        )
        self._repo.append_ledger(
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

        out: dict[str, Any] = {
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
            if res.get("error_class"):
                out["error_class"] = res["error_class"]
        if res.get("error"):
            out["error"] = res["error"]
        if res.get("hint"):
            out["hint"] = res["hint"]
        if res.get("warnings"):
            out["warnings"] = res["warnings"]
        return self.emit_bounded_or_json(
            rc=rc,
            bounded_reply=bounded,
            reply_only=reply_only,
            payload=out,
            keep_keys=("ok", "session", "turn", "reply"),
            pretty=pretty,
        )

    def status(self, rec: dict[str, Any], *, pretty: bool) -> int:
        emit_json(prune_empty({"ok": True, **rec}, keep_keys=("ok", "session")), pretty=pretty)
        return EXIT_OK
