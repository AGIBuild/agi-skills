"""macOS Desktop Accessibility transport wrapping desktop-ax-driver.swift."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .models import (
    DESKTOP_ALIASES,
    DESKTOP_TARGETS,
    EXIT_ERROR,
    cache_dir,
    parse_json_stream,
    scripts_dir,
)


def normalize_desktop_target(target: str) -> str:
    low = target.lower()
    mapped = DESKTOP_ALIASES.get(low, low)
    if mapped not in DESKTOP_TARGETS:
        raise ValueError(f"Unsupported desktop target '{target}'. Supported Tier 1 desktop apps: cursor, vscode (alias: copilot).")
    return mapped


def swift_source_path() -> Path:
    return scripts_dir() / "desktop-ax-driver.swift"


def driver_binary_path() -> Path:
    return cache_dir() / "bin" / "desktop-ax-driver"


def find_swiftc() -> str | None:
    found = shutil.which("swiftc")
    if found:
        return found
    for candidate in ("/usr/bin/swiftc", "/opt/homebrew/bin/swiftc"):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def ensure_desktop_driver(*, force_rebuild: bool = False) -> tuple[Path | None, str | None]:
    if platform.system() != "Darwin":
        return None, "Desktop Accessibility control requires macOS (Darwin). Use --transport cli on Linux/Windows."

    src = swift_source_path()
    if not src.is_file():
        return None, f"Missing Swift desktop engine source at {src}"

    bin_path = driver_binary_path()
    needs_build = force_rebuild or not bin_path.is_file()
    if not needs_build:
        try:
            needs_build = src.stat().st_mtime > bin_path.stat().st_mtime
        except OSError:
            needs_build = True

    if not needs_build:
        return bin_path, None

    swiftc = find_swiftc()
    if not swiftc:
        return None, "swiftc not found; install Xcode Command Line Tools (xcode-select --install)."

    bin_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = bin_path.with_suffix(".tmp")
    print(f"Compiling desktop-ax-driver -> {bin_path}", file=sys.stderr)
    proc = subprocess.run(
        [swiftc, "-O", str(src), "-o", str(tmp_out)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        tmp_out.unlink(missing_ok=True)
        return None, f"swiftc failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"

    os.chmod(tmp_out, 0o755)
    tmp_out.replace(bin_path)
    return bin_path, None


def detect_caller_desktop_host() -> str | None:
    """Best-effort detection of which Desktop IDE is currently hosting this controller invocation."""
    env = os.environ
    term_prog = (env.get("TERM_PROGRAM") or "").lower()
    if "cursor" in term_prog or env.get("CURSOR_TRACE_ID") or env.get("CURSOR_AGENT"):
        return "cursor"
    if term_prog == "vscode" or env.get("VSCODE_PID") or env.get("VSCODE_IPC_HOOK_CLI") or env.get("COPILOT_CLI"):
        return "vscode"
    # Check ancestor process command line as fallback (e.g. VS Code Copilot SDK runtime)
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


def invoke_driver(driver_args: list[str], *, timeout: int = 45) -> tuple[int, dict[str, Any]]:
    bin_path, err = ensure_desktop_driver()
    if err or bin_path is None:
        return EXIT_ERROR, {"ok": False, "error": err or "Desktop driver unavailable"}

    args = list(driver_args)
    if "--compact" not in args:
        args.append("--compact")

    proc = subprocess.run(
        [str(bin_path)] + args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)

    objs = parse_json_stream(proc.stdout)
    if objs:
        return proc.returncode, objs[-1]
    return proc.returncode, {
        "ok": proc.returncode == 0,
        "error": proc.stderr.strip() or f"desktop-ax-driver exited with {proc.returncode}",
        "raw_output": proc.stdout.strip()[:1000],
    }


def desktop_discover(*, target: str | None = None) -> tuple[int, dict[str, Any]]:
    args = ["discover"]
    if target:
        args += ["--app", normalize_desktop_target(target)]
    return invoke_driver(args, timeout=30)


def desktop_status(*, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
    args = ["status", "--app", normalize_desktop_target(target)]
    if window:
        args += ["--window", window]
    return invoke_driver(args, timeout=30)


def desktop_read(*, target: str, window: str | None = None, turns: int = 10) -> tuple[int, dict[str, Any]]:
    args = ["read", "--app", normalize_desktop_target(target), "--turns", str(turns)]
    if window:
        args += ["--window", window]
    return invoke_driver(args, timeout=30)


def desktop_new_chat(
    *,
    target: str,
    window: str | None = None,
    workspace_name: str | None = None,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    args = ["new-chat", "--app", normalize_desktop_target(target)]
    if window:
        args += ["--window", window]
    if workspace_name:
        args += ["--workspace-name", workspace_name]
    if not restore_focus:
        args.append("--no-restore-focus")
    return invoke_driver(args, timeout=30)


def desktop_send(
    *,
    target: str,
    prompt: str,
    window: str | None = None,
    verify: str | None = None,
    wait_sec: int = 180,
    restore_focus: bool = True,
    allow_focus_fallback: bool = True,
) -> tuple[int, dict[str, Any]]:
    fd, tmp_file = tempfile.mkstemp(prefix="agent_ctrl_prompt_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        args = ["send", "--app", normalize_desktop_target(target), "--file", tmp_file, "--wait", str(wait_sec)]
        if window:
            args += ["--window", window]
        if verify:
            args += ["--verify", verify]
        if not restore_focus:
            args.append("--no-restore-focus")
        if not allow_focus_fallback:
            args.append("--no-focus-fallback")
        return invoke_driver(args, timeout=max(wait_sec + 30, 60))
    finally:
        Path(tmp_file).unlink(missing_ok=True)


def desktop_click(
    *,
    target: str,
    window: str | None = None,
    action_id: str | None = None,
    label: str | None = None,
    wait_sec: int = 0,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    args = ["click", "--app", normalize_desktop_target(target), "--wait", str(wait_sec)]
    if window:
        args += ["--window", window]
    if action_id:
        args += ["--action-id", action_id]
    if label:
        args += ["--label", label]
    if not restore_focus:
        args.append("--no-restore-focus")
    return invoke_driver(args, timeout=max(wait_sec + 30, 45))


def desktop_cancel(*, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
    args = ["cancel", "--app", normalize_desktop_target(target)]
    if window:
        args += ["--window", window]
    return invoke_driver(args, timeout=20)


def desktop_wait(
    *,
    target: str,
    window: str | None = None,
    wait_sec: int = 180,
    restore_focus: bool = True,
    baseline: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    args = ["wait", "--app", normalize_desktop_target(target), "--wait", str(wait_sec)]
    if window:
        args += ["--window", window]
    if not restore_focus:
        args.append("--no-restore-focus")
    if baseline:
        args += [
            "--baseline-count", str(baseline.get("assistantCount", 0)),
            "--baseline-anchors", str(baseline.get("completionAnchors", 0)),
            "--baseline-tail", str(baseline.get("tailSignature", "")),
        ]
    return invoke_driver(args, timeout=max(wait_sec + 30, 60))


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
    args = ["window-op", "--app", normalize_desktop_target(target), "--op", op]
    if window:
        args += ["--window", window]
    if frame is not None:
        args += ["--frame", f"{frame[0]},{frame[1]},{frame[2]},{frame[3]}"]
    if other_app:
        args += ["--other-app", normalize_desktop_target(other_app)]
    if other_window:
        args += ["--other-window", other_window]
    if mode:
        args += ["--mode", mode]
    return invoke_driver(args, timeout=25)
