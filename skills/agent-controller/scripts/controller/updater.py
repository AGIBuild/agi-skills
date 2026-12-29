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

import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import desktop_transport, session_store
from .models import EXIT_ERROR, EXIT_OK, prune_empty

SKILL_NAME = "agent-controller"
UPSTREAM_REPO = "AGIBuild/agi-skills"
UPSTREAM_GIT_URL = f"https://github.com/{UPSTREAM_REPO}.git"
UPSTREAM_BRANCH = "main"
INSTALL_COMMAND = f"npx -y skills add {UPSTREAM_REPO} --skill {SKILL_NAME} -g -y"
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CHECK_VERSION_MIN_TIMEOUT = 1
CHECK_VERSION_MAX_TIMEOUT = 30
UPDATE_MIN_TIMEOUT = 10
UPDATE_MAX_TIMEOUT = 600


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


def fetch_remote_head(timeout: int) -> dict[str, Any]:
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
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"git ls-remote timed out after {timeout}s"}
    except OSError as exc:
        return {"status": "unreachable", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"git ls-remote failed ({exc.__class__.__name__})"}

    if proc.returncode != 0:
        return {"status": "unreachable", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"git ls-remote exited with {proc.returncode}"}

    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == expected_ref and _COMMIT_SHA_RE.match(parts[0].lower()):
            return {"status": "checked", "branch": UPSTREAM_BRANCH, "commit": parts[0].lower()}

    return {"status": "unreachable", "branch": UPSTREAM_BRANCH, "commit": None, "error": f"branch '{UPSTREAM_BRANCH}' not found on remote"}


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
    return [
        str(s.get("session"))
        for s in session_store.list_sessions(include_stopped=False)
        if s.get("transport") == "desktop" and s.get("status") == "active" and s.get("session")
    ]


def _sparse(payload: dict[str, Any], *, keep: tuple[str, ...] = ("ok",)) -> dict[str, Any]:
    out = prune_empty(payload, keep_keys=keep)
    for k, v in list(out.items()):
        if isinstance(v, dict):
            sub_keep = tuple(sk for sk in ("ok", "built", "needs_rebuild", "swiftc_available", "dirty") if sk in v)
            out[k] = prune_empty(v, keep_keys=sub_keep)
    return out


def execute_update(
    *,
    check_only: bool = False,
    force: bool = False,
    rebuild_driver: bool = True,
    run_self_test: bool = False,
    timeout: int = 120,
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
    deadline = time.monotonic() + timeout

    def _remaining(cap: int | None = None) -> int | None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        left = max(1, int(rem))
        return min(left, cap) if cap is not None else left

    default_script = Path(__file__).resolve().parent.parent / "agent_controller.py"
    resolved_script = (script_path or default_script).resolve()
    resolved_lock = lock_path if lock_path is not None else (Path.home() / ".agents" / ".skill-lock.json")
    install = detect_install_mode(resolved_script, resolved_lock)
    mode = install["mode"]
    skill_dir = Path(install["skill_dir"])
    repo_root = Path(install["repo_root"]) if install.get("repo_root") else None

    probe_budget = _remaining(CHECK_VERSION_MAX_TIMEOUT) or 1
    remote = (remote_fetcher or fetch_remote_head)(probe_budget)
    driver_before = (driver_probe or desktop_transport.driver_build_status)()

    git_state: dict[str, Any] | None = None
    if mode == "git" and repo_root is not None:
        git_state = (git_probe or read_git_repo_state)(repo_root)
        installed: dict[str, Any] = {
            "commit": git_state.get("commit"),
            "branch": git_state.get("branch"),
            "dirty": git_state.get("dirty"),
            "source": UPSTREAM_REPO,
        }
        write_targets = [repo_root / ".git", skill_dir]
    elif mode == "skills_cli":
        installed = read_installed_skill_info(resolved_lock)
        write_targets = [skill_dir, skill_dir / "scripts", resolved_lock]
    else:
        installed = {}
        write_targets = [skill_dir]

    unwritable = _unwritable_paths(write_targets)
    git_branch = (git_state or {}).get("branch") if mode == "git" else None
    if mode == "git" and git_branch and git_branch != UPSTREAM_BRANCH:
        status = "non_main_branch"
        update_cmd: str | None = None
    else:
        status = resolve_version_status(installed.get("commit"), remote.get("commit"))
        update_cmd = f"python3 {shlex.quote(str(resolved_script))} update" if mode in ("git", "skills_cli") else INSTALL_COMMAND

    if check_only:
        return EXIT_OK, _sparse(
            {
                "ok": True,
                "install_mode": mode,
                "skill_dir": str(skill_dir),
                "writable": not unwritable,
                "unwritable_paths": unwritable,
                "installed": installed,
                "remote": remote,
                "status": status,
                "driver": driver_before,
                "update_command": update_cmd,
            },
            keep=("ok", "writable"),
        )

    if mode == "unmanaged":
        return EXIT_ERROR, _sparse(
            {
                "ok": False,
                "error": f"Skill directory '{skill_dir}' is neither a git checkout nor tracked in '{resolved_lock}'.",
                "error_class": "config",
                "requires_human": True,
                "install_mode": mode,
                "hint": f"Reinstall via: {INSTALL_COMMAND}",
            }
        )

    if unwritable:
        fix_paths = " ".join(
            shlex.quote(p)
            for p in dict.fromkeys([str(skill_dir), str(resolved_lock)] if mode == "skills_cli" else [str(repo_root or skill_dir)])
        )
        return EXIT_ERROR, _sparse(
            {
                "ok": False,
                "error": f"Skill path is not writable by current user: {', '.join(unwritable)}",
                "error_class": "permission",
                "requires_human": True,
                "install_mode": mode,
                "unwritable_paths": unwritable,
                "hint": f'Fix ownership first: sudo chown -R "$(id -un):$(id -gn)" {fix_paths}',
            }
        )

    runner = command_runner or (lambda argv, t, env: _run_subprocess_bounded(argv, timeout=t, env=env))
    before_commit = installed.get("commit")
    after_commit = before_commit
    updated = False
    update_method = "skipped_up_to_date"
    skill_dir_confirmed_current = False

    need_pull = force or status != "up_to_date"
    pre_needs_rebuild = rebuild_driver and (force or bool(driver_before.get("needs_rebuild")))

    # Validate static human-blocking git preconditions before transient active_session checks.
    gbin: str | None = None
    if need_pull and mode == "git" and repo_root is not None:
        gbin = (git_finder or find_git)()
        if not gbin:
            return EXIT_ERROR, _sparse({"ok": False, "error": "git binary not available.", "error_class": "config", "requires_human": True, "install_mode": mode})
        if git_state and git_state.get("dirty"):
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Git working tree at '{repo_root}' has uncommitted changes; refusing to auto-pull.",
                    "error_class": "dirty_worktree",
                    "requires_human": True,
                    "install_mode": mode,
                    "hint": "Commit or clean local changes before running update.",
                }
            )
        cur_branch = (git_state or {}).get("branch")
        if cur_branch != UPSTREAM_BRANCH:
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Git checkout at '{repo_root}' is on branch '{cur_branch or 'unknown'}' (expected '{UPSTREAM_BRANCH}').",
                    "error_class": "config",
                    "requires_human": True,
                    "install_mode": mode,
                    "hint": f"Switch to '{UPSTREAM_BRANCH}' before running update.",
                }
            )

    if (need_pull or pre_needs_rebuild) and not force:
        active_desktop = (active_sessions_probe or _default_active_desktop_sessions)()
        if active_desktop:
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Refusing to update while {len(active_desktop)} active desktop session(s) exist.",
                    "error_class": "active_session",
                    "retryable": True,
                    "active_sessions": active_desktop,
                    "hint": "Stop or finish active desktop sessions first, or pass --force.",
                }
            )

    if need_pull:
        pull_budget = _remaining()
        if pull_budget is None:
            return EXIT_ERROR, _sparse({"ok": False, "error": f"Update timed out after {timeout}s.", "error_class": "timeout", "retryable": True})

        if mode == "git" and repo_root is not None and gbin is not None:
            argv = [gbin, "-C", str(repo_root), "pull", "--ff-only", "origin", UPSTREAM_BRANCH]
            rc, out, err = runner(argv, pull_budget, _git_env())
            if rc != 0:
                return EXIT_ERROR, _sparse(
                    {
                        "ok": False,
                        "error": f"git pull --ff-only failed (exit {rc}): {(err or out).strip()[:300]}",
                        "error_class": "timeout" if rc == 124 else "update_failed",
                        "retryable": rc == 124,
                        "install_mode": mode,
                        "hint": "Check network access or resolve diverged history manually.",
                    }
                )
            after_state = (git_probe or read_git_repo_state)(repo_root)
            after_commit = after_state.get("commit")
            updated = (after_commit != before_commit) if (before_commit and after_commit) else True
            update_method = "git_pull_ff_only"
        elif mode == "skills_cli":
            srun = (skills_runner_finder or find_skills_runner)()
            if not srun:
                return EXIT_ERROR, _sparse(
                    {
                        "ok": False,
                        "error": "Neither 'skills' nor 'npx' was found in PATH.",
                        "error_class": "config",
                        "requires_human": True,
                        "install_mode": mode,
                        "hint": f"Install Node.js/npm or update manually via: {INSTALL_COMMAND}",
                    }
                )
            if force:
                argv = [*srun, "add", UPSTREAM_REPO, "--skill", SKILL_NAME, "-g", "-y"]
                update_method = "skills_add_reinstall"
            else:
                argv = [*srun, "update", SKILL_NAME, "-g", "-y", "--json"]
                update_method = "skills_update"
            rc, out, err = runner(argv, pull_budget, None)
            cli_status = _parse_skills_cli_json_status(out)
            combined_low = f"{out}\n{err}".lower()
            # `skills update` may exit 0 even when printing "Failed to update N skill(s)"; fail closed.
            if rc != 0 or cli_status in ("failed", "error") or "failed to update" in combined_low:
                return EXIT_ERROR, _sparse(
                    {
                        "ok": False,
                        "error": f"skills CLI update failed (exit {rc}): {(err or out).strip()[:300]}",
                        "error_class": "timeout" if rc == 124 else "update_failed",
                        "retryable": True,
                        "install_mode": mode,
                        "hint": f"Retry manually: {INSTALL_COMMAND}",
                    }
                )
            after_info = read_installed_skill_info(resolved_lock)
            after_commit = after_info.get("commit")
            if before_commit and after_commit and after_commit == before_commit:
                updated = False
                # Only treat as confirmed current when skills CLI explicitly reports up_to_date/skipped (never on parse failure).
                if not force and (cli_status in ("up_to_date", "skipped") or "up to date" in (out or "").lower()):
                    skill_dir_confirmed_current = True
            else:
                updated = True

    driver_result: dict[str, Any] = {"attempted": False, "ok": True, "rebuilt": False}
    should_rebuild = rebuild_driver and (updated or force or bool(driver_before.get("needs_rebuild")))
    if should_rebuild:
        drv_budget = _remaining(180)
        if drv_budget is None:
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Update budget ({timeout}s) exhausted before driver rebuild.",
                    "error_class": "timeout",
                    "retryable": True,
                    "updated": updated,
                    "before_commit": before_commit,
                    "after_commit": after_commit,
                },
                keep=("ok", "updated"),
            )
        rebuilder = driver_rebuilder or (lambda sp, t, f: _run_fresh_driver_rebuild(sp, t, force=f))
        driver_result = rebuilder(resolved_script, drv_budget, force)
        if not driver_result.get("ok"):
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Driver rebuild failed: {driver_result.get('detail', '')}",
                    "error_class": "driver_build_failed",
                    "install_mode": mode,
                    "updated": updated,
                    "before_commit": before_commit,
                    "after_commit": after_commit,
                    "driver_rebuild": driver_result,
                },
                keep=("ok", "updated"),
            )

    self_test_result: dict[str, Any] | None = None
    if run_self_test:
        st_budget = _remaining(120)
        if st_budget is None:
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": f"Update budget ({timeout}s) exhausted before self-test.",
                    "error_class": "timeout",
                    "retryable": True,
                    "updated": updated,
                    "before_commit": before_commit,
                    "after_commit": after_commit,
                },
                keep=("ok", "updated"),
            )
        self_test_result = (self_tester or _run_fresh_self_test)(resolved_script, st_budget)
        if not self_test_result.get("ok"):
            return EXIT_ERROR, _sparse(
                {
                    "ok": False,
                    "error": "Post-update self-test failed.",
                    "error_class": "self_test_failed",
                    "install_mode": mode,
                    "updated": updated,
                    "before_commit": before_commit,
                    "after_commit": after_commit,
                    "self_test": self_test_result,
                },
                keep=("ok", "updated"),
            )

    final_status = resolve_version_status(after_commit, remote.get("commit"))
    repo_head_ahead_other_skills = False
    if skill_dir_confirmed_current:
        final_status = "up_to_date"
        repo_head_ahead_other_skills = bool(remote.get("commit") and after_commit and remote.get("commit") != after_commit)
    elif updated and final_status == "unverified":
        final_status = "up_to_date"

    return EXIT_OK, _sparse(
        {
            "ok": True,
            "install_mode": mode,
            "method": update_method,
            "updated": updated,
            "status": final_status,
            "repo_head_ahead_other_skills": repo_head_ahead_other_skills or None,
            "before_commit": before_commit,
            "after_commit": after_commit,
            "remote_commit": remote.get("commit"),
            "driver_rebuilt": bool(driver_result.get("rebuilt")),
            "self_test": self_test_result,
        },
        keep=("ok", "updated", "driver_rebuilt"),
    )


def build_version_report(
    timeout: int,
    *,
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
        script_path=script_path,
        lock_path=lock_path,
        remote_fetcher=remote_fetcher,
        driver_probe=driver_probe,
        git_probe=git_probe,
    )
    return payload
