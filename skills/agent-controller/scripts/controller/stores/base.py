"""Base Strategy protocol and shared read-only utilities for native IDE session stores."""

from __future__ import annotations

import datetime
import re
import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def home_dir() -> Path:
    return Path.home()


def is_safe_session_id(session_id: str | None) -> bool:
    return bool(session_id and _SAFE_SID_RE.match(session_id) and ".." not in session_id)


def connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)


@contextmanager
def open_ro_sqlite(path: Path) -> Iterator[sqlite3.Connection]:
    con = connect_ro(path)
    try:
        yield con
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass


def iso_from_ms(ms: int | float | None) -> str | None:
    if not ms:
        return None
    try:
        return datetime.datetime.fromtimestamp(float(ms) / 1000.0, tz=datetime.timezone.utc).isoformat()
    except (OSError, ValueError, OverflowError):
        return None


def iso_from_sec(sec: float | None) -> str | None:
    if not sec:
        return None
    try:
        return datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc).isoformat()
    except (OSError, ValueError, OverflowError):
        return None


def read_workspace_yaml(session_dir: Path) -> dict[str, str]:
    path = session_dir / "workspace.yaml"
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ":" not in line or line.startswith(" ") or line.startswith("#"):
                continue
            key, val = line.split(":", 1)
            out[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def normalize_alnum(text: str) -> str:
    """Strip Markdown punctuation & whitespace so flattened DOM text matches rich Markdown store text."""
    return re.sub(r"[\W_]+", "", text.lower())


def workspace_matches(workspace_paths: list[str] | str | None, expected_workspace: str | None) -> bool:
    if not expected_workspace:
        return True
    exp = expected_workspace.strip().lower()
    if not exp:
        return True
    paths = [workspace_paths] if isinstance(workspace_paths, str) else list(workspace_paths or [])
    if not paths:
        return False
    for raw in paths:
        path_str = str(raw or "").strip()
        if not path_str:
            continue
        low = path_str.lower()
        base = Path(path_str).name.lower()
        if exp == base or exp == low or exp in base or exp in low:
            return True
    return False


class NativeStoreAdapter(ABC):
    """Strategy interface for reading a target IDE's native persisted sessions & subagents."""

    key: str
    aliases: tuple[str, ...] = ()
    default_sync_wait_sec: float = 1.0

    @abstractmethod
    def list_sessions(self, *, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def read_session(
        self,
        session_id: str,
        *,
        turns_limit: int = 0,
        include_tools: bool = False,
        include_subagents: bool = False,
        subagent_filter: str | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def resolve_session_id(
        self,
        *,
        prompt_needle: str | None = None,
        since_ts: float | None = None,
        chat_title: str | None = None,
        workspace_name: str | None = None,
    ) -> str | None:
        raise NotImplementedError

    @abstractmethod
    def resolve_locator(self, session_id: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def store_path(self, session_id: str) -> Path | None:
        raise NotImplementedError

    @abstractmethod
    def watch_path(self, session_id: str) -> Path | None:
        raise NotImplementedError
