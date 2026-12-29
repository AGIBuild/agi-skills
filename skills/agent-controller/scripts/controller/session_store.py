"""Persistent session repository, circuit-breaker metadata, JSONL ledger, and GC."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable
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


class SessionRepository:
    """File-backed session repository with atomic writes, JSONL ledger append, and GC."""

    def __init__(self, root_provider: Callable[[], Path] = sessions_root) -> None:
        self._root_provider = root_provider

    def _root(self) -> Path:
        root = self._root_provider()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _state_path(self, session_id: str) -> Path:
        return self._root() / session_id / "state.json"

    def create(self, record: dict[str, Any]) -> dict[str, Any]:
        sid = record.get("session") or f"sess-{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        stored = dict(record)
        stored["session"] = sid
        stored.setdefault("status", "active")
        stored.setdefault("turns_completed", 0)
        stored.setdefault("created_at", now)
        stored["updated_at"] = now

        sdir = self._root() / sid
        sdir.mkdir(parents=True, exist_ok=True)
        self.save(stored)
        return stored

    def save(self, record: dict[str, Any]) -> None:
        sid = str(record["session"])
        record["updated_at"] = utc_now_iso()
        path = self._state_path(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".state.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_path, path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def load(self, session_id: str) -> dict[str, Any] | None:
        path = self._state_path(session_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def list(self, *, include_stopped: bool = False) -> list[dict[str, Any]]:
        root = self._root()
        out: list[dict[str, Any]] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            rec = self.load(child.name)
            if rec is None:
                continue
            if not include_stopped and rec.get("status") == "stopped":
                continue
            out.append(rec)
        out.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        return out

    def active_desktop_session_ids(self) -> list[str]:
        return [
            str(s["session"])
            for s in self.list(include_stopped=False)
            if s.get("transport") == "desktop" and s.get("status") == "active" and s.get("session")
        ]

    @staticmethod
    def append_ledger(ledger_path: str | None, entry: dict[str, Any]) -> None:
        if not ledger_path:
            return
        path = Path(ledger_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        row = dict(entry)
        row.setdefault("timestamp", utc_now_iso())
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def gc(self, *, max_age_hours: int = 24, remove_stopped: bool = True) -> dict[str, Any]:
        root = self._root()
        now = datetime.datetime.now(datetime.timezone.utc)
        removed: list[str] = []
        kept = 0

        for child in list(root.iterdir()):
            if not child.is_dir():
                continue
            rec = self.load(child.name)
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


DEFAULT_SESSION_REPOSITORY = SessionRepository()


def create_session(record: dict[str, Any]) -> dict[str, Any]:
    return DEFAULT_SESSION_REPOSITORY.create(record)


def save_session(record: dict[str, Any]) -> None:
    DEFAULT_SESSION_REPOSITORY.save(record)


def load_session(session_id: str) -> dict[str, Any] | None:
    return DEFAULT_SESSION_REPOSITORY.load(session_id)


def list_sessions(*, include_stopped: bool = False) -> list[dict[str, Any]]:
    return DEFAULT_SESSION_REPOSITORY.list(include_stopped=include_stopped)


def append_ledger(ledger_path: str | None, entry: dict[str, Any]) -> None:
    DEFAULT_SESSION_REPOSITORY.append_ledger(ledger_path, entry)


def gc_sessions(*, max_age_hours: int = 24, remove_stopped: bool = True) -> dict[str, Any]:
    return DEFAULT_SESSION_REPOSITORY.gc(max_age_hours=max_age_hours, remove_stopped=remove_stopped)
