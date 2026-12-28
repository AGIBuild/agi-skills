"""Native read-only session & subagent reader by target session_id / agent_id.

Separates the Data Plane (reading full conversation history, tool traces, and subagent
transcripts directly from each IDE's persisted local stores) from the Control Plane
(sending prompts & clicking UI cards via desktop-ax-driver).

Supported native stores (all opened strictly read-only):
- VS Code / GitHub Copilot (Agents window, Editor Chat, Copilot CLI):
  * ~/.copilot/session-state/<sdkSessionId>/events.jsonl (+ workspace.yaml)
  * ~/Library/Application Support/Code/User/globalStorage/agent-host.db
  * ~/.copilot/session-store.db
- Cursor Desktop (Grok Build / Molten) & Cursor CLI / Classic Cursor:
  * ~/Library/Application Support/Cursor/molten/molten-search-index.sqlite
  * ~/Library/Application Support/Cursor/molten/read-cursors.json & logs/molten.log
  * ~/.cursor/projects/*/agent-transcripts/<sessionId>/<sessionId>.jsonl (+ subagents/*.jsonl)
  * ~/.cursor/chats/*/<sessionId>/store.db
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

# MARK: - Store Path Discovery

def _home() -> Path:
    return Path.home()


def copilot_session_state_dir() -> Path:
    override = os.environ.get("COPILOT_SESSION_STATE_DIR")
    return Path(override).expanduser() if override else _home() / ".copilot" / "session-state"


def copilot_session_store_db() -> Path:
    return _home() / ".copilot" / "session-store.db"


def vscode_agent_host_db() -> Path:
    return _home() / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "agent-host.db"


def cursor_molten_dir() -> Path:
    override = os.environ.get("CURSOR_MOLTEN_DIR")
    return Path(override).expanduser() if override else _home() / "Library" / "Application Support" / "Cursor" / "molten"


def cursor_molten_index_db() -> Path:
    return cursor_molten_dir() / "molten-search-index.sqlite"


def cursor_projects_dir() -> Path:
    override = os.environ.get("CURSOR_PROJECTS_DIR")
    return Path(override).expanduser() if override else _home() / ".cursor" / "projects"


def cursor_chats_dir() -> Path:
    return _home() / ".cursor" / "chats"


def cursor_state_vscdb() -> Path:
    return _home() / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb"


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)


def _iso_from_ms(ms: int | float | None) -> str | None:
    if not ms:
        return None
    try:
        dt = datetime.datetime.fromtimestamp(float(ms) / 1000.0, tz=datetime.timezone.utc)
        return dt.isoformat()
    except (OSError, ValueError, OverflowError):
        return None


def _iso_from_sec(sec: float | None) -> str | None:
    if not sec:
        return None
    try:
        return datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc).isoformat()
    except (OSError, ValueError, OverflowError):
        return None


def _read_workspace_yaml(session_dir: Path) -> dict[str, str]:
    p = session_dir / "workspace.yaml"
    if not p.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ":" not in line or line.startswith(" ") or line.startswith("#"):
                continue
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


# MARK: - Native Target Normalization

def normalize_store_target(target: str) -> str:
    low = target.lower()
    if low in ("vscode", "copilot", "code"):
        return "copilot"
    if low in ("cursor", "grok", "grok-build"):
        return "cursor"
    return low


# MARK: - Copilot Native Session & Subagent Reader (~/.copilot/session-state/<id>/events.jsonl)

def _copilot_agent_host_metadata() -> dict[str, dict[str, Any]]:
    """Map sdkSessionId -> {title, model, updated_ms, chat_uri} from VS Code agent-host.db."""
    db = vscode_agent_host_db()
    if not db.is_file():
        return {}
    mapping: dict[str, dict[str, Any]] = {}
    try:
        con = _connect_ro(db)
        rows = con.execute(
            "SELECT chat_uri, owner_session_uri, provider_data, metadata FROM chats_v2"
        ).fetchall()
        con.close()
    except sqlite3.Error:
        return {}

    for chat_uri, owner_uri, pdata_raw, meta_raw in rows:
        sid = None
        model_id = None
        if isinstance(pdata_raw, str) and pdata_raw.startswith("{"):
            try:
                pd = json.loads(pdata_raw)
                sid = pd.get("sdkSessionId")
                m = pd.get("model")
                if isinstance(m, dict):
                    model_id = m.get("id")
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
        mapping[str(sid)] = {
            "chat_uri": chat_uri,
            "title": summary,
            "model": model_id,
        }
    return mapping


def _copilot_events_path(session_id: str) -> Path | None:
    p = copilot_session_state_dir() / session_id / "events.jsonl"
    return p if p.is_file() else None


def resolve_copilot_session_id(
    *,
    prompt_needle: str | None = None,
    since_ts: float | None = None,
    chat_title: str | None = None,
) -> str | None:
    """Resolve the exact native Copilot sdkSessionId for a live Desktop turn."""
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
    needle = (prompt_needle or "").strip()[:80]

    if needle:
        # events.jsonl stores content JSON-escaped, and the caller's own session also contains the
        # prompt (as tool-call arguments), so only a user.message that starts with it counts.
        escaped = json.dumps(needle, ensure_ascii=False)[1:-1].encode("utf-8")
        best: tuple[str, str] | None = None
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
                        if since_ts and stamp and stamp < (_iso_from_sec(since_ts - 5.0) or "")[:19]:
                            continue
                        if best is None or stamp > best[0]:
                            best = (stamp, ev_path.parent.name)
            except OSError:
                continue
        # Never guess an unrelated session when the prompt is not on disk yet
        return best[1] if best else None

    if chat_title:
        meta = _copilot_agent_host_metadata()
        low_title = chat_title.lower().removeprefix("chat:").strip()
        for _, ev_path in candidates[:15]:
            sid = ev_path.parent.name
            m = meta.get(sid) or {}
            t = str(m.get("title") or "").lower()
            if low_title and t and (low_title in t or t in low_title):
                return sid
        return None

    return candidates[0][1].parent.name if candidates else None


def parse_copilot_events(
    session_id: str,
    *,
    turns_limit: int = 0,
    include_tools: bool = False,
    include_subagents: bool = False,
    subagent_filter: str | None = None,
) -> dict[str, Any]:
    """Parse ~/.copilot/session-state/<session_id>/events.jsonl for main turns and full subagent trees.

    Uses exact 1:1 graph correlation (parentId chain + originatingMessageId + toolRequests) so
    arbitrary numbers of parallel subagents sharing models/turnIds never collide with each other
    or with the main agent.
    """
    ev_path = _copilot_events_path(session_id)
    if ev_path is None:
        return {"ok": False, "error": f"Copilot session '{session_id}' not found in {copilot_session_state_dir()}"}

    ws_meta = _read_workspace_yaml(ev_path.parent)
    ah_meta = _copilot_agent_host_metadata().get(session_id, {})

    main_turns: list[dict[str, Any]] = []
    subagents: dict[str, dict[str, Any]] = {}
    subagent_order: list[str] = []

    # 1:1 exact correlation maps (parallel-subagent safe)
    # event_id -> pending subagent user event dict (waiting for its assistant.turn_start parentToolCallId)
    pending_sub_user_by_evid: dict[str, dict[str, Any]] = {}
    # event_id -> parent event_id (for tracing user.message -> system.message -> assistant.turn_start)
    ev_parent: dict[str, str] = {}
    # user messageId -> subagent toolCallId
    sub_msgid_to_tcid: dict[str, str] = {}
    # inner toolCallId (from subagent assistant.message.toolRequests) -> subagent toolCallId
    inner_tool_to_sub: dict[str, str] = {}
    # ownerNativeSessionId -> subagent toolCallId
    owner_sid_to_sub: dict[str, str] = {}
    # Unattached subagent user messages if no parentId chain was emitted (e.g. minimal fixtures)
    pending_sub_users_by_task_id: dict[str, list[dict[str, Any]]] = {}

    tool_calls_by_id: dict[str, dict[str, Any]] = {}
    turn_in_progress = False
    last_error = ""
    model_seen: str | None = ah_meta.get("model")

    def _ensure_sub(tcid: str, ts: Any = None) -> dict[str, Any]:
        if tcid not in subagents:
            subagents[tcid] = {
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
            subagent_order.append(tcid)
        return subagents[tcid]

    def _bind_sub_user_ev(user_ev: dict[str, Any], sub_tcid: str) -> None:
        sub = _ensure_sub(sub_tcid)
        mid = user_ev.get("messageId")
        if mid:
            sub_msgid_to_tcid[mid] = sub_tcid
        content = user_ev.get("content") or ""
        if content:
            sub["turns"].append({"role": "user", "text": content})

    non_empty_lines = 0
    parsed_events = 0
    malformed_lines = 0
    with ev_path.open("r", encoding="utf-8", errors="ignore") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            non_empty_lines += 1
            if not line.startswith("{"):
                malformed_lines += 1
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                malformed_lines += 1
                continue
            if not isinstance(ev, dict):
                malformed_lines += 1
                continue
            parsed_events += 1

            etype = str(ev.get("type") or "")
            data = ev.get("data")
            if not isinstance(data, dict):
                data = {}
            ts = ev.get("timestamp")
            ev_id = str(ev.get("id") or "")
            parent_id = str(ev.get("parentId") or "")
            if ev_id and parent_id:
                ev_parent[ev_id] = parent_id

            if etype == "session.model_change" and data.get("newModel"):
                model_seen = str(data["newModel"])

            if etype == "session.error":
                last_error = str(data.get("message") or data.get("errorType") or "session error")
                continue

            if etype == "tool.execution_start":
                tcid = str(data.get("toolCallId") or "")
                tname = str(data.get("toolName") or "")
                args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
                if tname == "task" and tcid:
                    sub = _ensure_sub(tcid, ts=ts)
                    if args.get("name"):
                        sub["name"] = str(args["name"])
                    if args.get("agent_type"):
                        sub["agent_type"] = str(args["agent_type"])
                    if args.get("description"):
                        sub["description"] = str(args["description"])
                    if args.get("model"):
                        sub["model"] = str(args["model"])
                    if args.get("prompt"):
                        sub["prompt"] = str(args["prompt"])
                    continue

                own_sid = str(data.get("ownerNativeSessionId") or "")
                sub_owner = (
                    inner_tool_to_sub.get(tcid, "")
                    or (owner_sid_to_sub.get(own_sid, "") if own_sid else "")
                    or str(data.get("parentToolCallId") or "")
                )
                if sub_owner and own_sid:
                    owner_sid_to_sub[own_sid] = sub_owner

                tool_entry: dict[str, Any] = {
                    "id": tcid,
                    "tool": tname,
                    "title": str(data.get("toolTitle") or ""),
                    "args_preview": json.dumps(args, ensure_ascii=False)[:300] if args else "",
                }
                if tcid:
                    tool_calls_by_id[tcid] = tool_entry
                if sub_owner and sub_owner in subagents:
                    subagents[sub_owner]["tools"].append(tool_entry)
                elif include_tools and main_turns:
                    main_turns[-1].setdefault("tools", []).append(tool_entry)
                continue

            if etype == "subagent.started":
                tcid = str(data.get("toolCallId") or "")
                if not tcid:
                    continue
                sub = _ensure_sub(tcid, ts=ts)
                if data.get("agentDisplayName"):
                    sub["name"] = str(data["agentDisplayName"])
                if data.get("agentName"):
                    sub["agent_type"] = str(data["agentName"])
                if data.get("agentDescription") and not sub["description"]:
                    sub["description"] = str(data["agentDescription"])
                if data.get("model"):
                    sub["model"] = str(data["model"])
                continue

            if etype == "subagent.completed":
                tcid = str(data.get("toolCallId") or "")
                if tcid in subagents:
                    sub = subagents[tcid]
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
                continue

            if etype == "tool.execution_complete":
                tcid = str(data.get("toolCallId") or "")
                res_obj = data.get("result")
                res_text = ""
                if isinstance(res_obj, dict):
                    res_text = str(res_obj.get("content") or res_obj.get("detailedContent") or "")
                elif isinstance(res_obj, str):
                    res_text = res_obj

                if tcid in subagents:
                    sub = subagents[tcid]
                    if sub["status"] == "running":
                        sub["status"] = "completed" if data.get("success", True) else "failed"
                    sub["success"] = bool(data.get("success", True))
                    if res_text:
                        sub["result"] = res_text
                elif tcid in tool_calls_by_id:
                    tool_calls_by_id[tcid]["ok"] = bool(data.get("success", True))
                    if res_text:
                        tool_calls_by_id[tcid]["result_preview"] = res_text[:300]
                continue

            if etype == "assistant.turn_start":
                ptc = str(data.get("parentToolCallId") or "")
                # Walk up parentId chain (up to 6 hops) to classify any pending user.message with parentAgentTaskId
                matched_evid = None
                cur = parent_id
                for _ in range(6):
                    if not cur:
                        break
                    if cur in pending_sub_user_by_evid:
                        matched_evid = cur
                        break
                    cur = ev_parent.get(cur, "")

                if ptc:
                    if matched_evid is not None:
                        uev = pending_sub_user_by_evid.pop(matched_evid)
                        _bind_sub_user_ev(uev, ptc)
                else:
                    turn_in_progress = True
                    # Main VS Code Editor Chat user.messages also carry parentAgentTaskId, but their turn_start has NO parentToolCallId
                    if matched_evid is not None:
                        uev = pending_sub_user_by_evid.pop(matched_evid)
                        c = str(uev.get("content") or "")
                        if c:
                            main_turns.append({"role": "user", "text": c})
                            last_error = ""
                continue

            if etype == "assistant.turn_end":
                ptc = str(data.get("parentToolCallId") or "")
                if not ptc:
                    turn_in_progress = False
                continue

            if etype == "user.message":
                content = str(data.get("content") or "").strip()
                if not content:
                    continue
                parent_task_id = str(data.get("parentAgentTaskId") or "")
                mid = str(data.get("messageId") or "")
                if parent_task_id and subagents:
                    if parent_task_id in subagents:
                        _bind_sub_user_ev({"messageId": mid, "content": content}, parent_task_id)
                    elif ev_id:
                        pending_sub_user_by_evid[ev_id] = {
                            "messageId": mid,
                            "content": content,
                            "parentAgentTaskId": parent_task_id,
                        }
                    else:
                        pending_sub_users_by_task_id.setdefault(parent_task_id, []).append(
                            {"messageId": mid, "content": content}
                        )
                else:
                    main_turns.append({"role": "user", "text": content})
                    last_error = ""
                continue

            if etype == "assistant.message":
                content = str(data.get("content") or "").strip()
                omid = str(data.get("originatingMessageId") or "")
                sub_owner = sub_msgid_to_tcid.get(omid, "")

                # Register every inner tool request launched by this subagent message
                treqs = data.get("toolRequests")
                if sub_owner and isinstance(treqs, list):
                    for tr in treqs:
                        if isinstance(tr, dict) and tr.get("toolCallId"):
                            inner_tool_to_sub[str(tr["toolCallId"])] = sub_owner

                if not sub_owner and data.get("model") and not model_seen:
                    model_seen = str(data["model"])
                if not content:
                    continue

                if sub_owner and sub_owner in subagents:
                    subagents[sub_owner]["turns"].append({"role": "assistant", "text": content})
                else:
                    main_turns.append({"role": "assistant", "text": content})
                continue

    # Resolve any remaining deferred user messages: bind to matching subagent prompt if one exists, otherwise keep as main turn
    for _, uev in list(pending_sub_user_by_evid.items()):
        c = str(uev.get("content") or "")
        bound_sub = False
        for sid_key in subagent_order:
            sp = subagents[sid_key].get("prompt") or ""
            if sp and (c == sp or c.startswith(sp[:80]) or sp.startswith(c[:80])):
                _bind_sub_user_ev(uev, sid_key)
                bound_sub = True
                break
        if not bound_sub and c:
            main_turns.append({"role": "user", "text": c})

    # Build clean subagent summaries / details
    subagent_list: list[dict[str, Any]] = []
    for sid_key in subagent_order:
        s = subagents[sid_key]
        summary_item: dict[str, Any] = {
            "id": s["id"],
            "name": s["name"] or s["agent_type"],
            "agent_type": s["agent_type"],
            "model": s["model"],
            "status": s["status"],
            "inner_turns": len(s["turns"]),
            "tool_calls": s.get("total_tool_calls", len(s["tools"])),
        }
        if s.get("total_tokens") is not None:
            summary_item["tokens"] = s["total_tokens"]
        if s.get("duration_ms") is not None:
            summary_item["duration_ms"] = s["duration_ms"]
        if s.get("description"):
            summary_item["description"] = s["description"]

        if subagent_filter:
            fq = subagent_filter.lower()
            if fq not in s["id"].lower() and fq not in (s["name"] or "").lower() and fq not in (s["agent_type"] or "").lower():
                continue
            summary_item["prompt"] = s["prompt"]
            summary_item["turns"] = s["turns"]
            summary_item["result"] = s["result"]
            if include_tools:
                summary_item["tools"] = s["tools"]
        elif include_subagents:
            summary_item["prompt_preview"] = s["prompt"][:300]
            summary_item["result_preview"] = s["result"][:500]
            if s["turns"]:
                summary_item["turns"] = s["turns"]
            if include_tools:
                summary_item["tools"] = s["tools"]

        subagent_list.append(summary_item)

    selected_turns = main_turns[-turns_limit:] if turns_limit > 0 else main_turns
    latest_reply = ""
    for t in reversed(main_turns):
        if t.get("role") == "assistant" and t.get("text"):
            latest_reply = t["text"]
            break

    if non_empty_lines > 0 and parsed_events == 0 and malformed_lines > 0:
        return {
            "ok": False,
            "error_class": "schema_unsupported",
            "error": f"Copilot events file contains {malformed_lines} unreadable line(s) and 0 valid JSON events.",
            "hint": "Inspect store_path directly or pass --source ui.",
            "store_path": str(ev_path),
        }

    return {
        "ok": True,
        "target": "copilot",
        "session_id": session_id,
        "source": "store:copilot-events-jsonl",
        "store_path": str(ev_path),
        "title": ah_meta.get("title") or ws_meta.get("summary") or "",
        "workspace": ws_meta.get("cwd") or "",
        "model": model_seen or "",
        "busy": turn_in_progress,
        "last_error": last_error,
        "turn_count": len(main_turns),
        "latest_reply": latest_reply,
        "turns": selected_turns,
        "subagent_count": len(subagent_order),
        "subagents": subagent_list,
    }


def list_copilot_sessions(*, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
    state_dir = copilot_session_state_dir()
    if not state_dir.is_dir():
        return []
    ah_meta = _copilot_agent_host_metadata()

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
        ws = _read_workspace_yaml(ev_path.parent)
        ah = ah_meta.get(sid) or {}
        title = str(ah.get("title") or ws.get("summary") or "")
        cwd = str(ws.get("cwd") or "")
        if q and q not in sid.lower() and q not in title.lower() and q not in cwd.lower():
            continue

        # Fast scan for subagent count without loading huge files into RAM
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
            "updated_at": _iso_from_sec(mtime),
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


# MARK: - Cursor Native Session & Subagent Reader (Molten SQLite + agent-transcripts JSONL + chats store.db)

def resolve_cursor_session_id(
    *,
    prompt_needle: str | None = None,
    since_ts: float | None = None,
    chat_title: str | None = None,
) -> str | None:
    """Resolve native Cursor conversation_id / session_id (SQLite, then molten.log + read-cursors.json).

    The log/read-cursor guesses require since_ts (a just-submitted turn); without it they could
    bind whichever conversation happened to be active last.
    """
    db = cursor_molten_index_db()
    needle = (prompt_needle or "").strip()[:80]
    if needle and db.is_file():
        try:
            con = _connect_ro(db)
            row = con.execute(
                """
                SELECT s.session_id
                FROM bodies b
                JOIN messages m ON m.id = b.rowid
                JOIN sessions s ON s.id = m.session
                WHERE b.body LIKE ? AND m.idx = 0 AND s.updated_at >= ?
                ORDER BY s.updated_at DESC
                LIMIT 1
                """,
                (f"{needle}%", int((since_ts - 5.0) * 1000) if since_ts else 0),
            ).fetchone()
            con.close()
            if row and row[0]:
                return str(row[0])
        except sqlite3.Error:
            pass

    # 2. molten/logs/molten.log: latest conversation_id written since this turn was submitted
    mlog = cursor_molten_dir() / "logs" / "molten.log"
    if since_ts and mlog.is_file():
        try:
            size = mlog.stat().st_size
            with mlog.open("rb") as fh:
                if size > 131072:
                    fh.seek(size - 131072)
                tail = fh.read().decode("utf-8", errors="ignore")
            for line in reversed(tail.splitlines()):
                m_sid = re.search(r'"conversation_id"\s*:\s*"([0-9a-f-]{36})"', line)
                if not m_sid:
                    continue
                m_ts = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)", line)
                if m_ts:
                    try:
                        ev_epoch = datetime.datetime.fromisoformat(m_ts.group(1).replace("Z", "+00:00")).timestamp()
                        if ev_epoch < since_ts - 3.0:
                            continue
                    except ValueError:
                        pass
                return m_sid.group(1)
        except OSError:
            pass

    # 3. Fallback: latest active entry in molten/read-cursors.json
    rc_path = cursor_molten_dir() / "read-cursors.json"
    if since_ts and rc_path.is_file():
        try:
            data = json.loads(rc_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict) and data:
                best_sid, best_ms = max(data.items(), key=lambda kv: float(kv[1] or 0))
                if float(best_ms) / 1000.0 >= since_ts - 3.0:
                    return str(best_sid)
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    # 4. Fallback: match title in molten-search-index.sqlite
    if chat_title and db.is_file():
        clean_title = chat_title.removeprefix("Chat:").strip()
        if clean_title:
            try:
                con = _connect_ro(db)
                row = con.execute(
                    "SELECT session_id FROM sessions WHERE title LIKE ? ORDER BY updated_at DESC LIMIT 1",
                    (f"%{clean_title}%",),
                ).fetchone()
                con.close()
                if row and row[0]:
                    return str(row[0])
            except sqlite3.Error:
                pass
    return None


def _find_cursor_transcript_dir(session_id: str) -> Path | None:
    proj = cursor_projects_dir()
    if not proj.is_dir():
        return None
    for p in proj.glob(f"*/agent-transcripts/{session_id}"):
        if p.is_dir():
            return p
    return None


def _parse_cursor_jsonl_file(jsonl_path: Path) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                role = ev.get("role")
                if role not in ("user", "assistant"):
                    continue
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                content = msg.get("content")
                text_parts: list[str] = []
                if isinstance(content, str):
                    text_parts.append(content)
                elif isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                            text_parts.append(str(blk["text"]))
                text = "\n".join(text_parts).strip()
                # Strip Cursor's injected <timestamp>...</timestamp> and <user_query> wrapper
                if role == "user":
                    m = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.DOTALL)
                    if m:
                        text = m.group(1).strip()
                if text:
                    turns.append({"role": role, "text": text})
    except OSError:
        pass
    return turns


def _read_cursor_subagents_from_transcripts(session_id: str, *, subagent_filter: str | None = None) -> list[dict[str, Any]]:
    tdir = _find_cursor_transcript_dir(session_id)
    if tdir is None:
        return []
    sub_dir = tdir / "subagents"
    if not sub_dir.is_dir():
        return []
    subs: list[dict[str, Any]] = []
    for jf in sorted(sub_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
        sub_id = jf.stem
        if subagent_filter and subagent_filter.lower() not in sub_id.lower():
            continue
        turns = _parse_cursor_jsonl_file(jf)
        prompt = next((t["text"] for t in turns if t["role"] == "user"), "")
        result = next((t["text"] for t in reversed(turns) if t["role"] == "assistant"), "")
        item: dict[str, Any] = {
            "id": sub_id,
            "name": sub_id,
            "agent_type": "cursor-subagent",
            "status": "completed" if result else "unknown",
            "inner_turns": len(turns),
            "source": "cursor-transcript-subagent-jsonl",
        }
        if subagent_filter:
            item["prompt"] = prompt
            item["turns"] = turns
            item["result"] = result
        else:
            item["prompt_preview"] = prompt[:300]
            item["result_preview"] = result[:500]
        subs.append(item)
    return subs


def _read_cursor_session(
    session_id: str,
    *,
    turns_limit: int = 0,
    include_subagents: bool = False,
    subagent_filter: str | None = None,
) -> dict[str, Any]:
    # 1. Check ~/.cursor/projects/*/agent-transcripts/<session_id>/<session_id>.jsonl (Cursor CLI & Classic Cursor)
    tdir = _find_cursor_transcript_dir(session_id)
    subagents = _read_cursor_subagents_from_transcripts(session_id, subagent_filter=subagent_filter)

    if tdir is not None:
        main_jsonl = tdir / f"{session_id}.jsonl"
        if main_jsonl.is_file():
            turns = _parse_cursor_jsonl_file(main_jsonl)
            selected = turns[-turns_limit:] if turns_limit > 0 else turns
            latest_reply = next((t["text"] for t in reversed(turns) if t["role"] == "assistant"), "")
            return {
                "ok": True,
                "target": "cursor",
                "session_id": session_id,
                "source": "store:cursor-transcript-jsonl",
                "store_path": str(main_jsonl),
                "turn_count": len(turns),
                "latest_reply": latest_reply,
                "turns": selected,
                "subagent_count": len(subagents),
                "subagents": subagents if (include_subagents or subagent_filter) else [
                    {k: v for k, v in s.items() if k not in ("turns", "prompt", "result")}
                    for s in subagents
                ],
            }

    # 2. Check Cursor Desktop Molten SQLite index (~/Library/Application Support/Cursor/molten/molten-search-index.sqlite)
    db = cursor_molten_index_db()
    if db.is_file():
        try:
            con = _connect_ro(db)
            srow = con.execute(
                "SELECT id, session_id, title, updated_at, workspace FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if srow:
                internal_id, sid, title, updated_at, workspace = srow
                mrows = con.execute(
                    """
                    SELECT m.turn, m.idx, b.body
                    FROM messages m
                    JOIN bodies b ON b.rowid = m.id
                    WHERE m.session = ?
                    ORDER BY m.turn ASC, m.idx ASC
                    """,
                    (internal_id,),
                ).fetchall()
                con.close()

                # In Molten index, idx == 0 is the user prompt for that turn; idx > 0 are assistant output chunks
                turns: list[dict[str, Any]] = []
                by_turn: dict[int, list[tuple[int, str]]] = {}
                for turn_no, idx, body in mrows:
                    by_turn.setdefault(int(turn_no), []).append((int(idx), str(body or "").strip()))

                for turn_no in sorted(by_turn.keys()):
                    items = by_turn[turn_no]
                    user_texts = [txt for idx, txt in items if idx == 0 and txt]
                    asst_texts = [txt for idx, txt in items if idx > 0 and txt]
                    if user_texts:
                        turns.append({"role": "user", "text": "\n\n".join(user_texts)})
                    if asst_texts:
                        turns.append({"role": "assistant", "text": "\n\n".join(asst_texts)})

                selected = turns[-turns_limit:] if turns_limit > 0 else turns
                latest_reply = next((t["text"] for t in reversed(turns) if t["role"] == "assistant"), "")
                out: dict[str, Any] = {
                    "ok": True,
                    "target": "cursor",
                    "session_id": sid,
                    "source": "store:cursor-molten-sqlite",
                    "store_path": str(db),
                    "title": title or "",
                    "workspace": workspace or "",
                    "updated_at": _iso_from_ms(updated_at),
                    "turn_count": len(turns),
                    "latest_reply": latest_reply,
                    "turns": selected,
                    "subagent_count": len(subagents),
                    "subagents": subagents,
                }
                if not subagents:
                    out["subagent_note"] = (
                        "Cursor Molten local SQLite indexes main session turns; local subagent transcripts appear here "
                        "when written under ~/.cursor/projects/*/agent-transcripts/<session_id>/subagents/."
                    )
                return out
            con.close()
        except sqlite3.Error as exc:
            return {
                "ok": False,
                "error_class": "schema_unsupported",
                "error": f"Failed reading Cursor Molten SQLite index: {exc}",
                "hint": "Cursor's local SQLite schema may have changed; inspect store_path directly or pass --source ui.",
                "store_path": str(db),
            }

    return {
        "ok": False,
        "error": f"Cursor session '{session_id}' not found in agent-transcripts or molten-search-index.sqlite.",
        "hint": "Cursor Desktop's Molten search index syncs ~10-15s after a brand-new turn; retry shortly or pass --source ui.",
    }


def list_cursor_sessions(*, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    q = (query or "").lower().strip()

    db = cursor_molten_index_db()
    if db.is_file():
        try:
            con = _connect_ro(db)
            rows = con.execute(
                "SELECT session_id, title, updated_at, workspace FROM sessions ORDER BY updated_at DESC LIMIT ?",
                (max(limit * 4, 40),),
            ).fetchall()
            con.close()
            for sid, title, updated_at, workspace in rows:
                sid_s = str(sid)
                t_s = str(title or "")
                ws_s = str(workspace or "")
                if q and q not in sid_s.lower() and q not in t_s.lower() and q not in ws_s.lower():
                    continue
                seen.add(sid_s)
                item: dict[str, Any] = {
                    "target": "cursor",
                    "session_id": sid_s,
                    "updated_at": _iso_from_ms(updated_at),
                    "source": "cursor-molten-sqlite",
                }
                if t_s:
                    item["title"] = t_s
                if ws_s:
                    item["workspace"] = ws_s
                out.append(item)
                if len(out) >= limit:
                    return out
        except sqlite3.Error:
            pass

    # Also include recent ~/.cursor/projects/*/agent-transcripts/<sid>/<sid>.jsonl sessions
    proj = cursor_projects_dir()
    if proj.is_dir():
        files = sorted(proj.glob("*/agent-transcripts/*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for jf in files:
            if len(out) >= limit:
                break
            if jf.parent.name == "subagents":
                continue
            sid_s = jf.stem
            if sid_s in seen:
                continue
            proj_name = jf.parent.parent.parent.name
            if q and q not in sid_s.lower() and q not in proj_name.lower():
                continue
            sub_dir = jf.parent / "subagents"
            sub_cnt = len(list(sub_dir.glob("*.jsonl"))) if sub_dir.is_dir() else 0
            item = {
                "target": "cursor",
                "session_id": sid_s,
                "workspace": proj_name,
                "updated_at": _iso_from_sec(jf.stat().st_mtime),
                "source": "cursor-transcript-jsonl",
            }
            if sub_cnt:
                item["subagents"] = sub_cnt
            out.append(item)
            seen.add(sid_s)

    return out


# MARK: - Unified Facade

def list_native_sessions(*, target: str = "all", limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
    norm = target.lower()
    items: list[dict[str, Any]] = []
    if norm in ("all", "copilot", "vscode", "code"):
        items.extend(list_copilot_sessions(limit=limit, query=query))
    if norm in ("all", "cursor", "grok", "grok-build"):
        items.extend(list_cursor_sessions(limit=limit, query=query))
    items.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return items[:limit]


def read_native_session(
    *,
    target: str,
    session_id: str,
    turns_limit: int = 0,
    include_tools: bool = False,
    include_subagents: bool = False,
    subagent_filter: str | None = None,
) -> dict[str, Any]:
    norm = normalize_store_target(target)
    if norm == "copilot":
        return parse_copilot_events(
            session_id,
            turns_limit=turns_limit,
            include_tools=include_tools,
            include_subagents=include_subagents,
            subagent_filter=subagent_filter,
        )
    if norm == "cursor":
        return _read_cursor_session(
            session_id,
            turns_limit=turns_limit,
            include_subagents=include_subagents,
            subagent_filter=subagent_filter,
        )
    return {"ok": False, "error": f"Native session reading is not supported for target '{target}'."}


def resolve_native_session_id(
    *,
    target: str,
    prompt_needle: str | None = None,
    since_ts: float | None = None,
    chat_title: str | None = None,
) -> str | None:
    norm = normalize_store_target(target)
    if norm == "copilot":
        return resolve_copilot_session_id(prompt_needle=prompt_needle, since_ts=since_ts, chat_title=chat_title)
    if norm == "cursor":
        return resolve_cursor_session_id(prompt_needle=prompt_needle, since_ts=since_ts, chat_title=chat_title)
    return None


def _is_turn_fresh(
    snap: dict[str, Any],
    *,
    prompt_needle: str | None,
    before_store_turns: int | None,
) -> bool:
    """Guarantee we never return a stale prior turn from disk while the current turn is still flushing."""
    if not snap.get("ok"):
        return False
    turns = snap.get("turns") or []
    if not turns:
        return False
    errored = bool(snap.get("last_error"))
    if not errored and (turns[-1].get("role") != "assistant" or not str(turns[-1].get("text") or "").strip()):
        return False

    # A known baseline is authoritative: prompts like "continue" repeat, so text matching is not enough
    if before_store_turns is not None:
        return int(snap.get("turn_count") or len(turns)) > before_store_turns

    needle = (prompt_needle or "").strip()[:60]
    if not needle:
        return True
    for turn in reversed(turns):
        if turn.get("role") == "user":
            return needle in str(turn.get("text") or "")
    return False


def native_store_path(target: str, session_id: str | None) -> Path | None:
    """Return the live on-disk file backing a native session (used for watch-file activity & direct inspection)."""
    if not session_id:
        return None
    norm = normalize_store_target(target)
    if norm == "copilot":
        return _copilot_events_path(session_id)
    if norm == "cursor":
        tdir = _find_cursor_transcript_dir(session_id)
        if tdir is not None:
            jf = tdir / f"{session_id}.jsonl"
            if jf.is_file():
                return jf
        db = cursor_molten_index_db()
        if db.is_file():
            return db
    return None


def fetch_fresh_turn_from_store(
    *,
    target: str,
    session_id: str,
    prompt_needle: str | None = None,
    before_store_turns: int | None = None,
    before_subagent_ids: set[str] | None = None,
    sync_wait_sec: float | None = None,
) -> dict[str, Any]:
    """After DOM detects turn completion, immediately read the authoritative reply & subagent delta by session_id.

    Polls lightly up to `sync_wait_sec` (default 0.6s Copilot / 2.0s Cursor) to avoid long waits while
    enforcing the freshness gate so stale prior turns are never returned.
    """
    norm = normalize_store_target(target)
    budget = sync_wait_sec if sync_wait_sec is not None else (0.6 if norm == "copilot" else 2.0)
    deadline = time.monotonic() + max(0.0, budget)
    prev_subs = before_subagent_ids or set()

    while True:
        snap = read_native_session(
            target=norm,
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
        if _is_turn_fresh(snap, prompt_needle=prompt_needle, before_store_turns=before_store_turns):
            new_subs: list[dict[str, Any]] = []
            for s in snap.get("subagents") or []:
                sid = str(s.get("id") or "")
                if sid and sid not in prev_subs:
                    item: dict[str, Any] = {
                        "id": sid,
                        "name": s.get("name") or s.get("agent_type"),
                        "status": s.get("status"),
                    }
                    if s.get("agent_type") and s.get("agent_type") != item["name"]:
                        item["agent_type"] = s["agent_type"]
                    if s.get("tool_calls"):
                        item["tool_calls"] = s["tool_calls"]
                    new_subs.append(item)
            tail = (snap.get("turns") or [{}])[-1]
            return {
                "fresh": True,
                "reply": str(tail.get("text") or "") if tail.get("role") == "assistant" else "",
                "error": str(snap.get("last_error") or ""),
                "source": str(snap.get("source") or "store"),
                "store_path": snap.get("store_path"),
                "turn_count": int(snap.get("turn_count") or 0),
                "subagents_spawned": new_subs,
            }

        if time.monotonic() >= deadline:
            return {"fresh": False}
        time.sleep(0.25)
