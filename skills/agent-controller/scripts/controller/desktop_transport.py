"""macOS Desktop Accessibility transport wrapping desktop-ax-driver.swift."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import (
    DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    DEFAULT_DESKTOP_TIMEOUT_SEC,
    DESKTOP_ALIASES,
    DESKTOP_TARGETS,
    EXIT_ERROR,
    EXIT_TIMEOUT,
    cache_dir,
    parse_json_stream,
    scripts_dir,
)

_HEARTBEAT_SEC = 15  # silence longer than this on a long driver call looks like a hang
_AX_PATH_RE = re.compile(r"^0(\.\d+){0,95}$")


def adapters_dir() -> Path:
    return scripts_dir() / "adapters"


def load_adapter_keys() -> tuple[set[str], dict[str, str]]:
    """Read available adapter keys & aliases from scripts/adapters/*.json (falls back to built-in constants)."""
    keys: set[str] = set(DESKTOP_TARGETS)
    aliases: dict[str, str] = dict(DESKTOP_ALIASES)
    adir = adapters_dir()
    if adir.is_dir():
        for f in sorted(adir.glob("*.json")):
            try:
                spec = json.loads(f.read_text(encoding="utf-8"))
                k = str(spec.get("key") or "").strip().lower()
                if k:
                    keys.add(k)
                    for a in spec.get("aliases") or []:
                        al = str(a).strip().lower()
                        if al:
                            aliases[al] = k
            except (OSError, json.JSONDecodeError):
                continue
    return keys, aliases


def normalize_desktop_target(target: str) -> str:
    low = target.lower()
    keys, aliases = load_adapter_keys()
    mapped = aliases.get(low, low)
    if mapped not in keys:
        raise ValueError(f"Unsupported desktop target '{target}'. Loaded desktop adapters: {', '.join(sorted(keys))}.")
    return mapped


def validate_ax_path(path: str) -> bool:
    return bool(_AX_PATH_RE.match(path))


def swift_source_path() -> Path:
    return scripts_dir() / "desktop-ax-driver.swift"


_DRIVER_ID = "com.agibuild.agent-controller-driver"
# ponytail: an identifier-only designated requirement keeps the user's macOS grant (Accessibility / Input Monitoring)
# valid across every rebuild and skill update -> grant once. Ceiling: any local code signed with this identifier
# inherits the grant. Upgrade path: sign with a per-machine self-signed cert and require `certificate leaf = H"<hash>"`.
_STABLE_REQUIREMENT = f'designated => identifier "{_DRIVER_ID}"'


def _has_stable_requirement(app: Path) -> bool:
    try:
        out = subprocess.run(
            ["codesign", "-d", "-r-", str(app)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return _DRIVER_ID in (out.stdout + out.stderr) and "cdhash" not in (out.stdout + out.stderr)


def driver_app_path() -> Path:
    """The driver ships as its own .app so macOS TCC grants (Accessibility, Input Monitoring) attach to a
    stable identity instead of whatever detached helper (e.g. an agent daemon) happens to run the controller."""
    return cache_dir() / "AgentControllerDriver.app"


def driver_binary_path() -> Path:
    return driver_app_path() / "Contents" / "MacOS" / "desktop-ax-driver"


def driver_hash_path() -> Path:
    """Stored outside the signed .app bundle so writing the stamp never invalidates codesign."""
    return cache_dir() / "driver.sha256"


def _has_xcode_clt() -> bool:
    """Check whether Xcode or Command Line Tools are installed without triggering macOS's GUI install popup."""
    proc = subprocess.run(["xcode-select", "-p"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    dev_dir = proc.stdout.strip()
    return proc.returncode == 0 and bool(dev_dir) and Path(dev_dir).is_dir()


def find_swiftc() -> str | None:
    candidates: list[str] = []
    found = shutil.which("swiftc")
    if found:
        candidates.append(found)
    for c in ("/opt/homebrew/bin/swiftc", "/usr/bin/swiftc"):
        if c not in candidates:
            candidates.append(c)
    for candidate in candidates:
        p = Path(candidate)
        if not (p.is_file() and os.access(candidate, os.X_OK)):
            continue
        # /usr/bin/swiftc is always present on macOS as an xcrun shim even when Xcode CLT is missing.
        if str(p.resolve()) == "/usr/bin/swiftc" and not _has_xcode_clt():
            continue
        return candidate
    return None


def _read_bundle_version(app_path: Path) -> str | None:
    plist_path = app_path / "Contents" / "Info.plist"
    try:
        with plist_path.open("rb") as fh:
            info = plistlib.load(fh)
        val = info.get("CFBundleVersion") if isinstance(info, dict) else None
        return str(val).strip() if isinstance(val, str) and val.strip() else None
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None


def _driver_needs_build(src_hash: str, bin_path: Path, hash_path: Path, app_path: Path, *, force_rebuild: bool = False) -> bool:
    if force_rebuild or not bin_path.is_file():
        return True
    try:
        stored = hash_path.read_text(encoding="utf-8").strip()
    except OSError:
        stored = ""
    if stored != src_hash:
        return True
    if _read_bundle_version(app_path) != src_hash[:12]:
        return True
    return not _has_stable_requirement(app_path)


def driver_build_status() -> dict[str, Any]:
    """Read-only probe of macOS Swift desktop driver build state (never compiles or modifies files)."""
    sys_name = platform.system()
    plat = sys_name.lower()
    if sys_name != "Darwin":
        return {
            "platform": plat,
            "built": False,
            "needs_rebuild": False,
            "swiftc_available": False,
            "app_path": None,
        }

    app = driver_app_path()
    bin_path = driver_binary_path()
    hash_path = driver_hash_path()
    src = swift_source_path()
    built = bin_path.is_file()
    built_at: str | None = None
    if built:
        try:
            built_at = datetime.fromtimestamp(bin_path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except OSError:
            built_at = None
    source_sha256: str | None = None
    if src.is_file():
        src_hash = hashlib.sha256(src.read_bytes()).hexdigest()
        source_sha256 = src_hash[:12]
        needs_rebuild = _driver_needs_build(src_hash, bin_path, hash_path, app)
    else:
        needs_rebuild = True
    return {
        "platform": plat,
        "built": built,
        "built_at": built_at,
        "bundle_version": _read_bundle_version(app) if built else None,
        "source_sha256": source_sha256,
        "needs_rebuild": needs_rebuild,
        "swiftc_available": find_swiftc() is not None,
        "app_path": str(app),
    }


def ensure_desktop_driver(*, force_rebuild: bool = False) -> tuple[Path | None, str | None]:
    if platform.system() != "Darwin":
        return None, "Desktop Accessibility control requires macOS (Darwin). Use --transport cli on Linux/Windows."

    import fcntl

    src = swift_source_path()
    if not src.is_file():
        return None, f"Missing Swift desktop engine source at {src}"

    bin_path = driver_binary_path()
    hash_path = driver_hash_path()
    app = driver_app_path()
    src_hash = hashlib.sha256(src.read_bytes()).hexdigest()

    if not _driver_needs_build(src_hash, bin_path, hash_path, app, force_rebuild=force_rebuild):
        return bin_path, None

    swiftc = find_swiftc()
    if not swiftc:
        return None, (
            "Xcode Command Line Tools (swiftc) not installed. "
            "Run 'xcode-select --install' once (takes ~2 min), then retry—or pass --transport cli."
        )

    cache_root = cache_dir()
    cache_root.mkdir(parents=True, exist_ok=True)
    lock_path = cache_root / "driver.build.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            # Double-check under lock so concurrent callers don't duplicate compilation.
            if not _driver_needs_build(src_hash, bin_path, hash_path, app, force_rebuild=force_rebuild):
                return bin_path, None

            bin_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_out = bin_path.with_suffix(".tmp")
            if bin_path.is_file() and not _has_stable_requirement(app):  # legacy cdhash-bound build: grants are void once
                print(
                    "NOTICE: desktop driver re-signed with a stable identity; macOS needs Accessibility/Input Monitoring granted "
                    "ONE more time (never again after that). If the next call reports a missing permission, run "
                    "'python3 scripts/agent_controller.py grant-accessibility'.",
                    file=sys.stderr,
                )
            print(f"Compiling desktop-ax-driver -> {bin_path}", file=sys.stderr)
            try:
                proc = subprocess.run(
                    [swiftc, "-O", str(src), "-o", str(tmp_out)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                tmp_out.unlink(missing_ok=True)
                return None, "swiftc timed out after 120s"
            if proc.returncode != 0:
                tmp_out.unlink(missing_ok=True)
                return None, f"swiftc failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"

            os.chmod(tmp_out, 0o755)
            tmp_out.replace(bin_path)

            bundle_ver = src_hash[:12]
            plist_path = app / "Contents" / "Info.plist"
            plist_tmp = plist_path.with_suffix(".plist.tmp")
            try:
                with plist_tmp.open("wb") as fh:
                    plistlib.dump(
                        {
                            "CFBundleIdentifier": _DRIVER_ID,
                            "CFBundleName": "AgentControllerDriver",
                            "CFBundleExecutable": bin_path.name,
                            "CFBundlePackageType": "APPL",
                            "CFBundleShortVersionString": bundle_ver,
                            "CFBundleVersion": bundle_ver,
                            "LSUIElement": True,
                        },
                        fh,
                    )
                plist_tmp.replace(plist_path)
            except OSError as exc:
                plist_tmp.unlink(missing_ok=True)
                return None, f"failed to write Info.plist: {exc}"

            try:
                sign = subprocess.run(
                    ["codesign", "--force", "--sign", "-", f"-r={_STABLE_REQUIREMENT}", str(app)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return None, "codesign timed out after 30s"
            if sign.returncode != 0:
                return None, f"codesign failed: {sign.stderr.strip()}"

            hash_tmp = hash_path.with_suffix(".sha256.tmp")
            try:
                hash_tmp.write_text(src_hash + "\n", encoding="utf-8")
                hash_tmp.replace(hash_path)
            except OSError as exc:
                hash_tmp.unlink(missing_ok=True)
                return None, f"failed to write driver hash: {exc}"

            # Sync outer .app mtime so Finder and LaunchServices reflect the latest build without breaking codesign.
            try:
                os.utime(app, None)
            except OSError:
                pass

            # Clean up legacy pre-.app bare binary directory if present (never follow symlinks).
            legacy_bin_dir = cache_root / "bin"
            if legacy_bin_dir.is_dir() and not legacy_bin_dir.is_symlink():
                shutil.rmtree(legacy_bin_dir, ignore_errors=True)

            return bin_path, None
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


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
        return EXIT_ERROR, {"ok": False, "errorClass": "config", "error": err or "Desktop driver unavailable"}

    args = list(driver_args)
    if "--adapters-dir" not in args:
        args += ["--adapters-dir", str(adapters_dir())]
    if "--compact" not in args:
        args.append("--compact")

    # Launch via LaunchServices so the .app (not the caller's process tree) is the TCC client.
    # `open -W` drops the exit code, so the driver mirrors it into AC_RC_FILE.
    # The unique --run-id (ignored by the driver) lets us kill exactly our own instance on timeout.
    run_id = uuid.uuid4().hex[:8]
    with tempfile.TemporaryDirectory(prefix="agent_ctrl_drv_") as tmp:
        out, err_f, rc_f = (Path(tmp) / n for n in ("out", "err", "rc"))
        for f in (out, err_f):
            f.touch()
        proc = subprocess.Popen(
            ["open", "-W", "-n", "-a", str(driver_app_path()), "--stdout", str(out), "--stderr", str(err_f),
             "--env", f"AC_RC_FILE={rc_f}", "--args", *args, "--run-id", run_id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        t0 = time.monotonic()
        seen, next_beat = 0, t0 + _HEARTBEAT_SEC
        while proc.poll() is None:
            now = time.monotonic()
            if now - t0 > timeout:
                # `open -W` does not stop the app it launched; kill our instance explicitly.
                subprocess.run(["pkill", "-f", "--", f"run-id {run_id}"], check=False)
                proc.wait()
                return EXIT_TIMEOUT, {"ok": False, "error": f"desktop driver '{args[0]}' did not finish within {timeout}s; instance killed."}
            text = err_f.read_text(errors="replace")  # stream driver stderr as it is produced
            if len(text) > seen:
                print(text[seen:], end="", file=sys.stderr, flush=True)
                seen = len(text)
            if now >= next_beat:
                print(f"[driver] '{args[0]}' still running ({int(now - t0)}s / max {timeout}s)", file=sys.stderr, flush=True)
                next_beat = now + _HEARTBEAT_SEC
            time.sleep(0.5)
        text = err_f.read_text(errors="replace")
        if len(text) > seen:
            print(text[seen:], end="", file=sys.stderr, flush=True)
        stdout, stderr = out.read_text(errors="replace"), text.strip()
        launch_err = (proc.stderr.read() or "").strip()
        rc = int(rc_f.read_text()) if rc_f.is_file() else EXIT_ERROR

    objs = parse_json_stream(stdout)
    if objs:
        return rc, objs[-1]
    return rc, {
        "ok": rc == 0,
        "error": launch_err or stderr or f"desktop-ax-driver exited with {rc} without a result (crashed or failed to launch)",
        "raw_output": stdout.strip()[:1000],
    }


def desktop_discover(*, target: str | None = None, prompt_permissions: bool = False) -> tuple[int, dict[str, Any]]:
    args = ["discover"] + (["--prompt-permissions"] if prompt_permissions else [])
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
    expected_chat: str | None = None,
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
        args = [
            "send", "--app", normalize_desktop_target(target), "--file", tmp_file,
            "--wait", str(wait_sec), "--stall-timeout", str(stall_timeout_sec),
        ]
        if window:
            args += ["--window", window]
        if expected_chat:
            args += ["--expected-chat", expected_chat]
        if verify:
            args += ["--verify", verify]
        if watch_file:
            args += ["--watch-file", watch_file]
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
    stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    watch_file: str | None = None,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    args = [
        "click", "--app", normalize_desktop_target(target),
        "--wait", str(wait_sec), "--stall-timeout", str(stall_timeout_sec),
    ]
    if window:
        args += ["--window", window]
    if action_id:
        args += ["--action-id", action_id]
    if label:
        args += ["--label", label]
    if watch_file:
        args += ["--watch-file", watch_file]
    if not restore_focus:
        args.append("--no-restore-focus")
    return invoke_driver(args, timeout=max(wait_sec + 30, 45))


def desktop_chats(*, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
    args = ["chats", "--app", normalize_desktop_target(target)]
    if window:
        args += ["--window", window]
    return invoke_driver(args, timeout=30)


def desktop_open_chat(
    *,
    target: str,
    title: str,
    window: str | None = None,
    restore_focus: bool = True,
) -> tuple[int, dict[str, Any]]:
    args = ["open-chat", "--app", normalize_desktop_target(target), "--title", title]
    if window:
        args += ["--window", window]
    if not restore_focus:
        args.append("--no-restore-focus")
    return invoke_driver(args, timeout=45)


def desktop_cancel(*, target: str, window: str | None = None) -> tuple[int, dict[str, Any]]:
    args = ["cancel", "--app", normalize_desktop_target(target)]
    if window:
        args += ["--window", window]
    return invoke_driver(args, timeout=20)


def desktop_wait(
    *,
    target: str,
    window: str | None = None,
    wait_sec: int = DEFAULT_DESKTOP_TIMEOUT_SEC,
    stall_timeout_sec: int = DEFAULT_DESKTOP_STALL_TIMEOUT_SEC,
    watch_file: str | None = None,
    restore_focus: bool = True,
    baseline: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    args = [
        "wait", "--app", normalize_desktop_target(target),
        "--wait", str(wait_sec), "--stall-timeout", str(stall_timeout_sec),
    ]
    if window:
        args += ["--window", window]
    if watch_file:
        args += ["--watch-file", watch_file]
    if not restore_focus:
        args.append("--no-restore-focus")
    if baseline:
        args += [
            "--baseline-count", str(baseline.get("assistantCount", 0)),
            "--baseline-anchors", str(baseline.get("completionAnchors", 0)),
            "--baseline-tail", str(baseline.get("tailSignature", "")),
        ]
    return invoke_driver(args, timeout=max(wait_sec + 30, 60))


def desktop_inspect(
    *,
    target: str,
    window: str | None = None,
    query: str | None = None,
    max_depth: int = 56,
    max_nodes: int = 400,
) -> tuple[int, dict[str, Any]]:
    args = [
        "inspect", "--app", normalize_desktop_target(target),
        "--max-depth", str(max_depth), "--max-nodes", str(max_nodes),
    ]
    if window:
        args += ["--window", window]
    if query:
        args += ["--query", query]
    return invoke_driver(args, timeout=30)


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
        args = ["act", "--app", normalize_desktop_target(target), "--path", path, "--op", op]
        if window:
            args += ["--window", window]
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
        return invoke_driver(args, timeout=30)
    finally:
        if tmp_file:
            Path(tmp_file).unlink(missing_ok=True)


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


if __name__ == "__main__":
    if "--ensure-driver" in sys.argv[1:]:
        p, err = ensure_desktop_driver(force_rebuild="--force" in sys.argv[1:])
        print(str(p) if p else (err or "driver build failed"))
        sys.exit(0 if p else EXIT_ERROR)
