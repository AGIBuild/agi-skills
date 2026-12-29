"""Cursor / Grok Build native store adapter using a Chain of Responsibility across storage tiers.

Storage backends:
  1. GrokDaemonSqliteBackend   — per-session session.sqlite + meta.json (~8ms early bind & exclusive WAL watch)
  2. CursorTranscriptBackend   — per-session JSONL transcripts + subagents/*.jsonl + subagent-links.json (0ms)
  3. MoltenSqliteBackend       — shared molten-search-index.sqlite fallback (never used for --watch-file)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .base import (
    NativeStoreAdapter,
    home_dir,
    is_safe_session_id,
    iso_from_ms,
    iso_from_sec,
    open_ro_sqlite,
    workspace_matches,
)


def cursor_molten_dir() -> Path:
    override = os.environ.get("CURSOR_MOLTEN_DIR")
    return Path(override).expanduser() if override else home_dir() / "Library" / "Application Support" / "Cursor" / "molten"


def cursor_molten_index_db() -> Path:
    return cursor_molten_dir() / "molten-search-index.sqlite"


def grok_daemon_dir() -> Path:
    override = os.environ.get("GROK_DAEMON_DIR")
    return Path(override).expanduser() if override else home_dir() / ".grok" / "agent-host-daemon"


def cursor_projects_dir() -> Path:
    override = os.environ.get("CURSOR_PROJECTS_DIR")
    return Path(override).expanduser() if override else home_dir() / ".cursor" / "projects"


def cursor_chats_dir() -> Path:
    return home_dir() / ".cursor" / "chats"


def cursor_state_vscdb() -> Path:
    return home_dir() / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb"


def grok_daemon_enabled() -> bool:
    """Honor test isolation: skip real ~/.grok/agent-host-daemon when CURSOR_PROJECTS_DIR is overridden alone."""
    return not (os.environ.get("CURSOR_PROJECTS_DIR") and not os.environ.get("GROK_DAEMON_DIR"))


def cursor_project_roots() -> list[Path]:
    """Return project directories holding per-session Cursor/Grok agent-transcripts."""
    cur_override = os.environ.get("CURSOR_PROJECTS_DIR")
    grok_override = os.environ.get("GROK_DAEMON_DIR")
    roots: list[Path] = []
    if grok_override or not cur_override:
        roots.append(grok_daemon_dir() / "projects")
    roots.append(cursor_projects_dir())
    out: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if root not in seen and root.is_dir():
            seen.add(root)
            out.append(root)
    return out


def strip_cursor_user_wrapper(text: str) -> str:
    match = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.DOTALL)
    return match.group(1).strip() if match else text.strip()


def read_subagent_links() -> dict[str, dict[str, Any]]:
    if os.environ.get("CURSOR_PROJECTS_DIR") and not os.environ.get("CURSOR_MOLTEN_DIR"):
        return {}
    path = cursor_molten_dir() / "subagent-links.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


class CursorStorageBackend(ABC):
    """One storage tier in Cursor's Chain of Responsibility."""

    @abstractmethod
    def resolve_by_prompt(
        self,
        *,
        needle: str,
        needle_ws: str,
        since_ts: float | None,
        workspace_name: str | None,
    ) -> str | None:
        raise NotImplementedError

    def resolve_by_title(self, *, clean_title: str, workspace_name: str | None) -> str | None:
        return None

    @abstractmethod
    def read_session(
        self,
        session_id: str,
        *,
        turns_limit: int,
        include_tools: bool,
        include_subagents: bool,
        subagent_filter: str | None,
        subagents: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        raise NotImplementedError


class GrokDaemonSqliteBackend(CursorStorageBackend):
    """Tier 0: per-session ~/.grok/agent-host-daemon/sessions/<id>/{meta.json,session.sqlite,session.sqlite-wal}."""

    @staticmethod
    def read_meta(session_id: str) -> dict[str, Any]:
        if not is_safe_session_id(session_id) or not grok_daemon_enabled():
            return {}
        path = grok_daemon_dir() / "sessions" / session_id / "meta.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def read_sqlite_info(session_id: str) -> dict[str, Any]:
        """Read plain-JSON metadata and Turn 0 prompt (~8ms write latency after submit)."""
        if not is_safe_session_id(session_id) or not grok_daemon_enabled():
            return {}
        db = grok_daemon_dir() / "sessions" / session_id / "session.sqlite"
        if not db.is_file():
            return {}
        info: dict[str, Any] = {}
        try:
            with open_ro_sqlite(db) as con:
                for key, raw in con.execute(
                    "SELECT key, value FROM ItemTable WHERE key IN ('agentHost:sessionManifest', 'agentHost:listingProjection')"
                ).fetchall():
                    try:
                        txt = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
                        obj = json.loads(txt)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if key == "agentHost:sessionManifest" and obj.get("createdAtMs"):
                        info["createdAtMs"] = obj["createdAtMs"]
                    elif key == "agentHost:listingProjection":
                        if obj.get("title"):
                            info["title"] = str(obj["title"]).strip()
                        if obj.get("updatedAtMs"):
                            info["updatedAtMs"] = obj["updatedAtMs"]

                prow = con.execute(
                    "SELECT value FROM cursorDiskKV WHERE key = ?",
                    ("agentHost:prompt:000000000000",),
                ).fetchone()
                if prow and isinstance(prow[0], (bytes, bytearray)) and len(prow[0]) == 32:
                    brow = con.execute(
                        "SELECT value FROM cursorDiskKV WHERE key = ?",
                        (f"agentKv:blob:{bytes(prow[0]).hex()}",),
                    ).fetchone()
                    if brow and brow[0]:
                        raw_b = brow[0]
                        btxt = raw_b.decode("utf-8", errors="ignore") if isinstance(raw_b, (bytes, bytearray)) else str(raw_b)
                        try:
                            msg = json.loads(btxt)
                        except ValueError:
                            msg = None
                        if isinstance(msg, dict):
                            content = msg.get("content")
                            parts: list[str] = []
                            if isinstance(content, str):
                                parts.append(content)
                            elif isinstance(content, list):
                                for blk in content:
                                    if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                        parts.append(str(blk["text"]))
                            if parts:
                                info["first_prompt"] = strip_cursor_user_wrapper("\n".join(parts))
        except sqlite3.Error:
            return {}
        return info

    @staticmethod
    def iter_recent_session_dirs(*, since_ts: float | None = None, limit: int = 20) -> list[tuple[float, Path]]:
        if not grok_daemon_enabled():
            return []
        sroot = grok_daemon_dir() / "sessions"
        if not sroot.is_dir():
            return []
        cutoff = (since_ts - 5.0) if since_ts else 0.0
        entries: list[tuple[float, Path]] = []
        try:
            for child in sroot.iterdir():
                if not child.is_dir() or not is_safe_session_id(child.name):
                    continue
                mt = 0.0
                for fname in ("session.sqlite-wal", "session.sqlite", "meta.json"):
                    try:
                        st = (child / fname).stat()
                        if st.st_mtime > mt:
                            mt = st.st_mtime
                    except OSError:
                        continue
                if mt >= cutoff:
                    entries.append((mt, child))
        except OSError:
            return []
        entries.sort(key=lambda pair: pair[0], reverse=True)
        return entries[:limit]

    @staticmethod
    def primary_store_path(session_id: str) -> Path | None:
        if not grok_daemon_enabled():
            return None
        sdir = grok_daemon_dir() / "sessions" / session_id
        for fname in ("session.sqlite", "meta.json"):
            cand = sdir / fname
            if cand.is_file():
                return cand
        return None

    @staticmethod
    def exclusive_watch_path(session_id: str) -> Path | None:
        if not grok_daemon_enabled():
            return None
        sdir = grok_daemon_dir() / "sessions" / session_id
        for fname in ("session.sqlite-wal", "session.sqlite", "meta.json"):
            cand = sdir / fname
            if cand.is_file():
                return cand
        return None

    def resolve_by_prompt(
        self,
        *,
        needle: str,
        needle_ws: str,
        since_ts: float | None,
        workspace_name: str | None,
    ) -> str | None:
        for _, sdir in self.iter_recent_session_dirs(since_ts=since_ts, limit=20):
            sid = sdir.name
            meta = self.read_meta(sid)
            if workspace_name and meta.get("workspacePaths") and not workspace_matches(meta.get("workspacePaths"), workspace_name):
                continue
            sinfo = self.read_sqlite_info(sid)
            if since_ts:
                created_ms = sinfo.get("createdAtMs") or meta.get("createdAtMs")
                updated_ms = sinfo.get("updatedAtMs") or meta.get("updatedAtMs")
                best_ms = max(float(created_ms or 0), float(updated_ms or 0))
                if best_ms and (best_ms / 1000.0) < since_ts - 5.0:
                    continue
            first_prompt = str(sinfo.get("first_prompt") or "")
            if first_prompt and (needle in first_prompt or (needle_ws and needle_ws in " ".join(first_prompt.split()))):
                return sid
        return None

    def resolve_by_title(self, *, clean_title: str, workspace_name: str | None) -> str | None:
        if not grok_daemon_enabled():
            return None
        sroot = grok_daemon_dir() / "sessions"
        if not sroot.is_dir():
            return None
        low_title = clean_title.lower()
        best: tuple[float, str] | None = None
        try:
            for mf in sroot.glob("*/meta.json"):
                try:
                    meta = json.loads(mf.read_text(encoding="utf-8", errors="ignore"))
                except (OSError, json.JSONDecodeError):
                    continue
                if workspace_name and meta.get("workspacePaths") and not workspace_matches(meta.get("workspacePaths"), workspace_name):
                    continue
                title = str(meta.get("title") or "").strip().lower()
                if title and (low_title == title or low_title in title or title in low_title):
                    upd = float(meta.get("updatedAtMs") or 0)
                    sid_val = str(meta.get("sessionId") or mf.parent.name)
                    if best is None or upd > best[0]:
                        best = (upd, sid_val)
        except OSError:
            pass
        return best[1] if best else None

    def read_session(
        self,
        session_id: str,
        *,
        turns_limit: int,
        include_tools: bool,
        include_subagents: bool,
        subagent_filter: str | None,
        subagents: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        gmeta = self.read_meta(session_id)
        sinfo = self.read_sqlite_info(session_id)
        if not (gmeta or sinfo):
            return None
        title = str(sinfo.get("title") or gmeta.get("title") or "")
        ws_paths = gmeta.get("workspacePaths")
        workspace = str(ws_paths[0]) if isinstance(ws_paths, list) and ws_paths else ""
        turns_early: list[dict[str, Any]] = []
        if sinfo.get("first_prompt"):
            turns_early.append({"role": "user", "text": str(sinfo["first_prompt"])})
        selected_early = turns_early[-turns_limit:] if turns_limit > 0 else turns_early
        sfile = grok_daemon_dir() / "sessions" / session_id / "session.sqlite"
        return {
            "ok": True,
            "target": "cursor",
            "session_id": session_id,
            "source": "store:cursor-daemon-sqlite",
            "store_path": str(sfile) if sfile.is_file() else str(grok_daemon_dir() / "sessions" / session_id / "meta.json"),
            "title": title,
            "workspace": workspace,
            "updated_at": iso_from_ms(sinfo.get("updatedAtMs") or gmeta.get("updatedAtMs")),
            "turn_count": len(turns_early),
            "latest_reply": "",
            "turns": selected_early,
            "subagent_count": len(subagents),
            "subagents": subagents,
        }


class CursorTranscriptBackend(CursorStorageBackend):
    """Tier 1: per-session JSONL transcripts + subagents/*.jsonl."""

    def __init__(self, daemon_backend: GrokDaemonSqliteBackend, molten_backend: MoltenSqliteBackend) -> None:
        self._daemon = daemon_backend
        self._molten = molten_backend

    @staticmethod
    def find_transcript_dir(session_id: str) -> Path | None:
        if not is_safe_session_id(session_id):
            return None
        for root in cursor_project_roots():
            for path in root.glob(f"*/agent-transcripts/{session_id}"):
                if path.is_dir():
                    return path
        return None

    @staticmethod
    def iter_recent_transcripts(*, since_ts: float | None = None, limit: int = 30) -> list[tuple[float, Path]]:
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

    @staticmethod
    def parse_jsonl_file(jsonl_path: Path, *, include_tools: bool = False) -> tuple[list[dict[str, Any]], str | None]:
        """Parse Cursor / Grok Build JSONL transcript into collapsed logical turns."""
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
                        text = strip_cursor_user_wrapper(text)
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

    def read_subagents(
        self,
        session_id: str,
        *,
        include_tools: bool = False,
        subagent_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        tdir = self.find_transcript_dir(session_id)
        if tdir is None:
            return []
        sub_dir = tdir / "subagents"
        if not sub_dir.is_dir():
            return []
        links = read_subagent_links()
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
            turns, ended_status = self.parse_jsonl_file(jf, include_tools=True)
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

    def resolve_by_prompt(
        self,
        *,
        needle: str,
        needle_ws: str,
        since_ts: float | None,
        workspace_name: str | None,
    ) -> str | None:
        for _, jf in self.iter_recent_transcripts(since_ts=since_ts, limit=15):
            if workspace_name:
                meta = self._daemon.read_meta(jf.stem)
                ws_cand = meta.get("workspacePaths") or jf.parent.parent.parent.name
                if not workspace_matches(ws_cand, workspace_name):
                    continue
            turns, _ = self.parse_jsonl_file(jf)
            for turn in reversed(turns):
                if turn.get("role") == "user":
                    utxt = str(turn.get("text") or "")
                    if needle in utxt or (needle_ws and needle_ws in " ".join(utxt.split())):
                        return jf.stem
                    break
        return None

    def read_session(
        self,
        session_id: str,
        *,
        turns_limit: int,
        include_tools: bool,
        include_subagents: bool,
        subagent_filter: str | None,
        subagents: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        tdir = self.find_transcript_dir(session_id)
        if tdir is None:
            return None
        main_jsonl = tdir / f"{session_id}.jsonl"
        if not main_jsonl.is_file():
            return None
        turns, _ = self.parse_jsonl_file(main_jsonl, include_tools=include_tools)
        selected = turns[-turns_limit:] if turns_limit > 0 else turns
        latest_reply = next((t["text"] for t in reversed(turns) if t["role"] == "assistant"), "")
        gmeta = self._daemon.read_meta(session_id)
        mmeta = self._molten.read_meta(session_id) if not gmeta.get("title") else {}
        title = str(gmeta.get("title") or mmeta.get("title") or "")
        ws_paths = gmeta.get("workspacePaths")
        workspace = str(ws_paths[0]) if isinstance(ws_paths, list) and ws_paths else str(mmeta.get("workspace") or "")
        return {
            "ok": True,
            "target": "cursor",
            "session_id": session_id,
            "source": "store:cursor-transcript-jsonl",
            "store_path": str(main_jsonl),
            "title": title,
            "workspace": workspace,
            "updated_at": iso_from_ms(gmeta.get("updatedAtMs")) or iso_from_sec(main_jsonl.stat().st_mtime),
            "turn_count": len(turns),
            "latest_reply": latest_reply,
            "turns": selected,
            "subagent_count": len(subagents),
            "subagents": subagents if (include_subagents or subagent_filter) else [
                {k: v for k, v in s.items() if k not in ("turns", "prompt", "result")}
                for s in subagents
            ],
        }


class MoltenSqliteBackend(CursorStorageBackend):
    """Tier 2 fallback: shared molten-search-index.sqlite (never returned as --watch-file)."""

    @staticmethod
    def read_meta(session_id: str) -> dict[str, Any]:
        db = cursor_molten_index_db()
        if not db.is_file():
            return {}
        try:
            with open_ro_sqlite(db) as con:
                row = con.execute(
                    "SELECT title, workspace, updated_at FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            if row:
                return {"title": str(row[0] or ""), "workspace": str(row[1] or ""), "updated_at": iso_from_ms(row[2])}
        except sqlite3.Error:
            pass
        return {}

    def resolve_by_prompt(
        self,
        *,
        needle: str,
        needle_ws: str,
        since_ts: float | None,
        workspace_name: str | None,
    ) -> str | None:
        db = cursor_molten_index_db()
        if not db.is_file():
            return None
        try:
            with open_ro_sqlite(db) as con:
                rows = con.execute(
                    """
                    SELECT s.session_id, s.workspace
                    FROM bodies b
                    JOIN messages m ON m.id = b.rowid
                    JOIN sessions s ON s.id = m.session
                    WHERE b.body LIKE ? AND m.idx = 0 AND s.updated_at >= ?
                    ORDER BY s.updated_at DESC
                    LIMIT 10
                    """,
                    (f"{needle}%", int((since_ts - 5.0) * 1000) if since_ts else 0),
                ).fetchall()
            for sid_val, ws_val in rows:
                if not sid_val:
                    continue
                if workspace_name and ws_val and not workspace_matches(str(ws_val), workspace_name):
                    continue
                return str(sid_val)
        except sqlite3.Error:
            pass
        return None

    def resolve_by_title(self, *, clean_title: str, workspace_name: str | None) -> str | None:
        db = cursor_molten_index_db()
        if not db.is_file():
            return None
        try:
            with open_ro_sqlite(db) as con:
                rows = con.execute(
                    "SELECT session_id, workspace FROM sessions WHERE title LIKE ? ORDER BY updated_at DESC LIMIT 10",
                    (f"%{clean_title}%",),
                ).fetchall()
            for sid_val, ws_val in rows:
                if not sid_val:
                    continue
                if workspace_name and ws_val and not workspace_matches(str(ws_val), workspace_name):
                    continue
                return str(sid_val)
        except sqlite3.Error:
            pass
        return None

    def read_session(
        self,
        session_id: str,
        *,
        turns_limit: int,
        include_tools: bool,
        include_subagents: bool,
        subagent_filter: str | None,
        subagents: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        db = cursor_molten_index_db()
        if not db.is_file():
            return None
        try:
            with open_ro_sqlite(db) as con:
                srow = con.execute(
                    "SELECT id, session_id, title, updated_at, workspace FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if not srow:
                    return None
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
                "updated_at": iso_from_ms(updated_at),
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
        except sqlite3.Error as exc:
            return {
                "ok": False,
                "error_class": "schema_unsupported",
                "error": f"Failed reading Cursor Molten SQLite index: {exc}",
                "hint": "Cursor's local SQLite schema may have changed; inspect store_path directly or pass --source ui.",
                "store_path": str(db),
            }


class CursorStoreAdapter(NativeStoreAdapter):
    """Native store adapter for Cursor Desktop (Grok Build / Molten) and Cursor CLI."""

    key = "cursor"
    aliases = ("grok", "grok-build")
    default_sync_wait_sec = 2.0

    def __init__(self) -> None:
        self.daemon = GrokDaemonSqliteBackend()
        self.molten = MoltenSqliteBackend()
        self.transcript = CursorTranscriptBackend(self.daemon, self.molten)
        self._resolve_chain: tuple[CursorStorageBackend, ...] = (self.daemon, self.transcript, self.molten)
        self._read_chain: tuple[CursorStorageBackend, ...] = (self.transcript, self.molten, self.daemon)

    def store_path(self, session_id: str) -> Path | None:
        if not is_safe_session_id(session_id):
            return None
        tdir = self.transcript.find_transcript_dir(session_id)
        if tdir is not None:
            jf = tdir / f"{session_id}.jsonl"
            if jf.is_file():
                return jf
        daemon_path = self.daemon.primary_store_path(session_id)
        if daemon_path is not None:
            return daemon_path
        db = cursor_molten_index_db()
        return db if db.is_file() else None

    def watch_path(self, session_id: str) -> Path | None:
        """Return strictly per-session exclusive file for --watch-file (never shared Molten SQLite).

        Prefers actively written live files: Grok WAL -> JSONL transcript -> daemon SQLite -> meta.json.
        """
        if not is_safe_session_id(session_id):
            return None
        if grok_daemon_enabled():
            wal = grok_daemon_dir() / "sessions" / session_id / "session.sqlite-wal"
            if wal.is_file():
                return wal
        tdir = self.transcript.find_transcript_dir(session_id)
        if tdir is not None:
            jf = tdir / f"{session_id}.jsonl"
            if jf.is_file():
                return jf
        return self.daemon.exclusive_watch_path(session_id)

    def resolve_session_id(
        self,
        *,
        prompt_needle: str | None = None,
        since_ts: float | None = None,
        chat_title: str | None = None,
        workspace_name: str | None = None,
    ) -> str | None:
        needle = (prompt_needle or "").strip()[:80]
        needle_ws = " ".join(needle.split())
        if needle:
            for backend in self._resolve_chain:
                found = backend.resolve_by_prompt(
                    needle=needle,
                    needle_ws=needle_ws,
                    since_ts=since_ts,
                    workspace_name=workspace_name,
                )
                if found:
                    return found
            return None

        if chat_title:
            clean_title = chat_title.removeprefix("Chat:").strip()
            if clean_title and clean_title.lower() not in ("new agent", "new chat", ""):
                for backend in (self.daemon, self.molten):
                    found = backend.resolve_by_title(clean_title=clean_title, workspace_name=workspace_name)
                    if found:
                        return found
        return None

    def read_session(
        self,
        session_id: str,
        *,
        turns_limit: int = 0,
        include_tools: bool = False,
        include_subagents: bool = False,
        subagent_filter: str | None = None,
    ) -> dict[str, Any]:
        if not is_safe_session_id(session_id):
            return {"ok": False, "error": f"Invalid Cursor session_id '{session_id}'."}

        subagents = self.transcript.read_subagents(
            session_id,
            include_tools=include_tools,
            subagent_filter=subagent_filter,
        )
        deferred_error: dict[str, Any] | None = None
        for backend in self._read_chain:
            res = backend.read_session(
                session_id,
                turns_limit=turns_limit,
                include_tools=include_tools,
                include_subagents=include_subagents,
                subagent_filter=subagent_filter,
                subagents=subagents,
            )
            if res is None:
                continue
            if res.get("ok"):
                return res
            if deferred_error is None:
                deferred_error = res

        if deferred_error is not None:
            return deferred_error

        return {
            "ok": False,
            "error": f"Cursor session '{session_id}' not found in agent-transcripts or molten-search-index.sqlite.",
            "hint": "Wait a moment for the first turn to flush to disk or pass --source ui.",
        }

    def resolve_locator(self, session_id: str) -> dict[str, Any]:
        if not is_safe_session_id(session_id):
            return {}
        gmeta = self.daemon.read_meta(session_id)
        sinfo = self.daemon.read_sqlite_info(session_id)
        mmeta = self.molten.read_meta(session_id) if not (sinfo.get("title") or gmeta.get("title")) else {}

        title = str(sinfo.get("title") or gmeta.get("title") or mmeta.get("title") or "").strip()
        ws_paths = gmeta.get("workspacePaths")
        ws_full = str(ws_paths[0]) if isinstance(ws_paths, list) and ws_paths else str(mmeta.get("workspace") or "")
        ws_name = Path(ws_full).name if ws_full else ""

        rank: int | None = None
        dup_count = 1
        if title and grok_daemon_enabled():
            low_title = title.lower()
            sroot = grok_daemon_dir() / "sessions"
            if sroot.is_dir():
                peers: list[tuple[float, str]] = []
                try:
                    for mf in sroot.glob("*/meta.json"):
                        try:
                            meta = json.loads(mf.read_text(encoding="utf-8", errors="ignore"))
                        except (OSError, json.JSONDecodeError):
                            continue
                        if not isinstance(meta, dict) or meta.get("isArchived"):
                            continue
                        psid = str(meta.get("sessionId") or mf.parent.name)
                        if ws_name and meta.get("workspacePaths") and not workspace_matches(meta.get("workspacePaths"), ws_name):
                            continue
                        pt = str(meta.get("title") or "").strip()
                        if psid == session_id and not pt:
                            pt = title
                        if pt.lower() != low_title:
                            continue
                        upd = float(meta.get("updatedAtMs") or 0)
                        if psid == session_id and sinfo.get("updatedAtMs"):
                            upd = max(upd, float(sinfo["updatedAtMs"]))
                        peers.append((upd, psid))
                except OSError:
                    peers = []
                if peers:
                    peers.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
                    dup_count = len(peers)
                    for idx, (_, psid) in enumerate(peers):
                        if psid == session_id:
                            rank = idx
                            break

        return {
            "title": title,
            "workspace": ws_full,
            "workspace_name": ws_name,
            "rank": rank,
            "duplicate_count": dup_count,
        }

    def list_sessions(self, *, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        q = (query or "").lower().strip()

        db = cursor_molten_index_db()
        if db.is_file():
            try:
                with open_ro_sqlite(db) as con:
                    rows = con.execute(
                        "SELECT session_id, title, updated_at, workspace FROM sessions ORDER BY updated_at DESC LIMIT ?",
                        (max(limit * 4, 40),),
                    ).fetchall()
                for sid, title, updated_at, workspace in rows:
                    sid_s = str(sid)
                    t_s = str(title or "")
                    ws_s = str(workspace or "")
                    if q and q not in sid_s.lower() and q not in t_s.lower() and q not in ws_s.lower():
                        continue
                    seen.add(sid_s)
                    tdir = self.transcript.find_transcript_dir(sid_s)
                    sub_dir = (tdir / "subagents") if tdir else None
                    sub_cnt = len(list(sub_dir.glob("*.jsonl"))) if (sub_dir and sub_dir.is_dir()) else 0
                    item: dict[str, Any] = {
                        "target": "cursor",
                        "session_id": sid_s,
                        "updated_at": iso_from_ms(updated_at),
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

        for mtime, jf in self.transcript.iter_recent_transcripts(limit=max(limit * 4, 40)):
            if len(out) >= limit:
                break
            sid_s = jf.stem
            if sid_s in seen:
                continue
            proj_name = jf.parent.parent.parent.name
            gmeta = self.daemon.read_meta(sid_s)
            title = str(gmeta.get("title") or "")
            if q and q not in sid_s.lower() and q not in proj_name.lower() and q not in title.lower():
                continue
            sub_dir = jf.parent / "subagents"
            sub_cnt = len(list(sub_dir.glob("*.jsonl"))) if sub_dir.is_dir() else 0
            item = {
                "target": "cursor",
                "session_id": sid_s,
                "workspace": proj_name,
                "updated_at": iso_from_sec(mtime),
                "source": "cursor-transcript-jsonl",
            }
            if title:
                item["title"] = title
            if sub_cnt:
                item["subagents"] = sub_cnt
            out.append(item)
            seen.add(sid_s)

        return out
