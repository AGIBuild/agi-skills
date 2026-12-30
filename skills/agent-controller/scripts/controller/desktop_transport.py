"""macOS Desktop Accessibility RPC client & adapter registry wrapping desktop-ax-driver.swift."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .driver_manager import (
    DEFAULT_DRIVER_MANAGER,
    DRIVER_BUNDLE_ID as _DRIVER_ID,
    STABLE_REQUIREMENT as _STABLE_REQUIREMENT,
    DriverBuildManager,
    driver_app_path,
    driver_binary_path,
    driver_hash_path,
    driver_needs_build as _driver_needs_build,
    find_swiftc,
    has_stable_requirement as _has_stable_requirement,
    has_xcode_clt as _has_xcode_clt,
    read_bundle_version as _read_bundle_version,
    swift_source_path,
)
from .models import (
    DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    DEFAULT_DESKTOP_TIMEOUT_SEC,
    DESKTOP_ALIASES,
    DESKTOP_TARGETS,
    EXIT_ERROR,
    EXIT_TIMEOUT,
    BaselineSignal,
    ChatGuard,
    parse_json_stream,
    scripts_dir,
)

_HEARTBEAT_SEC = 15  # silence longer than this on a long driver call looks like a hang
_AX_PATH_RE = re.compile(r"^0(\.\d+){0,95}$")


def adapters_dir() -> Path:
    return scripts_dir() / "adapters"


class AdapterSpecRegistry:
    """Loads declarative per-app adapter keys & aliases from scripts/adapters/*.json."""

    def load_keys(self) -> tuple[set[str], dict[str, str]]:
        keys: set[str] = set(DESKTOP_TARGETS)
        aliases: dict[str, str] = dict(DESKTOP_ALIASES)
        adir = adapters_dir()
        if adir.is_dir():
            for spec_file in sorted(adir.glob("*.json")):
                try:
                    spec = json.loads(spec_file.read_text(encoding="utf-8"))
                    key = str(spec.get("key") or "").strip().lower()
                    if key:
                        keys.add(key)
                        for alias in spec.get("aliases") or []:
                            al = str(alias).strip().lower()
                            if al:
                                aliases[al] = key
                except (OSError, json.JSONDecodeError):
                    continue
        return keys, aliases

    def normalize(self, target: str) -> str:
        low = target.lower()
        keys, aliases = self.load_keys()
        mapped = aliases.get(low, low)
        if mapped not in keys:
            raise ValueError(
                f"Unsupported desktop target '{target}'. Loaded desktop adapters: {', '.join(sorted(keys))}."
            )
        return mapped


DEFAULT_ADAPTER_REGISTRY = AdapterSpecRegistry()


def load_adapter_keys() -> tuple[set[str], dict[str, str]]:
    return DEFAULT_ADAPTER_REGISTRY.load_keys()


def normalize_desktop_target(target: str) -> str:
    return DEFAULT_ADAPTER_REGISTRY.normalize(target)


def validate_ax_path(path: str) -> bool:
    return bool(_AX_PATH_RE.match(path))


def driver_build_status() -> dict[str, Any]:
    return DEFAULT_DRIVER_MANAGER.build_status()


def ensure_desktop_driver(*, force_rebuild: bool = False) -> tuple[Path | None, str | None]:
    return DEFAULT_DRIVER_MANAGER.ensure_built(force_rebuild=force_rebuild)


def detect_caller_desktop_host() -> str | None:
    """Best-effort detection of which Desktop IDE is currently hosting this controller invocation."""
    env = os.environ
    term_prog = (env.get("TERM_PROGRAM") or "").lower()
    if "cursor" in term_prog or env.get("CURSOR_TRACE_ID") or env.get("CURSOR_AGENT"):
        return "cursor"
    if term_prog == "vscode" or env.get("VSCODE_PID") or env.get("VSCODE_IPC_HOOK_CLI") or env.get("COPILOT_CLI"):
        return "vscode"
    try:
        pid = os.getppid()
        for _ in range(5):
            if pid <= 1:
                break
            proc = subprocess.run(
                ["ps", "-o", "ppid=,command=", "-p", str(pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            line = proc.stdout.strip()
            if not line:
                break
            parts = line.split(None, 1)
            cmd = parts[1].lower() if len(parts) > 1 else ""
            if "visual studio code.app" in cmd or "copilot-sdk" in cmd:
                return "vscode"
            if "cursor.app" in cmd or "grok build.app" in cmd:
                return "cursor"
            pid = int(parts[0])
    except Exception:
        pass
    return None


class DesktopDriverClient:
    """Typed RPC client invoking AgentControllerDriver.app via macOS LaunchServices."""

    def __init__(
        self,
        *,
        build_manager: DriverBuildManager = DEFAULT_DRIVER_MANAGER,
        adapter_registry: AdapterSpecRegistry = DEFAULT_ADAPTER_REGISTRY,
    ) -> None:
        self._build_manager = build_manager
        self._adapters = adapter_registry

    def invoke(self, driver_args: list[str], *, timeout: int = 45) -> tuple[int, dict[str, Any]]:
        bin_path, err = self._build_manager.ensure_built()
        if err or bin_path is None:
            return EXIT_ERROR, {"ok": False, "errorClass": "config", "error": err or "Desktop driver unavailable"}

        args = list(driver_args)
        if "--adapters-dir" not in args:
            args += ["--adapters-dir", str(adapters_dir())]
        if "--compact" not in args:
            args.append("--compact")

        app_bundle = (
            bin_path.parents[2]
            if len(bin_path.parents) >= 3 and bin_path.parents[2].suffix == ".app"
            else self._build_manager.app_path()
        )
        run_id = uuid.uuid4().hex[:8]
        with tempfile.TemporaryDirectory(prefix="agent_ctrl_drv_") as tmp:
            out, err_f, rc_f = (Path(tmp) / name for name in ("out", "err", "rc"))
            for f in (out, err_f):
                f.touch()
            with subprocess.Popen(
                [
                    "open", "-W", "-n", "-a", str(app_bundle),
                    "--stdout", str(out), "--stderr", str(err_f),
                    "--env", f"AC_RC_FILE={rc_f}",
                    "--args", *args, "--run-id", run_id,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                t0 = time.monotonic()
                seen, next_beat = 0, t0 + _HEARTBEAT_SEC
                try:
                    while proc.poll() is None:
                        now = time.monotonic()
                        if now - t0 > timeout:
                            subprocess.run(["pkill", "-f", "--", f"run-id {run_id}"], check=False)
                            proc.wait()
                            return EXIT_TIMEOUT, {
                                "ok": False,
                                "error": f"desktop driver '{args[0]}' did not finish within {timeout}s; instance killed.",
                            }
                        text = err_f.read_text(errors="replace")
                        if len(text) > seen:
                            print(text[seen:], end="", file=sys.stderr, flush=True)
                            seen = len(text)
                        if now >= next_beat:
                            print(f"[driver] '{args[0]}' still running ({int(now - t0)}s / max {timeout}s)", file=sys.stderr, flush=True)
                            next_beat = now + _HEARTBEAT_SEC
                        time.sleep(0.5)
                except BaseException:
                    if proc.poll() is None:
                        subprocess.run(["pkill", "-f", "--", f"run-id {run_id}"], check=False)
                        proc.wait()
                    raise
                text = err_f.read_text(errors="replace")
                if len(text) > seen:
                    print(text[seen:], end="", file=sys.stderr, flush=True)
                stdout, stderr = out.read_text(errors="replace"), text.strip()
                launch_err = (proc.stderr.read() or "").strip() if proc.stderr else ""
                rc = int(rc_f.read_text()) if rc_f.is_file() else EXIT_ERROR

        objs = parse_json_stream(stdout)
        if objs:
            return rc, objs[-1]
        return rc, {
            "ok": rc == 0,
            "error": launch_err or stderr or f"desktop-ax-driver exited with {rc} without a result (crashed or failed to launch)",
            "raw_output": stdout.strip()[:1000],
        }

    def _base_args(self, subcmd: str, target: str, *, window: str | None = None) -> list[str]:
        args = [subcmd, "--app", self._adapters.normalize(target)]
        if window:
            args += ["--window", window]
        return args

    @staticmethod
    def _append_wait_and_guard(
        args: list[str],
        *,
        guard: ChatGuard | None,
        wait_sec: int,
        stall_timeout_sec: int,
        watch_file: str | None,
        restore_focus: bool,
    ) -> None:
        args += ["--wait", str(wait_sec), "--stall-timeout", str(stall_timeout_sec)]
        if guard is not None:
            args += guard.to_driver_args(for_open_chat=False)
        if watch_file:
            args += ["--watch-file", watch_file]
        if not restore_focus:
            args.append("--no-restore-focus")

    def discover(self, *, target: str | None = None, prompt_permissions: bool = False) -> tuple[int, dict[str, Any]]:
        args = ["discover"] + (["--prompt-permissions"] if prompt_permissions else [])
        if target:
            args += ["--app", self._adapters.normalize(target)]
        return self.invoke(args, timeout=30)

    def status(self, *, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
        return self.invoke(self._base_args("status", target, window=window), timeout=30)

    def read(self, *, target: str, window: str | None = None, turns: int = 10) -> tuple[int, dict[str, Any]]:
        args = self._base_args("read", target, window=window) + ["--turns", str(turns)]
        return self.invoke(args, timeout=30)

    def new_chat(
        self,
        *,
        target: str,
        window: str | None = None,
        workspace_name: str | None = None,
        restore_focus: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        args = self._base_args("new-chat", target, window=window)
        if workspace_name:
            args += ["--workspace-name", workspace_name]
        if not restore_focus:
            args.append("--no-restore-focus")
        return self.invoke(args, timeout=30)

    def send(
        self,
        *,
        target: str,
        prompt: str,
        window: str | None = None,
        guard: ChatGuard | None = None,
        verify: str | None = None,
        wait_sec: int = DEFAULT_DESKTOP_TIMEOUT_SEC,
        stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
        watch_file: str | None = None,
        restore_focus: bool = True,
        allow_focus_fallback: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        fd, tmp_file = tempfile.mkstemp(prefix="agent_ctrl_prompt_", suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(prompt)
            args = self._base_args("send", target, window=window) + ["--file", tmp_file]
            self._append_wait_and_guard(
                args,
                guard=guard,
                wait_sec=wait_sec,
                stall_timeout_sec=stall_timeout_sec,
                watch_file=watch_file,
                restore_focus=restore_focus,
            )
            if verify:
                args += ["--verify", verify]
            if not allow_focus_fallback:
                args.append("--no-focus-fallback")
            return self.invoke(args, timeout=max(wait_sec + 30, 60))
        finally:
            Path(tmp_file).unlink(missing_ok=True)

    def click(
        self,
        *,
        target: str,
        window: str | None = None,
        guard: ChatGuard | None = None,
        action_id: str | None = None,
        label: str | None = None,
        wait_sec: int = 0,
        stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
        watch_file: str | None = None,
        restore_focus: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        args = self._base_args("click", target, window=window)
        self._append_wait_and_guard(
            args,
            guard=guard,
            wait_sec=wait_sec,
            stall_timeout_sec=stall_timeout_sec,
            watch_file=watch_file,
            restore_focus=restore_focus,
        )
        if action_id:
            args += ["--action-id", action_id]
        if label:
            args += ["--label", label]
        return self.invoke(args, timeout=max(wait_sec + 30, 45))

    def answer(
        self,
        *,
        target: str,
        window: str | None = None,
        guard: ChatGuard | None = None,
        options: list[str] | tuple[str, ...] = (),
        text: str | None = None,
        skip: bool = False,
        no_submit: bool = False,
        wait_sec: int = DEFAULT_DESKTOP_TIMEOUT_SEC,
        stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
        watch_file: str | None = None,
        restore_focus: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        effective_wait = 0 if no_submit else wait_sec
        tmp_file: str | None = None
        try:
            args = self._base_args("answer", target, window=window)
            self._append_wait_and_guard(
                args,
                guard=guard,
                wait_sec=effective_wait,
                stall_timeout_sec=stall_timeout_sec,
                watch_file=watch_file,
                restore_focus=restore_focus,
            )
            for opt in options:
                args += ["--option", str(opt)]
            if text is not None:
                fd, tmp_file = tempfile.mkstemp(prefix="agent_ctrl_answer_", suffix=".txt")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                args += ["--file", tmp_file]
            if skip:
                args.append("--skip")
            if no_submit:
                args.append("--no-submit")
            return self.invoke(args, timeout=max(effective_wait + 30, 45))
        finally:
            if tmp_file:
                Path(tmp_file).unlink(missing_ok=True)

    def chats(self, *, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
        return self.invoke(self._base_args("chats", target, window=window), timeout=30)

    def open_chat(
        self,
        *,
        target: str,
        title: str,
        window: str | None = None,
        guard: ChatGuard | None = None,
        restore_focus: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        args = self._base_args("open-chat", target, window=window) + ["--title", title]
        if guard is not None:
            args += guard.to_driver_args(for_open_chat=True)
        if not restore_focus:
            args.append("--no-restore-focus")
        return self.invoke(args, timeout=45)

    def cancel(
        self,
        *,
        target: str,
        window: str | None = None,
        guard: ChatGuard | None = None,
        restore_focus: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        args = self._base_args("cancel", target, window=window)
        if guard is not None:
            args += guard.to_driver_args(for_open_chat=False)
        if not restore_focus:
            args.append("--no-restore-focus")
        return self.invoke(args, timeout=20)

    def wait(
        self,
        *,
        target: str,
        window: str | None = None,
        guard: ChatGuard | None = None,
        wait_sec: int = DEFAULT_DESKTOP_TIMEOUT_SEC,
        stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
        watch_file: str | None = None,
        restore_focus: bool = True,
        baseline: dict[str, Any] | BaselineSignal | None = None,
    ) -> tuple[int, dict[str, Any]]:
        args = self._base_args("wait", target, window=window)
        self._append_wait_and_guard(
            args,
            guard=guard,
            wait_sec=wait_sec,
            stall_timeout_sec=stall_timeout_sec,
            watch_file=watch_file,
            restore_focus=restore_focus,
        )
        sig = baseline if isinstance(baseline, BaselineSignal) else BaselineSignal.from_dict(baseline)
        if sig is not None:
            args += sig.to_driver_args()
        return self.invoke(args, timeout=max(wait_sec + 30, 60))

    def inspect(
        self,
        *,
        target: str,
        window: str | None = None,
        query: str | None = None,
        max_depth: int = 56,
        max_nodes: int = 400,
    ) -> tuple[int, dict[str, Any]]:
        args = self._base_args("inspect", target, window=window) + [
            "--max-depth", str(max_depth), "--max-nodes", str(max_nodes),
        ]
        if query:
            args += ["--query", query]
        return self.invoke(args, timeout=30)

    def act(
        self,
        *,
        target: str,
        path: str,
        op: str,
        window: str | None = None,
        text: str | None = None,
        replace: bool = False,
        restore_focus: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        if not validate_ax_path(path):
            return EXIT_ERROR, {
                "ok": False,
                "errorClass": "config",
                "error": f"Invalid --path '{path}': expected dot-separated indices starting with 0 (e.g. '0.2.1.4').",
            }
        if op not in ("press", "click", "focus-paste"):
            return EXIT_ERROR, {"ok": False, "errorClass": "config", "error": f"Unsupported --op '{op}'."}
        tmp_file: str | None = None
        try:
            args = self._base_args("act", target, window=window) + ["--path", path, "--op", op]
            if op == "focus-paste":
                if not text:
                    return EXIT_ERROR, {"ok": False, "errorClass": "config", "error": "act --op focus-paste requires --prompt/--text."}
                fd, tmp_file = tempfile.mkstemp(prefix="agent_ctrl_act_", suffix=".txt")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                args += ["--file", tmp_file]
                if replace:
                    args.append("--replace")
            if not restore_focus:
                args.append("--no-restore-focus")
            return self.invoke(args, timeout=30)
        finally:
            if tmp_file:
                Path(tmp_file).unlink(missing_ok=True)

    def window_op(
        self,
        *,
        target: str,
        op: str,
        window: str | None = None,
        frame: tuple[int, int, int, int] | None = None,
        other_app: str | None = None,
        other_window: str | None = None,
        mode: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        args = self._base_args("window-op", target, window=window) + ["--op", op]
        if frame is not None:
            args += ["--frame", f"{frame[0]},{frame[1]},{frame[2]},{frame[3]}"]
        if other_app:
            args += ["--other-app", self._adapters.normalize(other_app)]
        if other_window:
            args += ["--other-window", other_window]
        if mode:
            args += ["--mode", mode]
        return self.invoke(args, timeout=25)


DEFAULT_DRIVER_CLIENT = DesktopDriverClient()


# MARK: - Backward-Compatible Module Facade

def invoke_driver(driver_args: list[str], *, timeout: int = 45) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.invoke(driver_args, timeout=timeout)


def desktop_discover(*, target: str | None = None, prompt_permissions: bool = False) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.discover(target=target, prompt_permissions=prompt_permissions)


def desktop_status(*, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.status(target=target, window=window)


def desktop_read(*, target: str, window: str | None = None, turns: int = 10) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.read(target=target, window=window, turns=turns)


def desktop_new_chat(
    *,
    target: str,
    window: str | None = None,
    workspace_name: str | None = None,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.new_chat(
        target=target,
        window=window,
        workspace_name=workspace_name,
        restore_focus=restore_focus,
    )


def desktop_send(
    *,
    target: str,
    prompt: str,
    window: str | None = None,
    expected_chat: str | None = None,
    expected_workspace: str | None = None,
    chat_rank: int | None = None,
    verify_turn: str | None = None,
    verify_replies: tuple[str, ...] | list[str] = (),
    verify: str | None = None,
    wait_sec: int = DEFAULT_DESKTOP_TIMEOUT_SEC,
    stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    watch_file: str | None = None,
    restore_focus: bool = True,
    allow_focus_fallback: bool = True,
) -> tuple[int, dict[str, Any]]:
    guard = ChatGuard(
        expected_chat=expected_chat,
        expected_workspace=expected_workspace,
        chat_rank=chat_rank,
        verify_turn=verify_turn,
        verify_replies=tuple(verify_replies),
    )
    return DEFAULT_DRIVER_CLIENT.send(
        target=target,
        prompt=prompt,
        window=window,
        guard=guard,
        verify=verify,
        wait_sec=wait_sec,
        stall_timeout_sec=stall_timeout_sec,
        watch_file=watch_file,
        restore_focus=restore_focus,
        allow_focus_fallback=allow_focus_fallback,
    )


def desktop_click(
    *,
    target: str,
    window: str | None = None,
    expected_chat: str | None = None,
    expected_workspace: str | None = None,
    chat_rank: int | None = None,
    verify_turn: str | None = None,
    verify_replies: tuple[str, ...] | list[str] = (),
    action_id: str | None = None,
    label: str | None = None,
    wait_sec: int = 0,
    stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    watch_file: str | None = None,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    guard = ChatGuard(
        expected_chat=expected_chat,
        expected_workspace=expected_workspace,
        chat_rank=chat_rank,
        verify_turn=verify_turn,
        verify_replies=tuple(verify_replies),
    )
    return DEFAULT_DRIVER_CLIENT.click(
        target=target,
        window=window,
        guard=guard,
        action_id=action_id,
        label=label,
        wait_sec=wait_sec,
        stall_timeout_sec=stall_timeout_sec,
        watch_file=watch_file,
        restore_focus=restore_focus,
    )


def desktop_answer(
    *,
    target: str,
    window: str | None = None,
    expected_chat: str | None = None,
    expected_workspace: str | None = None,
    chat_rank: int | None = None,
    verify_turn: str | None = None,
    verify_replies: tuple[str, ...] | list[str] = (),
    options: list[str] | tuple[str, ...] = (),
    text: str | None = None,
    skip: bool = False,
    no_submit: bool = False,
    wait_sec: int = DEFAULT_DESKTOP_TIMEOUT_SEC,
    stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    watch_file: str | None = None,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    guard = ChatGuard(
        expected_chat=expected_chat,
        expected_workspace=expected_workspace,
        chat_rank=chat_rank,
        verify_turn=verify_turn,
        verify_replies=tuple(verify_replies),
    )
    return DEFAULT_DRIVER_CLIENT.answer(
        target=target,
        window=window,
        guard=guard,
        options=options,
        text=text,
        skip=skip,
        no_submit=no_submit,
        wait_sec=wait_sec,
        stall_timeout_sec=stall_timeout_sec,
        watch_file=watch_file,
        restore_focus=restore_focus,
    )


def desktop_chats(*, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.chats(target=target, window=window)


def desktop_open_chat(
    *,
    target: str,
    title: str,
    window: str | None = None,
    workspace: str | None = None,
    rank: int | None = None,
    verify_turn: str | None = None,
    verify_replies: tuple[str, ...] | list[str] = (),
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    guard = ChatGuard(
        expected_workspace=workspace,
        chat_rank=rank,
        verify_turn=verify_turn,
        verify_replies=tuple(verify_replies),
    )
    return DEFAULT_DRIVER_CLIENT.open_chat(
        target=target,
        title=title,
        window=window,
        guard=guard,
        restore_focus=restore_focus,
    )


def desktop_cancel(
    *,
    target: str,
    window: str | None = None,
    expected_chat: str | None = None,
    expected_workspace: str | None = None,
    chat_rank: int | None = None,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    guard = ChatGuard(
        expected_chat=expected_chat,
        expected_workspace=expected_workspace,
        chat_rank=chat_rank,
    )
    return DEFAULT_DRIVER_CLIENT.cancel(target=target, window=window, guard=guard, restore_focus=restore_focus)


def desktop_wait(
    *,
    target: str,
    window: str | None = None,
    expected_chat: str | None = None,
    expected_workspace: str | None = None,
    chat_rank: int | None = None,
    verify_turn: str | None = None,
    verify_replies: tuple[str, ...] | list[str] = (),
    wait_sec: int = DEFAULT_DESKTOP_TIMEOUT_SEC,
    stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    watch_file: str | None = None,
    restore_focus: bool = True,
    baseline: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    guard = ChatGuard(
        expected_chat=expected_chat,
        expected_workspace=expected_workspace,
        chat_rank=chat_rank,
        verify_turn=verify_turn,
        verify_replies=tuple(verify_replies),
    )
    return DEFAULT_DRIVER_CLIENT.wait(
        target=target,
        window=window,
        guard=guard,
        wait_sec=wait_sec,
        stall_timeout_sec=stall_timeout_sec,
        watch_file=watch_file,
        restore_focus=restore_focus,
        baseline=baseline,
    )


def desktop_inspect(
    *,
    target: str,
    window: str | None = None,
    query: str | None = None,
    max_depth: int = 56,
    max_nodes: int = 400,
) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.inspect(
        target=target,
        window=window,
        query=query,
        max_depth=max_depth,
        max_nodes=max_nodes,
    )


def desktop_act(
    *,
    target: str,
    path: str,
    op: str,
    window: str | None = None,
    text: str | None = None,
    replace: bool = False,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.act(
        target=target,
        path=path,
        op=op,
        window=window,
        text=text,
        replace=replace,
        restore_focus=restore_focus,
    )


def desktop_window_op(
    *,
    target: str,
    op: str,
    window: str | None = None,
    frame: tuple[int, int, int, int] | None = None,
    other_app: str | None = None,
    other_window: str | None = None,
    mode: str | None = None,
) -> tuple[int, dict[str, Any]]:
    return DEFAULT_DRIVER_CLIENT.window_op(
        target=target,
        op=op,
        window=window,
        frame=frame,
        other_app=other_app,
        other_window=other_window,
        mode=mode,
    )


if __name__ == "__main__":
    if "--ensure-driver" in sys.argv[1:]:
        p, err = ensure_desktop_driver(force_rebuild="--force" in sys.argv[1:])
        print(str(p) if p else (err or "driver build failed"))
        sys.exit(0 if p else EXIT_ERROR)
