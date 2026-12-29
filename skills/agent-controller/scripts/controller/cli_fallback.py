"""Hardened optional Headless CLI fallback transport (--transport cli) using Strategy + Registry.

Safety & reliability invariants:
- Defaults to permission='read-only' across all targets (no silent writes).
- Validates Copilot --deny-tool syntax pre-flight (rejects invalid 'mcp:...' patterns).
- Auto-resolves --mcp-profile none for Copilot from ~/.copilot/mcp-config.json.
- Process-group isolation (start_new_session=True) with SIGTERM -> SIGKILL killpg on timeout.
- Cursor omits redundant create-chat spawn and inserts '--' before positional prompt.
- Copilot pre-assigns UUID via --session-id on Turn 1 so timeouts preserve session_id.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .models import (
    EXIT_ERROR,
    EXIT_TIMEOUT,
    PERMISSIONS,
    parse_json_stream,
)

# Verified Copilot permission rule syntax (`copilot help permissions`):
#   shell | shell(cmd) | write | write(path) | read | read(path) | url | url(pat) | memory | <mcp-server> | <mcp-server>(<tool>)
_COPILOT_RULE_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:\([^()\n]+\))?$")


def find_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")):
        cand = Path(prefix) / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def probe_version(binary: str) -> str | None:
    try:
        proc = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        text = (proc.stdout or proc.stderr or "").strip()
        return text.splitlines()[0].strip() if text else None
    except Exception:
        return None


def validate_copilot_deny_rule(rule: str) -> tuple[bool, str | None]:
    clean = rule.strip()
    if not clean:
        return False, "Empty --deny-tool rule."
    if ":" in clean.split("(", 1)[0]:
        return (
            False,
            f"Invalid Copilot --deny-tool rule '{rule}': colon prefix (like 'mcp:...') is rejected by Copilot CLI. "
            "Use 'shell', 'write', 'read', 'url(...)', 'memory', or '<mcp-server-name>(<tool-name>)' (e.g. 'runlayer-plugin(execute_tool)').",
        )
    if not _COPILOT_RULE_RE.match(clean):
        return (
            False,
            f"Invalid Copilot --deny-tool rule '{rule}'. Expected 'kind' or 'kind(arg)' (see 'copilot help permissions').",
        )
    return True, None


def configured_copilot_mcp_servers() -> list[str]:
    cfg = Path.home() / ".copilot" / "mcp-config.json"
    if not cfg.is_file():
        return []
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
        servers = data.get("mcpServers")
        if isinstance(servers, dict):
            return [str(k) for k in servers.keys()]
    except Exception:
        pass
    return []


def _parse_result_json_stream(raw: str, fallback_sid: str | None) -> dict[str, Any]:
    objs = parse_json_stream(raw)
    res = next((o for o in reversed(objs) if o.get("type") == "result"), objs[-1] if objs else None)
    if res is None:
        return {"target_session_id": fallback_sid, "reply": raw.strip(), "is_error": False}
    return {
        "target_session_id": res.get("session_id") or fallback_sid,
        "reply": str(res.get("result") or ""),
        "is_error": bool(res.get("is_error", False)),
        "duration_ms": res.get("duration_ms"),
        "usage": res.get("usage"),
    }


class CliTargetAdapter(ABC):
    """Strategy interface encapsulating one headless CLI target's command builder, rules, and parser."""

    key: str
    binary_name: str
    tier: str
    aliases: tuple[str, ...] = ()
    uses_workspace_cwd: bool = False

    def validate_deny_rules(self, deny_tools: list[str]) -> None:
        return None

    @abstractmethod
    def build_command(
        self,
        *,
        binary: str,
        workspace: str,
        prompt: str,
        target_session_id: str | None,
        is_new_session: bool,
        permission: str,
        mcp_profile: str,
        deny_tools: list[str],
        add_dirs: list[str],
        model: str | None,
        agent: str | None,
    ) -> tuple[list[str], list[str], str | None]:
        raise NotImplementedError

    @abstractmethod
    def parse_output(self, raw: str, fallback_sid: str | None) -> dict[str, Any]:
        raise NotImplementedError


class CursorCliAdapter(CliTargetAdapter):
    key = "cursor"
    binary_name = "cursor-agent"
    tier = "tier1-verified"

    def build_command(
        self,
        *,
        binary: str,
        workspace: str,
        prompt: str,
        target_session_id: str | None,
        is_new_session: bool,
        permission: str,
        mcp_profile: str,
        deny_tools: list[str],
        add_dirs: list[str],
        model: str | None,
        agent: str | None,
    ) -> tuple[list[str], list[str], str | None]:
        warnings: list[str] = []
        cmd = [binary, "-p", "--output-format", "json", "--workspace", workspace, "--trust"]
        if target_session_id:
            cmd += ["--resume", target_session_id]
        if permission == "read-only":
            cmd += ["--mode", "ask"]
        elif permission == "full":
            cmd.append("--force")
        if mcp_profile == "default" and permission != "read-only":
            cmd.append("--approve-mcps")
        if model:
            cmd += ["--model", model]
        for directory in add_dirs:
            cmd += ["--add-dir", directory]
        if deny_tools:
            warnings.append(
                "cursor-agent CLI does not support --deny-tool; enforce granular write blocks via hooks or --permission read-only."
            )
        if agent:
            warnings.append("cursor-agent CLI does not accept --agent; specify persona in prompt.")
        cmd += ["--", prompt]
        return cmd, warnings, target_session_id

    def parse_output(self, raw: str, fallback_sid: str | None) -> dict[str, Any]:
        return _parse_result_json_stream(raw, fallback_sid)


class CopilotCliAdapter(CliTargetAdapter):
    key = "copilot"
    binary_name = "copilot"
    tier = "tier1-verified"
    aliases = ("vscode",)

    def validate_deny_rules(self, deny_tools: list[str]) -> None:
        for rule in deny_tools:
            valid, err = validate_copilot_deny_rule(rule)
            if not valid:
                raise ValueError(err or f"Invalid rule: {rule}")

    def build_command(
        self,
        *,
        binary: str,
        workspace: str,
        prompt: str,
        target_session_id: str | None,
        is_new_session: bool,
        permission: str,
        mcp_profile: str,
        deny_tools: list[str],
        add_dirs: list[str],
        model: str | None,
        agent: str | None,
    ) -> tuple[list[str], list[str], str | None]:
        self.validate_deny_rules(deny_tools)
        sid_hint = target_session_id
        cmd = [binary, "-C", workspace, "--output-format", "json", "--no-ask-user"]
        if is_new_session:
            sid_hint = target_session_id or str(uuid.uuid4())
            cmd += ["--session-id", sid_hint]
        elif target_session_id:
            cmd += ["--resume", target_session_id]

        if permission == "read-only":
            cmd += ["--deny-tool", "shell", "--deny-tool", "write"]
        elif permission == "workspace-write":
            cmd += ["--allow-tool", f"write({workspace}/**)"]
        elif permission == "full":
            cmd.append("--allow-all-tools")

        if mcp_profile == "none":
            cmd.append("--disable-builtin-mcps")
            for srv in configured_copilot_mcp_servers():
                cmd += ["--disable-mcp-server", srv]

        for rule in deny_tools:
            cmd += ["--deny-tool", rule]
        if model:
            cmd += ["--model", model]
        if agent:
            cmd += ["--agent", agent]
        for directory in add_dirs:
            cmd += ["--add-dir", directory]
        cmd += ["-p", prompt]
        return cmd, [], sid_hint

    def parse_output(self, raw: str, fallback_sid: str | None) -> dict[str, Any]:
        objs = parse_json_stream(raw)
        if not objs:
            return {"target_session_id": fallback_sid, "reply": raw.strip(), "is_error": False}

        sid = fallback_sid
        model = None
        usage = None
        exit_ev = None
        finals: list[str] = []
        all_msgs: list[str] = []
        deltas: list[str] = []

        for obj in objs:
            ev_type = obj.get("type")
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            if ev_type == "session.start" and data.get("sessionId"):
                sid = str(data["sessionId"])
            elif ev_type == "result":
                if obj.get("sessionId"):
                    sid = str(obj["sessionId"])
                if obj.get("usage") is not None:
                    usage = obj.get("usage")
                if obj.get("exitCode") is not None:
                    exit_ev = obj.get("exitCode")
            elif ev_type == "assistant.message":
                if data.get("model"):
                    model = str(data["model"])
                content = data.get("content")
                if isinstance(content, str) and content.strip():
                    all_msgs.append(content)
                    if data.get("phase") == "final_answer":
                        finals.append(content)
            elif ev_type == "assistant.message_delta" and isinstance(data.get("deltaContent"), str):
                deltas.append(data["deltaContent"])

        reply = finals[-1] if finals else (all_msgs[-1] if all_msgs else "".join(deltas).strip())
        return {
            "target_session_id": sid,
            "reply": reply,
            "model": model,
            "usage": usage,
            "is_error": exit_ev not in (None, 0),
        }


class ClaudeCliAdapter(CliTargetAdapter):
    key = "claude"
    binary_name = "claude"
    tier = "tier2-experimental"
    uses_workspace_cwd = True

    def build_command(
        self,
        *,
        binary: str,
        workspace: str,
        prompt: str,
        target_session_id: str | None,
        is_new_session: bool,
        permission: str,
        mcp_profile: str,
        deny_tools: list[str],
        add_dirs: list[str],
        model: str | None,
        agent: str | None,
    ) -> tuple[list[str], list[str], str | None]:
        warnings = ["claude CLI target is Tier 2 experimental (unverified on this host)."]
        cmd = [binary, "-p", prompt, "--output-format", "json"]
        if target_session_id:
            cmd += ["--resume", target_session_id]
        if permission == "read-only":
            cmd += ["--permission-mode", "plan"]
        elif permission == "full":
            cmd.append("--dangerously-skip-permissions")
        if model:
            cmd += ["--model", model]
        if agent:
            cmd += ["--agent", agent]
        for directory in add_dirs:
            cmd += ["--add-dir", directory]
        if deny_tools:
            cmd += ["--disallowedTools", ",".join(deny_tools)]
        return cmd, warnings, target_session_id

    def parse_output(self, raw: str, fallback_sid: str | None) -> dict[str, Any]:
        return _parse_result_json_stream(raw, fallback_sid)


class CodexCliAdapter(CliTargetAdapter):
    key = "codex"
    binary_name = "codex"
    tier = "tier2-experimental"

    def build_command(
        self,
        *,
        binary: str,
        workspace: str,
        prompt: str,
        target_session_id: str | None,
        is_new_session: bool,
        permission: str,
        mcp_profile: str,
        deny_tools: list[str],
        add_dirs: list[str],
        model: str | None,
        agent: str | None,
    ) -> tuple[list[str], list[str], str | None]:
        warnings = ["codex CLI target is Tier 2 experimental (unverified on this host)."]
        if target_session_id:
            cmd = [binary, "exec", "resume", target_session_id, "--json"]
        else:
            cmd = [binary, "exec", "--json", "-C", workspace]
        if permission == "read-only":
            cmd += ["--sandbox", "read-only"]
        elif permission == "full":
            cmd.append("--full-auto")
        if model:
            cmd += ["-m", model]
        for directory in add_dirs:
            cmd += ["--add-dir", directory]
        if deny_tools:
            warnings.append("codex exec does not accept --deny-tool; rely on --permission read-only sandbox.")
        cmd += ["--", prompt]
        return cmd, warnings, target_session_id

    def parse_output(self, raw: str, fallback_sid: str | None) -> dict[str, Any]:
        objs = parse_json_stream(raw)
        if not objs:
            return {"target_session_id": fallback_sid, "reply": raw.strip(), "is_error": False}
        sid = fallback_sid
        msgs: list[str] = []
        usage = None
        is_err = False
        for obj in objs:
            ev_type = obj.get("type")
            if ev_type == "thread.started" and obj.get("thread_id"):
                sid = str(obj["thread_id"])
            elif ev_type == "item.completed":
                item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    msgs.append(item["text"])
            elif ev_type == "turn.completed" and obj.get("usage") is not None:
                usage = obj.get("usage")
            elif ev_type in ("error", "turn.failed"):
                is_err = True
        return {"target_session_id": sid, "reply": msgs[-1] if msgs else "", "usage": usage, "is_error": is_err}


class CliTargetRegistry:
    """Registry mapping CLI target names & aliases to concrete CliTargetAdapter strategies."""

    def __init__(self, adapters: tuple[CliTargetAdapter, ...] = ()) -> None:
        self._adapters: dict[str, CliTargetAdapter] = {}
        self._aliases: dict[str, str] = {}
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter: CliTargetAdapter) -> None:
        key = adapter.key.lower()
        self._adapters[key] = adapter
        self._aliases[key] = key
        for alias in adapter.aliases:
            self._aliases[alias.lower()] = key

    def normalize(self, target: str) -> str:
        low = target.lower()
        return self._aliases.get(low, low)

    def get(self, target: str) -> CliTargetAdapter:
        key = self.normalize(target)
        adapter = self._adapters.get(key)
        if adapter is None:
            raise ValueError(f"Unsupported CLI target: {target}")
        return adapter

    def keys(self) -> tuple[str, ...]:
        return tuple(self._adapters.keys())

    def discover_all(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, adapter in self._adapters.items():
            bpath = find_binary(adapter.binary_name)
            out[key] = {
                "available": bpath is not None,
                "binary": bpath,
                "expected_command": adapter.binary_name,
                "version": probe_version(bpath) if bpath else None,
                "tier": adapter.tier,
            }
        return out


DEFAULT_CLI_REGISTRY = CliTargetRegistry(
    (CursorCliAdapter(), CopilotCliAdapter(), ClaudeCliAdapter(), CodexCliAdapter())
)


def _kill_process_group(pid: int) -> None:
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except OSError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def target_binary_name(target: str) -> str:
    return DEFAULT_CLI_REGISTRY.get(target).binary_name


def discover_cli_targets() -> dict[str, Any]:
    return DEFAULT_CLI_REGISTRY.discover_all()


def build_cli_command(
    *,
    target: str,
    binary: str,
    workspace: str,
    prompt: str,
    target_session_id: str | None,
    is_new_session: bool,
    permission: str,
    mcp_profile: str,
    deny_tools: list[str],
    add_dirs: list[str],
    model: str | None,
    agent: str | None,
) -> tuple[list[str], list[str], str | None]:
    """Return (argv, warnings, resolved_session_id_hint). Raises ValueError on invalid rules."""
    if permission not in PERMISSIONS:
        raise ValueError(f"Unsupported permission '{permission}'. Choose from: {', '.join(PERMISSIONS)}.")
    adapter = DEFAULT_CLI_REGISTRY.get(target)
    return adapter.build_command(
        binary=binary,
        workspace=workspace,
        prompt=prompt,
        target_session_id=target_session_id,
        is_new_session=is_new_session,
        permission=permission,
        mcp_profile=mcp_profile,
        deny_tools=deny_tools,
        add_dirs=add_dirs,
        model=model,
        agent=agent,
    )


def cli_send_turn(
    *,
    target: str,
    workspace: str,
    prompt: str,
    target_session_id: str | None,
    is_new_session: bool,
    permission: str = "read-only",
    mcp_profile: str = "none",
    deny_tools: list[str] | None = None,
    add_dirs: list[str] | None = None,
    model: str | None = None,
    agent: str | None = None,
    timeout: int = 240,
    dry_run: bool = False,
) -> tuple[int, dict[str, Any]]:
    try:
        adapter = DEFAULT_CLI_REGISTRY.get(target)
    except ValueError as exc:
        return EXIT_ERROR, {"ok": False, "error_class": "config", "error": str(exc)}

    binary = find_binary(adapter.binary_name)
    if not binary and not dry_run:
        return EXIT_ERROR, {
            "ok": False,
            "error_class": "config",
            "error": f"Target CLI '{adapter.binary_name}' not found on PATH.",
            "hint": "Run 'python3 scripts/agent_controller.py discover' to inspect installed desktop apps and CLIs.",
        }

    try:
        argv, warnings, sid_hint = build_cli_command(
            target=adapter.key,
            binary=binary or adapter.binary_name,
            workspace=workspace,
            prompt=prompt,
            target_session_id=target_session_id,
            is_new_session=is_new_session,
            permission=permission,
            mcp_profile=mcp_profile,
            deny_tools=deny_tools or [],
            add_dirs=add_dirs or [],
            model=model,
            agent=agent,
        )
    except ValueError as exc:
        return EXIT_ERROR, {"ok": False, "error_class": "config", "error": str(exc)}

    for warning in warnings:
        print(f"WARN: {warning}", file=sys.stderr)

    if dry_run:
        return 0, {
            "ok": True,
            "dry_run": True,
            "target": adapter.key,
            "transport": "cli",
            "permission": permission,
            "mcp_profile": mcp_profile,
            "target_session_id": sid_hint,
            "argv": argv,
            "warnings": warnings,
        }

    started = time.monotonic()
    cwd = workspace if adapter.uses_workspace_cwd else None
    with subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            stdout_str, stderr_str = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc.pid)
            try:
                stdout_str, stderr_str = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    stdout_str, stderr_str = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    stdout_str, stderr_str = "", ""
            elapsed_ms = int((time.monotonic() - started) * 1000)
            partial_parsed = adapter.parse_output(stdout_str or "", sid_hint)
            return EXIT_TIMEOUT, {
                "ok": False,
                "error_class": "timeout",
                "error": f"Target CLI '{adapter.key}' timed out after {timeout}s (process group terminated cleanly).",
                "hint": "Use --mcp-profile none (Copilot) or raise --timeout; you can resume via the returned session handle.",
                "target": adapter.key,
                "transport": "cli",
                "target_session_id": partial_parsed.get("target_session_id") or sid_hint,
                "duration_ms": elapsed_ms,
                "partial_reply": str(partial_parsed.get("reply") or "")[-1000:],
                "partial_stdout_tail": (stdout_str or "")[-1000:],
            }
        except BaseException:
            if proc.poll() is None:
                _kill_process_group(proc.pid)
            raise
        child_rc = proc.returncode

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if stderr_str.strip():
        print(stderr_str.strip(), file=sys.stderr)

    parsed = adapter.parse_output(stdout_str or "", sid_hint)
    ok = child_rc == 0 and not parsed.get("is_error", False)
    result: dict[str, Any] = {
        "ok": ok,
        "target": adapter.key,
        "transport": "cli",
        "permission": permission,
        "target_session_id": parsed.get("target_session_id") or sid_hint,
        "reply": str(parsed.get("reply") or ""),
        "duration_ms": parsed.get("duration_ms") or elapsed_ms,
        "exit_code": child_rc,
    }
    if parsed.get("model"):
        result["model"] = parsed["model"]
    if parsed.get("usage") is not None:
        result["usage"] = parsed["usage"]
    if warnings:
        result["warnings"] = warnings
    if not ok:
        result["error_class"] = "target_error"
        result["stderr_tail"] = stderr_str.strip()[-1000:]
    # Normalize non-zero child exit codes to EXIT_ERROR so child codes 2/3/4 never spoof timeout/circuit-breaker/action.
    return (0 if ok else EXIT_ERROR), result
