"""Lifecycle manager for compiling, bundling, and ad-hoc signing AgentControllerDriver.app on macOS."""

from __future__ import annotations

import hashlib
import os
import platform
import plistlib
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import cache_dir, scripts_dir

DRIVER_BUNDLE_ID = "com.agibuild.agent-controller-driver"
# ponytail: an identifier-only designated requirement keeps the user's macOS grant (Accessibility / Input Monitoring)
# valid across every rebuild and skill update -> grant once. Ceiling: any local code signed with this identifier
# inherits the grant. Upgrade path: sign with a per-machine self-signed cert and require `certificate leaf = H"<hash>"`.
STABLE_REQUIREMENT = f'designated => identifier "{DRIVER_BUNDLE_ID}"'


def swift_source_path() -> Path:
    return scripts_dir() / "desktop-ax-driver.swift"


def driver_app_path() -> Path:
    """Stable .app bundle identity so macOS TCC grants attach once and survive rebuilds/updates."""
    return cache_dir() / "AgentControllerDriver.app"


def driver_binary_path() -> Path:
    return driver_app_path() / "Contents" / "MacOS" / "desktop-ax-driver"


def driver_hash_path() -> Path:
    """Stored outside the signed .app bundle so writing the stamp never invalidates codesign."""
    return cache_dir() / "driver.sha256"


def has_xcode_clt() -> bool:
    """Check whether Xcode or Command Line Tools are installed without triggering macOS's GUI install popup."""
    proc = subprocess.run(["xcode-select", "-p"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    dev_dir = proc.stdout.strip()
    return proc.returncode == 0 and bool(dev_dir) and Path(dev_dir).is_dir()


def find_swiftc() -> str | None:
    candidates: list[str] = []
    found = shutil.which("swiftc")
    if found:
        candidates.append(found)
    for cand in ("/opt/homebrew/bin/swiftc", "/usr/bin/swiftc"):
        if cand not in candidates:
            candidates.append(cand)
    for candidate in candidates:
        path = Path(candidate)
        if not (path.is_file() and os.access(candidate, os.X_OK)):
            continue
        if str(path.resolve()) == "/usr/bin/swiftc" and not has_xcode_clt():
            continue
        return candidate
    return None


def has_stable_requirement(app: Path) -> bool:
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
    combined = out.stdout + out.stderr
    return DRIVER_BUNDLE_ID in combined and "cdhash" not in combined


def read_bundle_version(app_path: Path) -> str | None:
    plist_path = app_path / "Contents" / "Info.plist"
    try:
        with plist_path.open("rb") as fh:
            info = plistlib.load(fh)
        val = info.get("CFBundleVersion") if isinstance(info, dict) else None
        return str(val).strip() if isinstance(val, str) and val.strip() else None
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None


def driver_needs_build(
    src_hash: str,
    bin_path: Path,
    hash_path: Path,
    app_path: Path,
    *,
    force_rebuild: bool = False,
) -> bool:
    if force_rebuild or not bin_path.is_file():
        return True
    try:
        stored = hash_path.read_text(encoding="utf-8").strip()
    except OSError:
        stored = ""
    if stored != src_hash:
        return True
    if read_bundle_version(app_path) != src_hash[:12]:
        return True
    return not has_stable_requirement(app_path)


class DriverBuildManager:
    """Manages read-only build probes and flock-serialized atomic builds of AgentControllerDriver.app."""

    def app_path(self) -> Path:
        return driver_app_path()

    def build_status(self) -> dict[str, Any]:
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
            needs_rebuild = driver_needs_build(src_hash, bin_path, hash_path, app)
        else:
            needs_rebuild = True
        return {
            "platform": plat,
            "built": built,
            "built_at": built_at,
            "bundle_version": read_bundle_version(app) if built else None,
            "source_sha256": source_sha256,
            "needs_rebuild": needs_rebuild,
            "swiftc_available": find_swiftc() is not None,
            "app_path": str(app),
        }

    def ensure_built(self, *, force_rebuild: bool = False) -> tuple[Path | None, str | None]:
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

        if not driver_needs_build(src_hash, bin_path, hash_path, app, force_rebuild=force_rebuild):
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
                if not driver_needs_build(src_hash, bin_path, hash_path, app, force_rebuild=force_rebuild):
                    return bin_path, None
                return self._compile_and_sign(
                    swiftc=swiftc,
                    src=src,
                    src_hash=src_hash,
                    app=app,
                    bin_path=bin_path,
                    hash_path=hash_path,
                    cache_root=cache_root,
                )
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _compile_and_sign(
        self,
        *,
        swiftc: str,
        src: Path,
        src_hash: str,
        app: Path,
        bin_path: Path,
        hash_path: Path,
        cache_root: Path,
    ) -> tuple[Path | None, str | None]:
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = bin_path.with_suffix(".tmp")
        if bin_path.is_file() and not has_stable_requirement(app):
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
                        "CFBundleIdentifier": DRIVER_BUNDLE_ID,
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
                ["codesign", "--force", "--sign", "-", f"-r={STABLE_REQUIREMENT}", str(app)],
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

        try:
            os.utime(app, None)
        except OSError:
            pass

        legacy_bin_dir = cache_root / "bin"
        if legacy_bin_dir.is_dir() and not legacy_bin_dir.is_symlink():
            shutil.rmtree(legacy_bin_dir, ignore_errors=True)

        return bin_path, None


DEFAULT_DRIVER_MANAGER = DriverBuildManager()
