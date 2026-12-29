"""Facade for native read-only IDE session & subagent stores.

Delegates all target-specific storage logic to Strategy adapters registered in
`controller.stores` (`CopilotStoreAdapter`, `CursorStoreAdapter`) and freshness
verification to `TurnFreshnessGate`, preserving full backward compatibility for
module-level callers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .stores import (
    DEFAULT_FRESHNESS_GATE,
    DEFAULT_STORE_REGISTRY,
    CopilotStoreAdapter,
    CursorStoreAdapter,
    NativeStoreAdapter,
    StoreRegistry,
    TurnFreshnessGate,
    is_turn_fresh as _is_turn_fresh,
    store_covers_dom_reply,
)
from .stores.base import is_safe_session_id as _is_safe_session_id
from .stores.copilot import (
    copilot_events_path as _copilot_events_path,
    copilot_session_state_dir,
    copilot_session_store_db,
    vscode_agent_host_db,
)
from .stores.cursor import (
    cursor_chats_dir,
    cursor_molten_dir,
    cursor_molten_index_db,
    cursor_project_roots,
    cursor_projects_dir,
    cursor_state_vscdb,
    grok_daemon_dir,
)

_COPILOT_ADAPTER = DEFAULT_STORE_REGISTRY.get("copilot")
_CURSOR_ADAPTER = DEFAULT_STORE_REGISTRY.get("cursor")
assert isinstance(_COPILOT_ADAPTER, CopilotStoreAdapter)
assert isinstance(_CURSOR_ADAPTER, CursorStoreAdapter)


def normalize_store_target(target: str) -> str:
    return DEFAULT_STORE_REGISTRY.normalize(target)


def resolve_copilot_session_id(
    *,
    prompt_needle: str | None = None,
    since_ts: float | None = None,
    chat_title: str | None = None,
) -> str | None:
    return _COPILOT_ADAPTER.resolve_session_id(
        prompt_needle=prompt_needle,
        since_ts=since_ts,
        chat_title=chat_title,
    )


def parse_copilot_events(
    session_id: str,
    *,
    turns_limit: int = 0,
    include_tools: bool = False,
    include_subagents: bool = False,
    subagent_filter: str | None = None,
) -> dict[str, Any]:
    return _COPILOT_ADAPTER.read_session(
        session_id,
        turns_limit=turns_limit,
        include_tools=include_tools,
        include_subagents=include_subagents,
        subagent_filter=subagent_filter,
    )


def list_copilot_sessions(*, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
    return _COPILOT_ADAPTER.list_sessions(limit=limit, query=query)


def resolve_cursor_session_id(
    *,
    prompt_needle: str | None = None,
    since_ts: float | None = None,
    chat_title: str | None = None,
    workspace_name: str | None = None,
) -> str | None:
    return _CURSOR_ADAPTER.resolve_session_id(
        prompt_needle=prompt_needle,
        since_ts=since_ts,
        chat_title=chat_title,
        workspace_name=workspace_name,
    )


def list_cursor_sessions(*, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
    return _CURSOR_ADAPTER.list_sessions(limit=limit, query=query)


# MARK: - Unified Facade

def list_native_sessions(*, target: str = "all", limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
    return DEFAULT_STORE_REGISTRY.list_sessions(target=target, limit=limit, query=query)


def read_native_session(
    *,
    target: str,
    session_id: str,
    turns_limit: int = 0,
    include_tools: bool = False,
    include_subagents: bool = False,
    subagent_filter: str | None = None,
) -> dict[str, Any]:
    return DEFAULT_STORE_REGISTRY.read_session(
        target=target,
        session_id=session_id,
        turns_limit=turns_limit,
        include_tools=include_tools,
        include_subagents=include_subagents,
        subagent_filter=subagent_filter,
    )


def resolve_native_session_id(
    *,
    target: str,
    prompt_needle: str | None = None,
    since_ts: float | None = None,
    chat_title: str | None = None,
    workspace_name: str | None = None,
) -> str | None:
    return DEFAULT_STORE_REGISTRY.resolve_session_id(
        target=target,
        prompt_needle=prompt_needle,
        since_ts=since_ts,
        chat_title=chat_title,
        workspace_name=workspace_name,
    )


def resolve_session_locator(*, target: str, session_id: str) -> dict[str, Any]:
    return DEFAULT_STORE_REGISTRY.resolve_locator(target=target, session_id=session_id)


def native_store_path(target: str, session_id: str | None) -> Path | None:
    return DEFAULT_STORE_REGISTRY.store_path(target, session_id)


def native_watch_path(target: str, session_id: str | None) -> Path | None:
    return DEFAULT_STORE_REGISTRY.watch_path(target, session_id)


def fetch_fresh_turn_from_store(
    *,
    target: str,
    session_id: str,
    prompt_needle: str | None = None,
    before_store_turns: int | None = None,
    before_subagent_ids: set[str] | None = None,
    dom_reply: str | None = None,
    sync_wait_sec: float | None = None,
) -> dict[str, Any]:
    return DEFAULT_FRESHNESS_GATE.fetch_fresh_turn(
        target=target,
        session_id=session_id,
        prompt_needle=prompt_needle,
        before_store_turns=before_store_turns,
        before_subagent_ids=before_subagent_ids,
        dom_reply=dom_reply,
        sync_wait_sec=sync_wait_sec,
    )


__all__ = [
    "CopilotStoreAdapter",
    "CursorStoreAdapter",
    "DEFAULT_FRESHNESS_GATE",
    "DEFAULT_STORE_REGISTRY",
    "NativeStoreAdapter",
    "StoreRegistry",
    "TurnFreshnessGate",
    "_copilot_events_path",
    "_is_safe_session_id",
    "_is_turn_fresh",
    "copilot_session_state_dir",
    "copilot_session_store_db",
    "cursor_chats_dir",
    "cursor_molten_dir",
    "cursor_molten_index_db",
    "cursor_project_roots",
    "cursor_projects_dir",
    "cursor_state_vscdb",
    "fetch_fresh_turn_from_store",
    "grok_daemon_dir",
    "list_copilot_sessions",
    "list_cursor_sessions",
    "list_native_sessions",
    "native_store_path",
    "native_watch_path",
    "normalize_store_target",
    "parse_copilot_events",
    "read_native_session",
    "resolve_copilot_session_id",
    "resolve_cursor_session_id",
    "resolve_native_session_id",
    "resolve_session_locator",
    "store_covers_dom_reply",
    "vscode_agent_host_db",
]
