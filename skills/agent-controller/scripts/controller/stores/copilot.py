"""Copilot / VS Code native session & parallel-subagent store adapter (~/.copilot/session-state)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .base import (
    NativeStoreAdapter,
    home_dir,
    is_safe_session_id,
    iso_from_sec,
    open_ro_sqlite,
    read_workspace_yaml,
    workspace_matches,
)


def copilot_session_state_dir() -> Path:
    override = os.environ.get("COPILOT_SESSION_STATE_DIR")
    return Path(override).expanduser() if override else home_dir() / ".copilot" / "session-state"


def copilot_session_store_db() -> Path:
    return home_dir() / ".copilot" / "session-store.db"


def vscode_agent_host_db() -> Path:
    return home_dir() / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "agent-host.db"


def copilot_events_path(session_id: str) -> Path | None:
    if not is_safe_session_id(session_id):
        return None
    path = copilot_session_state_dir() / session_id / "events.jsonl"
    return path if path.is_file() else None


def read_agent_host_metadata() -> dict[str, dict[str, Any]]:
    """Map sdkSessionId -> {title, model, chat_uri} from VS Code agent-host.db."""
    db = vscode_agent_host_db()
    if not db.is_file():
        return {}
    mapping: dict[str, dict[str, Any]] = {}
    try:
        with open_ro_sqlite(db) as con:
            rows = con.execute(
                "SELECT chat_uri, owner_session_uri, provider_data, metadata FROM chats_v2"
            ).fetchall()
    except sqlite3.Error:
        return {}

    for chat_uri, owner_uri, pdata_raw, meta_raw in rows:
        sid = None
        model_id = None
        if isinstance(pdata_raw, str) and pdata_raw.startswith("{"):
            try:
                pd = json.loads(pdata_raw)
                sid = pd.get("sdkSessionId")
                model_obj = pd.get("model")
                if isinstance(model_obj, dict):
                    model_id = model_obj.get("id")
            except json.JSONDecodeError:
                pass
        if not sid and isinstance(owner_uri, str) and owner_uri.startswith("copilotcli:/"):
            sid = owner_uri.split("copilotcli:/", 1)[1].strip("/")
        if not sid:
            continue
        summary = None
        if isinstance(meta_raw, str) and meta_raw.startswith("{"):
            try:
                md = json.loads(meta_raw)
                summary = (md.get("data") or {}).get("summary")
            except json.JSONDecodeError:
                pass
        mapping[str(sid)] = {"chat_uri": chat_uri, "title": summary, "model": model_id}
    return mapping


class CopilotEventParser:
    """Stateful event-dispatch parser for Copilot events.jsonl with 1:1 parallel-subagent correlation.

    Uses parentId chains, originatingMessageId, toolRequests, and ownerNativeSessionId so arbitrary
    numbers of parallel subagents sharing models/turnIds never cross-talk with each other or main.
    """

    def __init__(
        self,
        *,
        include_tools: bool = False,
        include_subagents: bool = False,
        subagent_filter: str | None = None,
        initial_model: str | None = None,
    ) -> None:
        self._include_tools = include_tools
        self._include_subagents = include_subagents
        self._subagent_filter = subagent_filter
        self._model_seen: str | None = initial_model

        self._main_turns: list[dict[str, Any]] = []
        self._main_turn_seqs: list[int] = []
        self._subagents: dict[str, dict[str, Any]] = {}
        self._subagent_order: list[str] = []
        self._event_seq = 0

        self._pending_sub_user_by_evid: dict[str, dict[str, Any]] = {}
        self._pending_sub_users_by_task_id: dict[str, list[dict[str, Any]]] = {}
        self._ev_parent: dict[str, str] = {}
        self._sub_msgid_to_tcid: dict[str, str] = {}
        self._inner_tool_to_sub: dict[str, str] = {}
        self._owner_sid_to_sub: dict[str, str] = {}
        self._tool_calls_by_id: dict[str, dict[str, Any]] = {}

        self._turn_in_progress = False
        self._last_error = ""
        self._non_empty_lines = 0
        self._parsed_events = 0
        self._malformed_lines = 0

        self._handlers: dict[str, Callable[[dict[str, Any], Any, str, str], None]] = {
            "session.model_change": self._on_model_change,
            "session.error": self._on_session_error,
            "tool.execution_start": self._on_tool_start,
            "subagent.started": self._on_subagent_started,
            "subagent.completed": self._on_subagent_completed,
            "tool.execution_complete": self._on_tool_complete,
            "assistant.turn_start": self._on_turn_start,
            "assistant.turn_end": self._on_turn_end,
            "user.message": self._on_user_message,
            "assistant.message": self._on_assistant_message,
        }

    def _ensure_sub(self, tcid: str, ts: Any = None) -> dict[str, Any]:
        if tcid not in self._subagents:
            self._subagents[tcid] = {
                "id": tcid,
                "name": "",
                "agent_type": "",
                "description": "",
                "model": "",
                "prompt": "",
                "status": "running",
                "started_at": ts,
                "turns": [],
                "tools": [],
                "result": "",
            }
            self._subagent_order.append(tcid)
        return self._subagents[tcid]

    def _append_main_turn(self, turn: dict[str, Any], seq: int | None = None) -> None:
        order = self._event_seq if seq is None else seq
        if not self._main_turn_seqs or order >= self._main_turn_seqs[-1]:
            self._main_turns.append(turn)
            self._main_turn_seqs.append(order)
            return
        idx = len(self._main_turn_seqs)
        while idx > 0 and self._main_turn_seqs[idx - 1] > order:
            idx -= 1
        self._main_turns.insert(idx, turn)
        self._main_turn_seqs.insert(idx, order)

    def _bind_sub_user(self, user_ev: dict[str, Any], sub_tcid: str) -> None:
        sub = self._ensure_sub(sub_tcid)
        mid = user_ev.get("messageId")
        if mid:
            self._sub_msgid_to_tcid[mid] = sub_tcid
        content = user_ev.get("content") or ""
        if content:
            sub["turns"].append({"role": "user", "text": content})

    def _on_model_change(self, data: dict[str, Any], _ts: Any, _ev_id: str, _parent_id: str) -> None:
        if data.get("newModel"):
            self._model_seen = str(data["newModel"])

    def _on_session_error(self, data: dict[str, Any], _ts: Any, _ev_id: str, _parent_id: str) -> None:
        self._last_error = str(data.get("message") or data.get("errorType") or "session error")

    def _on_tool_start(self, data: dict[str, Any], ts: Any, _ev_id: str, _parent_id: str) -> None:
        tcid = str(data.get("toolCallId") or "")
        tname = str(data.get("toolName") or "")
        args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
        if tname == "task" and tcid:
            sub = self._ensure_sub(tcid, ts=ts)
            for src_key, dst_key in (
                ("name", "name"),
                ("agent_type", "agent_type"),
                ("description", "description"),
                ("model", "model"),
                ("prompt", "prompt"),
            ):
                if args.get(src_key):
                    sub[dst_key] = str(args[src_key])
            return

        own_sid = str(data.get("ownerNativeSessionId") or "")
        sub_owner = (
            self._inner_tool_to_sub.get(tcid, "")
            or (self._owner_sid_to_sub.get(own_sid, "") if own_sid else "")
            or str(data.get("parentToolCallId") or "")
        )
        if sub_owner and own_sid:
            self._owner_sid_to_sub[own_sid] = sub_owner

        tool_entry: dict[str, Any] = {
            "id": tcid,
            "tool": tname,
            "title": str(data.get("toolTitle") or ""),
            "args_preview": json.dumps(args, ensure_ascii=False)[:300] if args else "",
        }
        if tcid:
            self._tool_calls_by_id[tcid] = tool_entry
        if sub_owner and sub_owner in self._subagents:
            self._subagents[sub_owner]["tools"].append(tool_entry)
        elif self._include_tools and self._main_turns:
            self._main_turns[-1].setdefault("tools", []).append(tool_entry)

    def _on_subagent_started(self, data: dict[str, Any], ts: Any, _ev_id: str, _parent_id: str) -> None:
        tcid = str(data.get("toolCallId") or "")
        if not tcid:
            return
        sub = self._ensure_sub(tcid, ts=ts)
        if data.get("agentDisplayName"):
            sub["name"] = str(data["agentDisplayName"])
        if data.get("agentName"):
            sub["agent_type"] = str(data["agentName"])
        if data.get("agentDescription") and not sub["description"]:
            sub["description"] = str(data["agentDescription"])
        if data.get("model"):
            sub["model"] = str(data["model"])

    def _on_subagent_completed(self, data: dict[str, Any], ts: Any, _ev_id: str, _parent_id: str) -> None:
        tcid = str(data.get("toolCallId") or "")
        if tcid not in self._subagents:
            return
        sub = self._subagents[tcid]
        sub["status"] = "completed"
        sub["completed_at"] = ts
        if data.get("model"):
            sub["model"] = str(data["model"])
        if data.get("totalToolCalls") is not None:
            sub["total_tool_calls"] = int(data["totalToolCalls"])
        if data.get("totalTokens") is not None:
            sub["total_tokens"] = int(data["totalTokens"])
        if data.get("durationMs") is not None:
            sub["duration_ms"] = int(data["durationMs"])

    def _on_tool_complete(self, data: dict[str, Any], _ts: Any, _ev_id: str, _parent_id: str) -> None:
        tcid = str(data.get("toolCallId") or "")
        res_obj = data.get("result")
        res_text = ""
        if isinstance(res_obj, dict):
            res_text = str(res_obj.get("content") or res_obj.get("detailedContent") or "")
        elif isinstance(res_obj, str):
            res_text = res_obj

        if tcid in self._subagents:
            sub = self._subagents[tcid]
            if sub["status"] == "running":
                sub["status"] = "completed" if data.get("success", True) else "failed"
            sub["success"] = bool(data.get("success", True))
            if res_text:
                sub["result"] = res_text
        elif tcid in self._tool_calls_by_id:
            self._tool_calls_by_id[tcid]["ok"] = bool(data.get("success", True))
            if res_text:
                self._tool_calls_by_id[tcid]["result_preview"] = res_text[:300]

    def _on_turn_start(self, data: dict[str, Any], _ts: Any, _ev_id: str, parent_id: str) -> None:
        ptc = str(data.get("parentToolCallId") or "")
        matched_evid = None
        cur = parent_id
        for _ in range(6):
            if not cur:
                break
            if cur in self._pending_sub_user_by_evid:
                matched_evid = cur
                break
            cur = self._ev_parent.get(cur, "")

        if ptc:
            if matched_evid is not None:
                self._bind_sub_user(self._pending_sub_user_by_evid.pop(matched_evid), ptc)
        else:
            self._turn_in_progress = True
            if matched_evid is not None:
                uev = self._pending_sub_user_by_evid.pop(matched_evid)
                content = str(uev.get("content") or "")
                if content:
                    self._append_main_turn({"role": "user", "text": content}, seq=uev.get("seq"))
                    self._last_error = ""

    def _on_turn_end(self, data: dict[str, Any], _ts: Any, _ev_id: str, _parent_id: str) -> None:
        if not str(data.get("parentToolCallId") or ""):
            self._turn_in_progress = False

    def _match_subagent_by_prompt(self, content: str) -> str | None:
        for sid_key in self._subagent_order:
            sp = self._subagents[sid_key].get("prompt") or ""
            if sp and (content == sp or content.startswith(sp[:80]) or sp.startswith(content[:80])):
                return sid_key
        return None

    def _on_user_message(self, data: dict[str, Any], _ts: Any, ev_id: str, _parent_id: str) -> None:
        content = str(data.get("content") or "").strip()
        if not content:
            return
        parent_task_id = str(data.get("parentAgentTaskId") or "")
        mid = str(data.get("messageId") or "")
        seq = self._event_seq
        if parent_task_id and self._subagents:
            if parent_task_id in self._subagents:
                self._bind_sub_user({"messageId": mid, "content": content, "seq": seq}, parent_task_id)
            elif ev_id:
                self._pending_sub_user_by_evid[ev_id] = {
                    "messageId": mid,
                    "content": content,
                    "parentAgentTaskId": parent_task_id,
                    "seq": seq,
                }
            else:
                matched_sub = self._match_subagent_by_prompt(content)
                if matched_sub is not None:
                    self._bind_sub_user({"messageId": mid, "content": content, "seq": seq}, matched_sub)
                else:
                    self._pending_sub_users_by_task_id.setdefault(parent_task_id, []).append(
                        {"messageId": mid, "content": content, "seq": seq}
                    )
        else:
            self._append_main_turn({"role": "user", "text": content}, seq=seq)
            self._last_error = ""

    def _on_assistant_message(self, data: dict[str, Any], _ts: Any, _ev_id: str, _parent_id: str) -> None:
        content = str(data.get("content") or "").strip()
        omid = str(data.get("originatingMessageId") or "")
        sub_owner = self._sub_msgid_to_tcid.get(omid, "")

        treqs = data.get("toolRequests")
        if sub_owner and isinstance(treqs, list):
            for tr in treqs:
                if isinstance(tr, dict) and tr.get("toolCallId"):
                    self._inner_tool_to_sub[str(tr["toolCallId"])] = sub_owner

        if not sub_owner and data.get("model") and not self._model_seen:
            self._model_seen = str(data["model"])
        if not content:
            return

        if sub_owner and sub_owner in self._subagents:
            self._subagents[sub_owner]["turns"].append({"role": "assistant", "text": content})
        else:
            self._append_main_turn({"role": "assistant", "text": content})

    def feed_file(self, ev_path: Path) -> None:
        with ev_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                self._non_empty_lines += 1
                if not line.startswith("{"):
                    self._malformed_lines += 1
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    self._malformed_lines += 1
                    continue
                if not isinstance(ev, dict):
                    self._malformed_lines += 1
                    continue
                self._parsed_events += 1
                self._event_seq += 1

                ev_id = str(ev.get("id") or "")
                parent_id = str(ev.get("parentId") or "")
                if ev_id and parent_id:
                    self._ev_parent[ev_id] = parent_id

                handler = self._handlers.get(str(ev.get("type") or ""))
                if handler is not None:
                    data = ev.get("data")
                    handler(data if isinstance(data, dict) else {}, ev.get("timestamp"), ev_id, parent_id)

        self._flush_deferred_user_messages()

    def _flush_deferred_user_messages(self) -> None:
        deferred: list[dict[str, Any]] = list(self._pending_sub_user_by_evid.values())
        self._pending_sub_user_by_evid.clear()
        for queued in self._pending_sub_users_by_task_id.values():
            deferred.extend(queued)
        self._pending_sub_users_by_task_id.clear()
        deferred.sort(key=lambda item: int(item.get("seq") or 0))

        for uev in deferred:
            content = str(uev.get("content") or "")
            if not content:
                continue
            matched_sub = self._match_subagent_by_prompt(content)
            if matched_sub is not None:
                self._bind_sub_user(uev, matched_sub)
            else:
                self._append_main_turn({"role": "user", "text": content}, seq=uev.get("seq"))
                self._last_error = ""

    def _build_subagent_summaries(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sid_key in self._subagent_order:
            sub = self._subagents[sid_key]
            item: dict[str, Any] = {
                "id": sub["id"],
                "name": sub["name"] or sub["agent_type"],
                "agent_type": sub["agent_type"],
                "model": sub["model"],
                "status": sub["status"],
                "inner_turns": len(sub["turns"]),
                "tool_calls": sub.get("total_tool_calls", len(sub["tools"])),
            }
            if sub.get("total_tokens") is not None:
                item["tokens"] = sub["total_tokens"]
            if sub.get("duration_ms") is not None:
                item["duration_ms"] = sub["duration_ms"]
            if sub.get("description"):
                item["description"] = sub["description"]

            if self._subagent_filter:
                fq = self._subagent_filter.lower()
                if (
                    fq not in sub["id"].lower()
                    and fq not in (sub["name"] or "").lower()
                    and fq not in (sub["agent_type"] or "").lower()
                ):
                    continue
                item["prompt"] = sub["prompt"]
                item["turns"] = sub["turns"]
                item["result"] = sub["result"]
                if self._include_tools:
                    item["tools"] = sub["tools"]
            elif self._include_subagents:
                item["prompt_preview"] = sub["prompt"][:300]
                item["result_preview"] = sub["result"][:500]
                if sub["turns"]:
                    item["turns"] = sub["turns"]
                if self._include_tools:
                    item["tools"] = sub["tools"]

            out.append(item)
        return out

    def build_result(
        self,
        *,
        session_id: str,
        ev_path: Path,
        ws_meta: dict[str, str],
        ah_meta: dict[str, Any],
        turns_limit: int,
    ) -> dict[str, Any]:
        if self._non_empty_lines > 0 and self._parsed_events == 0 and self._malformed_lines > 0:
            return {
                "ok": False,
                "error_class": "schema_unsupported",
                "error": f"Copilot events file contains {self._malformed_lines} unreadable line(s) and 0 valid JSON events.",
                "hint": "Inspect store_path directly or pass --source ui.",
                "store_path": str(ev_path),
            }

        selected_turns = self._main_turns[-turns_limit:] if turns_limit > 0 else self._main_turns
        latest_reply = next(
            (t["text"] for t in reversed(self._main_turns) if t.get("role") == "assistant" and t.get("text")),
            "",
        )
        return {
            "ok": True,
            "target": "copilot",
            "session_id": session_id,
            "source": "store:copilot-events-jsonl",
            "store_path": str(ev_path),
            "title": ah_meta.get("title") or ws_meta.get("summary") or "",
            "workspace": ws_meta.get("cwd") or "",
            "model": self._model_seen or "",
            "busy": self._turn_in_progress,
            "last_error": self._last_error,
            "turn_count": len(self._main_turns),
            "latest_reply": latest_reply,
            "turns": selected_turns,
            "subagent_count": len(self._subagent_order),
            "subagents": self._build_subagent_summaries(),
        }


class CopilotStoreAdapter(NativeStoreAdapter):
    """Native store adapter for VS Code / GitHub Copilot persisted sessions."""

    key = "copilot"
    aliases = ("vscode", "code")
    default_sync_wait_sec = 0.6

    def store_path(self, session_id: str) -> Path | None:
        return copilot_events_path(session_id)

    def watch_path(self, session_id: str) -> Path | None:
        return copilot_events_path(session_id)

    def read_session(
        self,
        session_id: str,
        *,
        turns_limit: int = 0,
        include_tools: bool = False,
        include_subagents: bool = False,
        subagent_filter: str | None = None,
    ) -> dict[str, Any]:
        ev_path = copilot_events_path(session_id)
        if ev_path is None:
            return {"ok": False, "error": f"Copilot session '{session_id}' not found in {copilot_session_state_dir()}"}

        ws_meta = read_workspace_yaml(ev_path.parent)
        ah_meta = read_agent_host_metadata().get(session_id, {})
        parser = CopilotEventParser(
            include_tools=include_tools,
            include_subagents=include_subagents,
            subagent_filter=subagent_filter,
            initial_model=ah_meta.get("model"),
        )
        parser.feed_file(ev_path)
        return parser.build_result(
            session_id=session_id,
            ev_path=ev_path,
            ws_meta=ws_meta,
            ah_meta=ah_meta,
            turns_limit=turns_limit,
        )

    def resolve_session_id(
        self,
        *,
        prompt_needle: str | None = None,
        since_ts: float | None = None,
        chat_title: str | None = None,
        workspace_name: str | None = None,
    ) -> str | None:
        state_dir = copilot_session_state_dir()
        if not state_dir.is_dir():
            return None

        cutoff = (since_ts - 5.0) if since_ts else (time.time() - 3600)
        candidates: list[tuple[float, Path]] = []
        try:
            for child in state_dir.iterdir():
                if not child.is_dir() or child.name.startswith("."):
                    continue
                ev = child / "events.jsonl"
                if not ev.is_file():
                    continue
                try:
                    mt = ev.stat().st_mtime
                except OSError:
                    continue
                if mt >= cutoff:
                    candidates.append((mt, ev))
        except OSError:
            return None

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        if workspace_name:
            ws_filtered: list[tuple[float, Path]] = []
            for mt, ev_path in candidates:
                cwd = read_workspace_yaml(ev_path.parent).get("cwd") or ""
                if cwd and not workspace_matches(cwd, workspace_name):
                    continue
                ws_filtered.append((mt, ev_path))
            candidates = ws_filtered
        needle = (prompt_needle or "").strip()[:80]

        if needle:
            escaped = json.dumps(needle, ensure_ascii=False)[1:-1].encode("utf-8")
            best: tuple[str, str] | None = None
            min_stamp = (iso_from_sec(since_ts - 5.0) or "")[:19] if since_ts else ""
            for _, ev_path in candidates[:12]:
                try:
                    with ev_path.open("rb") as fh:
                        for raw in fh:
                            if escaped not in raw or b"user.message" not in raw:
                                continue
                            try:
                                ev = json.loads(raw)
                            except (json.JSONDecodeError, UnicodeDecodeError):
                                continue
                            if ev.get("type") != "user.message":
                                continue
                            if not str((ev.get("data") or {}).get("content") or "").strip().startswith(needle):
                                continue
                            stamp = str(ev.get("timestamp") or "")
                            if min_stamp and stamp and stamp < min_stamp:
                                continue
                            if best is None or stamp > best[0]:
                                best = (stamp, ev_path.parent.name)
                except OSError:
                    continue
            return best[1] if best else None

        if chat_title:
            meta = read_agent_host_metadata()
            low_title = chat_title.lower().removeprefix("chat:").strip()
            for _, ev_path in candidates[:15]:
                sid = ev_path.parent.name
                m = meta.get(sid) or {}
                title = str(m.get("title") or "").lower()
                if low_title and title and (low_title in title or title in low_title):
                    return sid
            return None

        return candidates[0][1].parent.name if candidates else None

    def resolve_locator(self, session_id: str) -> dict[str, Any]:
        ev_path = copilot_events_path(session_id)
        if ev_path is None:
            return {}
        ws_meta = read_workspace_yaml(ev_path.parent)
        ah_meta = read_agent_host_metadata().get(session_id, {})
        title = str(ah_meta.get("title") or ws_meta.get("summary") or "").strip()
        ws = str(ws_meta.get("cwd") or "").strip()
        return {
            "title": title,
            "workspace": ws,
            "workspace_name": Path(ws).name if ws else "",
            "rank": None,
            "duplicate_count": 1,
        }

    def list_sessions(self, *, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
        state_dir = copilot_session_state_dir()
        if not state_dir.is_dir():
            return []
        ah_meta = read_agent_host_metadata()

        entries: list[tuple[float, Path]] = []
        try:
            for child in state_dir.iterdir():
                if not child.is_dir() or child.name.startswith("."):
                    continue
                ev = child / "events.jsonl"
                if ev.is_file():
                    try:
                        entries.append((ev.stat().st_mtime, ev))
                    except OSError:
                        pass
        except OSError:
            return []

        entries.sort(key=lambda pair: pair[0], reverse=True)
        out: list[dict[str, Any]] = []
        q = (query or "").lower().strip()

        for mtime, ev_path in entries:
            if len(out) >= limit:
                break
            sid = ev_path.parent.name
            ws = read_workspace_yaml(ev_path.parent)
            ah = ah_meta.get(sid) or {}
            title = str(ah.get("title") or ws.get("summary") or "")
            cwd = str(ws.get("cwd") or "")
            if q and q not in sid.lower() and q not in title.lower() and q not in cwd.lower():
                continue

            sub_count = 0
            try:
                with ev_path.open("rb") as fh:
                    for raw in fh:
                        if b'"subagent.started"' in raw:
                            sub_count += 1
            except OSError:
                pass

            item: dict[str, Any] = {
                "target": "copilot",
                "session_id": sid,
                "updated_at": iso_from_sec(mtime),
                "source": "copilot-events-jsonl",
            }
            if title:
                item["title"] = title
            if cwd:
                item["workspace"] = cwd
            if ah.get("model"):
                item["model"] = ah["model"]
            if sub_count:
                item["subagents"] = sub_count
            out.append(item)
        return out
