"""Persistent session registry, circuit-breaker enforcement, JSONL ledger, and GC."""

from __future__ import annotations

import datetime
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from .models import cache_dir, utc_now_iso


def sessions_root() -> Path:
    root = cache_dir() / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    return root


def session_dir(session_id: str) -> Path:
    return sessions_root() / session_id


def state_path(session_id: str) -> Path:
    return session_dir(session_id) / "state.json"


def create_session(record: dict[str, Any]) -> dict[str, Any]:
    sid = record.get("session") or f"sess-{uuid.uuid4().hex[:10]}"
    now = utc_now_iso()
    record = dict(record)
    record["session"] = sid
    record.setdefault("status", "active")
    record.setdefault("turns_completed", 0)
    record.setdefault("created_at", now)
    record["updated_at"] = now

    sdir = session_dir(sid)
    sdir.mkdir(parents=True, exist_ok=True)
    save_session(record)
    return record


def save_session(record: dict[str, Any]) -> None:
    sid = str(record["session"])
    record["updated_at"] = utc_now_iso()
    p = state_path(sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(p)


def load_session(session_id: str) -> dict[str, Any] | None:
    p = state_path(session_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def list_sessions(*, include_stopped: bool = False) -> list[dict[str, Any]]:
    root = sessions_root()
    out: list[dict[str, Any]] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        rec = load_session(child.name)
        if rec is None:
            continue
        if not include_stopped and rec.get("status") == "stopped":
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return out


def append_ledger(ledger_path: str | None, entry: dict[str, Any]) -> None:
    if not ledger_path:
        return
    p = Path(ledger_path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    row = dict(entry)
    row.setdefault("timestamp", utc_now_iso())
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def gc_sessions(*, max_age_hours: int = 24, remove_stopped: bool = True) -> dict[str, Any]:
    root = sessions_root()
    now = datetime.datetime.now(datetime.timezone.utc)
    removed: list[str] = []
    kept = 0

    for child in list(root.iterdir()):
        if not child.is_dir():
            continue
        rec = load_session(child.name)
        should_remove = False
        if rec is None:
            should_remove = True
        elif remove_stopped and rec.get("status") == "stopped":
            should_remove = True
        else:
            ts = str(rec.get("updated_at") or rec.get("created_at") or "")
            try:
                dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if (now - dt).total_seconds() > max_age_hours * 3600:
                    should_remove = True
            except ValueError:
                pass
        if should_remove:
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.name)
        else:
            kept += 1

    return {"ok": True, "removed": removed, "removed_count": len(removed), "kept_count": kept}
