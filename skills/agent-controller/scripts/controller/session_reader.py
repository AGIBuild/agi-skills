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


def grok_daemon_dir() -> Path:
    override = os.environ.get("GROK_DAEMON_DIR")
    return Path(override).expanduser() if override else _home() / ".grok" / "agent-host-daemon"


def cursor_projects_dir() -> Path:
    override = os.environ.get("CURSOR_PROJECTS_DIR")
    return Path(override).expanduser() if override else _home() / ".cursor" / "projects"


def cursor_project_roots() -> list[Path]:
    """Return project directories that store per-session Cursor/Grok agent-transcripts.

    When CURSOR_PROJECTS_DIR is explicitly overridden (e.g. in offline tests), only include
    GROK_DAEMON_DIR if explicitly set as well so tests stay isolated from real user data.
    """
    cur_override = os.environ.get("CURSOR_PROJECTS_DIR")
    grok_override = os.environ.get("GROK_DAEMON_DIR")
    roots: list[Path] = []
    if grok_override or not cur_override:
        roots.append(grok_daemon_dir() / "projects")
    roots.append(cursor_projects_dir())
    out: list[Path] = []
    seen: set[Path] = set()
    for r in roots:
        if r not in seen and r.is_dir():
            seen.add(r)
            out.append(r)
    return out


_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _is_safe_session_id(session_id: str | None) -> bool:
    return bool(session_id and _SAFE_SID_RE.match(session_id) and ".." not in session_id)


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
    if not _is_safe_session_id(session_id):
        return None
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


# MARK: - Cursor / Grok Build Native Session & Subagent Reader
# Supports:
#   1. Per-session real-time JSONL transcripts + subagents/*.jsonl under
#      ~/.grok/agent-host-daemon/projects/*/agent-transcripts/<sid>/ (Cursor Desktop / Grok Build)
#      and ~/.cursor/projects/*/agent-transcripts/<sid>/ (Cursor CLI & Classic Cursor)
#   2. Per-session daemon metadata & WAL (~/.grok/agent-host-daemon/sessions/<sid>/{meta.json,session.sqlite-wal})
#   3. Molten subagent-links.json + fallback molten-search-index.sqlite

def _read_grok_session_meta(session_id: str) -> dict[str, Any]:
    if not _is_safe_session_id(session_id):
        return {}
    if os.environ.get("CURSOR_PROJECTS_DIR") and not os.environ.get("GROK_DAEMON_DIR"):
        return {}
    p = grok_daemon_dir() / "sessions" / session_id / "meta.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_cursor_subagent_links() -> dict[str, dict[str, Any]]:
    """Read ~/Library/Application Support/Cursor/molten/subagent-links.json (sub_id -> {parentId, title})."""
    if os.environ.get("CURSOR_PROJECTS_DIR") and not os.environ.get("CURSOR_MOLTEN_DIR"):
        return {}
    p = cursor_molten_dir() / "subagent-links.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_molten_session_meta(session_id: str) -> dict[str, Any]:
    db = cursor_molten_index_db()
    if not db.is_file():
        return {}
    try:
        con = _connect_ro(db)
        row = con.execute(
            "SELECT title, workspace, updated_at FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        con.close()
        if row:
            return {"title": str(row[0] or ""), "workspace": str(row[1] or ""), "updated_at": _iso_from_ms(row[2])}
    except sqlite3.Error:
        pass
    return {}


def _iter_recent_cursor_transcripts(*, since_ts: float | None = None, limit: int = 30) -> list[tuple[float, Path]]:
    cutoff = (since_ts - 5.0) if since_ts else 0.0
    entries: list[tuple[float, Path]] = []
    for root in cursor_project_roots():
        try:
            for jf in root.glob("*/agent-transcripts/*/*.jsonl"):
                if jf.parent.name == "subagents" or jf.stem != jf.parent.name:
                    continue
                try:
                    mt = jf.stat().st_mtime
                except OSError:
                    continue
                if mt >= cutoff:
                    entries.append((mt, jf))
        except OSError:
            continue
    entries.sort(key=lambda pair: pair[0], reverse=True)
    return entries[:limit]


def resolve_cursor_session_id(
    *,
    prompt_needle: str | None = None,
    since_ts: float | None = None,
    chat_title: str | None = None,
) -> str | None:
    """Resolve native Cursor/Grok conversation_id / session_id.

    Checks per-session JSONL transcripts & daemon meta first (0ms lag), then Molten SQLite,
    molten.log, and read-cursors.json. Log/read-cursor guesses require since_ts.
    """
    needle = (prompt_needle or "").strip()[:80]
    needle_ws = " ".join(needle.split())

    # 1. Per-session JSONL transcripts (0ms latency for Grok Build & Cursor CLI)
    if needle:
        for _, jf in _iter_recent_cursor_transcripts(since_ts=since_ts, limit=15):
            turns, _ = _parse_cursor_jsonl_file(jf)
            for t in reversed(turns):
                if t.get("role") == "user":
                    utxt = str(t.get("text") or "")
                    if needle in utxt or (needle_ws and needle_ws in " ".join(utxt.split())):
                        return jf.stem
                    break

    # 2. Molten SQLite prompt match
    db = cursor_molten_index_db()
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

    # 3. molten/logs/molten.log: latest conversation_id written since this turn was submitted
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

    # 4. Fallback: latest active entry in molten/read-cursors.json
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

    # 5. Match title in daemon sessions/*/meta.json (0ms) then molten-search-index.sqlite
    if chat_title:
        clean_title = chat_title.removeprefix("Chat:").strip()
        low_title = clean_title.lower()
        if clean_title and low_title not in ("new agent", "new chat", ""):
            if not (os.environ.get("CURSOR_PROJECTS_DIR") and not os.environ.get("GROK_DAEMON_DIR")):
                sroot = grok_daemon_dir() / "sessions"
                if sroot.is_dir():
                    best: tuple[float, str] | None = None
                    try:
                        for mf in sroot.glob("*/meta.json"):
                            try:
                                meta = json.loads(mf.read_text(encoding="utf-8", errors="ignore"))
                            except (OSError, json.JSONDecodeError):
                                continue
                            t = str(meta.get("title") or "").strip().lower()
                            if t and (low_title == t or low_title in t or t in low_title):
                                upd = float(meta.get("updatedAtMs") or 0)
                                sid_val = str(meta.get("sessionId") or mf.parent.name)
                                if best is None or upd > best[0]:
                                    best = (upd, sid_val)
                    except OSError:
                        pass
                    if best:
                        return best[1]
            if db.is_file():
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
    if not _is_safe_session_id(session_id):
        return None
    for root in cursor_project_roots():
        for p in root.glob(f"*/agent-transcripts/{session_id}"):
            if p.is_dir():
                return p
    return None


def _parse_cursor_jsonl_file(
    jsonl_path: Path,
    *,
    include_tools: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    """Parse Cursor / Grok Build JSONL transcript into collapsed logical turns.

    Within each user->assistant exchange, keeps the final non-empty assistant text chunk
    (preventing pre-tool transitional bubbles from bloating output or displacing the final reply),
    while optionally attaching all tool_use calls when include_tools=True.
    Returns (turns, turn_ended_status).
    """
    turns: list[dict[str, Any]] = []
    cur_asst_text = ""
    cur_tools: list[dict[str, Any]] = []
    has_asst_chunk = False
    turn_ended_status: str | None = None

    def flush_assistant() -> None:
        nonlocal cur_asst_text, cur_tools, has_asst_chunk
        if not has_asst_chunk:
            return
        if cur_asst_text or (include_tools and cur_tools):
            entry: dict[str, Any] = {"role": "assistant", "text": cur_asst_text}
            if include_tools and cur_tools:
                entry["tools"] = list(cur_tools)
            turns.append(entry)
        cur_asst_text = ""
        cur_tools = []
        has_asst_chunk = False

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
                if ev.get("type") == "turn_ended" and ev.get("status"):
                    turn_ended_status = str(ev["status"])
                    continue
                role = ev.get("role")
                if role not in ("user", "assistant"):
                    continue
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                content = msg.get("content")
                text_parts: list[str] = []
                tool_uses: list[dict[str, Any]] = []
                if isinstance(content, str):
                    text_parts.append(content)
                elif isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        btype = blk.get("type")
                        if btype == "text" and blk.get("text"):
                            text_parts.append(str(blk["text"]))
                        elif btype == "tool_use":
                            t_input = blk.get("input")
                            tool_uses.append(
                                {
                                    "id": str(blk.get("id") or ""),
                                    "tool": str(blk.get("name") or ""),
                                    "args_preview": json.dumps(t_input, ensure_ascii=False)[:300] if t_input else "",
                                }
                            )
                text = "\n".join(text_parts).strip()
                if role == "user":
                    flush_assistant()
                    # Strip Cursor's injected <timestamp>...</timestamp> and <user_query> wrapper
                    m = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.DOTALL)
                    if m:
                        text = m.group(1).strip()
                    if text:
                        turns.append({"role": "user", "text": text})
                else:
                    has_asst_chunk = True
                    if text:
                        cur_asst_text = text
                    if tool_uses:
                        cur_tools.extend(tool_uses)
        flush_assistant()
    except OSError:
        pass
    return turns, turn_ended_status


def _read_cursor_subagents_from_transcripts(
    session_id: str,
    *,
    include_tools: bool = False,
    subagent_filter: str | None = None,
) -> list[dict[str, Any]]:
    tdir = _find_cursor_transcript_dir(session_id)
    if tdir is None:
        return []
    sub_dir = tdir / "subagents"
    if not sub_dir.is_dir():
        return []
    links = _read_cursor_subagent_links()
    subs: list[dict[str, Any]] = []
    for jf in sorted(sub_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
        sub_id = jf.stem
        link = links.get(sub_id) if isinstance(links.get(sub_id), dict) else {}
        link_title = str(link.get("title") or "").strip() if link.get("parentId") in (None, session_id) else ""
        display_name = link_title or sub_id
        if subagent_filter:
            fq = subagent_filter.lower()
            if fq not in sub_id.lower() and fq not in display_name.lower():
                continue
        turns, ended_status = _parse_cursor_jsonl_file(jf, include_tools=True)
        prompt = next((t["text"] for t in turns if t["role"] == "user"), "")
        result = next((t["text"] for t in reversed(turns) if t["role"] == "assistant"), "")
        all_tools = [tool for t in turns for tool in (t.get("tools") or [])]
        if ended_status == "success":
            status = "completed"
        elif ended_status:
            status = ended_status
        else:
            status = "completed" if result else "unknown"
        item: dict[str, Any] = {
            "id": sub_id,
            "name": display_name,
            "agent_type": "cursor-subagent",
            "status": status,
            "inner_turns": len(turns),
            "tool_calls": len(all_tools),
            "source": "cursor-transcript-subagent-jsonl",
        }
        if subagent_filter:
            item["prompt"] = prompt
            item["turns"] = [{k: v for k, v in t.items() if k != "tools"} for t in turns]
            item["result"] = result
            if include_tools and all_tools:
                item["tools"] = all_tools
        else:
            item["prompt_preview"] = prompt[:300]
            item["result_preview"] = result[:500]
            if include_tools and all_tools:
                item["tools"] = all_tools
        subs.append(item)
    return subs


def _read_cursor_session(
    session_id: str,
    *,
    turns_limit: int = 0,
    include_tools: bool = False,
    include_subagents: bool = False,
    subagent_filter: str | None = None,
) -> dict[str, Any]:
    if not _is_safe_session_id(session_id):
        return {"ok": False, "error": f"Invalid Cursor session_id '{session_id}'."}

    # 1. Check per-session JSONL transcripts first (~/.grok/agent-host-daemon/projects & ~/.cursor/projects)
    tdir = _find_cursor_transcript_dir(session_id)
    subagents = _read_cursor_subagents_from_transcripts(
        session_id,
        include_tools=include_tools,
        subagent_filter=subagent_filter,
    )

    if tdir is not None:
        main_jsonl = tdir / f"{session_id}.jsonl"
        if main_jsonl.is_file():
            turns, _ = _parse_cursor_jsonl_file(main_jsonl, include_tools=include_tools)
            selected = turns[-turns_limit:] if turns_limit > 0 else turns
            latest_reply = next((t["text"] for t in reversed(turns) if t["role"] == "assistant"), "")
            gmeta = _read_grok_session_meta(session_id)
            mmeta = _read_molten_session_meta(session_id) if not gmeta.get("title") else {}
            title = str(gmeta.get("title") or mmeta.get("title") or "")
            ws_paths = gmeta.get("workspacePaths")
            workspace = str(ws_paths[0]) if isinstance(ws_paths, list) and ws_paths else str(mmeta.get("workspace") or "")
            out_j: dict[str, Any] = {
                "ok": True,
                "target": "cursor",
                "session_id": session_id,
                "source": "store:cursor-transcript-jsonl",
                "store_path": str(main_jsonl),
                "title": title,
                "workspace": workspace,
                "updated_at": _iso_from_ms(gmeta.get("updatedAtMs")) or _iso_from_sec(main_jsonl.stat().st_mtime),
                "turn_count": len(turns),
                "latest_reply": latest_reply,
                "turns": selected,
                "subagent_count": len(subagents),
                "subagents": subagents if (include_subagents or subagent_filter) else [
                    {k: v for k, v in s.items() if k not in ("turns", "prompt", "result")}
                    for s in subagents
                ],
            }
            return out_j

    # 2. Fallback: Cursor Desktop Molten SQLite search index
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

                # In Molten index, idx == 0 is the user prompt; idx > 0 are incremental assistant chunks.
                # Keep only the final non-empty idx > 0 chunk per turn so pre-tool commentary never bloats replies.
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
                        turns.append({"role": "assistant", "text": asst_texts[-1]})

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
                        "No local subagent JSONL transcripts found for this session under "
                        "~/.grok/agent-host-daemon/projects/*/agent-transcripts/<session_id>/subagents/ "
                        "or ~/.cursor/projects/*/agent-transcripts/<session_id>/subagents/."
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
        "hint": "Wait a moment for the first turn to flush to disk or pass --source ui.",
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
                tdir = _find_cursor_transcript_dir(sid_s)
                sub_dir = (tdir / "subagents") if tdir else None
                sub_cnt = len(list(sub_dir.glob("*.jsonl"))) if (sub_dir and sub_dir.is_dir()) else 0
                item: dict[str, Any] = {
                    "target": "cursor",
                    "session_id": sid_s,
                    "updated_at": _iso_from_ms(updated_at),
                    "source": "cursor-transcript-jsonl" if (tdir and (tdir / f"{sid_s}.jsonl").is_file()) else "cursor-molten-sqlite",
                }
                if t_s:
                    item["title"] = t_s
                if ws_s:
                    item["workspace"] = ws_s
                if sub_cnt:
                    item["subagents"] = sub_cnt
                out.append(item)
                if len(out) >= limit:
                    return out
        except sqlite3.Error:
            pass

    # Also include recent per-session JSONL transcripts across Grok Build & Cursor CLI roots
    for mtime, jf in _iter_recent_cursor_transcripts(limit=max(limit * 4, 40)):
        if len(out) >= limit:
            break
        sid_s = jf.stem
        if sid_s in seen:
            continue
        proj_name = jf.parent.parent.parent.name
        gmeta = _read_grok_session_meta(sid_s)
        title = str(gmeta.get("title") or "")
        if q and q not in sid_s.lower() and q not in proj_name.lower() and q not in title.lower():
            continue
        sub_dir = jf.parent / "subagents"
        sub_cnt = len(list(sub_dir.glob("*.jsonl"))) if sub_dir.is_dir() else 0
        item = {
            "target": "cursor",
            "session_id": sid_s,
            "workspace": proj_name,
            "updated_at": _iso_from_sec(mtime),
            "source": "cursor-transcript-jsonl",
        }
        if title:
            item["title"] = title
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
            include_tools=include_tools,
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


def _normalize_alnum(text: str) -> str:
    """Strip Markdown punctuation & whitespace so flattened DOM text matches rich Markdown store text."""
    return re.sub(r"[\W_]+", "", text.lower())


def store_covers_dom_reply(store_reply: str, dom_reply: str) -> bool:
    """Verify the store reply has caught up to the DOM reply (prevents lagging transitional bubbles
    from overwriting a complete DOM reply, while still accepting richer/longer store Markdown when DOM truncated)."""
    dom_norm = _normalize_alnum(dom_reply)
    if not dom_norm:
        return True
    store_norm = _normalize_alnum(store_reply)
    if not store_norm:
        return False
    tail = dom_norm[-120:] if len(dom_norm) > 120 else dom_norm
    return tail in store_norm


def _is_turn_fresh(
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
    if not errored and (turns[-1].get("role") != "assistant" or not str(turns[-1].get("text") or "").strip()):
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


def native_store_path(target: str, session_id: str | None) -> Path | None:
    """Return the primary on-disk store backing a native session (for direct inspection / store_path reporting)."""
    if not _is_safe_session_id(session_id):
        return None
    assert session_id is not None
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


def native_watch_path(target: str, session_id: str | None) -> Path | None:
    """Return a strictly per-session exclusive file for --watch-file liveness tracking.

    NEVER returns shared multi-session databases like molten-search-index.sqlite, whose unrelated
    background writes would falsely reset stall_timeout.
    """
    if not _is_safe_session_id(session_id):
        return None
    assert session_id is not None
    norm = normalize_store_target(target)
    if norm == "copilot":
        return _copilot_events_path(session_id)
    if norm == "cursor":
        # Prefer Grok Build's live per-session WAL/SQLite (updated on every tool step during active turns)
        if not (os.environ.get("CURSOR_PROJECTS_DIR") and not os.environ.get("GROK_DAEMON_DIR")):
            sdir = grok_daemon_dir() / "sessions" / session_id
            for fname in ("session.sqlite-wal", "session.sqlite", "meta.json"):
                cand = sdir / fname
                if cand.is_file():
                    return cand
        tdir = _find_cursor_transcript_dir(session_id)
        if tdir is not None:
            jf = tdir / f"{session_id}.jsonl"
            if jf.is_file():
                return jf
    return None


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
    """After DOM detects turn completion, read the authoritative reply & subagent delta by session_id.

    Polls lightly up to `sync_wait_sec` (default 0.6s Copilot / 2.0s Cursor) while enforcing both
    turn freshness and DOM-vs-store completeness so stale transitional bubbles never overwrite DOM.
    """
    norm = normalize_store_target(target)
    budget = sync_wait_sec if sync_wait_sec is not None else (0.6 if norm == "copilot" else 2.0)
    deadline = time.monotonic() + max(0.0, budget)
    prev_subs = before_subagent_ids or set()
    saw_incomplete_store = False
    last_store_path: str | None = None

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
            tail = (snap.get("turns") or [{}])[-1]
            store_reply = str(tail.get("text") or "") if tail.get("role") == "assistant" else ""
            err_text = str(snap.get("last_error") or "")
            if not err_text and dom_reply and not store_covers_dom_reply(store_reply, dom_reply):
                saw_incomplete_store = True
                last_store_path = snap.get("store_path")
            else:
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
