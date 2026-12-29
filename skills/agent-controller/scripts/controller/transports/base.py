"""SessionTransport Strategy interface and shared turn-lifecycle helpers."""

from __future__ import annotations

import argparse
from abc import ABC, abstractmethod
from typing import Any

from .. import session_store
from ..models import (
    DEFAULT_MAX_REPLY_CHARS,
    DEFAULT_MAX_TURNS,
    EXIT_CIRCUIT_BREAKER,
    EXIT_ERROR,
    EXIT_OK,
    bound_reply_output,
    emit_error,
    emit_json,
    prune_empty,
)


def is_pretty(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "pretty", False)) and not bool(getattr(args, "compact", False))


def resolve_max_reply_chars(rec: dict[str, Any] | None, args: argparse.Namespace | None = None) -> int:
    override = getattr(args, "max_reply_chars", None) if args is not None else None
    if override is not None:
        return int(override)
    rec_val = (rec or {}).get("max_reply_chars")
    return int(rec_val) if rec_val is not None else DEFAULT_MAX_REPLY_CHARS


def check_circuit_breaker(rec: dict[str, Any], *, pretty: bool) -> int | None:
    """Return EXIT_CIRCUIT_BREAKER (after emitting error JSON) if max_turns is reached, else None."""
    turns_done = int(rec.get("turns_completed") or 0)
    raw_max = rec.get("max_turns")
    max_turns = int(raw_max) if raw_max is not None else DEFAULT_MAX_TURNS
    if max_turns > 0 and turns_done >= max_turns:
        return emit_error(
            f"Circuit breaker tripped: session '{rec['session']}' reached max_turns ({turns_done}/{max_turns}).",
            hint="Inspect progress, stop this session, or start a fresh session with a higher --max-turns if intended.",
            code=EXIT_CIRCUIT_BREAKER,
            pretty=pretty,
            extra={"circuit_breaker": "max_turns_exceeded", "turns": turns_done, "max_turns": max_turns},
        )
    return None


class SessionTransport(ABC):
    """Strategy interface encapsulating start, send, status, and transport-specific operations."""

    name: str

    def __init__(self, repo: session_store.SessionRepository = session_store.DEFAULT_SESSION_REPOSITORY) -> None:
        self._repo = repo

    @abstractmethod
    def start(self, args: argparse.Namespace, *, initial_prompt: str | None, pretty: bool) -> int:
        raise NotImplementedError

    def send(self, rec: dict[str, Any], prompt: str, args: argparse.Namespace) -> int:
        """Template Method enforcing max_turns circuit breaker before delegating transport send."""
        pretty = is_pretty(args)
        tripped = check_circuit_breaker(rec, pretty=pretty)
        if tripped is not None:
            return tripped
        return self._send_turn(
            rec=rec,
            prompt=prompt,
            args=args,
            turns_done=int(rec.get("turns_completed") or 0),
            max_chars=resolve_max_reply_chars(rec, args),
            output_file=getattr(args, "output_file", None),
            reply_only=bool(getattr(args, "reply_only", False)),
            pretty=pretty,
        )

    @abstractmethod
    def _send_turn(
        self,
        *,
        rec: dict[str, Any],
        prompt: str,
        args: argparse.Namespace,
        turns_done: int,
        max_chars: int,
        output_file: str | None,
        reply_only: bool,
        pretty: bool,
    ) -> int:
        raise NotImplementedError

    @abstractmethod
    def status(self, rec: dict[str, Any], *, pretty: bool) -> int:
        raise NotImplementedError

    def wait(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        return emit_error("wait is only applicable to desktop sessions.", pretty=pretty)

    def click(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        return emit_error("click is only supported for desktop sessions.", error_class="config", pretty=pretty)

    def answer(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        return emit_error("answer is only supported for desktop sessions.", error_class="config", pretty=pretty)

    def cancel(self, rec: dict[str, Any], *, pretty: bool) -> int:
        return emit_error("cancel is only supported for active desktop sessions.", pretty=pretty)

    def rebind(self, rec: dict[str, Any], args: argparse.Namespace, *, pretty: bool) -> int:
        return emit_error("rebind is only applicable to desktop sessions.", error_class="config", pretty=pretty)

    @staticmethod
    def emit_bounded_or_json(
        *,
        rc: int,
        bounded_reply: str,
        reply_only: bool,
        payload: dict[str, Any],
        keep_keys: tuple[str, ...],
        pretty: bool,
    ) -> int:
        if reply_only and rc == EXIT_OK:
            print(bounded_reply)
            return rc
        emit_json(prune_empty(payload, keep_keys=keep_keys), pretty=pretty)
        return rc

    @staticmethod
    def bound_reply(reply: str, *, tag: str, max_chars: int, output_file: str | None) -> tuple[str, bool, str | None]:
        return bound_reply_output(reply, tag=tag, max_reply_chars=max_chars, output_file=output_file)
