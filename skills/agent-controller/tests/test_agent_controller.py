"""Focused unit & contract tests for the refactored agent-controller architecture (stdlib only)."""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import agent_controller
from controller import cli_fallback, desktop_transport, matrix_verify, session_reader, session_store, updater
from controller.models import (
    EXIT_CIRCUIT_BREAKER,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_WAITING_FOR_ACTION,
    BaselineSignal,
    ChatGuard,
    PendingTurn,
    driver_error_class,
    extract_reply_fingerprints,
    is_placeholder_chat_title,
)
from controller.stores import NativeStoreAdapter, StoreRegistry
from controller.transports import (
    DEFAULT_TRANSPORT_REGISTRY,
    CliSessionTransport,
    DesktopSessionTransport,
    DesktopTurnReconciler,
    TransportRegistry,
)


class ValueObjectTests(unittest.TestCase):
    def test_chat_guard_flag_mapping_for_send_vs_open_chat(self) -> None:
        guard = ChatGuard(
            expected_chat="My Thread",
            expected_workspace="agi-skills",
            chat_rank=2,
            verify_turn="Turn 1 prompt",
        )
        self.assertEqual(
            guard.to_driver_args(for_open_chat=False),
            [
                "--expected-chat", "My Thread",
                "--expected-workspace", "agi-skills",
                "--chat-rank", "2",
                "--verify-turn", "Turn 1 prompt",
            ],
        )
        self.assertEqual(
            guard.to_driver_args(for_open_chat=True),
            [
                "--workspace", "agi-skills",
                "--rank", "2",
                "--verify-turn", "Turn 1 prompt",
            ],
        )

    def test_baseline_and_pending_turn_roundtrip(self) -> None:
        sig = BaselineSignal.from_dict({"assistantCount": 3, "completionAnchors": 2, "tailSignature": "abc"})
        self.assertIsNotNone(sig)
        assert sig is not None
        self.assertEqual(
            sig.to_driver_args(),
            ["--baseline-count", "3", "--baseline-anchors", "2", "--baseline-tail", "abc"],
        )
        self.assertIsNone(BaselineSignal.from_dict(None))
        self.assertIsNone(BaselineSignal.from_dict({}))

        pt = PendingTurn(needle="hello", since=123.5, before_turns=4, before_subagents=("b", "a"), baseline={"assistantCount": 1})
        restored = PendingTurn.from_dict(pt.to_dict())
        self.assertEqual(restored.needle, "hello")
        self.assertEqual(restored.before_turns, 4)
        self.assertEqual(restored.before_subagents, ("a", "b"))

    def test_placeholder_title_and_error_class_inference(self) -> None:
        self.assertTrue(is_placeholder_chat_title("Chat: New Agent"))
        self.assertTrue(is_placeholder_chat_title("  New Session "))
        self.assertFalse(is_placeholder_chat_title("SPD-60 Discovery"))
        self.assertEqual(driver_error_class({"error": "AXIsProcessTrusted=false"}), "permission")
        self.assertEqual(driver_error_class({"errorClass": "ui_drift"}), "ui_drift")
        self.assertEqual(driver_error_class({}, default="target_error"), "target_error")


class SessionRepositoryTests(unittest.TestCase):
    def test_isolated_repository_lifecycle_and_gc(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_repo_") as td:
            root = Path(td) / "sessions"
            repo = session_store.SessionRepository(root_provider=lambda: root)

            s_desk = repo.create({"transport": "desktop", "target": "cursor", "max_turns": 5})
            s_cli = repo.create({"transport": "cli", "target": "copilot", "max_turns": 3})
            self.assertEqual(repo.active_desktop_session_ids(), [s_desk["session"]])

            ledger_path = str(Path(td) / "audit.jsonl")
            repo.append_ledger(ledger_path, {"session": s_desk["session"], "turn": 1})
            lines = Path(ledger_path).read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["turn"], 1)

            s_cli["status"] = "stopped"
            repo.save(s_cli)
            self.assertEqual(len(repo.list(include_stopped=False)), 1)
            self.assertEqual(len(repo.list(include_stopped=True)), 2)

            gc_res = repo.gc(max_age_hours=24, remove_stopped=True)
            self.assertEqual(gc_res["removed"], [s_cli["session"]])
            self.assertEqual(gc_res["kept_count"], 1)


class StoreRegistryAndCursorChainTests(unittest.TestCase):
    def test_custom_store_registration_and_unknown_target(self) -> None:
        class DummyStore(NativeStoreAdapter):
            key = "dummy"
            aliases = ("dum",)

            def list_sessions(self, *, limit: int = 10, query: str | None = None) -> list[dict[str, Any]]:
                return [{"target": "dummy", "session_id": "d1", "updated_at": "2026-12-29T00:00:00+00:00"}]

            def read_session(self, session_id: str, **_kw: Any) -> dict[str, Any]:
                return {"ok": True, "target": "dummy", "session_id": session_id, "turns": []}

            def resolve_session_id(self, **_kw: Any) -> str | None:
                return "d1"

            def resolve_locator(self, session_id: str) -> dict[str, Any]:
                return {"title": "Dummy", "rank": 0}

            def store_path(self, session_id: str) -> Path | None:
                return None

            def watch_path(self, session_id: str) -> Path | None:
                return None

        reg = StoreRegistry((DummyStore(),))
        self.assertEqual(reg.normalize("dum"), "dummy")
        self.assertEqual(reg.read_session(target="dum", session_id="d1")["session_id"], "d1")
        self.assertFalse(reg.read_session(target="missing", session_id="x")["ok"])

    def test_cursor_read_chain_falls_back_from_jsonl_to_molten_to_daemon(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_chain_") as td:
            base = Path(td)
            molten_dir = base / "molten"
            grok_dir = base / "grok"
            cproj_dir = base / "cproj"
            molten_dir.mkdir()
            cproj_dir.mkdir()

            sid = "eeeeeeee-1111-2222-3333-444444444444"
            sdir = grok_dir / "sessions" / sid
            sdir.mkdir(parents=True)
            (sdir / "meta.json").write_text(json.dumps({"sessionId": sid, "title": "Early Daemon"}), encoding="utf-8")

            env_patch = {
                "CURSOR_MOLTEN_DIR": str(molten_dir),
                "GROK_DAEMON_DIR": str(grok_dir),
                "CURSOR_PROJECTS_DIR": str(cproj_dir),
            }
            with mock.patch.dict("os.environ", env_patch):
                # 1. Only daemon meta exists -> Tier 3 fallback (store:cursor-daemon-sqlite)
                r1 = session_reader.read_native_session(target="cursor", session_id=sid)
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["source"], "store:cursor-daemon-sqlite")

                # 2. Add Molten SQLite -> Tier 2 takes precedence
                con = sqlite3.connect(molten_dir / "molten-search-index.sqlite")
                con.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, session_id TEXT, title TEXT, updated_at INTEGER, workspace TEXT)")
                con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session INTEGER, turn INTEGER, idx INTEGER)")
                con.execute("CREATE TABLE bodies (rowid INTEGER PRIMARY KEY, body TEXT)")
                con.execute("INSERT INTO sessions VALUES (1, ?, 'Molten Title', 1700000000000, '/ws')", (sid,))
                con.execute("INSERT INTO messages VALUES (1, 1, 0, 0), (2, 1, 0, 1)")
                con.execute("INSERT INTO bodies VALUES (1, 'hello'), (2, 'from molten')")
                con.commit()
                con.close()
                r2 = session_reader.read_native_session(target="cursor", session_id=sid)
                self.assertEqual(r2["source"], "store:cursor-molten-sqlite")
                self.assertEqual(r2["latest_reply"], "from molten")

                # 3. Add per-session JSONL -> Tier 1 takes precedence
                tdir = grok_dir / "projects" / "p" / "agent-transcripts" / sid
                tdir.mkdir(parents=True)
                (tdir / f"{sid}.jsonl").write_text(
                    json.dumps({"role": "user", "message": {"content": "hello"}}) + "\n"
                    + json.dumps({"role": "assistant", "message": {"content": "from jsonl"}}) + "\n",
                    encoding="utf-8",
                )
                r3 = session_reader.read_native_session(target="cursor", session_id=sid)
                self.assertEqual(r3["source"], "store:cursor-transcript-jsonl")
                self.assertEqual(r3["latest_reply"], "from jsonl")


class CliStrategyRegistryTests(unittest.TestCase):
    def test_vscode_alias_maps_to_copilot_and_codex_parses_stream(self) -> None:
        adapter = cli_fallback.DEFAULT_CLI_REGISTRY.get("vscode")
        self.assertEqual(adapter.key, "copilot")
        self.assertEqual(cli_fallback.DEFAULT_CLI_REGISTRY.get("claude").uses_workspace_cwd, True)

        codex = cli_fallback.DEFAULT_CLI_REGISTRY.get("codex")
        stream = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-99"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Done!"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}),
        ])
        parsed = codex.parse_output(stream, None)
        self.assertEqual(parsed["target_session_id"], "th-99")
        self.assertEqual(parsed["reply"], "Done!")
        self.assertFalse(parsed["is_error"])


class TransportAndReconcilerTests(unittest.TestCase):
    def test_circuit_breaker_enforced_by_transport_template_method(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_cb_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            cli_t = CliSessionTransport(repo=repo)
            rec = repo.create({"transport": "cli", "target": "cursor", "workspace": td, "max_turns": 2, "turns_completed": 2})
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_t.send(rec, "should trip", argparse.Namespace(pretty=False, compact=True))
            self.assertEqual(rc, EXIT_CIRCUIT_BREAKER)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["circuit_breaker"], "max_turns_exceeded")

    def test_cli_transport_rejects_desktop_only_operations(self) -> None:
        cli_t = DEFAULT_TRANSPORT_REGISTRY.get("cli")
        rec = {"session": "sess-cli1", "transport": "cli", "target": "copilot"}
        ns = argparse.Namespace()
        for fn in (
            lambda: cli_t.wait(rec, ns, pretty=False),
            lambda: cli_t.click(rec, ns, pretty=False),
            lambda: cli_t.cancel(rec, pretty=False),
            lambda: cli_t.rebind(rec, ns, pretty=False),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = fn()
            self.assertEqual(rc, EXIT_ERROR)
            self.assertFalse(json.loads(buf.getvalue())["ok"])

    def test_reconciler_preserves_pending_on_session_drifted_and_clears_on_ok(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_rec_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            reconciler = DesktopTurnReconciler(repo=repo)

            rec_drift = {
                "session": "sess-d1",
                "target": "cursor",
                "chat_title": "Original",
                "pending": {"needle": "prompt 1"},
            }
            with mock.patch.object(
                desktop_transport,
                "desktop_open_chat",
                return_value=(EXIT_ERROR, {"ok": False, "error": "missing", "errorClass": "session_drifted"}),
            ):
                out_drift = reconciler.finalize_turn(
                    rec_drift,
                    {"ok": False, "driftedWhileWaiting": True, "errorClass": "session_drifted"},
                    EXIT_ERROR,
                )
            self.assertEqual(out_drift.exit_code, EXIT_ERROR)
            self.assertIn("pending", rec_drift)

            rec_ok = {
                "session": "sess-d2",
                "target": "cursor",
                "pending": {"needle": "prompt 2"},
            }
            with mock.patch.object(session_reader, "resolve_native_session_id", return_value=None):
                out_ok = reconciler.finalize_turn(rec_ok, {"ok": True, "latestReply": "Hello"}, EXIT_OK)
            self.assertEqual(out_ok.exit_code, EXIT_OK)
            self.assertNotIn("pending", rec_ok)

    def test_transport_registry_unknown_transport_raises(self) -> None:
        reg = TransportRegistry((DesktopSessionTransport(),))
        with self.assertRaises(ValueError):
            reg.get("nonexistent")


class UpdaterAndMatrixStrategyTests(unittest.TestCase):
    def test_monotonic_budget_and_strategy_table(self) -> None:
        self.assertEqual(set(updater.INSTALL_STRATEGIES.keys()), {"git", "skills_cli", "unmanaged"})
        expired = updater.MonotonicBudget(0)
        self.assertIsNone(expired.remaining())
        active = updater.MonotonicBudget(60)
        self.assertLessEqual(active.remaining(10) or 0, 10)

    def test_fetch_remote_head_prefers_lightweight_http_with_retry_cache_and_stale_context(self) -> None:
        sha_live = "049290017dd91c4c7b091ce6147671977567e143"
        with tempfile.TemporaryDirectory(prefix="ac_remote_cache_") as td:
            cpath = Path(td) / "remote-head.json"
            http_calls = 0
            git_calls = 0

            def fake_http(_t: float) -> tuple[str, str | None, bool]:
                nonlocal http_calls
                http_calls += 1
                if http_calls == 1:
                    return "unreachable", "GitHub API HTTP 503", True
                return "ok", sha_live, False

            def fake_git(_t: int) -> dict[str, Any]:
                nonlocal git_calls
                git_calls += 1
                return {"status": "unreachable", "branch": "main", "commit": None, "error": "should not run"}

            res1 = updater.fetch_remote_head(
                20,
                cache_path=cpath,
                http_probe=fake_http,
                git_probe=fake_git,
                retry_delay_sec=0.0,
            )
            self.assertEqual(res1["status"], "checked")
            self.assertEqual(res1["commit"], sha_live)
            self.assertFalse(res1.get("cached", False))
            self.assertEqual(http_calls, 2)
            self.assertEqual(git_calls, 0)

            # Warm cache hit must not invoke HTTP or git
            res2 = updater.fetch_remote_head(
                20,
                cache_path=cpath,
                http_probe=lambda _t: (_ for _ in ()).throw(AssertionError("should use cache")),
                git_probe=lambda _t: (_ for _ in ()).throw(AssertionError("should use cache")),
            )
            self.assertEqual(res2["status"], "checked")
            self.assertEqual(res2["commit"], sha_live)
            self.assertTrue(res2["cached"])
            self.assertTrue(res2["cached_at"])

            # Bypassing cache when network times out must degrade honestly with last_known_commit
            res3 = updater.fetch_remote_head(
                10,
                use_cache=False,
                cache_path=cpath,
                http_probe=lambda _t: ("timeout", "GitHub API timed out", True),
                git_probe=lambda _t: {"status": "timeout", "branch": "main", "commit": None, "error": "git ls-remote timed out"},
                retry_delay_sec=0.0,
            )
            self.assertEqual(res3["status"], "timeout")
            self.assertIsNone(res3["commit"])
            self.assertEqual(res3["last_known_commit"], sha_live)
            self.assertTrue(res3["last_checked_at"])

    def test_fetch_remote_head_falls_back_to_git_on_http_rate_limit(self) -> None:
        sha_git = "1fac46419582223c3ed8d0dc95aa47e7e87bb344"
        with tempfile.TemporaryDirectory(prefix="ac_remote_fb_") as td:
            cpath = Path(td) / "remote-head.json"
            http_calls = 0
            git_calls = 0

            def fake_http(_t: float) -> tuple[str, str | None, bool]:
                nonlocal http_calls
                http_calls += 1
                return "unreachable", "GitHub API HTTP 403", False

            def fake_git(_t: int) -> dict[str, Any]:
                nonlocal git_calls
                git_calls += 1
                return {"status": "checked", "branch": "main", "commit": sha_git}

            res = updater.fetch_remote_head(
                20,
                cache_path=cpath,
                http_probe=fake_http,
                git_probe=fake_git,
                retry_delay_sec=0.0,
            )
            self.assertEqual(res["status"], "checked")
            self.assertEqual(res["commit"], sha_git)
            self.assertEqual(http_calls, 1)
            self.assertEqual(git_calls, 1)

    def test_check_version_cli_supports_extended_timeout_and_no_cache(self) -> None:
        parser = agent_controller.build_parser()
        args = parser.parse_args(["check-version", "--timeout", "60", "--no-cache"])
        self.assertEqual(args.timeout, 60)
        self.assertTrue(args.no_cache)
        default_args = parser.parse_args(["check-version"])
        self.assertEqual(default_args.timeout, 20)
        self.assertFalse(default_args.no_cache)

    def test_manual_update_guidance_on_unwritable_and_all_update_failure_paths(self) -> None:
        sha_a = "7060f845c930c138626ee569fe37a5dde0718c5a"
        sha_b = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        fake_driver = {"platform": "darwin", "built": True, "needs_rebuild": False, "swiftc_available": True}
        with tempfile.TemporaryDirectory(prefix="ac_upd_manual_") as td:
            base = Path(td)
            cli_script = base / "agents" / "skills" / "agent-controller" / "scripts" / "agent_controller.py"
            cli_script.parent.mkdir(parents=True)
            cli_script.write_text("# stub", encoding="utf-8")
            cli_lock = base / "agents" / ".skill-lock.json"
            cli_lock.write_text(
                json.dumps({"skills": {"agent-controller": {"commit": sha_a, "source": updater.UPSTREAM_REPO}}}),
                encoding="utf-8",
            )
            git_repo = base / "repo"
            (git_repo / ".git").mkdir(parents=True)
            git_script = git_repo / "skills" / "agent-controller" / "scripts" / "agent_controller.py"
            git_script.parent.mkdir(parents=True)
            git_script.write_text("# stub", encoding="utf-8")
            unm_script = base / "unmanaged" / "agent-controller" / "scripts" / "agent_controller.py"
            unm_script.parent.mkdir(parents=True)
            unm_script.write_text("# stub", encoding="utf-8")

            # 1. Writable healthy check-version stays minimal (no hint / manual_update_options noise)
            healthy = updater.build_version_report(
                10,
                script_path=cli_script,
                lock_path=cli_lock,
                remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                driver_probe=lambda: fake_driver,
            )
            self.assertTrue(healthy["writable"])
            self.assertNotIn("hint", healthy)
            self.assertNotIn("manual_update_options", healthy)

            # 2. Unwritable skills_cli: BOTH check-version AND update must return hint + multiple actionable alternatives
            unwritable_list = [str(cli_script.parent.parent), str(cli_lock)]
            with mock.patch.object(updater, "_unwritable_paths", return_value=unwritable_list):
                chk_ro = updater.build_version_report(
                    10,
                    script_path=cli_script,
                    lock_path=cli_lock,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                )
                rc_ro, upd_ro = updater.execute_update(
                    script_path=cli_script,
                    lock_path=cli_lock,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                )

            self.assertFalse(chk_ro["writable"])
            self.assertEqual(chk_ro["unwritable_paths"], unwritable_list)
            self.assertTrue(chk_ro.get("hint"))
            self.assertGreaterEqual(len(chk_ro.get("manual_update_options", [])), 3)
            opt_ids_chk = [o["id"] for o in chk_ro["manual_update_options"]]
            self.assertEqual(opt_ids_chk[0], "manual_npx_update")
            self.assertIn("manual_git_clone", opt_ids_chk)
            self.assertIn("use_installed", opt_ids_chk)
            self.assertIn(updater.INSTALL_COMMAND, chk_ro["update_command"])
            if os.name == "posix":
                self.assertIn("sudo chown", chk_ro["update_command"])
                self.assertNotIn("sudo npx", json.dumps(chk_ro["manual_update_options"]))

            self.assertEqual(rc_ro, EXIT_ERROR)
            self.assertEqual(upd_ro["error_class"], "permission")
            self.assertTrue(upd_ro.get("requires_human"))
            self.assertEqual(upd_ro.get("manual_update_options"), chk_ro.get("manual_update_options"))

            # 3. Every other update failure path also returns non-empty hint + >=2 manual_update_options
            failure_cases = [
                updater.execute_update(
                    script_path=unm_script,
                    lock_path=cli_lock,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                ),
                updater.execute_update(
                    script_path=git_script,
                    lock_path=base / "missing.json",
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                    git_probe=lambda _r: {"commit": sha_a, "branch": "main", "dirty": True, "error": None},
                    git_finder=lambda: "/usr/bin/git",
                    active_sessions_probe=lambda: [],
                ),
                updater.execute_update(
                    script_path=git_script,
                    lock_path=base / "missing.json",
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                    git_probe=lambda _r: {"commit": sha_a, "branch": "feat/x", "dirty": False, "error": None},
                    git_finder=lambda: "/usr/bin/git",
                    active_sessions_probe=lambda: [],
                ),
                updater.execute_update(
                    script_path=git_script,
                    lock_path=base / "missing.json",
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                    git_probe=lambda _r: {"commit": sha_a, "branch": "main", "dirty": False, "error": None},
                    git_finder=lambda: None,
                    active_sessions_probe=lambda: [],
                ),
                updater.execute_update(
                    script_path=git_script,
                    lock_path=base / "missing.json",
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                    git_probe=lambda _r: {"commit": sha_a, "branch": "main", "dirty": False, "error": None},
                    git_finder=lambda: "/usr/bin/git",
                    active_sessions_probe=lambda: [],
                    command_runner=lambda _a, _t, _e: (1, "", "diverged"),
                ),
                updater.execute_update(
                    script_path=cli_script,
                    lock_path=cli_lock,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                    skills_runner_finder=lambda: None,
                    active_sessions_probe=lambda: [],
                ),
                updater.execute_update(
                    script_path=cli_script,
                    lock_path=cli_lock,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                    skills_runner_finder=lambda: ["/usr/local/bin/skills"],
                    active_sessions_probe=lambda: [],
                    command_runner=lambda _a, _t, _e: (1, "", "network error"),
                ),
                updater.execute_update(
                    script_path=cli_script,
                    lock_path=cli_lock,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
                    driver_probe=lambda: fake_driver,
                    active_sessions_probe=lambda: ["sess-live123"],
                ),
                updater.execute_update(
                    script_path=cli_script,
                    lock_path=cli_lock,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a},
                    driver_probe=lambda: {**fake_driver, "needs_rebuild": True},
                    active_sessions_probe=lambda: [],
                    driver_rebuilder=lambda _p, _t, _f: {"attempted": True, "ok": False, "rebuilt": False, "detail": "swiftc missing"},
                ),
                updater.execute_update(
                    script_path=cli_script,
                    lock_path=cli_lock,
                    run_self_test=True,
                    remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a},
                    driver_probe=lambda: fake_driver,
                    active_sessions_probe=lambda: [],
                    self_tester=lambda _p, _t: {"ok": False, "error": "1 check failed"},
                ),
            ]
            for rc_err, payload in failure_cases:
                self.assertEqual(rc_err, EXIT_ERROR, payload)
                self.assertFalse(payload["ok"], payload)
                self.assertTrue(payload.get("hint"), payload)
                opts = payload.get("manual_update_options")
                self.assertIsInstance(opts, list, payload)
                self.assertGreaterEqual(len(opts), 2, payload)
                for opt in opts:
                    self.assertTrue(opt.get("id") and opt.get("label"), opt)

    def test_matrix_scenario_verify_predicates(self) -> None:
        self.assertEqual(tuple(matrix_verify.SCENARIO_REGISTRY.keys()), matrix_verify.ALL_SCENARIOS)
        self.assertTrue(matrix_verify.SCENARIO_REGISTRY["top"].verify_arranged("foreground_top", 0.0, False, False))
        self.assertTrue(matrix_verify.SCENARIO_REGISTRY["behind"].verify_arranged("behind_other_windows", 0.95, False, False))
        self.assertTrue(matrix_verify.SCENARIO_REGISTRY["minimized"].verify_arranged("minimized", 0.0, False, True))
        self.assertTrue(matrix_verify.SCENARIO_REGISTRY["occluded"].verify_arranged("partially_occluded", 0.45, False, False))
        self.assertFalse(matrix_verify.SCENARIO_REGISTRY["occluded"].verify_arranged("partially_occluded", 0.45, True, False))


class CliEntrypointSmokeTests(unittest.TestCase):
    def test_main_list_and_self_test_json_contracts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_cli_smoke_") as td:
            with mock.patch.dict("os.environ", {"AGENT_CONTROLLER_CACHE_DIR": td}):
                buf_list = io.StringIO()
                with redirect_stdout(buf_list):
                    rc_list = agent_controller.main(["list"])
                self.assertEqual(rc_list, EXIT_OK)
                self.assertEqual(json.loads(buf_list.getvalue()), {"ok": True, "count": 0, "sessions": []})

            buf_st = io.StringIO()
            with redirect_stdout(buf_st):
                rc_st = agent_controller.main(["self-test"])
            self.assertEqual(rc_st, EXIT_OK)
            st_payload = json.loads(buf_st.getvalue())
            self.assertTrue(st_payload["ok"])
            self.assertEqual(st_payload["passed"], st_payload["total"])


    def test_unknown_persisted_transport_returns_json_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_bad_t_") as td:
            with mock.patch.dict("os.environ", {"AGENT_CONTROLLER_CACHE_DIR": td}):
                rec = session_store.create_session({"transport": "legacy_bad", "target": "cursor"})
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = agent_controller.main(["status", "--session", rec["session"]])
                self.assertEqual(rc, EXIT_ERROR)
                payload = json.loads(buf.getvalue())
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error_class"], "config")


class Pass1RegressionTests(unittest.TestCase):
    def test_zero_max_reply_chars_and_zero_max_turns_are_not_overridden(self) -> None:
        from controller.transports.base import check_circuit_breaker, resolve_max_reply_chars

        rec = {"session": "sess-z", "max_reply_chars": 0, "max_turns": 0, "turns_completed": 100}
        self.assertEqual(resolve_max_reply_chars(rec, argparse.Namespace()), 0)
        self.assertIsNone(check_circuit_breaker(rec, pretty=False))

    def test_recover_from_wait_drift_rejects_stale_turn_n_minus_1_dom_reply(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_stale_drift_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            stale_reply = "STALE Turn 1 reply"
            baseline = {"assistantCount": 1, "completionAnchors": 1, "tailSignature": f"{len(stale_reply)}:{stale_reply[-240:]}"}

            class FakeDriver:
                @staticmethod
                def desktop_open_chat(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_OK, {
                        "ok": True,
                        "busy": False,
                        "assistantCount": 1,
                        "latestReply": stale_reply,
                        "pendingActions": [],
                    }

            class FakeReader:
                @staticmethod
                def resolve_session_locator(**_kw: Any) -> dict[str, Any]:
                    return {"title": "Chat A", "workspace_name": "ws", "rank": 0}

                @staticmethod
                def fetch_fresh_turn_from_store(**_kw: Any) -> dict[str, Any]:
                    return {"fresh": False}

            reconciler = DesktopTurnReconciler(repo=repo, driver=FakeDriver(), reader=FakeReader())
            rec = {
                "session": "sess-drift",
                "target": "cursor",
                "target_session_id": "sid-1",
                "chat_title": "Chat A",
                "turns_completed": 1,
                "pending": {"needle": "Turn 2 prompt", "before_turns": 2, "baseline": baseline},
            }
            out = reconciler.finalize_turn(
                rec,
                {"ok": False, "driftedWhileWaiting": True, "errorClass": "session_drifted"},
                EXIT_ERROR,
            )
            self.assertEqual(out.exit_code, EXIT_ERROR)
            self.assertEqual(out.reply_source, "dom_drifted")
            self.assertIn("pending", rec)

    def test_rebind_chat_title_re_resolves_target_session_id(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_rebind_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create({
                "transport": "desktop",
                "target": "cursor",
                "target_session_id": "sid-A",
                "chat_title": "Chat A",
                "workspace": "ws",
                "turns_completed": 2,
                "last_sent_prompt": "Old prompt",
            })

            class FakeDriver:
                @staticmethod
                def desktop_open_chat(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_OK, {
                        "ok": True,
                        "window": "Cursor",
                        "chatTitle": "Chat B",
                        "hasChatPanel": True,
                        "hasPrompt": True,
                    }

            class FakeReader:
                @staticmethod
                def resolve_session_locator(*, target: str, session_id: str) -> dict[str, Any]:
                    return {"title": "Chat A" if session_id == "sid-A" else "Chat B", "workspace_name": "ws", "rank": 0}

                @staticmethod
                def resolve_native_session_id(*, chat_title: str | None = None, **_kw: Any) -> str | None:
                    return "sid-B" if chat_title == "Chat B" else None

            transport = DesktopSessionTransport(repo=repo, driver=FakeDriver(), reader=FakeReader())
            self.assertIs(transport._reconciler._repo, repo)
            ns = argparse.Namespace(window=None, chat_title="Chat B", session_id=None, no_restore_focus=False)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = transport.rebind(rec, ns, pretty=False)
            self.assertEqual(rc, EXIT_OK)
            saved = repo.load(rec["session"])
            assert saved is not None
            self.assertEqual(saved["chat_title"], "Chat B")
            self.assertEqual(saved["target_session_id"], "sid-B")
            self.assertNotIn("last_sent_prompt", saved)

    def test_copilot_parser_handles_idless_subagent_user_messages_and_fast_locator(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_cop_idless_") as td:
            sid = "77777777-8888-9999-0000-111111111111"
            sdir = Path(td) / sid
            sdir.mkdir(parents=True)
            (sdir / "workspace.yaml").write_text("summary: Fast Locator Title\ncwd: /tmp/demo-ws\n", encoding="utf-8")
            events = [
                {"type": "user.message", "data": {"messageId": "m-main", "content": "Main prompt"}},
                {"type": "tool.execution_start", "data": {"toolCallId": "sub-1", "toolName": "task", "arguments": {"name": "s1", "prompt": "Sub prompt"}}},
                {"type": "user.message", "data": {"messageId": "m-sub", "content": "Sub prompt", "parentAgentTaskId": "task-1"}},
                {"type": "assistant.message", "data": {"originatingMessageId": "m-sub", "content": "Sub secret answer"}},
                {"type": "assistant.message", "data": {"originatingMessageId": "m-main", "content": "Main answer"}},
            ]
            (sdir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            with mock.patch.dict("os.environ", {"COPILOT_SESSION_STATE_DIR": td}):
                parsed = session_reader.read_native_session(target="copilot", session_id=sid, include_subagents=True)
                self.assertTrue(parsed["ok"])
                self.assertEqual([t["text"] for t in parsed["turns"]], ["Main prompt", "Main answer"])
                self.assertEqual([t["text"] for t in parsed["subagents"][0]["turns"]], ["Sub prompt", "Sub secret answer"])

                # resolve_locator must not invoke CopilotEventParser.feed_file
                with mock.patch("controller.stores.copilot.CopilotEventParser.feed_file", side_effect=AssertionError("should not parse events.jsonl")):
                    loc = session_reader.resolve_session_locator(target="copilot", session_id=sid)
                self.assertEqual(loc["title"], "Fast Locator Title")
                self.assertEqual(loc["workspace_name"], "demo-ws")

    def test_cursor_read_chain_falls_through_molten_schema_error_and_auto_read_uses_ui(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_cur_fallback_") as td:
            base = Path(td)
            molten_dir = base / "molten"
            grok_dir = base / "grok"
            cproj_dir = base / "cproj"
            molten_dir.mkdir()
            cproj_dir.mkdir()
            sid = "ffffffff-1111-2222-3333-444444444444"
            sdir = grok_dir / "sessions" / sid
            sdir.mkdir(parents=True)
            (sdir / "meta.json").write_text(json.dumps({"sessionId": sid, "title": "Daemon Only"}), encoding="utf-8")
            # Broken Molten schema (missing tables) must NOT short-circuit daemon fallback
            sqlite3.connect(molten_dir / "molten-search-index.sqlite").close()

            env_patch = {
                "CURSOR_MOLTEN_DIR": str(molten_dir),
                "GROK_DAEMON_DIR": str(grok_dir),
                "CURSOR_PROJECTS_DIR": str(cproj_dir),
                "AGENT_CONTROLLER_CACHE_DIR": str(base / "cache"),
            }
            with mock.patch.dict("os.environ", env_patch):
                res = session_reader.read_native_session(target="cursor", session_id=sid)
                self.assertTrue(res["ok"])
                self.assertEqual(res["source"], "store:cursor-daemon-sqlite")
                self.assertEqual(session_reader.native_store_path("cursor", sid), sdir / "meta.json")

                # cmd_read --source auto on daemon-only session must fall back to desktop UI for replies
                rec = session_store.create_session({
                    "transport": "desktop",
                    "target": "cursor",
                    "target_session_id": sid,
                    "turns_completed": 1,
                })
                with mock.patch.object(
                    desktop_transport,
                    "desktop_read",
                    return_value=(EXIT_OK, {"ok": True, "latestReply": "Live UI Reply", "turns": [{"role": "assistant", "text": "Live UI Reply"}]}),
                ) as mock_ui:
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = agent_controller.main(["read", "--session", rec["session"], "--source", "auto", "--reply-only"])
                    self.assertEqual(rc, EXIT_OK)
                    self.assertEqual(buf.getvalue().strip(), "Live UI Reply")
                    mock_ui.assert_called_once()

    def test_cli_nonzero_exit_code_2_3_4_normalized_to_exit_error(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.__enter__.return_value = fake_proc
        fake_proc.communicate.return_value = ("", "usage error")
        fake_proc.returncode = 2
        with mock.patch.object(cli_fallback, "find_binary", return_value="/usr/bin/fake-cursor"), \
             mock.patch("subprocess.Popen", return_value=fake_proc):
            rc, res = cli_fallback.cli_send_turn(
                target="cursor",
                workspace="/tmp",
                prompt="hi",
                target_session_id=None,
                is_new_session=True,
            )
        self.assertEqual(rc, EXIT_ERROR)
        self.assertEqual(res["exit_code"], 2)


class Pass2RegressionTests(unittest.TestCase):
    def test_early_store_error_preserves_diagnostics_and_busy_reply_does_not_skip_wait(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_p2_early_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create({"transport": "desktop", "target": "copilot", "workspace": "ws", "max_turns": 5})

            wait_called = False

            class FakeDriver:
                @staticmethod
                def desktop_send(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_OK, {"ok": True, "sent": True, "sendMethod": "ax_background", "baseline": {"assistantCount": 0, "completionAnchors": 0, "tailSignature": ""}}

                @staticmethod
                def desktop_wait(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    nonlocal wait_called
                    wait_called = True
                    return EXIT_OK, {"ok": True, "latestReply": "Final answer"}

            class ErrorReader:
                @staticmethod
                def native_watch_path(*_a: Any) -> Path | None:
                    return None

                @staticmethod
                def native_store_path(*_a: Any) -> Path | None:
                    return None

                @staticmethod
                def resolve_native_session_id(**_kw: Any) -> str | None:
                    return "sid-err"

                @staticmethod
                def resolve_session_locator(**_kw: Any) -> dict[str, Any]:
                    return {"title": "Chat Err", "workspace_name": "ws"}

                @staticmethod
                def fetch_fresh_turn_from_store(**_kw: Any) -> dict[str, Any]:
                    return {"fresh": True, "error": "Model unavailable", "reply": "", "source": "store:copilot-events-jsonl"}

            t_err = DesktopSessionTransport(repo=repo, driver=FakeDriver(), reader=ErrorReader())
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = t_err.send(rec, "Turn 1", argparse.Namespace(pretty=False, compact=True, timeout=30))
            payload = json.loads(buf.getvalue())
            self.assertEqual(rc, EXIT_ERROR)
            self.assertFalse(wait_called)
            self.assertEqual(payload["error"], "Target turn failed: Model unavailable")
            self.assertEqual(payload["error_class"], "target_error")
            self.assertEqual(payload["reply_source"], "store:copilot-events-jsonl")

    def test_is_turn_fresh_rejects_busy_turn_and_drift_blocks_unicode_stale_reply(self) -> None:
        from controller.stores.reconciler import is_turn_fresh

        busy_snap = {
            "ok": True,
            "busy": True,
            "turn_count": 2,
            "turns": [{"role": "user", "text": "Go"}, {"role": "assistant", "text": "Working on it..."}],
        }
        self.assertFalse(is_turn_fresh(busy_snap, prompt_needle="Go", before_store_turns=0))

        # Emoji grapheme cluster (Swift count=1, Python len=2) must NOT falsely look like DOM progress
        pending = PendingTurn(
            needle="Turn 2",
            before_turns=2,
            baseline={"assistantCount": 1, "completionAnchors": 1, "tailSignature": "1:👋🏽"},
        )
        self.assertFalse(
            DesktopTurnReconciler._dom_progressed_past_baseline(
                {"assistantCount": 1, "latestReply": "👋🏽"},
                pending,
            )
        )
        self.assertTrue(
            DesktopTurnReconciler._dom_progressed_past_baseline(
                {"assistantCount": 1, "latestReply": "New answer!"},
                pending,
            )
        )

    def test_rebind_substring_of_same_chat_preserves_sid_and_new_sid_clears_pending(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_p2_rebind_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create({
                "transport": "desktop",
                "target": "cursor",
                "target_session_id": "sid-orig",
                "chat_title": "PM agent discovery",
                "workspace": "ws",
                "pending": {"needle": "in-flight"},
                "last_sent_prompt": "in-flight",
            })

            class FakeDriver:
                @staticmethod
                def desktop_open_chat(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_OK, {"ok": True, "window": "Cursor", "chatTitle": "PM agent discovery", "hasChatPanel": True, "hasPrompt": True}

            class FakeReader:
                @staticmethod
                def resolve_session_locator(*, target: str, session_id: str) -> dict[str, Any]:
                    return {"title": "PM agent discovery" if session_id == "sid-orig" else "Other Chat", "workspace_name": "ws"}

                @staticmethod
                def resolve_native_session_id(**_kw: Any) -> str | None:
                    return None

            transport = DesktopSessionTransport(repo=repo, driver=FakeDriver(), reader=FakeReader())
            # Substring of the SAME chat must NOT wipe target_session_id or pending
            with redirect_stdout(io.StringIO()):
                rc1 = transport.rebind(rec, argparse.Namespace(window=None, chat_title="PM agent", session_id=None, no_restore_focus=False), pretty=False)
            self.assertEqual(rc1, EXIT_OK)
            saved1 = repo.load(rec["session"])
            assert saved1 is not None
            self.assertEqual(saved1["target_session_id"], "sid-orig")
            self.assertIn("pending", saved1)

            # Switching --session-id to a different session MUST clear old pending & last_sent_prompt
            with redirect_stdout(io.StringIO()):
                rc2 = transport.rebind(saved1, argparse.Namespace(window=None, chat_title=None, session_id="sid-other", no_restore_focus=False), pretty=False)
            self.assertEqual(rc2, EXIT_OK)
            saved2 = repo.load(rec["session"])
            assert saved2 is not None
            self.assertEqual(saved2["target_session_id"], "sid-other")
            self.assertNotIn("pending", saved2)
            self.assertNotIn("last_sent_prompt", saved2)

    def test_copilot_resolve_filters_by_workspace_and_auto_read_blocks_drifted_ui(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_p2_ws_") as td:
            base = Path(td)
            cop_dir = base / "cop"
            for sid, ws_cwd, ts in (
                ("sid-ws-a", "/Users/me/proj-a", "2026-01-01T00:00:01Z"),
                ("sid-ws-b", "/Users/me/proj-b", "2026-01-01T00:00:09Z"),
            ):
                sdir = cop_dir / sid
                sdir.mkdir(parents=True)
                (sdir / "workspace.yaml").write_text(f"cwd: {ws_cwd}\n", encoding="utf-8")
                (sdir / "events.jsonl").write_text(
                    json.dumps({"type": "user.message", "timestamp": ts, "data": {"content": "continue"}}) + "\n",
                    encoding="utf-8",
                )
            with mock.patch.dict("os.environ", {"COPILOT_SESSION_STATE_DIR": str(cop_dir)}):
                self.assertEqual(
                    session_reader.resolve_native_session_id(target="copilot", prompt_needle="continue", workspace_name="proj-a"),
                    "sid-ws-a",
                )

            # Auto-read UI fallback must fail closed with session_drifted if window shows another chat
            with mock.patch.dict("os.environ", {"AGENT_CONTROLLER_CACHE_DIR": str(base / "cache")}):
                rec = session_store.create_session({
                    "transport": "desktop",
                    "target": "cursor",
                    "target_session_id": "sid-expected",
                    "chat_title": "Expected Chat",
                    "turns_completed": 1,
                })
                with mock.patch.object(
                    session_reader,
                    "read_native_session",
                    return_value={"ok": True, "source": "store:cursor-daemon-sqlite", "title": "Expected Chat", "latest_reply": "", "turns": []},
                ), mock.patch.object(
                    desktop_transport,
                    "desktop_read",
                    return_value=(EXIT_OK, {"ok": True, "chatTitle": "Unrelated Chat", "latestReply": "Wrong chat secret", "turns": []}),
                ):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = agent_controller.main(["read", "--session", rec["session"], "--source", "auto"])
                    self.assertEqual(rc, EXIT_ERROR)
                    err = json.loads(buf.getvalue())
                    self.assertEqual(err["error_class"], "session_drifted")


class AiNativeContractTests(unittest.TestCase):
    def test_argparse_error_emits_json_and_exits_1_not_2(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                agent_controller.main(["send", "--session", "s1", "--text", "hi"])
        self.assertEqual(ctx.exception.code, EXIT_ERROR)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_class"], "config")
        self.assertIn("--help", payload["hint"])

    def test_start_accepts_adapter_aliases_like_grok(self) -> None:
        parser = agent_controller.build_parser()
        args = parser.parse_args(["start", "--target", "grok", "--new-chat"])
        self.assertEqual(args.target, "grok")

    def test_bound_turns_enforces_true_total_budget_with_tools(self) -> None:
        from controller.commands import bound_turns

        turns = [
            {
                "role": "assistant",
                "text": f"Turn {i} " + ("X" * 5000),
                "tools": [{"tool": "bash", "args_preview": "A" * 300, "result_preview": "B" * 300}] * 10,
            }
            for i in range(30)
        ]
        bounded = bound_turns(turns, 16000)
        serialized_len = len(json.dumps(bounded))
        self.assertLess(serialized_len, 24000)
        # Newest turn is preserved at the end
        self.assertIn("Turn 29", bounded[-1]["text"])

    def test_status_and_ui_read_errors_emit_snake_case_error_class(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ac_err_norm_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create({"transport": "desktop", "target": "cursor", "window": "Cursor"})

            class ErrDriver:
                @staticmethod
                def desktop_status(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_ERROR, {"ok": False, "error": "Permission denied", "errorClass": "permission", "hint": "Grant"}

            transport = DesktopSessionTransport(repo=repo, driver=ErrDriver())
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = transport.status(rec, pretty=False)
            self.assertEqual(rc, EXIT_ERROR)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["error_class"], "permission")
            self.assertNotIn("errorClass", payload)

    def test_adapter_specs_define_valid_question_card_selectors(self) -> None:
        adir = desktop_transport.adapters_dir()
        for name in ("cursor.json", "vscode.json"):
            spec = json.loads((adir / name).read_text(encoding="utf-8"))
            qc = spec.get("questionCard")
            self.assertIsInstance(qc, dict, f"{name} missing questionCard")
            self.assertIn("container", qc)
            self.assertIn("optionSelector", qc)
            self.assertIn("textInputSelector", qc)
            self.assertIn("submitButtonSelector", qc)
            self.assertIn("skipButtonSelector", qc)
        cursor_spec = json.loads((adir / "cursor.json").read_text(encoding="utf-8"))
        # Must not use loose case-insensitive substring "Other" (which false-matches "another").
        other_sel = json.dumps(cursor_spec["questionCard"].get("otherOptionSelector", {}))
        self.assertNotIn("descContains", other_sel)
        self.assertNotIn("titleContains", other_sel)
        # Submit button must require ui-button so it never matches ui-icon-button stepper arrows ("Next step").
        self.assertIn("ui-button", cursor_spec["questionCard"]["submitButtonSelector"].get("classAny", []))
        # Grok Build exposes all toggle options as AXCheckBox; do not false-flag single-select cards as multiSelect.
        self.assertNotIn("multiSelectSelector", cursor_spec["questionCard"])
        vscode_spec = json.loads((adir / "vscode.json").read_text(encoding="utf-8"))
        excl = vscode_spec["questionCard"]["container"]["selector"]["not"]["classAny"]
        self.assertIn("chat-question-carousel-used", excl)

    def test_answer_cli_parser_and_validation_guards(self) -> None:
        parser = agent_controller.build_parser()
        args = parser.parse_args(
            ["answer", "--session", "sess-1", "--option", "opt-1", "--option", "opt-2", "--text", "Custom", "--wait", "90"]
        )
        self.assertEqual(args.command, "answer")
        self.assertEqual(args.option, ["opt-1", "opt-2"])
        self.assertEqual(args.text, "Custom")
        self.assertEqual(args.wait, 90)

        with tempfile.TemporaryDirectory(prefix="ac_ans_val_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create({"transport": "desktop", "target": "cursor", "window": "Cursor"})
            transport = DesktopSessionTransport(repo=repo)
            oversized = Path(td) / "huge.txt"
            oversized.write_bytes(b"A" * (DesktopSessionTransport._MAX_ANSWER_TEXT_BYTES + 16))

            for bad_argv in (
                ["answer", "--session", rec["session"]],
                ["answer", "--session", rec["session"], "--skip", "--option", "opt-1"],
                ["answer", "--session", rec["session"], "--text", "hi", "--text-file", "/tmp/x"],
                ["answer", "--session", rec["session"], "--text-file", str(oversized)],
                ["answer", "--session", rec["session"], "--text", "B" * (DesktopSessionTransport._MAX_ANSWER_TEXT_BYTES + 16)],
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = transport.answer(rec, parser.parse_args(bad_argv), pretty=False)
                self.assertEqual(rc, EXIT_ERROR)
                payload = json.loads(buf.getvalue())
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error_class"], "config")

            # CLI transport rejects desktop-only answer cleanly
            cli_rec = repo.create({"transport": "cli", "target": "cursor"})
            buf_cli = io.StringIO()
            with redirect_stdout(buf_cli):
                rc_cli = CliSessionTransport(repo=repo).answer(
                    cli_rec, parser.parse_args(["answer", "--session", cli_rec["session"], "--option", "opt-1"]), pretty=False
                )
            self.assertEqual(rc_cli, EXIT_ERROR)
            self.assertEqual(json.loads(buf_cli.getvalue())["error_class"], "config")

    def test_desktop_answer_multi_step_freeform_reconcile_and_temp_file_cleanup(self) -> None:
        parser = agent_controller.build_parser()
        q2_card = {
            "title": "Confirm storage",
            "prompt": "Where should the draft live?",
            "step": "2 / 2",
            "options": [
                {"id": "opt-1", "label": "Keep local", "selected": False},
                {"id": "opt-2", "label": "Other...", "selected": False, "isOther": True},
            ],
            "actions": [{"id": "submit", "label": "Continue", "kind": "submit", "enabled": False}],
        }

        with tempfile.TemporaryDirectory(prefix="ac_ans_flow_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create(
                {
                    "transport": "desktop",
                    "target": "cursor",
                    "target_session_id": "sid-q1",
                    "window": "Cursor",
                    "chat_title": "Test Chat",
                    "ledger": str(Path(td) / "ledger.jsonl"),
                    "pending": {"needle": "Initiative name", "before_turns": 1},
                }
            )
            calls: list[dict[str, Any]] = []

            class FakeDriver:
                @staticmethod
                def desktop_answer(**kw: Any) -> tuple[int, dict[str, Any]]:
                    calls.append(kw)
                    if kw.get("no_submit"):
                        return EXIT_WAITING_FOR_ACTION, {
                            "ok": True,
                            "answered": True,
                            "selectedOptions": ["Start with a different name"],
                            "submitted": False,
                            "waitingForAction": True,
                            "pendingQuestion": q2_card,
                        }
                    if kw.get("text"):
                        return EXIT_OK, {
                            "ok": True,
                            "answered": True,
                            "selectedOptions": [f"Other: {kw['text']}"],
                            "submitted": True,
                            "latestReply": "Draft created for PayTo recurring collections.",
                        }
                    return EXIT_WAITING_FOR_ACTION, {
                        "ok": True,
                        "answered": True,
                        "selectedOptions": ["Start with a different name"],
                        "submitted": True,
                        "waitingForAction": True,
                        "latestReply": "Question step 1",
                        "pendingQuestion": q2_card,
                        "pendingActions": [{"id": "act-1", "label": "Skip", "category": "question"}],
                    }

            class FakeReader:
                @staticmethod
                def native_watch_path(_target: str, _sid: str | None) -> None:
                    return None

                @staticmethod
                def native_store_path(_target: str, _sid: str | None) -> Path:
                    return Path("/tmp/fake-cursor-store.jsonl")

                @staticmethod
                def resolve_session_locator(**_kw: Any) -> dict[str, Any]:
                    return {"title": "Test Chat", "workspace_name": "ws"}

                @staticmethod
                def fetch_fresh_turn_from_store(**_kw: Any) -> dict[str, Any]:
                    return {
                        "fresh": True,
                        "reply": "Authoritative store reply after AskQuestion.",
                        "source": "store:cursor-transcript-jsonl",
                        "subagents_spawned": [],
                    }

            transport = DesktopSessionTransport(repo=repo, driver=FakeDriver(), reader=FakeReader())

            # 1) Multi-step Q1 -> Q2 returns exit 4 with next pendingQuestion
            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                rc1 = transport.answer(
                    rec, parser.parse_args(["answer", "--session", rec["session"], "--option", "opt-1", "--wait", "60"]), pretty=False
                )
            self.assertEqual(rc1, EXIT_WAITING_FOR_ACTION)
            out1 = json.loads(buf1.getvalue())
            self.assertTrue(out1["ok"])
            self.assertTrue(out1["waiting_for_action"])
            self.assertEqual(out1["pendingQuestion"]["step"], "2 / 2")

            # 2) --no-submit forces wait_sec=0
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = transport.answer(
                    rec,
                    parser.parse_args(["answer", "--session", rec["session"], "--option", "opt-1", "--no-submit", "--wait", "120"]),
                    pretty=False,
                )
            self.assertEqual(rc2, EXIT_WAITING_FOR_ACTION)
            self.assertEqual(calls[-1]["wait_sec"], 0)
            self.assertTrue(calls[-1]["no_submit"])

            # 3) Custom --text finishes turn, reconciles with authoritative store, exposes store_path, and logs ledger
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = transport.answer(
                    rec,
                    parser.parse_args(["answer", "--session", rec["session"], "--text", "PayTo recurring collections", "--wait", "60"]),
                    pretty=False,
                )
            self.assertEqual(rc3, EXIT_OK)
            out3 = json.loads(buf3.getvalue())
            self.assertTrue(out3["ok"])
            self.assertEqual(out3["reply"], "Authoritative store reply after AskQuestion.")
            self.assertEqual(out3["reply_source"], "store:cursor-transcript-jsonl")
            self.assertEqual(out3["store_path"], "/tmp/fake-cursor-store.jsonl")
            ledger_lines = [json.loads(line) for line in Path(rec["ledger"]).read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(ledger_lines), 3)
            self.assertEqual(ledger_lines[-1]["action"], "answer")
            self.assertTrue(ledger_lines[-1]["submitted"])

        # 4) DesktopDriverClient.answer passes repeatable --option, temp --file, and removes temp file afterward
        captured_argv: list[str] = []
        captured_text: list[str] = []

        class StubClient(desktop_transport.DesktopDriverClient):
            def invoke(self, driver_args: list[str], *, timeout: int = 45) -> tuple[int, dict[str, Any]]:
                captured_argv.extend(driver_args)
                if "--file" in driver_args:
                    fpath = Path(driver_args[driver_args.index("--file") + 1])
                    captured_text.append(fpath.read_text(encoding="utf-8"))
                return EXIT_OK, {"ok": True}

        client = StubClient()
        rc_c, _ = client.answer(target="cursor", options=["opt-1", "opt-2"], text="Custom\nanswer", wait_sec=30)
        self.assertEqual(rc_c, EXIT_OK)
        self.assertEqual(captured_argv.count("--option"), 2)
        self.assertEqual(captured_text, ["Custom\nanswer"])
        temp_path = Path(captured_argv[captured_argv.index("--file") + 1])
        self.assertFalse(temp_path.exists())

    def test_send_wait_status_and_drift_recovery_surface_pending_question(self) -> None:
        parser = agent_controller.build_parser()
        pq = {
            "title": "Name already in use",
            "prompt": "How should I continue?",
            "options": [
                {"id": "opt-1", "label": "Start with a different name", "selected": False},
                {"id": "opt-2", "label": "Resume existing folder", "selected": False},
            ],
            "actions": [
                {"id": "submit", "label": "Continue", "kind": "submit", "enabled": False},
                {"id": "skip", "label": "Skip", "kind": "skip", "enabled": True},
            ],
        }

        with tempfile.TemporaryDirectory(prefix="ac_pq_prop_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create(
                {
                    "transport": "desktop",
                    "target": "cursor",
                    "target_session_id": "sid-pq",
                    "window": "Cursor",
                    "chat_title": "Test Chat",
                }
            )

            class BlockingDriver:
                @staticmethod
                def desktop_send(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_WAITING_FOR_ACTION, {
                        "ok": False,
                        "waitingForAction": True,
                        "errorClass": "waiting_for_action",
                        "error": "Grok Build is waiting on an interactive question card",
                        "hint": "Answer the active question card with 'answer' instead of cancelling.",
                        "pendingQuestion": pq,
                        "pendingActions": [{"id": "act-1", "label": "Skip", "category": "question"}],
                    }

                @staticmethod
                def desktop_status(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_OK, {
                        "ok": True,
                        "window": "Cursor",
                        "busy": True,
                        "pendingQuestion": pq,
                        "pendingActions": [{"id": "act-1", "label": "Skip", "category": "question"}],
                    }

                @staticmethod
                def desktop_open_chat(**_kw: Any) -> tuple[int, dict[str, Any]]:
                    return EXIT_OK, {
                        "ok": True,
                        "chatTitle": "Test Chat",
                        "busy": True,
                        "latestReply": "Clarify name collision",
                        "pendingQuestion": pq,
                        "pendingActions": [{"id": "stop", "label": "Stop generation", "category": "stop"}],
                    }

            class EmptyReader:
                @staticmethod
                def native_watch_path(_t: str, _s: str | None) -> None:
                    return None

                @staticmethod
                def read_native_session(**_kw: Any) -> dict[str, Any]:
                    return {"ok": False}

                @staticmethod
                def resolve_session_locator(**_kw: Any) -> dict[str, Any]:
                    return {"title": "Test Chat"}

                @staticmethod
                def native_store_path(_t: str, _s: str | None) -> None:
                    return None

                @staticmethod
                def fetch_fresh_turn_from_store(**_kw: Any) -> dict[str, Any]:
                    return {"fresh": False}

            transport = DesktopSessionTransport(repo=repo, driver=BlockingDriver(), reader=EmptyReader())

            # send while question card is open returns exit 4 with pendingQuestion (never misleads with 'busy'/'cancel')
            buf_s = io.StringIO()
            with redirect_stdout(buf_s):
                rc_s = transport.send(rec, "Try text bypass", parser.parse_args(["send", "--session", rec["session"], "--prompt", "Try text bypass"]))
            self.assertEqual(rc_s, EXIT_WAITING_FOR_ACTION)
            out_s = json.loads(buf_s.getvalue())
            self.assertEqual(out_s["error_class"], "waiting_for_action")
            self.assertEqual(out_s["pendingQuestion"]["title"], "Name already in use")
            self.assertEqual(len(out_s["pendingQuestion"]["options"]), 2)

            # status surfaces pendingQuestion
            buf_st = io.StringIO()
            with redirect_stdout(buf_st):
                rc_st = transport.status(rec, pretty=False)
            self.assertEqual(rc_st, EXIT_OK)
            self.assertEqual(json.loads(buf_st.getvalue())["pendingQuestion"]["prompt"], "How should I continue?")

            # drift recovery treats pendingQuestion (even with zero approval pendingActions) as EXIT_WAITING_FOR_ACTION
            reconciler = DesktopTurnReconciler(repo=repo, driver=BlockingDriver(), reader=EmptyReader())
            drift_out = reconciler.recover_from_wait_drift(
                rec, {"ok": False, "driftedWhileWaiting": True, "errorClass": "session_drifted", "latestReply": ""}
            )
            self.assertEqual(drift_out.exit_code, EXIT_WAITING_FOR_ACTION)
            self.assertEqual(drift_out.driver_res["pendingQuestion"]["title"], "Name already in use")

    def test_dual_anchor_fingerprint_and_reply_extraction_contracts(self) -> None:
        # Short/boilerplate replies are rejected as reply fingerprints
        self.assertEqual(extract_reply_fingerprints("OK."), ())
        self.assertEqual(extract_reply_fingerprints("   "), ())

        # Markdown link URLs are stripped and trailing hidden thinking summaries never mask visible bottom prose
        md_reply = (
            "## Phase 1 — Problem Definition\n\n"
            "| Stage | Status |\n|---|---|\n| 1 | Done |\n\n"
            "See [Learn more about Product Harness](https://example.internal/wiki/spaces/origami/12345).\n\n"
            "What difficulty has a customer or merchant run into with a recurring payment today?\n\n"
            "I'm about to send the message exactly as written and keep the Clarify heading intact."
        )
        fps = extract_reply_fingerprints(md_reply)
        self.assertGreaterEqual(len(fps), 2)
        self.assertTrue(all("https://" not in fp for fp in fps))
        self.assertTrue(any("recurring payment today?" in fp for fp in fps))

        guard = ChatGuard(
            expected_chat="Product Harness run",
            expected_workspace="Embeded-Finance-ARL-Enablement-Workspace",
            chat_rank=0,
            verify_turn="Initiative name: Account-to-account payments",
            verify_replies=fps,
        )
        self.assertIn("--verify-reply", guard.to_driver_args(for_open_chat=False))
        self.assertIn("--verify-reply", guard.to_driver_args(for_open_chat=True))

        # cursor.json must exclude sidebar hover action buttons (Pin / Archive)
        cursor_spec = json.loads((_SCRIPTS_DIR / "adapters" / "cursor.json").read_text(encoding="utf-8"))
        chrome = set(cursor_spec["chats"]["chromeExclude"])
        for label in ("Pin", "Unpin", "Archive", "Delete", "Rename"):
            self.assertIn(label, chrome)

    def test_resolve_guard_uses_store_dual_fingerprints_and_answer_lifecycle(self) -> None:
        parser = agent_controller.build_parser()
        with tempfile.TemporaryDirectory(prefix="ac_dual_fp_") as td:
            repo = session_store.SessionRepository(root_provider=lambda: Path(td) / "sessions")
            rec = repo.create(
                {
                    "transport": "desktop",
                    "target": "cursor",
                    "target_session_id": "sid-long-chat",
                    "window": "Cursor",
                    "workspace": "Embeded-Finance-ARL-Enablement-Workspace",
                    "chat_title": "Product Harness run",
                    "turns_completed": 3,
                    "last_sent_prompt": "Initiative name: Account-to-account payments\n\nBased on SPD-60.",
                }
            )

            answer_calls: list[dict[str, Any]] = []
            send_calls: list[dict[str, Any]] = []
            fetch_calls: list[dict[str, Any]] = []
            store_reply_holder = {
                "reply": "What difficulty has a customer or merchant run into with a recurring payment today?"
            }

            class StoreReader:
                @staticmethod
                def native_watch_path(_t: str, _s: str | None) -> None:
                    return None

                @staticmethod
                def native_store_path(_t: str, _s: str | None) -> Path:
                    return Path("/tmp/sid-long-chat.jsonl")

                @staticmethod
                def resolve_session_locator(**_kw: Any) -> dict[str, Any]:
                    return {
                        "title": "Product Harness run",
                        "workspace_name": "Embeded-Finance-ARL-Enablement-Workspace",
                        "rank": 0,
                    }

                @staticmethod
                def read_native_session(**_kw: Any) -> dict[str, Any]:
                    return {
                        "ok": True,
                        "title": "Product Harness run",
                        "turn_count": 6,
                        "turns": [
                            {"role": "user", "text": "Initiative name: Account-to-account payments\n\nBased on SPD-60."},
                            {"role": "assistant", "text": store_reply_holder["reply"]},
                        ],
                        "latest_reply": store_reply_holder["reply"],
                        "subagents": [],
                    }

                @staticmethod
                def fetch_fresh_turn_from_store(**kw: Any) -> dict[str, Any]:
                    fetch_calls.append(kw)
                    return {
                        "fresh": True,
                        "reply": store_reply_holder["reply"],
                        "source": "store:cursor-transcript-jsonl",
                        "subagents_spawned": [],
                    }

            class DualDriver:
                @staticmethod
                def desktop_answer(**kw: Any) -> tuple[int, dict[str, Any]]:
                    answer_calls.append(kw)
                    if kw.get("options") == ["opt-fail"]:
                        return EXIT_ERROR, {"ok": False, "answered": False, "error": "card gone", "errorClass": "target_error"}
                    return EXIT_OK, {
                        "ok": True,
                        "answered": True,
                        "selectedOptions": ["Keep local"],
                        "submitted": True,
                        "chatTitle": "Product Harness run",
                        "latestReply": store_reply_holder["reply"],
                    }

                @staticmethod
                def desktop_send(**kw: Any) -> tuple[int, dict[str, Any]]:
                    send_calls.append(kw)
                    return EXIT_OK, {"ok": True, "sent": True, "latestReply": "Got it, thanks."}

            transport = DesktopSessionTransport(repo=repo, driver=DualDriver(), reader=StoreReader())

            # 1) Failed answer() must not leave a dangling pending turn
            with redirect_stdout(io.StringIO()):
                rc_fail = transport.answer(
                    rec, parser.parse_args(["answer", "--session", rec["session"], "--option", "opt-fail", "--wait", "30"]), pretty=False
                )
            self.assertEqual(rc_fail, EXIT_ERROR)
            self.assertNotIn("pending", repo.load(rec["session"]) or {})

            # 2) Successful answer() sets pending with before_turns=None, reconciles store, and caches last_reply_fingerprint
            with redirect_stdout(io.StringIO()):
                rc_ok = transport.answer(
                    rec, parser.parse_args(["answer", "--session", rec["session"], "--option", "opt-1", "--wait", "30"]), pretty=False
                )
            self.assertEqual(rc_ok, EXIT_OK)
            self.assertIsNone(fetch_calls[0]["before_store_turns"])
            self.assertIn("Initiative name", str(fetch_calls[0]["prompt_needle"]))
            saved = repo.load(rec["session"])
            assert saved is not None
            self.assertIn("recurring payment today?", saved.get("last_reply_fingerprint", ""))

            # 3) Next send() receives BOTH verify_turn and verify_replies (protects against virtualized user bubble)
            with redirect_stdout(io.StringIO()):
                rc_send = transport.send(
                    saved,
                    "Merchants with repeat invoices still get paid by bank transfer.",
                    parser.parse_args(["send", "--session", rec["session"], "--prompt", "Merchants..."]),
                )
            self.assertEqual(rc_send, EXIT_OK)
            self.assertEqual(fetch_calls[1]["before_store_turns"], 6)
            self.assertTrue(send_calls[-1]["verify_turn"].startswith("Initiative name:"))
            self.assertTrue(send_calls[-1]["verify_replies"])
            self.assertIn("recurring payment today?", send_calls[-1]["verify_replies"][0])


if __name__ == "__main__":
    unittest.main()
