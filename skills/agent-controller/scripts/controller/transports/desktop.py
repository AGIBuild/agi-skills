"""Desktop Accessibility SessionTransport strategy."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

from .. import desktop_transport, session_reader, session_store
from ..models import (
    DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    DEFAULT_DESKTOP_TIMEOUT_SEC,
    DEFAULT_MAX_TURNS,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_WAITING_FOR_ACTION,
    PendingTurn,
    ReconciledTurn,
    copy_diagnostic_fields,
    driver_error_class,
    emit_error,
    emit_json,
    extract_reply_fingerprints,
    is_placeholder_chat_title,
    prune_empty,
)
from .base import SessionTransport, resolve_max_reply_chars
from .reconciler import DEFAULT_RECONCILER, DesktopTurnReconciler


class DesktopSessionTransport(SessionTransport):
    """macOS Desktop Accessibility transport strategy wrapping desktop_transport + DesktopTurnReconciler."""

    name = "desktop"

    def __init__(
        self,
        *,
        repo: session_store.SessionRepository = session_store.DEFAULT_SESSION_REPOSITORY,
        reconciler: DesktopTurnReconciler | None = None,
        driver: Any | None = None,
        reader: Any | None = None,
    ) -> None:
        super().__init__(repo)
        self._driver = driver
        self._reader = reader
        if reconciler is not None:
            self._reconciler = reconciler
        elif repo is session_store.DEFAULT_SESSION_REPOSITORY and driver is None and reader is None:
            self._reconciler = DEFAULT_RECONCILER
        else:
            self._reconciler = DesktopTurnReconciler(repo=repo, driver=driver, reader=reader)

    def _drv(self) -> Any:
        return self._driver if self._driver is not None else desktop_transport

    def _store(self) -> Any:
        return self._reader if self._reader is not None else session_reader

    def start(self, args: argparse.Namespace, *, initial_prompt: str | None, pretty: bool) -> int:
        try:
            desktop_target = desktop_transport.normalize_desktop_target(args.target)
        except ValueError as exc:
            return emit_error(str(exc), error_class="config", pretty=pretty)

        caller_host = desktop_transport.detect_caller_desktop_host()
        if caller_host == desktop_target and not args.allow_self_control:
            return emit_error(
                f"Self-control guard blocked targeting '{desktop_target}' from inside '{caller_host}'.",
                hint=(
                    "Control the OTHER desktop IDE (e.g. VS Code -> cursor, or Cursor -> vscode), "
                    "pass --allow-self-control to target an isolated separate window, or use --transport cli."
                ),
                error_class="config",
                pretty=pretty,
                extra={"caller_host": caller_host, "target": desktop_target},
            )

        if args.new_chat and (args.chat_title or args.session_id):
            return emit_error("--new-chat cannot be combined with --chat-title/--session-id.", error_class="config", pretty=pretty)

        chat_title = args.chat_title
        open_ws = args.workspace_name
        open_rank: int | None = None
        if args.session_id:
            loc = self._store().resolve_session_locator(target=desktop_target, session_id=args.session_id)
            if not chat_title:
                chat_title = str(loc.get("title") or "").strip() or None
            if not open_ws:
                open_ws = str(loc.get("workspace_name") or loc.get("workspace") or "").strip() or None
            if not args.chat_title and loc.get("rank") is not None:
                open_rank = int(loc["rank"])
            if not chat_title:
                meta = self._store().read_native_session(target=desktop_target, session_id=args.session_id, turns_limit=1)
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
            rc, snap = self._drv().desktop_open_chat(
                target=desktop_target,
                title=chat_title,
                window=args.window,
                workspace=open_ws,
                rank=open_rank,
                restore_focus=not args.no_restore_focus,
            )
        elif args.new_chat:
            rc, snap = self._drv().desktop_new_chat(
                target=desktop_target,
                window=args.window,
                workspace_name=args.workspace_name,
                restore_focus=not args.no_restore_focus,
            )
        else:
            rc, snap = self._drv().desktop_status(target=desktop_target, window=args.window)

        if rc != 0 or not snap.get("ok"):
            return emit_error(
                str(snap.get("error") or f"Failed to attach to {desktop_target} desktop window."),
                hint=snap.get("hint"),
                error_class=driver_error_class(snap),
                code=rc if rc != 0 else EXIT_ERROR,
                pretty=pretty,
                extra=copy_diagnostic_fields(snap),
            )

        if not snap.get("hasChatPanel") or not snap.get("hasPrompt"):
            return emit_error(
                f"Desktop window '{snap.get('window')}' does not expose an active Chat prompt.",
                hint=f"Open the Chat/Agent sidebar in {snap.get('appName') or desktop_target} and retry.",
                error_class="ui_drift",
                pretty=pretty,
                extra={"window": snap.get("window"), "hasChatPanel": snap.get("hasChatPanel"), "hasPrompt": snap.get("hasPrompt")},
            )

        native_sid = args.session_id
        if not native_sid and not args.new_chat:
            native_sid = self._store().resolve_native_session_id(
                target=desktop_target,
                chat_title=snap.get("chatTitle"),
                workspace_name=open_ws,
            )

        rec = self._repo.create(
            {
                "transport": "desktop",
                "target": desktop_target,
                "target_session_id": native_sid,
                "window": args.window or snap.get("window"),
                "window_index": snap.get("windowIndex"),
                "workspace": open_ws or "",
                "chat_title": snap.get("chatTitle", ""),
                "max_turns": args.max_turns,
                "max_reply_chars": args.max_reply_chars,
                "restore_focus": not args.no_restore_focus,
                "allow_focus_fallback": not args.no_focus_fallback,
                "ledger": str(Path(args.ledger).expanduser()) if args.ledger else None,
            }
        )
        if initial_prompt is not None:
            return self.send(rec, initial_prompt, args)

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
                    "pendingQuestion": snap.get("pendingQuestion"),
                    "pendingActions": snap.get("pendingActions"),
                },
                keep_keys=("ok", "session", "target", "window"),
            ),
            pretty=pretty,
        )
        return EXIT_OK

    @staticmethod
    def _record_reply_fingerprint(rec: dict[str, Any], reply: str, res: dict[str, Any]) -> None:
        if res.get("driftedWhileWaiting") or driver_error_class(res) == "session_drifted":
            return
        # Prefer live DOM latestReply tail (exact visible AX text without hidden thinking summaries);
        # fall back to reconciled store reply when DOM reply was absent.
        dom_fps = extract_reply_fingerprints(str(res.get("latestReply") or ""), max_needles=1)
        if dom_fps:
            rec["last_reply_fingerprint"] = dom_fps[0]
            return
        fps = extract_reply_fingerprints(reply, max_needles=1)
        if fps:
            rec["last_reply_fingerprint"] = fps[0]

    def _snapshot_pre_turn_store(self, rec: dict[str, Any]) -> tuple[int | None, set[str]]:
        existing_sid = rec.get("target_session_id")
        if not existing_sid:
            return None, set()
        read_fn = getattr(self._store(), "read_native_session", None)
        if not callable(read_fn):
            return None, set()
        pre_snap = read_fn(
            target=rec["target"],
            session_id=existing_sid,
            turns_limit=1,
            include_subagents=True,
        )
        if not isinstance(pre_snap, dict) or not pre_snap.get("ok"):
            return None, set()
        before_turns = int(pre_snap.get("turn_count") or 0)
        before_subs = {str(s.get("id")) for s in (pre_snap.get("subagents") or []) if s.get("id")}
        store_title = str(pre_snap.get("title") or "").strip()
        if store_title and not is_placeholder_chat_title(store_title):
            rec["chat_title"] = store_title
        return before_turns, before_subs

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
        wait_sec = timeout_arg if timeout_arg is not None else DEFAULT_DESKTOP_TIMEOUT_SEC
        stall_arg = getattr(args, "stall_timeout", None)
        stall_sec = stall_arg if stall_arg is not None else DEFAULT_DESKTOP_STALL_TIMEOUT_SEC
        send_started_at = time.time()

        existing_sid = rec.get("target_session_id")
        watch_path = self._store().native_watch_path(rec["target"], existing_sid)
        before_store_turns, before_subagent_ids = self._snapshot_pre_turn_store(rec)
        guard = self._reconciler.resolve_guard(rec, include_verify_turn=True)

        # Persist pre-dispatch pending metadata so killing the controller mid-wait never loses evidence of the turn.
        prev_pending = rec.get("pending")
        prev_last_prompt = rec.get("last_sent_prompt")
        rec["last_sent_prompt"] = prompt[:160]
        rec["pending"] = PendingTurn(
            needle=prompt[:80],
            since=send_started_at,
            before_turns=before_store_turns,
            before_subagents=tuple(sorted(before_subagent_ids)),
            baseline=None,
        ).to_dict()
        self._repo.save(rec)

        split_early_bind = (not existing_sid) and (wait_sec > 0)
        rc, res = self._drv().desktop_send(
            target=rec["target"],
            prompt=prompt,
            window=rec.get("window"),
            expected_chat=guard.expected_chat,
            expected_workspace=guard.expected_workspace,
            chat_rank=guard.chat_rank,
            verify_turn=guard.verify_turn,
            verify_replies=guard.verify_replies,
            verify=getattr(args, "verify", None),
            wait_sec=0 if split_early_bind else wait_sec,
            stall_timeout_sec=stall_sec,
            watch_file=str(watch_path) if watch_path else None,
            restore_focus=bool(rec.get("restore_focus", True)),
            allow_focus_fallback=bool(rec.get("allow_focus_fallback", True)),
        )

        # Retry once if the chat was renamed in the IDE and we have an immutable session_id
        if rc != EXIT_OK and driver_error_class(res) == "session_drifted" and existing_sid and not res.get("sent"):
            refreshed = self._reconciler.resolve_guard(rec, include_verify_turn=True)
            if refreshed.expected_chat and (
                refreshed.expected_chat.lower() != (guard.expected_chat or "").lower()
                or refreshed.chat_rank != guard.chat_rank
            ):
                guard = refreshed
                rc, res = self._drv().desktop_send(
                    target=rec["target"],
                    prompt=prompt,
                    window=rec.get("window"),
                    expected_chat=guard.expected_chat,
                    expected_workspace=guard.expected_workspace,
                    chat_rank=guard.chat_rank,
                    verify_turn=guard.verify_turn,
                    verify_replies=guard.verify_replies,
                    verify=getattr(args, "verify", None),
                    wait_sec=wait_sec,
                    stall_timeout_sec=stall_sec,
                    watch_file=str(watch_path) if watch_path else None,
                    restore_focus=bool(rec.get("restore_focus", True)),
                    allow_focus_fallback=bool(rec.get("allow_focus_fallback", True)),
                )

        if not res.get("sent"):
            if prev_pending is None:
                rec.pop("pending", None)
            else:
                rec["pending"] = prev_pending
            if prev_last_prompt is None:
                rec.pop("last_sent_prompt", None)
            else:
                rec["last_sent_prompt"] = prev_last_prompt

        early_terminal: ReconciledTurn | None = None
        if split_early_bind and rc == EXIT_OK and res.get("sent"):
            submit_meta = {
                "sent": True,
                "sendMethod": res.get("sendMethod"),
                "windowStateBefore": res.get("windowStateBefore"),
                "chatRebound": res.get("chatRebound"),
                "baseline": res.get("baseline"),
            }
            rec["pending"] = PendingTurn(
                needle=prompt[:80],
                since=send_started_at,
                before_turns=before_store_turns,
                before_subagents=tuple(sorted(before_subagent_ids)),
                baseline=res.get("baseline"),
            ).to_dict()
            self._repo.save(rec)
            bound_sid = self._reconciler.bind_session_id_early(rec, prompt, send_started_at, budget_sec=3.0)
            if bound_sid:
                existing_sid = bound_sid
                watch_path = self._store().native_watch_path(rec["target"], bound_sid)
                guard = self._reconciler.resolve_guard(rec, include_verify_turn=False)
                # Only short-circuit DOM wait on a terminal error (never on an active streaming reply).
                early = self._store().fetch_fresh_turn_from_store(
                    target=rec["target"],
                    session_id=bound_sid,
                    prompt_needle=prompt[:80],
                    before_store_turns=before_store_turns,
                    sync_wait_sec=0.0,
                )
                if early.get("fresh") and early.get("error"):
                    err_res = {**submit_meta, "ok": False, "latestReply": str(early.get("reply") or ""), "sent": True}
                    early_terminal = ReconciledTurn(
                        exit_code=EXIT_ERROR,
                        reply=str(early.get("reply") or ""),
                        reply_source=str(early.get("source") or "store"),
                        subagents_spawned=list(early.get("subagents_spawned") or []),
                        turn_error=str(early["error"]),
                        driver_res=err_res,
                    )
                    rc, res = EXIT_ERROR, err_res
                    rec.pop("pending", None)
            if early_terminal is None:
                rc, w_res = self._drv().desktop_wait(
                    target=rec["target"],
                    window=rec.get("window"),
                    expected_chat=guard.expected_chat,
                    expected_workspace=guard.expected_workspace,
                    chat_rank=guard.chat_rank,
                    wait_sec=wait_sec,
                    stall_timeout_sec=stall_sec,
                    watch_file=str(watch_path) if watch_path else None,
                    restore_focus=bool(rec.get("restore_focus", True)),
                    baseline=submit_meta.get("baseline"),
                )
                res = {**submit_meta, **w_res, "sent": True}

        if early_terminal is not None:
            outcome = early_terminal
        else:
            outcome = ReconciledTurn(exit_code=rc, reply=str(res.get("latestReply") or ""), reply_source="dom", driver_res=res)
            if res.get("sent"):
                rec["pending"] = PendingTurn(
                    needle=prompt[:80],
                    since=send_started_at,
                    before_turns=before_store_turns,
                    before_subagents=tuple(sorted(before_subagent_ids)),
                    baseline=res.get("baseline"),
                ).to_dict()
                if res.get("driftedWhileWaiting") or wait_sec > 0:
                    outcome = self._reconciler.finalize_turn(rec, res, rc)
                    rc, res = outcome.exit_code, outcome.driver_res
                elif not (rec.get("target_session_id") or existing_sid):
                    self._reconciler.bind_session_id_early(rec, prompt, send_started_at, budget_sec=2.0)

        native_sid = rec.get("target_session_id") or existing_sid
        bounded, truncated, reply_file = self.bound_reply(
            outcome.reply,
            tag=f"desktop-{rec['target']}",
            max_chars=max_chars,
            output_file=output_file,
        )

        next_turn = turns_done + 1 if res.get("sent") else turns_done
        rec["turns_completed"] = next_turn
        if (
            res.get("chatTitle")
            and not is_placeholder_chat_title(res.get("chatTitle"))
            and not res.get("driftedWhileWaiting")
            and driver_error_class(res) != "session_drifted"
        ):
            rec["chat_title"] = res["chatTitle"]
        self._record_reply_fingerprint(rec, outcome.reply, res)
        self._repo.save(rec)

        self._repo.append_ledger(
            rec.get("ledger"),
            {
                "session": rec["session"],
                "transport": "desktop",
                "target": rec["target"],
                "target_session_id": native_sid,
                "turn": next_turn,
                "ok": bool(res.get("ok")) and not outcome.turn_error,
                "exit_code": rc,
                "waiting_for_action": bool(res.get("waitingForAction", False)),
                "chat_rebound": bool(res.get("chatRebound", False)),
                "sticky_stop": bool(res.get("stickyStop", False)),
                "send_method": res.get("sendMethod"),
                "reply_source": outcome.reply_source,
                "subagents_spawned": len(outcome.subagents_spawned),
                "window_state_before": res.get("windowStateBefore"),
                "window_state_after": res.get("windowStateAfter"),
                "prompt_preview": prompt[:200],
                "reply_preview": bounded[:300],
            },
        )

        store_file = self._store().native_store_path(rec["target"], native_sid)
        out: dict[str, Any] = {
            "ok": bool(res.get("ok")) and not outcome.turn_error,
            "session": rec["session"],
            "target_session_id": native_sid,
            "store_path": str(store_file) if store_file else None,
            "turn": next_turn,
            "send_method": res.get("sendMethod"),
            "reply_source": outcome.reply_source if wait_sec > 0 else None,
            "reply": bounded,
        }
        if res.get("chatRebound"):
            out["chat_rebound"] = True
        if res.get("stickyStop"):
            out["sticky_stop"] = True
        if res.get("domTruncated") and outcome.reply_source.startswith("dom"):
            out["dom_truncated"] = True
        if outcome.subagents_spawned:
            out["subagents_spawned"] = outcome.subagents_spawned
        if res.get("windowStateBefore") and res.get("windowStateBefore") != "foreground_top":
            out["state"] = res["windowStateBefore"]
        if res.get("waitingForAction"):
            out["waiting_for_action"] = True
            if res.get("pendingQuestion"):
                out["pendingQuestion"] = res["pendingQuestion"]
            out["pendingActions"] = res.get("pendingActions", [])
        elif res.get("pendingActions"):
            non_stop = [a for a in res["pendingActions"] if a.get("category") != "stop"]
            if non_stop:
                out["pendingActions"] = non_stop
        if truncated:
            out["truncated"] = True
        if reply_file:
            out["reply_file"] = reply_file
        self._reconciler.attach_error_diagnostics(out, rc=rc, res=res, turn_error=outcome.turn_error)
        return self.emit_bounded_or_json(
            rc=rc,
            bounded_reply=bounded,
            reply_only=reply_only,
            payload=out,
            keep_keys=("ok", "session", "turn", "reply"),
            pretty=pretty,
        )

    def status(self, rec: dict[str, Any], *, pretty: bool) -> int:
        rc, res = self._drv().desktop_status(target=rec["target"], window=rec.get("window"))
        if rc != 0 or not res.get("ok"):
            return emit_error(
                str(res.get("error") or f"Failed to inspect status for session '{rec['session']}'."),
                hint=res.get("hint"),
                error_class=driver_error_class(res, default="target_error"),
                code=rc or EXIT_ERROR,
                pretty=pretty,
                extra=copy_diagnostic_fields(res),
            )
        out: dict[str, Any] = {
            "ok": True,
            "session": rec["session"],
            "target": rec["target"],
            "window": res.get("window"),
            "state": res.get("windowState"),
            "busy": bool(res.get("busy")),
            "turns": rec.get("turns_completed", 0),
            "max_turns": rec.get("max_turns") if rec.get("max_turns") is not None else DEFAULT_MAX_TURNS,
            "mode": res.get("mode"),
            "model": res.get("model"),
            "pendingQuestion": res.get("pendingQuestion"),
            "pendingActions": res.get("pendingActions"),
        }
        emit_json(prune_empty(out, keep_keys=("ok", "session", "busy", "turns")), pretty=pretty)
        return rc

    def wait(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        wait_sec = args.timeout if args.timeout is not None else DEFAULT_DESKTOP_TIMEOUT_SEC
        stall_sec = args.stall_timeout if args.stall_timeout is not None else DEFAULT_DESKTOP_STALL_TIMEOUT_SEC
        watch_path = self._store().native_watch_path(rec["target"], rec.get("target_session_id"))
        pending = PendingTurn.from_dict(rec.get("pending"))

        outcome = ReconciledTurn(exit_code=EXIT_OK, reply="", reply_source="dom", driver_res={})
        if rec.get("pending") and rec.get("target_session_id"):
            early = self._store().fetch_fresh_turn_from_store(
                target=rec["target"],
                session_id=rec["target_session_id"],
                prompt_needle=pending.needle or None,
                before_store_turns=pending.before_turns,
                sync_wait_sec=0.0,
            )
            if early.get("fresh") and early.get("error"):
                outcome = ReconciledTurn(
                    exit_code=EXIT_ERROR,
                    reply=str(early.get("reply") or ""),
                    reply_source=str(early.get("source")),
                    turn_error=str(early["error"]),
                    driver_res={},
                )
                rec.pop("pending", None)

        if not outcome.turn_error:
            guard = self._reconciler.resolve_guard(rec, include_verify_turn=True)
            rc, res = self._drv().desktop_wait(
                target=rec["target"],
                window=rec.get("window"),
                expected_chat=guard.expected_chat,
                expected_workspace=guard.expected_workspace,
                chat_rank=guard.chat_rank,
                verify_turn=guard.verify_turn,
                verify_replies=guard.verify_replies,
                wait_sec=wait_sec,
                stall_timeout_sec=stall_sec,
                watch_file=str(watch_path) if watch_path else None,
                restore_focus=bool(rec.get("restore_focus", True)),
                baseline=pending.baseline,
            )
            outcome = self._reconciler.finalize_turn(rec, res, rc)

        self._record_reply_fingerprint(rec, outcome.reply, outcome.driver_res)
        self._repo.save(rec)
        rc, res = outcome.exit_code, outcome.driver_res
        max_chars = resolve_max_reply_chars(rec, args)
        bounded, truncated, reply_file = self.bound_reply(
            outcome.reply,
            tag=f"wait-{rec['target']}",
            max_chars=max_chars,
            output_file=args.output_file,
        )

        store_file = self._store().native_store_path(rec["target"], rec.get("target_session_id"))
        out: dict[str, Any] = {
            "ok": rc in (EXIT_OK, EXIT_WAITING_FOR_ACTION),
            "session": rec["session"],
            "target_session_id": rec.get("target_session_id"),
            "store_path": str(store_file) if store_file else None,
            "reply_source": outcome.reply_source,
            "reply": bounded,
        }
        if res.get("alreadyIdle"):
            out["already_idle"] = True
        if res.get("stickyStop"):
            out["sticky_stop"] = True
        if res.get("domTruncated") and outcome.reply_source.startswith("dom"):
            out["dom_truncated"] = True
        if outcome.subagents_spawned:
            out["subagents_spawned"] = outcome.subagents_spawned
        if res.get("waitingForAction"):
            out["waiting_for_action"] = True
            if res.get("pendingQuestion"):
                out["pendingQuestion"] = res["pendingQuestion"]
            out["pendingActions"] = res.get("pendingActions", [])
        if truncated:
            out["truncated"] = True
        if reply_file:
            out["reply_file"] = reply_file
        self._reconciler.attach_error_diagnostics(
            out, rc=rc, res=res, turn_error=outcome.turn_error, include_drifted_flag=True
        )
        return self.emit_bounded_or_json(
            rc=rc,
            bounded_reply=bounded,
            reply_only=bool(args.reply_only),
            payload=out,
            keep_keys=("ok", "session", "reply"),
            pretty=pretty,
        )

    def click(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        if not args.action_id and not args.label:
            return emit_error("click requires --action-id <id> or --label <substring>.", error_class="config", pretty=pretty)

        stall_sec = args.stall_timeout if args.stall_timeout is not None else DEFAULT_DESKTOP_STALL_TIMEOUT_SEC
        watch_path = self._store().native_watch_path(rec["target"], rec.get("target_session_id"))
        guard = self._reconciler.resolve_guard(rec, include_verify_turn=True)
        rc, res = self._drv().desktop_click(
            target=rec["target"],
            window=rec.get("window"),
            action_id=args.action_id,
            label=args.label,
            expected_chat=guard.expected_chat,
            expected_workspace=guard.expected_workspace,
            chat_rank=guard.chat_rank,
            verify_turn=guard.verify_turn,
            verify_replies=guard.verify_replies,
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
        if "latestReply" in res or res.get("driftedWhileWaiting"):
            outcome = self._reconciler.finalize_turn(rec, res, rc)
            rc, res, turn_error = outcome.exit_code, outcome.driver_res, outcome.turn_error
            self._record_reply_fingerprint(rec, outcome.reply, res)
            self._repo.save(rec)
            max_chars = resolve_max_reply_chars(rec, args)
            bounded, truncated, reply_file = self.bound_reply(
                outcome.reply,
                tag=f"click-{rec['target']}",
                max_chars=max_chars,
                output_file=None,
            )
            out["ok"] = rc in (EXIT_OK, EXIT_WAITING_FOR_ACTION)
            out["reply"] = bounded
            out["reply_source"] = outcome.reply_source
            if outcome.subagents_spawned:
                out["subagents_spawned"] = outcome.subagents_spawned
            if truncated:
                out["truncated"] = True
            if reply_file:
                out["reply_file"] = reply_file

        out["target_session_id"] = rec.get("target_session_id")
        if res.get("stickyStop"):
            out["sticky_stop"] = True
        if res.get("waitingForAction"):
            out["waiting_for_action"] = True
            if res.get("pendingQuestion"):
                out["pendingQuestion"] = res["pendingQuestion"]
            out["pendingActions"] = res.get("pendingActions", [])
        self._reconciler.attach_error_diagnostics(
            out, rc=rc, res=res, turn_error=turn_error, include_stalled=False, include_drifted_flag=True
        )
        if turn_error:
            out["ok"] = False
        emit_json(prune_empty(out, keep_keys=("ok", "session")), pretty=pretty)
        return rc

    _MAX_ANSWER_TEXT_BYTES = 256 * 1024

    def answer(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        options = [str(o).strip() for o in (getattr(args, "option", None) or []) if str(o).strip()]
        skip = bool(getattr(args, "skip", False))
        no_submit = bool(getattr(args, "no_submit", False))
        text_arg = getattr(args, "text", None)
        text_file_arg = getattr(args, "text_file", None)

        if text_arg is not None and text_file_arg is not None:
            return emit_error("Provide either --text or --text-file, not both.", error_class="config", pretty=pretty)
        custom_text: str | None = None
        if text_file_arg is not None:
            path = Path(text_file_arg).expanduser()
            if not path.is_file():
                return emit_error(f"Answer text file not found: {path}", error_class="config", pretty=pretty)
            if path.stat().st_size > self._MAX_ANSWER_TEXT_BYTES:
                return emit_error(
                    f"Answer text file exceeds maximum size ({self._MAX_ANSWER_TEXT_BYTES} bytes): {path}",
                    error_class="config",
                    pretty=pretty,
                )
            raw = path.read_text(encoding="utf-8").strip()
            if not raw:
                return emit_error(f"Answer text file is empty: {path}", error_class="config", pretty=pretty)
            custom_text = raw
        elif text_arg == "-":
            raw = sys.stdin.read(self._MAX_ANSWER_TEXT_BYTES + 1)
            if len(raw.encode("utf-8")) > self._MAX_ANSWER_TEXT_BYTES:
                return emit_error(
                    f"Stdin answer text exceeds maximum size ({self._MAX_ANSWER_TEXT_BYTES} bytes).",
                    error_class="config",
                    pretty=pretty,
                )
            raw = raw.strip()
            if not raw:
                return emit_error("Stdin answer text ('--text -') was empty.", error_class="config", pretty=pretty)
            custom_text = raw
        elif text_arg is not None:
            raw = str(text_arg).strip()
            if not raw:
                return emit_error("--text must be non-empty.", error_class="config", pretty=pretty)
            if len(raw.encode("utf-8")) > self._MAX_ANSWER_TEXT_BYTES:
                return emit_error(
                    f"--text exceeds maximum size ({self._MAX_ANSWER_TEXT_BYTES} bytes).",
                    error_class="config",
                    pretty=pretty,
                )
            custom_text = raw

        if skip and (options or custom_text is not None):
            return emit_error("--skip cannot be combined with --option or --text/--text-file.", error_class="config", pretty=pretty)
        if not skip and not options and custom_text is None:
            return emit_error(
                "answer requires --option <id|idx|label>, --text/--text-file <answer>, or --skip.",
                error_class="config",
                pretty=pretty,
            )

        wait_arg = getattr(args, "wait", None)
        wait_sec = 0 if no_submit else (wait_arg if wait_arg is not None else DEFAULT_DESKTOP_TIMEOUT_SEC)
        stall_arg = getattr(args, "stall_timeout", None)
        stall_sec = stall_arg if stall_arg is not None else DEFAULT_DESKTOP_STALL_TIMEOUT_SEC
        watch_path = self._store().native_watch_path(rec["target"], rec.get("target_session_id"))
        _, before_subagent_ids = self._snapshot_pre_turn_store(rec)
        guard = self._reconciler.resolve_guard(rec, include_verify_turn=True)

        prev_pending = rec.get("pending")
        existing_pending = PendingTurn.from_dict(prev_pending)
        if not no_submit:
            # AskQuestion continuation updates the current assistant turn in-place without adding a new user
            # JSONL turn, so keep before_turns=None and rely on prompt needle + store_covers_dom_reply().
            rec["pending"] = PendingTurn(
                needle=existing_pending.needle or str(rec.get("last_sent_prompt") or "")[:80] or str(guard.verify_turn or ""),
                since=time.time(),
                before_turns=None,
                before_subagents=tuple(sorted(before_subagent_ids)),
                baseline=None,
            ).to_dict()
            self._repo.save(rec)

        rc, res = self._drv().desktop_answer(
            target=rec["target"],
            window=rec.get("window"),
            options=options,
            text=custom_text,
            skip=skip,
            no_submit=no_submit,
            expected_chat=guard.expected_chat,
            expected_workspace=guard.expected_workspace,
            chat_rank=guard.chat_rank,
            verify_turn=guard.verify_turn,
            verify_replies=guard.verify_replies,
            wait_sec=wait_sec,
            stall_timeout_sec=stall_sec,
            watch_file=str(watch_path) if watch_path else None,
            restore_focus=bool(rec.get("restore_focus", True)),
        )

        if not no_submit and not res.get("answered"):
            if prev_pending is None:
                rec.pop("pending", None)
            else:
                rec["pending"] = prev_pending
            self._repo.save(rec)

        out: dict[str, Any] = {
            "ok": bool(res.get("ok")),
            "session": rec["session"],
            "answered": bool(res.get("answered")),
            "selected_options": res.get("selectedOptions"),
            "submitted": res.get("submitted"),
        }
        turn_error = ""
        bounded = ""
        if "latestReply" in res or res.get("driftedWhileWaiting"):
            outcome = self._reconciler.finalize_turn(rec, res, rc)
            rc, res, turn_error = outcome.exit_code, outcome.driver_res, outcome.turn_error
            if (
                res.get("chatTitle")
                and not is_placeholder_chat_title(res.get("chatTitle"))
                and not res.get("driftedWhileWaiting")
                and driver_error_class(res) != "session_drifted"
            ):
                rec["chat_title"] = res["chatTitle"]
            self._record_reply_fingerprint(rec, outcome.reply, res)
            self._repo.save(rec)
            max_chars = resolve_max_reply_chars(rec, args)
            bounded, truncated, reply_file = self.bound_reply(
                outcome.reply,
                tag=f"answer-{rec['target']}",
                max_chars=max_chars,
                output_file=getattr(args, "output_file", None),
            )
            out["ok"] = rc in (EXIT_OK, EXIT_WAITING_FOR_ACTION)
            out["reply"] = bounded
            out["reply_source"] = outcome.reply_source
            if outcome.subagents_spawned:
                out["subagents_spawned"] = outcome.subagents_spawned
            if truncated:
                out["truncated"] = True
            if reply_file:
                out["reply_file"] = reply_file

        native_sid = rec.get("target_session_id")
        store_file = self._store().native_store_path(rec["target"], native_sid)
        out["target_session_id"] = native_sid
        if store_file:
            out["store_path"] = str(store_file)
        if res.get("stickyStop"):
            out["sticky_stop"] = True
        if res.get("waitingForAction"):
            out["waiting_for_action"] = True
            if res.get("pendingQuestion"):
                out["pendingQuestion"] = res["pendingQuestion"]
            out["pendingActions"] = res.get("pendingActions", [])
        elif res.get("pendingQuestion"):
            out["pendingQuestion"] = res["pendingQuestion"]
        self._reconciler.attach_error_diagnostics(
            out, rc=rc, res=res, turn_error=turn_error, include_stalled=True, include_drifted_flag=True
        )
        if turn_error:
            out["ok"] = False
        self._repo.append_ledger(
            rec.get("ledger"),
            {
                "session": rec["session"],
                "action": "answer",
                "transport": "desktop",
                "target": rec["target"],
                "target_session_id": native_sid,
                "ok": bool(out.get("ok")),
                "exit_code": rc,
                "selected_options": res.get("selectedOptions"),
                "submitted": bool(res.get("submitted", False)),
                "waiting_for_action": bool(res.get("waitingForAction", False)),
                "reply_source": out.get("reply_source"),
                "reply_preview": bounded[:300],
            },
        )
        return self.emit_bounded_or_json(
            rc=rc,
            bounded_reply=bounded,
            reply_only=bool(getattr(args, "reply_only", False)),
            payload=out,
            keep_keys=("ok", "session"),
            pretty=pretty,
        )

    def cancel(self, rec: dict[str, Any], *, pretty: bool) -> int:
        guard = self._reconciler.resolve_guard(rec, include_verify_turn=False)
        rc, res = self._drv().desktop_cancel(
            target=rec["target"],
            window=rec.get("window"),
            expected_chat=guard.expected_chat,
            expected_workspace=guard.expected_workspace,
            chat_rank=guard.chat_rank,
            restore_focus=bool(rec.get("restore_focus", True)),
        )
        out: dict[str, Any] = {
            "ok": bool(res.get("ok")),
            "session": rec["session"],
            "cancelled": bool(res.get("cancelled")),
            "reason": res.get("reason"),
        }
        if rc != EXIT_OK:
            ec = driver_error_class(res)
            if ec:
                out["error_class"] = ec
            out.update(copy_diagnostic_fields(res))
            if res.get("error"):
                out["error"] = res["error"]
            if res.get("hint"):
                out["hint"] = res["hint"]
        emit_json(prune_empty(out, keep_keys=("ok", "session", "cancelled")), pretty=pretty)
        return rc

    def rebind(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        desktop_target = rec["target"]
        target_window = args.window or rec.get("window")
        prev_sid = rec.get("target_session_id")
        native_sid = args.session_id or prev_sid
        sid_changed = bool(args.session_id and args.session_id != prev_sid)
        if args.session_id:
            rec["target_session_id"] = args.session_id
        guard = self._reconciler.resolve_guard(rec, include_verify_turn=True)
        prev_title = guard.expected_chat or ""
        chat_title = args.chat_title or guard.expected_chat
        title_arg_clean = (args.chat_title or "").strip().lower().removeprefix("chat:").strip()
        prev_title_clean = prev_title.strip().lower().removeprefix("chat:").strip()
        likely_different_chat = bool(
            title_arg_clean
            and not args.session_id
            and (not prev_title_clean or (title_arg_clean != prev_title_clean and title_arg_clean not in prev_title_clean))
        )
        if not chat_title and native_sid:
            meta = self._store().read_native_session(target=desktop_target, session_id=native_sid, turns_limit=1)
            if meta.get("ok"):
                store_title = str(meta.get("title") or "").strip()
                if store_title and not is_placeholder_chat_title(store_title):
                    chat_title = store_title
        if not chat_title and not is_placeholder_chat_title(rec.get("chat_title")):
            chat_title = str(rec.get("chat_title") or "").strip()

        restore_focus = not bool(args.no_restore_focus) if args.no_restore_focus else bool(rec.get("restore_focus", True))
        if chat_title:
            keep_verify = not args.session_id and not likely_different_chat
            rc, snap = self._drv().desktop_open_chat(
                target=desktop_target,
                title=chat_title,
                window=target_window,
                workspace=guard.expected_workspace,
                rank=guard.chat_rank if not args.chat_title else None,
                verify_turn=guard.verify_turn if keep_verify else None,
                verify_replies=guard.verify_replies if keep_verify else (),
                restore_focus=restore_focus,
            )
        else:
            rc, snap = self._drv().desktop_status(target=desktop_target, window=target_window)

        if rc != 0 or not snap.get("ok"):
            return emit_error(
                str(snap.get("error") or f"Failed to rebind session '{rec['session']}'."),
                hint=snap.get("hint"),
                error_class=driver_error_class(snap, default="session_drifted"),
                code=rc if rc != 0 else EXIT_ERROR,
                pretty=pretty,
                extra=copy_diagnostic_fields(snap),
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
        opened_title = ""
        if snap.get("chatTitle") and not is_placeholder_chat_title(snap.get("chatTitle")):
            opened_title = str(snap["chatTitle"]).strip()
            rec["chat_title"] = opened_title
        elif chat_title:
            opened_title = str(chat_title).strip()
            rec["chat_title"] = opened_title

        opened_clean = opened_title.lower().removeprefix("chat:").strip()
        resolved_title_changed = bool(
            args.chat_title
            and not args.session_id
            and opened_clean
            and prev_title_clean
            and opened_clean != prev_title_clean
        )
        if resolved_title_changed:
            rec["target_session_id"] = self._store().resolve_native_session_id(
                target=desktop_target,
                chat_title=opened_title,
                workspace_name=guard.expected_workspace,
            )
            rec.pop("pending", None)
            rec.pop("last_sent_prompt", None)
            rec.pop("last_reply_fingerprint", None)
        elif sid_changed:
            rec["target_session_id"] = args.session_id
            rec.pop("pending", None)
            rec.pop("last_sent_prompt", None)
            rec.pop("last_reply_fingerprint", None)
        elif native_sid:
            rec["target_session_id"] = native_sid
        if guard.expected_workspace and not rec.get("workspace"):
            rec["workspace"] = guard.expected_workspace
        self._repo.save(rec)

        emit_json(
            prune_empty(
                {
                    "ok": True,
                    "rebound": True,
                    "session": rec["session"],
                    "target": desktop_target,
                    "target_session_id": rec.get("target_session_id"),
                    "window": rec.get("window"),
                    "workspace": rec.get("workspace"),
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
