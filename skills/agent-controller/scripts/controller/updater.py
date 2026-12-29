"""Version inspection and one-call updater for agent-controller.

Design invariants:
- Single source of truth for both `check-version` and `update --check`.
- Never self-downloads tarballs or mutates files directly: delegates strictly to
  allowlisted `git pull --ff-only` or `skills update/add` subprocesses (shell=False).
- Fail-closed on unmanaged copies, unwritable paths, dirty worktrees, non-main branches,
  and active in-flight desktop sessions.
- Enforces a single monotonic timeout budget across all phases.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import desktop_transport, session_store
from .models import EXIT_ERROR, EXIT_OK, prune_empty

SKILL_NAME = "agent-controller"
UPSTREAM_REPO = "AGIBuild/agi-skills"
UPSTREAM_GIT_URL = f"https://github.com/{UPSTREAM_REPO}.git"
UPSTREAM_BRANCH = "main"
UPSTREAM_API_SHA_URL = f"https://api.github.com/repos/{UPSTREAM_REPO}/commits/{UPSTREAM_BRANCH}"
INSTALL_COMMAND = f"npx -y skills add {UPSTREAM_REPO} --skill {SKILL_NAME} -g -y"
CLONE_COMMAND = f"git clone {UPSTREAM_GIT_URL} ~/agi-skills"
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CHECK_VERSION_MIN_TIMEOUT = 1
CHECK_VERSION_DEFAULT_TIMEOUT = 20
CHECK_VERSION_MAX_TIMEOUT = 120
UPDATE_MIN_TIMEOUT = 10
UPDATE_DEFAULT_TIMEOUT = 180
UPDATE_MAX_TIMEOUT = 600
UPDATE_REMOTE_PROBE_CAP_SEC = 45
REMOTE_CACHE_TTL_SEC = 1800
REMOTE_CACHE_STALE_MAX_SEC = 7 * 24 * 3600
REMOTE_RETRY_DELAY_SEC = 0.8


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "echo"
    return env


def find_git() -> str | None:
    candidates: list[str] = []
    found = shutil.which("git")
    if found:
        candidates.append(found)
    if platform.system() == "Darwin":
        for c in ("/opt/homebrew/bin/git", "/usr/local/bin/git"):
            if c not in candidates:
                candidates.append(c)
    for candidate in candidates:
        p = Path(candidate)
        if not (p.is_file() and os.access(candidate, os.X_OK)):
            continue
        # /usr/bin/git on macOS is an xcrun shim that opens a GUI popup when Xcode CLT is missing.
        if platform.system() == "Darwin" and str(p.resolve()) == "/usr/bin/git" and not desktop_transport._has_xcode_clt():
            continue
        return candidate
    return None


def find_skills_runner() -> list[str] | None:
    """Locate an executable `skills` CLI or `npx` without invoking a shell."""
    extra_dirs = ("/opt/homebrew/bin", "/usr/local/bin") if platform.system() == "Darwin" else ()
    for bin_name, prefix in (("skills", []), ("npx", ["-y", "skills"])):
        candidates: list[str] = []
        found = shutil.which(bin_name)
        if found:
            candidates.append(found)
        for d in extra_dirs:
            c = str(Path(d) / bin_name)
            if c not in candidates:
                candidates.append(c)
        for candidate in candidates:
            p = Path(candidate)
            if p.is_file() and os.access(candidate, os.X_OK):
                return [candidate, *prefix]
    return None


def read_installed_skill_info(lock_path: Path | None = None) -> dict[str, Any]:
    path = lock_path if lock_path is not None else (Path.home() / ".agents" / ".skill-lock.json")
    empty: dict[str, Any] = {"commit": None, "updated_at": None, "source": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(data, dict):
        return empty
    skills = data.get("skills")
    if not isinstance(skills, dict):
        return empty
    entry = skills.get(SKILL_NAME)
    if not isinstance(entry, dict):
        return empty

    raw_commit = str(entry.get("commit") or "").strip().lower()
    commit = raw_commit if _COMMIT_SHA_RE.match(raw_commit) else None
    raw_updated = entry.get("updatedAt") or entry.get("installedAt")
    updated_at = raw_updated.strip() if isinstance(raw_updated, str) and raw_updated.strip() else None
    raw_source = entry.get("source")
    source = raw_source.strip() if isinstance(raw_source, str) and raw_source.strip() else None
    return {"commit": commit, "updated_at": updated_at, "source": source}


def detect_install_mode(
    script_path: Path | None = None,
    lock_path: Path | None = None,
) -> dict[str, Any]:
    """Identify whether this skill runs from a git checkout or a skills-CLI managed install."""
    default_script = Path(__file__).resolve().parent.parent / "agent_controller.py"
    resolved_script = (script_path or default_script).resolve()
    skill_dir = resolved_script.parent.parent
    resolved_lock = lock_path if lock_path is not None else (Path.home() / ".agents" / ".skill-lock.json")

    cur = skill_dir
    for _ in range(4):
        if (cur / ".git").exists():
            return {
                "mode": "git",
                "skill_dir": str(skill_dir),
                "repo_root": str(cur),
                "lock_path": str(resolved_lock),
            }
        if cur.parent == cur:
            break
        cur = cur.parent

    expected_cli_dir = (resolved_lock.parent / "skills" / SKILL_NAME).resolve()
    lock_info = read_installed_skill_info(resolved_lock)
    if skill_dir == expected_cli_dir and (lock_info.get("commit") or lock_info.get("source")):
        return {
            "mode": "skills_cli",
            "skill_dir": str(skill_dir),
            "repo_root": None,
            "lock_path": str(resolved_lock),
        }

    return {
        "mode": "unmanaged",
        "skill_dir": str(skill_dir),
        "repo_root": None,
        "lock_path": str(resolved_lock),
    }


def _default_remote_cache_path() -> Path:
    override = os.environ.get("AGENT_CONTROLLER_CACHE_DIR")
    base = Path(override).expanduser() if override else (Path.home() / ".cache" / "agent-controller")
    return base / "remote-head.json"


def _read_remote_cache(cache_path: Path) -> tuple[str | None, str | None, float | None]:
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, None, None
    if not isinstance(data, dict) or data.get("branch") != UPSTREAM_BRANCH:
        return None, None, None
    raw_commit = str(data.get("commit") or "").strip().lower()
    if not _COMMIT_SHA_RE.match(raw_commit):
        return None, None, None
    checked_at = data.get("checked_at")
    if not isinstance(checked_at, str) or not checked_at.strip():
        return None, None, None
    try:
        ts = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        age_sec = (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds()
    except ValueError:
        return None, None, None
    return raw_commit, checked_at, age_sec


def _write_remote_cache(cache_path: Path, commit: str) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "repo": UPSTREAM_REPO,
            "branch": UPSTREAM_BRANCH,
            "commit": commit,
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        tmp = cache_path.with_name(f"{cache_path.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        # Best-effort cache persistence; never fail version inspection on read-only cache dirs.
        pass


def _probe_remote_head_http(timeout_sec: float) -> tuple[str, str | None, bool]:
    """Fetch 40-byte commit SHA from GitHub REST API (1 HTTPS round-trip)."""
    req = urllib.request.Request(
        UPSTREAM_API_SHA_URL,
        headers={
            "Accept": "application/vnd.github.sha",
            "User-Agent": "agent-controller-updater",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=max(1.0, float(timeout_sec))) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(256).decode("utf-8", errors="replace").strip().lower()
            if status == 200 and _COMMIT_SHA_RE.match(body):
                return "ok", body, False
            return "unreachable", f"GitHub API returned unexpected payload (HTTP {status})", status >= 500
    except urllib.error.HTTPError as exc:
        retryable = exc.code >= 500
        return "unreachable", f"GitHub API HTTP {exc.code}", retryable
    except (TimeoutError, socket.timeout):
        return "timeout", f"GitHub API timed out after {int(round(timeout_sec))}s", True
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            return "timeout", f"GitHub API timed out after {int(round(timeout_sec))}s", True
        return "unreachable", f"GitHub API unreachable ({reason})", True
    except OSError as exc:
        return "unreachable", f"GitHub API failed ({exc.__class__.__name__})", True


def _probe_remote_head_git(timeout_sec: int) -> dict[str, Any]:
    git_bin = find_git()
    if not git_bin:
        return {"status": "unavailable", "branch": UPSTREAM_BRANCH, "commit": None, "error": "git binary not available"}

    expected_ref = f"refs/heads/{UPSTREAM_BRANCH}"
    try:
        proc = subprocess.run(
            [git_bin, "-c", "credential.helper=", "ls-remote", "--heads", UPSTREAM_GIT_URL, expected_ref],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(1, int(timeout_sec)),
            env=_git_env(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"git ls-remote timed out after {timeout_sec}s"}
    except OSError as exc:
        return {"status": "unreachable", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"git ls-remote failed ({exc.__class__.__name__})"}

    if proc.returncode != 0:
        return {"status": "unreachable", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"git ls-remote exited with {proc.returncode}"}

    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == expected_ref and _COMMIT_SHA_RE.match(parts[0].lower()):
            return {"status": "checked", "branch": UPSTREAM_BRANCH, "commit": parts[0].lower()}

    return {"status": "unreachable", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"branch '{UPSTREAM_BRANCH}' not found on remote"}


def fetch_remote_head(
    timeout: int,
    *,
    use_cache: bool = True,
    cache_path: Path | None = None,
    cache_ttl_sec: int = REMOTE_CACHE_TTL_SEC,
    http_probe: Callable[[float], tuple[str, str | None, bool]] | None = None,
    git_probe: Callable[[int], dict[str, Any]] | None = None,
    retry_delay_sec: float = REMOTE_RETRY_DELAY_SEC,
) -> dict[str, Any]:
    """Resilient remote HEAD lookup: fresh local cache -> 40B HTTPS API (with retry) -> git ls-remote fallback."""
    resolved_cache = cache_path if cache_path is not None else _default_remote_cache_path()
    cached_sha, cached_at, cache_age = _read_remote_cache(resolved_cache)

    if use_cache and cached_sha and cached_at and cache_age is not None and 0 <= cache_age <= cache_ttl_sec:
        return {
            "status": "checked",
            "branch": UPSTREAM_BRANCH,
            "commit": cached_sha,
            "cached": True,
            "cached_at": cached_at,
        }

    stale_meta: dict[str, Any] = {}
    if cached_sha and cached_at and cache_age is not None and cache_age <= REMOTE_CACHE_STALE_MAX_SEC:
        stale_meta = {"last_known_commit": cached_sha, "last_checked_at": cached_at}

    budget = MonotonicBudget(max(1, int(timeout)))
    run_http = http_probe or _probe_remote_head_http
    run_git = git_probe or _probe_remote_head_git

    last_status = "unreachable"
    last_error = "remote lookup failed"

    # Phase 1: Lightweight 40-byte HTTPS SHA probe (retry fast transient errors; if timed out and git exists, switch to git fallback)
    has_git = git_probe is not None or find_git() is not None
    http_cap = max(1, int(round(max(1, timeout) * (0.6 if has_git else 0.55))))
    for attempt in range(2):
        rem = budget.remaining(http_cap if attempt == 0 else None)
        if rem is None:
            break
        status, val, retryable = run_http(rem)
        if status == "ok" and val and _COMMIT_SHA_RE.match(val):
            _write_remote_cache(resolved_cache, val)
            return {"status": "checked", "branch": UPSTREAM_BRANCH, "commit": val}
        last_status = status
        last_error = val or last_error
        if not retryable or attempt == 1:
            break
        # If HTTP timed out and git fallback is available with <= 50% budget left, pivot directly to git ls-remote
        rem_after = budget.remaining()
        if rem_after is None or rem_after < 2:
            break
        if status == "timeout" and has_git and rem_after <= max(2, int(timeout * 0.5)):
            break
        if retry_delay_sec > 0:
            time.sleep(min(retry_delay_sec, max(0.0, rem_after - 1.0)))

    # Phase 2: Fallback to git ls-remote within the remaining monotonic budget
    git_rem = budget.remaining()
    if git_rem is not None:
        git_res = run_git(git_rem)
        if git_res.get("status") == "checked" and git_res.get("commit"):
            _write_remote_cache(resolved_cache, git_res["commit"])
            return git_res
        if git_res.get("status") != "unavailable":
            last_status = str(git_res.get("status") or last_status)
            last_error = str(git_res.get("error") or last_error)

    out: dict[str, Any] = {
        "status": last_status,
        "branch": UPSTREAM_BRANCH,
        "commit": None,
        "error": last_error,
    }
    out.update(stale_meta)
    return out


def read_git_repo_state(repo_root: Path, git_bin: str | None = None, timeout: int = 10) -> dict[str, Any]:
    """Single atomic read-only git probe returning HEAD commit, branch name, and dirty state."""
    gbin = git_bin or find_git()
    empty: dict[str, Any] = {"commit": None, "branch": None, "dirty": False, "error": None}
    if not gbin:
        empty["error"] = "git binary not available"
        return empty
    try:
        proc = subprocess.run(
            [gbin, "-C", str(repo_root), "status", "--porcelain=v2", "--branch"],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        empty["error"] = f"git probe failed ({exc.__class__.__name__})"
        return empty

    if proc.returncode != 0:
        empty["error"] = f"git status exited with {proc.returncode}"
        return empty

    commit: str | None = None
    branch: str | None = None
    dirty = False
    for line in (proc.stdout or "").splitlines():
        if line.startswith("# branch.oid "):
            raw = line[len("# branch.oid "):].strip().lower()
            if _COMMIT_SHA_RE.match(raw):
                commit = raw
        elif line.startswith("# branch.head "):
            raw_b = line[len("# branch.head "):].strip()
            branch = raw_b or None
        elif line.startswith("#"):
            continue
        elif line.strip():
            dirty = True

    return {
        "commit": commit,
        "branch": branch,
        "dirty": dirty,
        "error": None if commit else "unable to resolve git HEAD",
    }


def resolve_version_status(installed_commit: str | None, remote_commit: str | None) -> str:
    if not installed_commit or not remote_commit:
        return "unverified"
    return "up_to_date" if installed_commit == remote_commit else "update_available"


def _unwritable_paths(paths: list[Path]) -> list[str]:
    bad: list[str] = []
    for p in paths:
        target = p if p.exists() else p.parent
        if target.exists() and not os.access(target, os.W_OK):
            bad.append(str(p))
    return bad


def _run_subprocess_bounded(
    argv: list[str],
    *,
    timeout: int,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    max_chars: int = 16384,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(cwd) if cwd else None,
            check=False,
        )
        return proc.returncode, (proc.stdout or "")[-max_chars:], (proc.stderr or "")[-max_chars:]
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s"
    except OSError as exc:
        return 1, "", f"command failed to launch ({exc.__class__.__name__})"


def _find_skill_status_in_obj(obj: Any) -> str | None:
    if isinstance(obj, dict):
        if obj.get("name") == SKILL_NAME:
            st = obj.get("status")
            if isinstance(st, str) and st.strip():
                return st.strip().lower()
        for v in obj.values():
            found = _find_skill_status_in_obj(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_skill_status_in_obj(item)
            if found:
                return found
    return None


def _parse_skills_cli_json_status(stdout: str) -> str | None:
    """Extract skill status from JSON printed by `skills update/check --json` (handles nested objects/arrays)."""
    text = (stdout or "").strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    # Check index 0 and every line start so multi-line prose prefixes before the JSON root are skipped cleanly.
    starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]
    for pos in starts:
        while pos < len(text) and text[pos] in " \t\r":
            pos += 1
        if pos >= len(text) or text[pos] not in "[{":
            continue
        try:
            parsed, _ = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            continue
        found = _find_skill_status_in_obj(parsed)
        if found:
            return found
    return None


def _run_fresh_driver_rebuild(script_path: Path, timeout: int, *, force: bool = False) -> dict[str, Any]:
    """Build macOS desktop-ax-driver in a fresh Python process using newly updated files on disk."""
    if platform.system() != "Darwin":
        return {"attempted": False, "ok": True, "rebuilt": False, "detail": "non-macOS platform"}
    scripts_dir = script_path.resolve().parent
    argv = [sys.executable, "-m", "controller.desktop_transport", "--ensure-driver"]
    if force:
        argv.append("--force")
    rc, out, err = _run_subprocess_bounded(argv, timeout=timeout, cwd=scripts_dir)
    msg = (out.strip() or err.strip())[:400]
    return {"attempted": True, "ok": rc == 0, "rebuilt": rc == 0, "detail": msg}


def _run_fresh_self_test(script_path: Path, timeout: int) -> dict[str, Any]:
    """Run self-test in a fresh Python process so tests verify the newly updated files on disk."""
    rc, out, err = _run_subprocess_bounded(
        [sys.executable, str(script_path.resolve()), "self-test"],
        timeout=timeout,
    )
    parsed: dict[str, Any] = {}
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                parsed = {}
            break
    if parsed and "passed" in parsed and "total" in parsed:
        return {"ok": rc == 0 and bool(parsed.get("ok")), "passed": parsed["passed"], "total": parsed["total"]}
    return {"ok": False, "error": (err.strip() or out.strip() or f"self-test exited with {rc}")[:400]}


def _default_active_desktop_sessions() -> list[str]:
    return session_store.DEFAULT_SESSION_REPOSITORY.active_desktop_session_ids()


def _sparse(payload: dict[str, Any], *, keep: tuple[str, ...] = ("ok",)) -> dict[str, Any]:
    out = prune_empty(payload, keep_keys=keep)
    for k, v in list(out.items()):
        if isinstance(v, dict):
            sub_keep = tuple(sk for sk in ("ok", "built", "needs_rebuild", "swiftc_available", "dirty") if sk in v)
            out[k] = prune_empty(v, keep_keys=sub_keep)
    return out


class MonotonicBudget:
    """Single monotonic timeout budget shared across all update phases."""

    def __init__(self, timeout_sec: int) -> None:
        self.total_sec = timeout_sec
        self._deadline = time.monotonic() + timeout_sec

    def remaining(self, cap: int | None = None) -> int | None:
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            return None
        left = max(1, int(rem))
        return min(left, cap) if cap is not None else left


@dataclass(frozen=True)
class UpdateDependencies:
    remote_fetcher: Callable[[int], dict[str, Any]]
    driver_probe: Callable[[], dict[str, Any]]
    git_probe: Callable[[Path], dict[str, Any]]
    command_runner: Callable[[list[str], int, dict[str, str] | None], tuple[int, str, str]]
    driver_rebuilder: Callable[[Path, int, bool], dict[str, Any]]
    self_tester: Callable[[Path, int], dict[str, Any]]
    skills_runner_finder: Callable[[], list[str] | None]
    git_finder: Callable[[], str | None]
    active_sessions_probe: Callable[[], list[str]]


@dataclass(frozen=True)
class InstallInspection:
    mode: str
    script_path: Path
    skill_dir: Path
    repo_root: Path | None
    lock_path: Path
    installed: dict[str, Any]
    write_targets: list[Path]
    status: str
    update_command: str | None
    git_state: dict[str, Any] | None = None


@dataclass(frozen=True)
class PullOutcome:
    updated: bool
    after_commit: str | None
    method: str
    skill_dir_confirmed_current: bool = False


class InstallModeStrategy(ABC):
    """Strategy interface encapsulating inspection, preflight guards, and pull for one install mode."""

    mode: str

    @abstractmethod
    def inspect(
        self,
        *,
        script_path: Path,
        skill_dir: Path,
        repo_root: Path | None,
        lock_path: Path,
        remote: dict[str, Any],
        deps: UpdateDependencies,
    ) -> InstallInspection:
        raise NotImplementedError

    def preflight_error(
        self,
        inspection: InstallInspection,
        *,
        need_pull: bool,
        deps: UpdateDependencies,
    ) -> dict[str, Any] | None:
        return None

    def writable_fix_paths(self, inspection: InstallInspection) -> list[str]:
        return [str(inspection.repo_root or inspection.skill_dir)]

    @abstractmethod
    def pull(
        self,
        inspection: InstallInspection,
        *,
        force: bool,
        budget_sec: int,
        deps: UpdateDependencies,
    ) -> tuple[PullOutcome | None, dict[str, Any] | None]:
        raise NotImplementedError


class GitInstallStrategy(InstallModeStrategy):
    mode = "git"

    def inspect(
        self,
        *,
        script_path: Path,
        skill_dir: Path,
        repo_root: Path | None,
        lock_path: Path,
        remote: dict[str, Any],
        deps: UpdateDependencies,
    ) -> InstallInspection:
        assert repo_root is not None
        git_state = deps.git_probe(repo_root)
        installed: dict[str, Any] = {
            "commit": git_state.get("commit"),
            "branch": git_state.get("branch"),
            "dirty": git_state.get("dirty"),
            "source": UPSTREAM_REPO,
        }
        branch = git_state.get("branch")
        if branch and branch != UPSTREAM_BRANCH:
            status = "non_main_branch"
            update_cmd = None
        else:
            status = resolve_version_status(installed.get("commit"), remote.get("commit"))
            update_cmd = f"python3 {shlex.quote(str(script_path))} update"
        return InstallInspection(
            mode=self.mode,
            script_path=script_path,
            skill_dir=skill_dir,
            repo_root=repo_root,
            lock_path=lock_path,
            installed=installed,
            write_targets=[repo_root / ".git", skill_dir],
            status=status,
            update_command=update_cmd,
            git_state=git_state,
        )

    def preflight_error(
        self,
        inspection: InstallInspection,
        *,
        need_pull: bool,
        deps: UpdateDependencies,
    ) -> dict[str, Any] | None:
        if not need_pull or inspection.repo_root is None:
            return None
        if not deps.git_finder():
            hint, options = _build_manual_update_guidance("git_missing", self, inspection)
            return _sparse(
                {
                    "ok": False,
                    "error": "git binary not available.",
                    "error_class": "config",
                    "requires_human": True,
                    "install_mode": self.mode,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        git_state = inspection.git_state or {}
        if git_state.get("dirty"):
            hint, options = _build_manual_update_guidance("dirty_worktree", self, inspection)
            return _sparse(
                {
                    "ok": False,
                    "error": f"Git working tree at '{inspection.repo_root}' has uncommitted changes; refusing to auto-pull.",
                    "error_class": "dirty_worktree",
                    "requires_human": True,
                    "install_mode": self.mode,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        cur_branch = git_state.get("branch")
        if cur_branch != UPSTREAM_BRANCH:
            hint, options = _build_manual_update_guidance("non_main_branch", self, inspection)
            return _sparse(
                {
                    "ok": False,
                    "error": f"Git checkout at '{inspection.repo_root}' is on branch '{cur_branch or 'unknown'}' (expected '{UPSTREAM_BRANCH}').",
                    "error_class": "config",
                    "requires_human": True,
                    "install_mode": self.mode,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        return None

    def pull(
        self,
        inspection: InstallInspection,
        *,
        force: bool,
        budget_sec: int,
        deps: UpdateDependencies,
    ) -> tuple[PullOutcome | None, dict[str, Any] | None]:
        assert inspection.repo_root is not None
        gbin = deps.git_finder()
        if not gbin:
            hint, options = _build_manual_update_guidance("git_missing", self, inspection)
            return None, _sparse(
                {
                    "ok": False,
                    "error": "git binary not available.",
                    "error_class": "config",
                    "requires_human": True,
                    "install_mode": self.mode,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        argv = [gbin, "-C", str(inspection.repo_root), "pull", "--ff-only", "origin", UPSTREAM_BRANCH]
        rc, out, err = deps.command_runner(argv, budget_sec, _git_env())
        if rc != 0:
            hint, options = _build_manual_update_guidance("git_pull_failed", self, inspection)
            return None, _sparse(
                {
                    "ok": False,
                    "error": f"git pull --ff-only failed (exit {rc}): {(err or out).strip()[:300]}",
                    "error_class": "timeout" if rc == 124 else "update_failed",
                    "retryable": rc == 124,
                    "install_mode": self.mode,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        after_state = deps.git_probe(inspection.repo_root)
        before_commit = inspection.installed.get("commit")
        after_commit = after_state.get("commit")
        updated = (after_commit != before_commit) if (before_commit and after_commit) else True
        return PullOutcome(updated=updated, after_commit=after_commit, method="git_pull_ff_only"), None


class SkillsCliInstallStrategy(InstallModeStrategy):
    mode = "skills_cli"

    def inspect(
        self,
        *,
        script_path: Path,
        skill_dir: Path,
        repo_root: Path | None,
        lock_path: Path,
        remote: dict[str, Any],
        deps: UpdateDependencies,
    ) -> InstallInspection:
        installed = read_installed_skill_info(lock_path)
        status = resolve_version_status(installed.get("commit"), remote.get("commit"))
        return InstallInspection(
            mode=self.mode,
            script_path=script_path,
            skill_dir=skill_dir,
            repo_root=None,
            lock_path=lock_path,
            installed=installed,
            write_targets=[skill_dir, skill_dir / "scripts", lock_path],
            status=status,
            update_command=f"python3 {shlex.quote(str(script_path))} update",
        )

    def writable_fix_paths(self, inspection: InstallInspection) -> list[str]:
        return [str(inspection.skill_dir), str(inspection.lock_path)]

    def pull(
        self,
        inspection: InstallInspection,
        *,
        force: bool,
        budget_sec: int,
        deps: UpdateDependencies,
    ) -> tuple[PullOutcome | None, dict[str, Any] | None]:
        srun = deps.skills_runner_finder()
        if not srun:
            hint, options = _build_manual_update_guidance("skills_runner_missing", self, inspection)
            return None, _sparse(
                {
                    "ok": False,
                    "error": "Neither 'skills' nor 'npx' was found in PATH.",
                    "error_class": "config",
                    "requires_human": True,
                    "install_mode": self.mode,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        if force:
            argv = [*srun, "add", UPSTREAM_REPO, "--skill", SKILL_NAME, "-g", "-y"]
            method = "skills_add_reinstall"
        else:
            argv = [*srun, "update", SKILL_NAME, "-g", "-y", "--json"]
            method = "skills_update"
        rc, out, err = deps.command_runner(argv, budget_sec, None)
        cli_status = _parse_skills_cli_json_status(out)
        combined_low = f"{out}\n{err}".lower()
        if rc != 0 or cli_status in ("failed", "error") or "failed to update" in combined_low:
            hint, options = _build_manual_update_guidance("skills_update_failed", self, inspection)
            return None, _sparse(
                {
                    "ok": False,
                    "error": f"skills CLI update failed (exit {rc}): {(err or out).strip()[:300]}",
                    "error_class": "timeout" if rc == 124 else "update_failed",
                    "retryable": True,
                    "install_mode": self.mode,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        before_commit = inspection.installed.get("commit")
        after_commit = read_installed_skill_info(inspection.lock_path).get("commit")
        confirmed_current = False
        if before_commit and after_commit and after_commit == before_commit:
            updated = False
            if not force and (cli_status in ("up_to_date", "skipped") or "up to date" in (out or "").lower()):
                confirmed_current = True
        else:
            updated = True
        return PullOutcome(
            updated=updated,
            after_commit=after_commit,
            method=method,
            skill_dir_confirmed_current=confirmed_current,
        ), None


class UnmanagedInstallStrategy(InstallModeStrategy):
    mode = "unmanaged"

    def inspect(
        self,
        *,
        script_path: Path,
        skill_dir: Path,
        repo_root: Path | None,
        lock_path: Path,
        remote: dict[str, Any],
        deps: UpdateDependencies,
    ) -> InstallInspection:
        return InstallInspection(
            mode=self.mode,
            script_path=script_path,
            skill_dir=skill_dir,
            repo_root=None,
            lock_path=lock_path,
            installed={},
            write_targets=[skill_dir],
            status=resolve_version_status(None, remote.get("commit")),
            update_command=INSTALL_COMMAND,
        )

    def pull(
        self,
        inspection: InstallInspection,
        *,
        force: bool,
        budget_sec: int,
        deps: UpdateDependencies,
    ) -> tuple[PullOutcome | None, dict[str, Any] | None]:
        hint, options = _build_manual_update_guidance("unmanaged", self, inspection)
        return None, _sparse(
            {
                "ok": False,
                "error": f"Skill directory '{inspection.skill_dir}' is neither a git checkout nor tracked in '{inspection.lock_path}'.",
                "error_class": "config",
                "requires_human": True,
                "install_mode": self.mode,
                "hint": hint,
                "manual_update_options": options,
            }
        )


INSTALL_STRATEGIES: dict[str, InstallModeStrategy] = {
    "git": GitInstallStrategy(),
    "skills_cli": SkillsCliInstallStrategy(),
    "unmanaged": UnmanagedInstallStrategy(),
}


def _manual_option(
    opt_id: str,
    label: str,
    *,
    command: str | None = None,
    note: str | None = None,
) -> dict[str, str]:
    item: dict[str, str] = {"id": opt_id, "label": label}
    if command:
        item["command"] = command
    if note:
        item["note"] = note
    return item


def _build_manual_update_guidance(
    reason: str,
    strategy: InstallModeStrategy,
    inspection: InstallInspection,
    *,
    active_sessions: list[str] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """Single source of truth for actionable manual update guidance & alternatives."""
    quoted_script = shlex.quote(str(inspection.script_path))
    update_cmd = f"python3 {quoted_script} update"
    quoted_repo = shlex.quote(str(inspection.repo_root)) if inspection.repo_root else None
    quoted_scripts_dir = shlex.quote(str(inspection.script_path.parent))
    use_installed_opt = _manual_option(
        "use_installed",
        "Continue with the currently installed version",
        note="Read-only execution works without updating if the latest upstream commit is not required right now.",
    )
    clone_opt = _manual_option(
        "manual_git_clone",
        "Clone a separate user-writable copy (no sudo or Node.js required)",
        command=f"{CLONE_COMMAND} && python3 ~/agi-skills/skills/{SKILL_NAME}/scripts/agent_controller.py check-version",
    )

    if reason == "permission":
        raw_fix_paths = list(dict.fromkeys(strategy.writable_fix_paths(inspection)))
        fix_paths = " ".join(shlex.quote(p) for p in raw_fix_paths)
        manual_cmd = (
            f"git -C {quoted_repo} pull --ff-only origin {UPSTREAM_BRANCH}"
            if (inspection.mode == "git" and quoted_repo)
            else INSTALL_COMMAND
        )
        if os.name == "posix":
            fix_and_manual = f'sudo chown -R "$(id -un):$(id -gn)" {fix_paths} && {manual_cmd}'
            primary = _manual_option(
                "fix_ownership_and_manual_update",
                (
                    "Restore directory ownership and pull manually (recommended)"
                    if inspection.mode == "git"
                    else "Restore directory ownership and update manually via npx (recommended)"
                ),
                command=fix_and_manual,
            )
            hint = (
                f"Fix ownership then update manually: {fix_and_manual} — "
                "or pick an alternative in manual_update_options (direct npx update, no-sudo clone, or keep using the installed version)."
            )
        else:
            primary = _manual_option(
                "fix_permissions_and_manual_update",
                (
                    "Grant write permissions and pull manually (recommended)"
                    if inspection.mode == "git"
                    else "Grant write permissions and update manually via npx (recommended)"
                ),
                command=manual_cmd,
                note=f"Restore user write access on {', '.join(raw_fix_paths)} first, then run this command.",
            )
            hint = (
                f"Restore write permissions on {', '.join(raw_fix_paths)} then update manually: {manual_cmd} — "
                "or pick an alternative in manual_update_options."
            )
        npx_opt = _manual_option(
            "manual_npx_update",
            "Update manually via npx skills CLI",
            command=INSTALL_COMMAND,
            note="Requires write access to ~/.agents; avoid running npx with sudo so skill files stay user-owned.",
        )
        return hint, [primary, npx_opt, clone_opt, use_installed_opt]

    if reason == "unmanaged":
        options = [
            _manual_option(
                "reinstall_skills_cli",
                "Install as a managed skill via skills CLI (recommended)",
                command=INSTALL_COMMAND,
            ),
            clone_opt,
            use_installed_opt,
        ]
        return f"Install as a managed skill via: {INSTALL_COMMAND} — or choose an alternative in manual_update_options.", options

    if reason == "dirty_worktree" and quoted_repo:
        stash_cmd = f"git -C {quoted_repo} stash push -u && {update_cmd} && git -C {quoted_repo} stash pop"
        options = [
            _manual_option(
                "stash_and_update",
                "Stash local changes, update, and re-apply",
                command=stash_cmd,
            ),
            _manual_option(
                "clean_and_update",
                "Commit or clean local changes, then re-run update",
                command=f"git -C {quoted_repo} status",
                note=f"After committing or discarding changes, run: {update_cmd}",
            ),
            _manual_option(
                "reinstall_skills_cli",
                "Install a separate global copy without touching this checkout",
                command=INSTALL_COMMAND,
            ),
            use_installed_opt,
        ]
        return f"Commit/stash local changes before updating (e.g. {stash_cmd}) — or choose an alternative in manual_update_options.", options

    if reason == "non_main_branch" and quoted_repo:
        switch_cmd = f"git -C {quoted_repo} switch {UPSTREAM_BRANCH} && {update_cmd}"
        is_dirty = bool((inspection.git_state or {}).get("dirty"))
        options = [
            _manual_option(
                "switch_main_and_update",
                f"Switch to '{UPSTREAM_BRANCH}' and run auto-update",
                command=switch_cmd,
                note="Commit or stash local changes before switching branches." if is_dirty else None,
            ),
            _manual_option(
                "manual_merge_origin_main",
                f"Stay on this branch and merge origin/{UPSTREAM_BRANCH} manually",
                command=f"git -C {quoted_repo} fetch origin {UPSTREAM_BRANCH} && git -C {quoted_repo} merge origin/{UPSTREAM_BRANCH}",
            ),
            _manual_option(
                "reinstall_skills_cli",
                "Install a separate global copy without leaving your branch",
                command=INSTALL_COMMAND,
            ),
            use_installed_opt,
        ]
        return f"Switch to '{UPSTREAM_BRANCH}' to auto-update ({switch_cmd}) — or choose an alternative in manual_update_options.", options

    if reason == "git_missing":
        options = [
            _manual_option(
                "install_git_and_update",
                "Install Git, then re-run auto-update",
                command=f"xcode-select --install && {update_cmd}" if platform.system() == "Darwin" else update_cmd,
                note="Ensure `git` is installed and on PATH before running update.",
            ),
            _manual_option(
                "reinstall_skills_cli",
                "Update via skills CLI instead of git",
                command=INSTALL_COMMAND,
            ),
            use_installed_opt,
        ]
        return f"Install git or update via skills CLI: {INSTALL_COMMAND}", options

    if reason == "git_pull_failed" and quoted_repo:
        manual_pull = f"git -C {quoted_repo} fetch origin {UPSTREAM_BRANCH} && git -C {quoted_repo} pull --ff-only origin {UPSTREAM_BRANCH}"
        options = [
            _manual_option(
                "retry_update",
                "Retry auto-update with an extended timeout",
                command=f"{update_cmd} --timeout 300",
            ),
            _manual_option(
                "manual_git_pull",
                "Fetch and pull manually to inspect network or diverged history",
                command=manual_pull,
            ),
            _manual_option(
                "reinstall_skills_cli",
                "Install a fresh global copy via skills CLI",
                command=INSTALL_COMMAND,
            ),
            use_installed_opt,
        ]
        return f"Pull manually ({manual_pull}) or reinstall via {INSTALL_COMMAND}.", options

    if reason == "skills_runner_missing":
        options = [
            _manual_option(
                "install_node_and_update",
                "Install Node.js/npm so npx is available, then reinstall via skills CLI",
                command=INSTALL_COMMAND,
            ),
            clone_opt,
            use_installed_opt,
        ]
        return f"Install Node.js/npm and run: {INSTALL_COMMAND} — or clone directly without Node.js ({CLONE_COMMAND}).", options

    if reason == "skills_update_failed":
        options = [
            _manual_option(
                "reinstall_skills_cli",
                "Reinstall directly via skills CLI (recommended)",
                command=INSTALL_COMMAND,
            ),
            _manual_option(
                "retry_update_force",
                "Retry one-call update with --force and extended timeout",
                command=f"{update_cmd} --force --timeout 300",
            ),
            clone_opt,
            use_installed_opt,
        ]
        return f"Retry manually via: {INSTALL_COMMAND} — or choose an alternative in manual_update_options.", options

    if reason == "active_session":
        stop_cmd = (
            f"python3 {quoted_script} stop --session {shlex.quote(active_sessions[0])} && {update_cmd}"
            if active_sessions
            else update_cmd
        )
        options = [
            _manual_option(
                "stop_sessions_and_update",
                "Stop active desktop session(s) cleanly, then re-run update (recommended)",
                command=stop_cmd,
            ),
            _manual_option(
                "force_update",
                "Force update immediately while sessions remain open",
                command=f"{update_cmd} --force",
            ),
        ]
        return f"Stop active desktop sessions first (e.g. {stop_cmd}), or force with: {update_cmd} --force", options

    if reason == "driver_build_failed":
        rebuild_cmd = f"cd {quoted_scripts_dir} && python3 -m controller.desktop_transport --ensure-driver --force"
        options = [
            _manual_option(
                "rebuild_driver_manually",
                "Ensure Xcode CLT is installed and rebuild AgentControllerDriver.app manually",
                command=rebuild_cmd,
                note="Run `xcode-select --install` first if swiftc is missing.",
            ),
            _manual_option(
                "update_without_rebuild",
                "Finish update without driver rebuild or temporarily use CLI transport",
                command=f"{update_cmd} --no-rebuild",
                note="Desktop control needs a working Swift driver; pass `--transport cli` as a fallback.",
            ),
        ]
        return f"Rebuild the macOS driver manually ({rebuild_cmd}) or pass --no-rebuild / use --transport cli.", options

    if reason == "self_test_failed":
        test_cmd = f"python3 {quoted_script} self-test --pretty"
        reinstall_cmd = f"git -C {quoted_repo} status" if (inspection.mode == "git" and quoted_repo) else INSTALL_COMMAND
        options = [
            _manual_option(
                "inspect_self_test",
                "Run self-test with pretty JSON to inspect failing checks",
                command=test_cmd,
            ),
            _manual_option(
                "reinstall_clean",
                "Verify checkout or reinstall a clean copy",
                command=reinstall_cmd,
            ),
        ]
        return f"Inspect failures with: {test_cmd} — or reinstall cleanly via: {reinstall_cmd}", options

    # Default / timeout
    direct_cmd = (
        f"git -C {quoted_repo} pull --ff-only origin {UPSTREAM_BRANCH}"
        if (inspection.mode == "git" and quoted_repo)
        else INSTALL_COMMAND
    )
    options = [
        _manual_option(
            "manual_update_direct",
            "Update manually via git pull" if (inspection.mode == "git" and quoted_repo) else "Update manually via npx skills CLI (recommended)",
            command=direct_cmd,
        ),
        _manual_option(
            "retry_longer_timeout",
            "Retry auto-update with a larger timeout",
            command=f"{update_cmd} --timeout 300",
        ),
        _manual_option(
            "update_without_rebuild",
            "Update files first without rebuilding the macOS driver",
            command=f"{update_cmd} --no-rebuild",
        ),
    ]
    return f"Update manually via: {direct_cmd} — or retry with a longer timeout ({update_cmd} --timeout 300).", options


def execute_update(
    *,
    check_only: bool = False,
    force: bool = False,
    rebuild_driver: bool = True,
    run_self_test: bool = False,
    timeout: int = UPDATE_DEFAULT_TIMEOUT,
    use_cache: bool = True,
    script_path: Path | None = None,
    lock_path: Path | None = None,
    remote_fetcher: Callable[[int], dict[str, Any]] | None = None,
    driver_probe: Callable[[], dict[str, Any]] | None = None,
    git_probe: Callable[[Path], dict[str, Any]] | None = None,
    command_runner: Callable[[list[str], int, dict[str, str] | None], tuple[int, str, str]] | None = None,
    driver_rebuilder: Callable[[Path, int, bool], dict[str, Any]] | None = None,
    self_tester: Callable[[Path, int], dict[str, Any]] | None = None,
    skills_runner_finder: Callable[[], list[str] | None] | None = None,
    git_finder: Callable[[], str | None] | None = None,
    active_sessions_probe: Callable[[], list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    budget = MonotonicBudget(timeout)
    allow_cache = bool(check_only and use_cache)
    deps = UpdateDependencies(
        remote_fetcher=remote_fetcher or (lambda t: fetch_remote_head(t, use_cache=allow_cache)),
        driver_probe=driver_probe or desktop_transport.driver_build_status,
        git_probe=git_probe or read_git_repo_state,
        command_runner=command_runner or (lambda argv, t, env: _run_subprocess_bounded(argv, timeout=t, env=env)),
        driver_rebuilder=driver_rebuilder or (lambda sp, t, f: _run_fresh_driver_rebuild(sp, t, force=f)),
        self_tester=self_tester or _run_fresh_self_test,
        skills_runner_finder=skills_runner_finder or find_skills_runner,
        git_finder=git_finder or find_git,
        active_sessions_probe=active_sessions_probe or _default_active_desktop_sessions,
    )

    default_script = Path(__file__).resolve().parent.parent / "agent_controller.py"
    resolved_script = (script_path or default_script).resolve()
    resolved_lock = lock_path if lock_path is not None else (Path.home() / ".agents" / ".skill-lock.json")
    install = detect_install_mode(resolved_script, resolved_lock)
    strategy = INSTALL_STRATEGIES[install["mode"]]

    remote_cap = CHECK_VERSION_MAX_TIMEOUT if check_only else UPDATE_REMOTE_PROBE_CAP_SEC
    remote = deps.remote_fetcher(budget.remaining(remote_cap) or 1)
    driver_before = deps.driver_probe()
    inspection = strategy.inspect(
        script_path=resolved_script,
        skill_dir=Path(install["skill_dir"]),
        repo_root=Path(install["repo_root"]) if install.get("repo_root") else None,
        lock_path=resolved_lock,
        remote=remote,
        deps=deps,
    )
    unwritable = _unwritable_paths(inspection.write_targets)

    if check_only:
        blocked_reason: str | None = None
        if inspection.mode == "unmanaged":
            blocked_reason = "unmanaged"
        elif unwritable:
            blocked_reason = "permission"
        elif inspection.mode == "git" and inspection.status == "non_main_branch":
            blocked_reason = "non_main_branch"
        elif inspection.mode == "git" and (inspection.git_state or {}).get("dirty"):
            blocked_reason = "dirty_worktree"

        check_hint: str | None = None
        manual_options: list[dict[str, str]] | None = None
        effective_update_command = inspection.update_command
        if blocked_reason:
            check_hint, manual_options = _build_manual_update_guidance(blocked_reason, strategy, inspection)
            if blocked_reason == "permission" and manual_options and manual_options[0].get("command"):
                effective_update_command = manual_options[0]["command"]

        return EXIT_OK, _sparse(
            {
                "ok": True,
                "install_mode": inspection.mode,
                "skill_dir": str(inspection.skill_dir),
                "writable": not unwritable,
                "unwritable_paths": unwritable,
                "installed": inspection.installed,
                "remote": remote,
                "status": inspection.status,
                "driver": driver_before,
                "update_command": effective_update_command,
                "hint": check_hint,
                "manual_update_options": manual_options,
            },
            keep=("ok", "writable"),
        )

    if inspection.mode == "unmanaged":
        _, err_payload = strategy.pull(inspection, force=force, budget_sec=0, deps=deps)
        return EXIT_ERROR, err_payload or _sparse({"ok": False, "error": "Unmanaged installation."})

    if unwritable:
        hint, options = _build_manual_update_guidance("permission", strategy, inspection)
        return EXIT_ERROR, _sparse(
            {
                "ok": False,
                "error": f"Skill path is not writable by current user: {', '.join(unwritable)}",
                "error_class": "permission",
                "requires_human": True,
                "install_mode": inspection.mode,
                "unwritable_paths": unwritable,
                "hint": hint,
                "manual_update_options": options,
            }
        )

    before_commit = inspection.installed.get("commit")
    need_pull = force or inspection.status != "up_to_date"
    pre_needs_rebuild = rebuild_driver and (force or bool(driver_before.get("needs_rebuild")))

    static_err = strategy.preflight_error(inspection, need_pull=need_pull, deps=deps)
    if static_err is not None:
        return EXIT_ERROR, static_err

    if (need_pull or pre_needs_rebuild) and not force:
        active_desktop = deps.active_sessions_probe()
        if active_desktop:
            hint, options = _build_manual_update_guidance(
                "active_session", strategy, inspection, active_sessions=active_desktop
            )
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Refusing to update while {len(active_desktop)} active desktop session(s) exist.",
                    "error_class": "active_session",
                    "retryable": True,
                    "active_sessions": active_desktop,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )

    pull_outcome = PullOutcome(updated=False, after_commit=before_commit, method="skipped_up_to_date")
    if need_pull:
        pull_budget = budget.remaining()
        if pull_budget is None:
            hint, options = _build_manual_update_guidance("timeout", strategy, inspection)
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Update timed out after {timeout}s.",
                    "error_class": "timeout",
                    "retryable": True,
                    "hint": hint,
                    "manual_update_options": options,
                }
            )
        res_outcome, pull_err = strategy.pull(inspection, force=force, budget_sec=pull_budget, deps=deps)
        if pull_err is not None or res_outcome is None:
            return EXIT_ERROR, pull_err or _sparse({"ok": False, "error": "Update pull failed."})
        pull_outcome = res_outcome

    driver_result: dict[str, Any] = {"attempted": False, "ok": True, "rebuilt": False}
    if rebuild_driver and (pull_outcome.updated or force or bool(driver_before.get("needs_rebuild"))):
        drv_budget = budget.remaining(180)
        if drv_budget is None:
            hint, options = _build_manual_update_guidance("timeout", strategy, inspection)
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Update budget ({timeout}s) exhausted before driver rebuild.",
                    "error_class": "timeout",
                    "retryable": True,
                    "updated": pull_outcome.updated,
                    "before_commit": before_commit,
                    "after_commit": pull_outcome.after_commit,
                    "hint": hint,
                    "manual_update_options": options,
                },
                keep=("ok", "updated"),
            )
        driver_result = deps.driver_rebuilder(resolved_script, drv_budget, force)
        if not driver_result.get("ok"):
            hint, options = _build_manual_update_guidance("driver_build_failed", strategy, inspection)
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Driver rebuild failed: {driver_result.get('detail', '')}",
                    "error_class": "driver_build_failed",
                    "install_mode": inspection.mode,
                    "updated": pull_outcome.updated,
                    "before_commit": before_commit,
                    "after_commit": pull_outcome.after_commit,
                    "driver_rebuild": driver_result,
                    "hint": hint,
                    "manual_update_options": options,
                },
                keep=("ok", "updated"),
            )

    self_test_result: dict[str, Any] | None = None
    if run_self_test:
        st_budget = budget.remaining(120)
        if st_budget is None:
            hint, options = _build_manual_update_guidance("timeout", strategy, inspection)
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Update budget ({timeout}s) exhausted before self-test.",
                    "error_class": "timeout",
                    "retryable": True,
                    "updated": pull_outcome.updated,
                    "before_commit": before_commit,
                    "after_commit": pull_outcome.after_commit,
                    "hint": hint,
                    "manual_update_options": options,
                },
                keep=("ok", "updated"),
            )
        self_test_result = deps.self_tester(resolved_script, st_budget)
        if not self_test_result.get("ok"):
            hint, options = _build_manual_update_guidance("self_test_failed", strategy, inspection)
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": "Post-update self-test failed.",
                    "error_class": "self_test_failed",
                    "install_mode": inspection.mode,
                    "updated": pull_outcome.updated,
                    "before_commit": before_commit,
                    "after_commit": pull_outcome.after_commit,
                    "self_test": self_test_result,
                    "hint": hint,
                    "manual_update_options": options,
                },
                keep=("ok", "updated"),
            )

    final_status = resolve_version_status(pull_outcome.after_commit, remote.get("commit"))
    repo_head_ahead_other_skills = False
    if pull_outcome.skill_dir_confirmed_current:
        final_status = "up_to_date"
        repo_head_ahead_other_skills = bool(
            remote.get("commit") and pull_outcome.after_commit and remote.get("commit") != pull_outcome.after_commit
        )
    elif pull_outcome.updated and final_status == "unverified":
        final_status = "up_to_date"

    return EXIT_OK, _sparse(
        {
            "ok": True,
            "install_mode": inspection.mode,
            "method": pull_outcome.method,
            "updated": pull_outcome.updated,
            "status": final_status,
            "repo_head_ahead_other_skills": repo_head_ahead_other_skills or None,
            "before_commit": before_commit,
            "after_commit": pull_outcome.after_commit,
            "remote_commit": remote.get("commit"),
            "driver_rebuilt": bool(driver_result.get("rebuilt")),
            "self_test": self_test_result,
        },
        keep=("ok", "updated", "driver_rebuilt"),
    )


def build_version_report(
    timeout: int,
    *,
    use_cache: bool = True,
    script_path: Path | None = None,
    lock_path: Path | None = None,
    remote_fetcher: Callable[[int], dict[str, Any]] | None = None,
    driver_probe: Callable[[], dict[str, Any]] | None = None,
    git_probe: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read-only version report sharing the exact same install-mode & status logic as `update --check`."""
    _, payload = execute_update(
        check_only=True,
        timeout=timeout,
        use_cache=use_cache,
        script_path=script_path,
        lock_path=lock_path,
        remote_fetcher=remote_fetcher,
        driver_probe=driver_probe,
        git_probe=git_probe,
    )
    return payload
