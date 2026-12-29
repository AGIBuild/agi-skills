"""Freshness & DOM-vs-store completeness gate for post-turn authoritative reads."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from .base import normalize_alnum

if TYPE_CHECKING:
    from . import StoreRegistry


def store_covers_dom_reply(store_reply: str, dom_reply: str) -> bool:
    """Verify the store reply has caught up to the DOM reply (prevents lagging transitional bubbles
    from overwriting a complete DOM reply, while still accepting richer/longer store Markdown when DOM truncated)."""
    dom_norm = normalize_alnum(dom_reply)
    if not dom_norm:
        return True
    store_norm = normalize_alnum(store_reply)
    if not store_norm:
        return False
    tail = dom_norm[-120:] if len(dom_norm) > 120 else dom_norm
    return tail in store_norm


def is_turn_fresh(
    snap: dict[str, Any],
    *,
    prompt_needle: str | None,
    before_store_turns: int | None,
) -> bool:
    """Guarantee we never return a stale prior turn from disk while the current turn is still flushing.

    Enforces BOTH baseline growth (blocks repeated prompts like 'continue' from matching Turn N-1)
    AND latest user prompt match (blocks a stale lagging baseline from matching Turn N-1 as Turn N).
    """
    if not snap.get("ok"):
        return False
    turns = snap.get("turns") or []
    if not turns:
        return False
    errored = bool(snap.get("last_error"))
    if not errored:
        if snap.get("busy"):
            return False
        if turns[-1].get("role") != "assistant" or not str(turns[-1].get("text") or "").strip():
            return False

    if before_store_turns is not None:
        if int(snap.get("turn_count") or len(turns)) <= before_store_turns:
            return False

    needle = (prompt_needle or "").strip()[:60]
    if not needle:
        return True
    needle_ws = " ".join(needle.split())
    for turn in reversed(turns):
        if turn.get("role") == "user":
            utxt = str(turn.get("text") or "")
            return needle in utxt or (bool(needle_ws) and needle_ws in " ".join(utxt.split()))
    return False


class TurnFreshnessGate:
    """Polls a target's NativeStoreAdapter until a turn passes freshness & DOM completeness gates."""

    def __init__(self, registry: StoreRegistry) -> None:
        self._registry = registry

    def fetch_fresh_turn(
        self,
        *,
        target: str,
        session_id: str,
        prompt_needle: str | None = None,
        before_store_turns: int | None = None,
        before_subagent_ids: set[str] | None = None,
        dom_reply: str | None = None,
        sync_wait_sec: float | None = None,
    ) -> dict[str, Any]:
        adapter = self._registry.get(target)
        default_wait = adapter.default_sync_wait_sec if adapter else 2.0
        budget = sync_wait_sec if sync_wait_sec is not None else default_wait
        deadline = time.monotonic() + max(0.0, budget)
        prev_subs = before_subagent_ids or set()
        saw_incomplete_store = False
        last_store_path: str | None = None

        while True:
            snap = self._registry.read_session(
                target=target,
                session_id=session_id,
                turns_limit=0,
                include_subagents=True,
            )
            if snap.get("error_class") == "schema_unsupported":
                return {
                    "fresh": False,
                    "error_class": "schema_unsupported",
                    "error": str(snap.get("error") or ""),
                    "store_path": snap.get("store_path"),
                }
            if is_turn_fresh(snap, prompt_needle=prompt_needle, before_store_turns=before_store_turns):
                tail = (snap.get("turns") or [{}])[-1]
                store_reply = str(tail.get("text") or "") if tail.get("role") == "assistant" else ""
                err_text = str(snap.get("last_error") or "")
                if not err_text and dom_reply and not store_covers_dom_reply(store_reply, dom_reply):
                    saw_incomplete_store = True
                    last_store_path = snap.get("store_path")
                else:
                    new_subs = self._diff_subagents(snap.get("subagents") or [], prev_subs)
                    return {
                        "fresh": True,
                        "reply": store_reply,
                        "error": err_text,
                        "source": str(snap.get("source") or "store"),
                        "store_path": snap.get("store_path"),
                        "title": str(snap.get("title") or ""),
                        "turn_count": int(snap.get("turn_count") or 0),
                        "subagents_spawned": new_subs,
                    }

            if time.monotonic() >= deadline:
                res: dict[str, Any] = {"fresh": False}
                if saw_incomplete_store:
                    res["stale_reason"] = "dom_newer_than_store"
                    if last_store_path:
                        res["store_path"] = last_store_path
                return res
            time.sleep(0.25)

    @staticmethod
    def _diff_subagents(subagents: list[dict[str, Any]], prev_subs: set[str]) -> list[dict[str, Any]]:
        new_subs: list[dict[str, Any]] = []
        for sub in subagents:
            sid = str(sub.get("id") or "")
            if sid and sid not in prev_subs:
                item: dict[str, Any] = {
                    "id": sid,
                    "name": sub.get("name") or sub.get("agent_type"),
                    "status": sub.get("status"),
                }
                if sub.get("agent_type") and sub.get("agent_type") != item["name"]:
                    item["agent_type"] = sub["agent_type"]
                if sub.get("tool_calls"):
                    item["tool_calls"] = sub["tool_calls"]
                new_subs.append(item)
        return new_subs
