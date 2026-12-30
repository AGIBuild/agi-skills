"""Domain service reconciling Desktop AX DOM turn outcomes with native disk session stores."""

from __future__ import annotations

import time
from typing import Any

from .. import desktop_transport, session_reader, session_store
from ..models import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TIMEOUT,
    EXIT_WAITING_FOR_ACTION,
    BaselineSignal,
    ChatGuard,
    PendingTurn,
    ReconciledTurn,
    copy_diagnostic_fields,
    driver_error_class,
    extract_reply_fingerprints,
    is_placeholder_chat_title,
    norm_alnum,
)


class DesktopTurnReconciler:
    """Owns Locks 1-3 + AC-1..AC-6 reconciliation between AX DOM and native disk stores."""

    def __init__(
        self,
        repo: session_store.SessionRepository = session_store.DEFAULT_SESSION_REPOSITORY,
        *,
        driver: Any | None = None,
        reader: Any | None = None,
    ) -> None:
        self._repo = repo
        self._driver = driver
        self._reader = reader

    def _drv(self) -> Any:
        return self._driver if self._driver is not None else desktop_transport

    def _store(self) -> Any:
        return self._reader if self._reader is not None else session_reader

    def resolve_guard(self, rec: dict[str, Any], *, include_verify_turn: bool = True) -> ChatGuard:
        """Resolve fresh ChatGuard (title, workspace, duplicate rank, verify_turn) from immutable target_session_id."""
        native_sid = rec.get("target_session_id")
        rank: int | None = None
        ws = str(rec.get("workspace") or "").strip()
        if native_sid:
            loc = self._store().resolve_session_locator(target=rec["target"], session_id=str(native_sid))
            loc_title = str(loc.get("title") or "").strip()
            if loc_title and not is_placeholder_chat_title(loc_title):
                rec["chat_title"] = loc_title
            loc_ws = str(loc.get("workspace_name") or loc.get("workspace") or "").strip()
            if loc_ws and not ws:
                ws = loc_ws
                rec["workspace"] = loc_ws
            elif loc_ws:
                ws = loc_ws
            if loc.get("rank") is not None:
                rank = int(loc["rank"])

        expected_chat = str(rec.get("chat_title") or "").strip()
        if is_placeholder_chat_title(expected_chat):
            expected_chat = ""

        verify_turn: str | None = None
        verify_replies: tuple[str, ...] = ()
        if include_verify_turn:
            store_user = ""
            store_reply = ""
            if native_sid:
                read_fn = getattr(self._store(), "read_native_session", None)
                if callable(read_fn):
                    snap = read_fn(target=rec["target"], session_id=str(native_sid), turns_limit=2)
                    if isinstance(snap, dict) and snap.get("ok"):
                        for t in reversed(snap.get("turns") or []):
                            role = t.get("role")
                            txt = str(t.get("text") or "").strip()
                            if role == "assistant" and txt and not store_reply:
                                store_reply = txt
                            elif role == "user" and txt and not store_user:
                                store_user = txt
                            if store_user and store_reply:
                                break
                        if not store_reply and snap.get("latest_reply"):
                            store_reply = str(snap["latest_reply"]).strip()

            if int(rec.get("turns_completed") or 0) > 0:
                last_p = str(rec.get("last_sent_prompt") or "").strip()
                if last_p:
                    verify_turn = last_p[:64]
            if not verify_turn and store_user:
                verify_turn = store_user[:64]

            store_fps = extract_reply_fingerprints(store_reply, max_needles=3)
            cached_fps = extract_reply_fingerprints(str(rec.get("last_reply_fingerprint") or ""), max_needles=1)
            combined: list[str] = []
            seen_keys: set[str] = set()
            if cached_fps:
                c_norm = norm_alnum(cached_fps[0])
                if not store_reply or (c_norm and c_norm[-48:] in norm_alnum(store_reply)):
                    # Keep DOM-captured tail first when it still belongs to the latest store reply
                    # (DOM tail never contains hidden thinking summaries appended in JSONL exports).
                    combined.append(cached_fps[0])
                    if c_norm:
                        seen_keys.add(c_norm[-48:])
            for fp in store_fps:
                key = norm_alnum(fp)[-48:]
                if key not in seen_keys and len(combined) < 3:
                    seen_keys.add(key)
                    combined.append(fp)
            verify_replies = tuple(combined)

        return ChatGuard(
            expected_chat=expected_chat or None,
            expected_workspace=ws or None,
            chat_rank=rank,
            verify_turn=verify_turn,
            verify_replies=verify_replies,
        )

    def bind_session_id_early(
        self,
        rec: dict[str, Any],
        prompt: str,
        since_ts: float,
        *,
        budget_sec: float = 3.0,
    ) -> str | None:
        """Bind immutable native target_session_id right after Turn 1 submit via content-verified disk store."""
        if rec.get("target_session_id"):
            return str(rec["target_session_id"])
        needle = prompt.strip()[:80]
        if not needle:
            return None
        deadline = time.monotonic() + max(0.0, budget_sec)
        while True:
            sid = self._store().resolve_native_session_id(
                target=rec["target"],
                prompt_needle=needle,
                since_ts=since_ts,
                workspace_name=rec.get("workspace") or None,
            )
            if sid:
                rec["target_session_id"] = sid
                self.resolve_guard(rec, include_verify_turn=False)
                self._repo.save(rec)
                return sid
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.20)

    def reconcile_with_store(self, rec: dict[str, Any], res: dict[str, Any], rc: int) -> ReconciledTurn:
        """After the DOM trigger, make the native session store authoritative with freshness + completeness gates."""
        pending = PendingTurn.from_dict(rec.get("pending"))
        reply = str(res.get("latestReply") or "")
        needle = pending.needle or None
        store = self._store()

        def resolve_verified() -> str | None:
            if needle:
                return store.resolve_native_session_id(
                    target=rec["target"],
                    prompt_needle=needle,
                    since_ts=pending.since,
                    workspace_name=rec.get("workspace") or None,
                )
            if res.get("driftedWhileWaiting"):
                return None
            return store.resolve_native_session_id(
                target=rec["target"],
                chat_title=res.get("chatTitle"),
                workspace_name=rec.get("workspace") or None,
            )

        native_sid = rec.get("target_session_id")
        if not native_sid:
            native_sid = resolve_verified()
            if native_sid:
                rec["target_session_id"] = native_sid
        if rc not in (EXIT_OK, EXIT_TIMEOUT):
            return ReconciledTurn(exit_code=rc, reply=reply, reply_source="dom", driver_res=res)

        fetched: dict[str, Any] = {}
        if native_sid:
            fetched = store.fetch_fresh_turn_from_store(
                target=rec["target"],
                session_id=native_sid,
                prompt_needle=needle,
                before_store_turns=pending.before_turns,
                before_subagent_ids=set(pending.before_subagents),
                dom_reply=reply if rc == EXIT_OK else None,
            )

        if not fetched.get("fresh"):
            src = "dom_newer_than_store" if fetched.get("stale_reason") == "dom_newer_than_store" else "dom_pending_store"
            return ReconciledTurn(exit_code=rc, reply=reply, reply_source=src, driver_res=res)

        store_title = str(fetched.get("title") or "").strip()
        if store_title and not is_placeholder_chat_title(store_title):
            rec["chat_title"] = store_title

        error = str(fetched.get("error") or "")
        if rc == EXIT_TIMEOUT and not error:
            return ReconciledTurn(exit_code=rc, reply=reply, reply_source="dom", driver_res=res)
        return ReconciledTurn(
            exit_code=EXIT_ERROR if error else rc,
            reply=str(fetched.get("reply") or ("" if error else reply)),
            reply_source=str(fetched.get("source") or "store"),
            subagents_spawned=list(fetched.get("subagents_spawned") or []),
            turn_error=error,
            driver_res=res,
        )

    @staticmethod
    def _dom_progressed_past_baseline(snap: dict[str, Any], pending: PendingTurn) -> bool:
        """Verify rebound DOM reply actually moved past the pre-send baseline (blocks stale Turn N-1 DOM replies).

        Compares the raw tail text (not Swift grapheme count vs Python code-point length) so Unicode
        grapheme clusters like skin-tone emojis never falsely register as progress.
        """
        reply = str(snap.get("latestReply") or "").strip()
        if not reply:
            return False
        baseline = BaselineSignal.from_dict(pending.baseline)
        if baseline is None:
            return False
        if baseline.assistant_count == 0 and not baseline.tail_signature:
            return True
        snap_asst = snap.get("assistantCount")
        if snap_asst is not None and int(snap_asst) > baseline.assistant_count:
            return True
        base_tail = baseline.tail_signature.split(":", 1)[1] if ":" in baseline.tail_signature else baseline.tail_signature
        if not base_tail:
            return True
        return not reply.endswith(base_tail)

    def recover_from_wait_drift(self, rec: dict[str, Any], res: dict[str, Any]) -> ReconciledTurn:
        """Handle driftedWhileWaiting: check authoritative store first (0 focus hijack), else 1 verified rebind, else fail closed."""
        pending = PendingTurn.from_dict(rec.get("pending"))
        if rec.get("target_session_id") or pending.needle:
            store_turn = self.reconcile_with_store(rec, {**res, "latestReply": ""}, EXIT_OK)
            if store_turn.reply_source.startswith("store") and (store_turn.reply.strip() or store_turn.turn_error):
                merged = dict(res)
                merged["ok"] = store_turn.exit_code == EXIT_OK and not store_turn.turn_error
                merged.pop("error", None)
                merged.pop("errorClass", None)
                merged["driftedWhileWaiting"] = True
                store_turn.driver_res = merged
                return store_turn

        guard = self.resolve_guard(rec, include_verify_turn=True)
        verify_turn = guard.verify_turn
        if not verify_turn and rec.get("last_sent_prompt"):
            verify_turn = str(rec["last_sent_prompt"])[:64]

        if guard.expected_chat:
            o_rc, snap = self._drv().desktop_open_chat(
                target=rec["target"],
                title=guard.expected_chat,
                window=rec.get("window"),
                workspace=guard.expected_workspace,
                rank=guard.chat_rank,
                verify_turn=verify_turn,
                verify_replies=guard.verify_replies,
                restore_focus=bool(rec.get("restore_focus", True)),
            )
            if o_rc == 0 and snap.get("ok"):
                blocking = [a for a in (snap.get("pendingActions") or []) if a.get("category") in ("approval", "question")]
                if blocking or snap.get("pendingQuestion"):
                    merged = {**res, **snap, "ok": True, "waitingForAction": True, "chatRebound": True, "driftedWhileWaiting": False}
                    merged.pop("error", None)
                    merged.pop("errorClass", None)
                    return ReconciledTurn(
                        exit_code=EXIT_WAITING_FOR_ACTION,
                        reply=str(snap.get("latestReply") or ""),
                        reply_source="dom",
                        driver_res=merged,
                    )
                if not snap.get("busy"):
                    store_turn = self.reconcile_with_store(rec, snap, EXIT_OK)
                    if store_turn.reply_source.startswith("store") or self._dom_progressed_past_baseline(snap, pending):
                        merged = {
                            **res,
                            **snap,
                            "ok": store_turn.exit_code == EXIT_OK and not store_turn.turn_error,
                            "chatRebound": True,
                            "driftedWhileWaiting": False,
                        }
                        merged.pop("error", None)
                        merged.pop("errorClass", None)
                        store_turn.driver_res = merged
                        return store_turn

        merged = dict(res)
        merged["ok"] = False
        merged["errorClass"] = "session_drifted"
        if guard.expected_chat:
            merged["expectedChat"] = guard.expected_chat
        if guard.expected_workspace:
            merged["expectedWorkspace"] = guard.expected_workspace
        merged["error"] = (
            f"Window drifted away from bound session '{rec.get('target_session_id') or rec['session']}' "
            f"('{guard.expected_chat or rec.get('chat_title') or 'unknown'}') while waiting and could not verify completion or rebind."
        )
        merged["hint"] = (
            f"Switch back to '{guard.expected_chat or 'the original chat'}' (session_id={rec.get('target_session_id') or 'unbound'}) "
            "in the target IDE and run 'rebind --session <handle>' or 'wait --session <handle>'. Do NOT create a new session."
        )
        return ReconciledTurn(exit_code=EXIT_ERROR, reply="", reply_source="dom_drifted", driver_res=merged)

    def finalize_turn(self, rec: dict[str, Any], res: dict[str, Any], rc: int) -> ReconciledTurn:
        """Unified post-DOM reconciliation & pending-turn clearing shared by send, wait, and click."""
        if res.get("driftedWhileWaiting") or (res.get("sent") and driver_error_class(res) == "session_drifted"):
            outcome = self.recover_from_wait_drift(rec, res)
        else:
            outcome = self.reconcile_with_store(rec, res, rc)
        if outcome.exit_code in (EXIT_OK, EXIT_ERROR) and driver_error_class(outcome.driver_res) != "session_drifted":
            rec.pop("pending", None)
        return outcome

    @staticmethod
    def attach_error_diagnostics(
        out: dict[str, Any],
        *,
        rc: int,
        res: dict[str, Any],
        turn_error: str,
        include_stalled: bool = True,
        include_drifted_flag: bool = False,
    ) -> None:
        if rc != EXIT_OK:
            out["exit_code"] = rc
            if include_stalled and res.get("stalled"):
                out["stalled"] = True
                out["idle_sec"] = res.get("idleSec")
            if include_drifted_flag and res.get("driftedWhileWaiting"):
                out["drifted_while_waiting"] = True
            ec = "target_error" if turn_error else driver_error_class(res)
            if ec:
                out["error_class"] = ec
            out.update(copy_diagnostic_fields(res))
        if turn_error:
            out["error"] = f"Target turn failed: {turn_error}"
        elif res.get("error"):
            out["error"] = res["error"]
        if res.get("hint"):
            out["hint"] = res["hint"]


DEFAULT_RECONCILER = DesktopTurnReconciler()
