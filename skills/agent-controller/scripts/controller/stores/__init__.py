"""Strategy Registry for native read-only IDE session stores."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import NativeStoreAdapter
from .copilot import CopilotStoreAdapter
from .cursor import CursorStoreAdapter
from .reconciler import TurnFreshnessGate, is_turn_fresh, store_covers_dom_reply


class StoreRegistry:
    """Registry mapping target names and aliases to concrete NativeStoreAdapter strategies."""

    def __init__(self, adapters: tuple[NativeStoreAdapter, ...] = ()) -> None:
        self._adapters: dict[str, NativeStoreAdapter] = {}
        self._aliases: dict[str, str] = {}
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter: NativeStoreAdapter) -> None:
        key = adapter.key.lower()
        self._adapters[key] = adapter
        self._aliases[key] = key
        for alias in adapter.aliases:
            self._aliases[alias.lower()] = key

    def normalize(self, target: str) -> str:
        low = target.lower()
        return self._aliases.get(low, low)

    def get(self, target: str) -> NativeStoreAdapter | None:
        return self._adapters.get(self.normalize(target))

    def list_sessions(self, *, target: str = "all", limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
        norm = target.lower()
        items: list[dict[str, Any]] = []
        if norm == "all":
            for adapter in self._adapters.values():
                items.extend(adapter.list_sessions(limit=limit, query=query))
        else:
            adapter = self.get(norm)
            if adapter is not None:
                items.extend(adapter.list_sessions(limit=limit, query=query))
        items.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        return items[:limit]

    def read_session(
        self,
        *,
        target: str,
        session_id: str,
        turns_limit: int = 0,
        include_tools: bool = False,
        include_subagents: bool = False,
        subagent_filter: str | None = None,
    ) -> dict[str, Any]:
        adapter = self.get(target)
        if adapter is None:
            return {"ok": False, "error": f"Native session reading is not supported for target '{target}'."}
        return adapter.read_session(
            session_id,
            turns_limit=turns_limit,
            include_tools=include_tools,
            include_subagents=include_subagents,
            subagent_filter=subagent_filter,
        )

    def resolve_session_id(
        self,
        *,
        target: str,
        prompt_needle: str | None = None,
        since_ts: float | None = None,
        chat_title: str | None = None,
        workspace_name: str | None = None,
    ) -> str | None:
        adapter = self.get(target)
        if adapter is None:
            return None
        return adapter.resolve_session_id(
            prompt_needle=prompt_needle,
            since_ts=since_ts,
            chat_title=chat_title,
            workspace_name=workspace_name,
        )

    def resolve_locator(self, *, target: str, session_id: str) -> dict[str, Any]:
        adapter = self.get(target)
        return adapter.resolve_locator(session_id) if adapter is not None else {}

    def store_path(self, target: str, session_id: str | None) -> Path | None:
        if not session_id:
            return None
        adapter = self.get(target)
        return adapter.store_path(session_id) if adapter is not None else None

    def watch_path(self, target: str, session_id: str | None) -> Path | None:
        if not session_id:
            return None
        adapter = self.get(target)
        return adapter.watch_path(session_id) if adapter is not None else None


DEFAULT_STORE_REGISTRY = StoreRegistry((CopilotStoreAdapter(), CursorStoreAdapter()))
DEFAULT_FRESHNESS_GATE = TurnFreshnessGate(DEFAULT_STORE_REGISTRY)

__all__ = [
    "CopilotStoreAdapter",
    "CursorStoreAdapter",
    "DEFAULT_FRESHNESS_GATE",
    "DEFAULT_STORE_REGISTRY",
    "NativeStoreAdapter",
    "StoreRegistry",
    "TurnFreshnessGate",
    "is_turn_fresh",
    "store_covers_dom_reply",
]
