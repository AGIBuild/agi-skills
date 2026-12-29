"""Deterministic offline self-test suite invoked by `agent_controller.py self-test`."""

from __future__ import annotations

import argparse
import json
import os
import platform
import plistlib
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import cli_fallback, commands, desktop_transport, session_reader, session_store, updater
from .models import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TIMEOUT,
    bound_reply_output,
    driver_error_class,
    emit_json,
    prune_empty,
)
from .transports import DEFAULT_RECONCILER, is_pretty


@contextmanager
def _env_override(**overrides: str | None) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for key, val in overrides.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        yield
    finally:
        for key, old_val in saved.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val


def run_self_test(
    *,
    live: bool = False,
    pretty: bool = False,
    parser_factory: Callable[[], argparse.ArgumentParser],
) -> int:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(ok), "detail": detail})

    # 1. Swift engine presence
    check("desktop_swift_source_present", desktop_transport.swift_source_path().is_file(), str(desktop_transport.swift_source_path()))

    # 2. Desktop target alias normalization
    check(
        "desktop_target_aliases",
        desktop_transport.normalize_desktop_target("copilot") == "vscode"
        and desktop_transport.normalize_desktop_target("grok") == "cursor",
    )

    # 3. Copilot deny rule validation (rejects broken mcp: prefix, accepts valid server(tool))
    bad_ok, _ = cli_fallback.validate_copilot_deny_rule("mcp:confluence*")
    good_ok, _ = cli_fallback.validate_copilot_deny_rule("runlayer-plugin(execute_tool)")
    shell_ok, _ = cli_fallback.validate_copilot_deny_rule("shell(git push)")
    check("copilot_deny_rule_validation", (not bad_ok) and good_ok and shell_ok)

    # 4. CLI default read-only + Cursor '--' dash guard + Copilot '--session-id' pre-assignment
    cur_argv, _, _ = cli_fallback.build_cli_command(
        target="cursor",
        binary="cursor-agent",
        workspace="/tmp",
        prompt="- list item",
        target_session_id=None,
        is_new_session=True,
        permission="read-only",
        mcp_profile="none",
        deny_tools=[],
        add_dirs=[],
        model=None,
        agent=None,
    )
    check(
        "cursor_cli_readonly_and_dash_guard",
        "--mode" in cur_argv and "ask" in cur_argv and cur_argv[-2:] == ["--", "- list item"],
    )

    cop_argv, _, cop_sid = cli_fallback.build_cli_command(
        target="copilot",
        binary="copilot",
        workspace="/tmp",
        prompt="hi",
        target_session_id=None,
        is_new_session=True,
        permission="read-only",
        mcp_profile="none",
        deny_tools=["runlayer-plugin(execute_tool)"],
        add_dirs=[],
        model=None,
        agent=None,
    )
    check(
        "copilot_cli_readonly_and_preassigned_sid",
        bool(cop_sid)
        and "--session-id" in cop_argv
        and "--no-ask-user" in cop_argv
        and "--disable-builtin-mcps" in cop_argv
        and cop_argv.count("--deny-tool") == 3,
    )

    # 5. Output bounding ALWAYS caps stdout even when --output-file is specified
    with tempfile.TemporaryDirectory(prefix="ac_test_") as td:
        out_f = str(Path(td) / "full.txt")
        bounded, trunc, rfile = bound_reply_output("A" * 500, tag="test", max_reply_chars=100, output_file=out_f)
        check(
            "output_file_still_bounds_stdout",
            trunc and len(bounded) < 260 and rfile == out_f and len(Path(out_f).read_text(encoding="utf-8")) == 500,
        )

    # 6. Session store lifecycle + circuit breaker check
    with tempfile.TemporaryDirectory(prefix="ac_sess_") as td, _env_override(AGENT_CONTROLLER_CACHE_DIR=td):
        sess = session_store.create_session({"transport": "desktop", "target": "cursor", "max_turns": 2})
        loaded = session_store.load_session(sess["session"])
        check("session_store_roundtrip", loaded is not None and loaded["max_turns"] == 2)

    # 7. Sparse pruning minimizes token overhead
    pruned = prune_empty({"ok": True, "a": "", "b": [], "c": None, "d": "val"}, keep_keys=("ok",))
    check("sparse_json_pruning", pruned == {"ok": True, "d": "val"})

    # 8. Native session_reader parses Copilot events.jsonl with TWO PARALLEL subagents (zero cross-talk)
    with tempfile.TemporaryDirectory(prefix="ac_cop_store_") as td, _env_override(COPILOT_SESSION_STATE_DIR=td):
        sid = "11111111-2222-3333-4444-555555555555"
        sdir = Path(td) / sid
        sdir.mkdir(parents=True)
        events = [
            {"id": "e1", "type": "user.message", "data": {"messageId": "m-main", "content": "Audit X and Y", "parentAgentTaskId": "main-task-uuid-0"}},
            {"id": "e2", "parentId": "e1", "type": "tool.execution_start", "data": {"toolCallId": "call_sub_A", "toolName": "task", "arguments": {"name": "sec-A", "agent_type": "security-review", "prompt": "Scan X"}}},
            {"id": "e3", "parentId": "e2", "type": "tool.execution_start", "data": {"toolCallId": "call_sub_B", "toolName": "task", "arguments": {"name": "perf-B", "agent_type": "explore", "prompt": "Profile Y"}}},
            {"id": "e4", "type": "subagent.started", "data": {"toolCallId": "call_sub_A", "agentName": "security-review", "agentDisplayName": "sec-A", "model": "gpt-6-luna", "interactionId": "int-shared"}},
            {"id": "e5", "type": "subagent.started", "data": {"toolCallId": "call_sub_B", "agentName": "explore", "agentDisplayName": "perf-B", "model": "gpt-6-luna", "interactionId": "int-shared"}},
            {"id": "e6", "type": "user.message", "data": {"messageId": "m-sub-A", "content": "Scan X", "parentAgentTaskId": "task-uuid-A", "turnId": "0"}},
            {"id": "e7", "parentId": "e6", "type": "system.message", "data": {"content": "sys A"}},
            {"id": "e8", "parentId": "e7", "type": "assistant.turn_start", "data": {"turnId": "0", "parentToolCallId": "call_sub_A"}},
            {"id": "e9", "type": "user.message", "data": {"messageId": "m-sub-B", "content": "Profile Y", "parentAgentTaskId": "task-uuid-B", "turnId": "0"}},
            {"id": "e10", "parentId": "e9", "type": "system.message", "data": {"content": "sys B"}},
            {"id": "e11", "parentId": "e10", "type": "assistant.turn_start", "data": {"turnId": "0", "parentToolCallId": "call_sub_B"}},
            {"id": "e12", "type": "assistant.message", "data": {"originatingMessageId": "m-sub-A", "content": "Sub A found SQLi", "toolRequests": [{"toolCallId": "tc_inner_A"}]}},
            {"id": "e13", "type": "tool.execution_start", "data": {"toolCallId": "tc_inner_A", "toolName": "grep", "ownerNativeSessionId": "own-A"}},
            {"id": "e14", "type": "assistant.message", "data": {"originatingMessageId": "m-sub-B", "content": "Sub B found 2x alloc", "toolRequests": [{"toolCallId": "tc_inner_B"}]}},
            {"id": "e15", "type": "tool.execution_start", "data": {"toolCallId": "tc_inner_B", "toolName": "bash", "ownerNativeSessionId": "own-B"}},
            {"id": "e16", "type": "subagent.completed", "data": {"toolCallId": "call_sub_A", "totalToolCalls": 1, "totalTokens": 500, "durationMs": 800}},
            {"id": "e17", "type": "subagent.completed", "data": {"toolCallId": "call_sub_B", "totalToolCalls": 1, "totalTokens": 600, "durationMs": 900}},
            {"id": "e18", "type": "tool.execution_complete", "data": {"toolCallId": "call_sub_A", "success": True, "result": {"content": "Report A"}}},
            {"id": "e19", "type": "tool.execution_complete", "data": {"toolCallId": "call_sub_B", "success": True, "result": {"content": "Report B"}}},
            {"id": "e20", "type": "assistant.message", "data": {"originatingMessageId": "m-main", "content": "Main summary done."}},
        ]
        (sdir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        parsed_a = session_reader.read_native_session(target="copilot", session_id=sid, include_tools=True, subagent_filter="sec-A")
        parsed_b = session_reader.read_native_session(target="copilot", session_id=sid, include_tools=True, subagent_filter="perf-B")
        sub_ok = (
            parsed_a.get("ok")
            and parsed_a.get("latest_reply") == "Main summary done."
            and parsed_a.get("subagent_count") == 2
            and [t["text"] for t in parsed_a["subagents"][0]["turns"]] == ["Scan X", "Sub A found SQLi"]
            and [t["tool"] for t in parsed_a["subagents"][0]["tools"]] == ["grep"]
            and [t["text"] for t in parsed_b["subagents"][0]["turns"]] == ["Profile Y", "Sub B found 2x alloc"]
            and [t["tool"] for t in parsed_b["subagents"][0]["tools"]] == ["bash"]
        )
        check("native_copilot_store_and_parallel_subagents", bool(sub_ok))

        stale = session_reader.fetch_fresh_turn_from_store(
            target="copilot", session_id=sid, prompt_needle="Unflushed Turn 2", before_store_turns=2, sync_wait_sec=0.0
        )
        fresh = session_reader.fetch_fresh_turn_from_store(
            target="copilot", session_id=sid, prompt_needle="Audit X and Y", before_store_turns=0, before_subagent_ids={"call_sub_A"}, sync_wait_sec=0.0
        )
        check(
            "store_freshness_gate_and_subagent_delta",
            (not stale.get("fresh"))
            and fresh.get("fresh")
            and fresh.get("reply") == "Main summary done."
            and [s["id"] for s in fresh.get("subagents_spawned", [])] == ["call_sub_B"],
        )
        repeated = session_reader.fetch_fresh_turn_from_store(
            target="copilot", session_id=sid, prompt_needle="Audit X and Y", before_store_turns=2, sync_wait_sec=0.0
        )
        check("repeated_prompt_is_not_stale_match", not repeated.get("fresh"))

        prompt = 'Say "hi"\nthen stop'
        target_sid, caller_sid = "22222222-target", "33333333-caller"
        rows = {
            target_sid: [
                {"type": "user.message", "timestamp": "2026-01-01T00:00:00Z", "data": {"content": prompt}},
                {"type": "session.error", "data": {"message": "ETIMEDOUT"}},
            ],
            caller_sid: [
                {"type": "tool.execution_start", "data": {"toolName": "bash", "arguments": {"command": prompt}}},
            ],
        }
        for name, evs in rows.items():
            (Path(td) / name).mkdir()
            (Path(td) / name / "events.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")
        check(
            "resolve_escaped_prompt_skips_caller_session",
            session_reader.resolve_native_session_id(target="copilot", prompt_needle=prompt) == target_sid,
        )
        failed = session_reader.fetch_fresh_turn_from_store(
            target="copilot", session_id=target_sid, prompt_needle=prompt, sync_wait_sec=0.0
        )
        check("errored_turn_surfaces_error", failed.get("fresh") and failed.get("error") == "ETIMEDOUT" and failed.get("reply") == "")
        rec = {"target": "vscode", "target_session_id": target_sid, "pending": {"needle": prompt}}
        outcome = DEFAULT_RECONCILER.reconcile_with_store(rec, {"latestReply": "placeholder"}, EXIT_TIMEOUT)
        check(
            "dom_timeout_on_failed_turn_reports_error",
            outcome.exit_code == EXIT_ERROR and outcome.turn_error == "ETIMEDOUT" and outcome.reply == "",
        )

    # 9. Native session_reader parses Cursor agent-transcripts + subagents JSONL
    with tempfile.TemporaryDirectory(prefix="ac_cur_store_") as td, _env_override(CURSOR_PROJECTS_DIR=td):
        csid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        tdir = Path(td) / "demo-proj" / "agent-transcripts" / csid
        (tdir / "subagents").mkdir(parents=True)
        (tdir / f"{csid}.jsonl").write_text(
            json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nCheck API\n</user_query>"}]}}) + "\n"
            + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "API checked OK."}]}}) + "\n",
            encoding="utf-8",
        )
        (tdir / "subagents" / "sub-explore-1.jsonl").write_text(
            json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "Find routes"}]}}) + "\n"
            + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "3 routes found"}]}}) + "\n",
            encoding="utf-8",
        )
        cparsed = session_reader.read_native_session(target="cursor", session_id=csid, subagent_filter="sub-explore-1")
        cur_sub_ok = (
            cparsed.get("ok")
            and cparsed.get("latest_reply") == "API checked OK."
            and cparsed.get("subagent_count") == 1
            and cparsed["subagents"][0].get("result") == "3 routes found"
        )
        check("native_cursor_store_and_subagents", bool(cur_sub_ok))

    # 10. Spec-driven adapters, AX path validation, SHA-256 rebuild gate, and schema_unsupported error taxonomy
    keys, aliases = desktop_transport.load_adapter_keys()
    check("declarative_adapter_specs_loaded", "cursor" in keys and "vscode" in keys and aliases.get("copilot") == "vscode", f"keys={sorted(keys)}")
    check(
        "ax_path_validation",
        desktop_transport.validate_ax_path("0.2.1.4")
        and desktop_transport.validate_ax_path("0")
        and not desktop_transport.validate_ax_path("1.2")
        and not desktop_transport.validate_ax_path("../etc")
        and not desktop_transport.validate_ax_path("0.-1"),
    )
    with tempfile.TemporaryDirectory(prefix="ac_hash_gate_") as td:
        fake_app = Path(td) / "AgentControllerDriver.app"
        fake_bin = fake_app / "Contents" / "MacOS" / "desktop-ax-driver"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_bytes(b"bin")
        fake_hash = Path(td) / "driver.sha256"
        fake_hash.write_text("old_hash\n", encoding="utf-8")
        check("sha256_rebuild_ignores_preserved_mtime", desktop_transport._driver_needs_build("new_hash", fake_bin, fake_hash, fake_app))
        same_hash = "0123456789abcdef" * 4
        fake_hash.write_text(same_hash + "\n", encoding="utf-8")
        check("missing_bundle_version_triggers_rebuild", desktop_transport._driver_needs_build(same_hash, fake_bin, fake_hash, fake_app))
        with (fake_app / "Contents" / "Info.plist").open("wb") as fh:
            plistlib.dump({"CFBundleVersion": same_hash[:12]}, fh)
        check("bundle_version_reader_extracts_version", desktop_transport._read_bundle_version(fake_app) == same_hash[:12])

    with tempfile.TemporaryDirectory(prefix="ac_bad_store_") as td, _env_override(COPILOT_SESSION_STATE_DIR=td):
        bad_sid = "99999999-9999-9999-9999-999999999999"
        sdir = Path(td) / bad_sid
        sdir.mkdir(parents=True)
        (sdir / "events.jsonl").write_text("NOT_JSON_SCHEMA_V2\n{broken\n", encoding="utf-8")
        bad_res = session_reader.read_native_session(target="copilot", session_id=bad_sid)
        check(
            "schema_unsupported_explicit",
            not bad_res.get("ok") and bad_res.get("error_class") == "schema_unsupported" and bool(bad_res.get("store_path")),
        )

    # 11. AC-1..AC-6 regression checks
    stale_baseline_snap = {
        "ok": True,
        "turn_count": 2,
        "turns": [
            {"role": "user", "text": "Turn 4 prompt"},
            {"role": "assistant", "text": "[BLOCK & REDIRECT] old reply"},
        ],
    }
    check(
        "ac1_stale_baseline_still_checks_prompt_needle",
        not session_reader._is_turn_fresh(stale_baseline_snap, prompt_needle="Turn 5 prompt", before_store_turns=0),
    )
    check(
        "ac1_store_covers_dom_markdown_and_rejects_partial",
        session_reader.store_covers_dom_reply(
            "D2 is closed locally. Saved `prototypes/a2a.html` and **PRD**.",
            "D2 is closed locally. Saved prototypes/a2a.html and PRD.",
        )
        and session_reader.store_covers_dom_reply(
            "First section complete. Second section with trailing questions.",
            "First section complete.",
        )
        and not session_reader.store_covers_dom_reply(
            "The ledger is bound. I'll run the read-only search directly.",
            "Snowflake findings: 42 rows matched. Which option should we take?",
        ),
    )

    with tempfile.TemporaryDirectory(prefix="ac_molten_grok_") as td:
        td_path = Path(td)
        molten_dir = td_path / "molten"
        molten_dir.mkdir()
        grok_dir = td_path / "grok_daemon"
        cproj_dir = td_path / "empty_cursor_proj"
        cproj_dir.mkdir()
        with _env_override(CURSOR_MOLTEN_DIR=str(molten_dir), GROK_DAEMON_DIR=str(grok_dir), CURSOR_PROJECTS_DIR=str(cproj_dir)):
            msid = "bbbbbbbb-1111-2222-3333-444444444444"
            db_path = molten_dir / "molten-search-index.sqlite"
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, session_id TEXT, title TEXT, updated_at INTEGER, workspace TEXT)")
            con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session INTEGER, turn INTEGER, idx INTEGER)")
            con.execute("CREATE TABLE bodies (rowid INTEGER PRIMARY KEY, body TEXT)")
            con.execute("INSERT INTO sessions VALUES (1, ?, 'Molten Test', 1700000000000, '/ws')", (msid,))
            con.execute("INSERT INTO messages VALUES (1, 1, 0, 0), (2, 1, 0, 2), (3, 1, 0, 9)")
            con.execute("INSERT INTO bodies VALUES (1, 'Run audit'), (2, 'I will check files...'), (3, 'Final audit report complete.')")
            con.commit()
            con.close()

            mres = session_reader.read_native_session(target="cursor", session_id=msid)
            check("ac1_molten_sqlite_keeps_final_idx_only", bool(mres.get("ok")) and mres.get("latest_reply") == "Final audit report complete.")
            check("ac2_watch_path_never_returns_shared_molten_sqlite", session_reader.native_watch_path("cursor", msid) is None)

            gsid = "cccccccc-1111-2222-3333-555555555555"
            sub_uuid = "dddddddd-1111-2222-3333-666666666666"
            sdir = grok_dir / "sessions" / gsid
            sdir.mkdir(parents=True)
            (sdir / "meta.json").write_text(json.dumps({"sessionId": gsid, "title": "Product Harness run", "workspacePaths": ["/ws"]}), encoding="utf-8")
            (sdir / "session.sqlite-wal").write_bytes(b"wal")
            tdir = grok_dir / "projects" / "ws-proj" / "agent-transcripts" / gsid
            (tdir / "subagents").mkdir(parents=True)
            (tdir / f"{gsid}.jsonl").write_text(
                json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nRun Stage 3\n</user_query>"}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "I'll launch reviewers."}, {"type": "tool_use", "id": "t1", "name": "Task", "input": {"prompt": "review"}}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "Stage 3 complete with verdict."}]}}) + "\n",
                encoding="utf-8",
            )
            (tdir / "subagents" / f"{sub_uuid}.jsonl").write_text(
                json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "Review evidence"}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "Evidence verified."}]}}) + "\n"
                + json.dumps({"type": "turn_ended", "status": "success"}) + "\n",
                encoding="utf-8",
            )
            (molten_dir / "subagent-links.json").write_text(
                json.dumps({sub_uuid: {"parentId": gsid, "title": "Evidence reviewer"}}),
                encoding="utf-8",
            )
            gres = session_reader.read_native_session(target="cursor", session_id=gsid, include_tools=True, include_subagents=True)
            wpath = session_reader.native_watch_path("cursor", gsid)
            check(
                "ac6_grok_jsonl_subagents_and_per_session_watch",
                bool(gres.get("ok"))
                and gres.get("title") == "Product Harness run"
                and gres.get("latest_reply") == "Stage 3 complete with verdict."
                and gres.get("turn_count") == 2
                and gres.get("subagent_count") == 1
                and gres["subagents"][0]["name"] == "Evidence reviewer"
                and gres["subagents"][0]["status"] == "completed"
                and wpath is not None
                and wpath.name == "session.sqlite-wal",
            )

    # 11c. AC-4 & AC-5 CLI surface
    p_test_parser = parser_factory()
    a_after = p_test_parser.parse_args(["discover", "--include-cli", "--pretty"])
    a_before = p_test_parser.parse_args(["--pretty", "discover"])
    a_read_ui = p_test_parser.parse_args(["read", "--target", "cursor", "--source", "ui"])
    a_rebind = p_test_parser.parse_args(["rebind", "--session", "sess-1234", "--chat-title", "Product Harness run"])
    _, ui_tgt, ui_sid, ui_rc = commands.resolve_read_target(a_read_ui, pretty=False)
    check(
        "ac4_ac5_ac3_cli_surface",
        is_pretty(a_after)
        and is_pretty(a_before)
        and ui_rc == EXIT_OK
        and ui_tgt == "cursor"
        and ui_sid is None
        and a_rebind.command == "rebind"
        and a_rebind.chat_title == "Product Harness run",
    )

    # 11d. check-version & update matrix
    sha_a = "7060f845c930c138626ee569fe37a5dde0718c5a"
    sha_b = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    fake_driver = {"platform": "darwin", "built": True, "needs_rebuild": False, "swiftc_available": True, "app_path": "/tmp/fake.app"}
    with tempfile.TemporaryDirectory(prefix="ac_ver_test_") as td:
        base = Path(td)
        git_repo = base / "repo"
        (git_repo / ".git").mkdir(parents=True)
        git_script = git_repo / "skills" / "agent-controller" / "scripts" / "agent_controller.py"
        git_script.parent.mkdir(parents=True)
        git_script.write_text("# stub", encoding="utf-8")
        no_lock = base / "missing.json"

        cli_skill = base / "agents" / "skills" / "agent-controller" / "scripts" / "agent_controller.py"
        cli_skill.parent.mkdir(parents=True)
        cli_skill.write_text("# stub", encoding="utf-8")
        cli_lock = base / "agents" / ".skill-lock.json"
        cli_lock.write_text(
            json.dumps({"skills": {"agent-controller": {"commit": sha_a, "updatedAt": "2026-12-28T14:13:56.117Z", "source": updater.UPSTREAM_REPO}}}),
            encoding="utf-8",
        )
        lock_empty = base / "empty_agents" / ".skill-lock.json"
        lock_empty.parent.mkdir(parents=True)
        lock_empty.write_text(json.dumps({"skills": {}}), encoding="utf-8")

        unm_script = base / "random" / "agent-controller" / "scripts" / "agent_controller.py"
        unm_script.parent.mkdir(parents=True)
        unm_script.write_text("# stub", encoding="utf-8")

        rep_up = updater.build_version_report(
            10, script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a},
            driver_probe=lambda: fake_driver,
        )
        rep_upd = updater.build_version_report(
            10, script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
        )
        rep_git = updater.build_version_report(
            10, script_path=git_script, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a},
            driver_probe=lambda: fake_driver,
            git_probe=lambda _r: {"commit": sha_a, "branch": "main", "dirty": False, "error": None},
        )
        rep_net_fail = updater.build_version_report(
            10, script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "timeout", "branch": "main", "commit": None, "error": "timed out"},
            driver_probe=lambda: fake_driver,
        )
        rep_no_entry = updater.build_version_report(
            10, script_path=unm_script, lock_path=lock_empty,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
        )
        check(
            "check_version_status_matrix",
            rep_up["status"] == "up_to_date"
            and rep_up["install_mode"] == "skills_cli"
            and rep_up["installed"]["commit"] == sha_a
            and "unwritable_paths" not in rep_up
            and rep_up["update_command"].endswith("update")
            and rep_upd["status"] == "update_available"
            and rep_git["install_mode"] == "git"
            and rep_git["status"] == "up_to_date"
            and rep_net_fail["status"] == "unverified"
            and rep_no_entry["status"] == "unverified"
            and rep_no_entry["update_command"] == updater.INSTALL_COMMAND,
        )

        m_git = updater.detect_install_mode(git_script, no_lock)
        m_cli = updater.detect_install_mode(cli_skill, cli_lock)
        m_unm = updater.detect_install_mode(unm_script, cli_lock)

        rep_feat = updater.build_version_report(
            10, script_path=git_script, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a},
            driver_probe=lambda: fake_driver,
            git_probe=lambda _r: {"commit": sha_b, "branch": "feat/x", "dirty": False, "error": None},
        )
        runner_calls: list[list[str]] = []
        rc_skip, res_skip = updater.execute_update(
            script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a},
            driver_probe=lambda: fake_driver,
            active_sessions_probe=lambda: ["sess-live123"],
            command_runner=lambda argv, _t, _e: (runner_calls.append(argv) or (0, "", "")),
        )
        rc_active, res_active = updater.execute_update(
            script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            active_sessions_probe=lambda: ["sess-live123"],
        )
        rc_dirty, res_dirty = updater.execute_update(
            script_path=git_script, lock_path=no_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            git_probe=lambda _r: {"commit": sha_a, "branch": "main", "dirty": True, "error": None},
            git_finder=lambda: "/usr/bin/git",
            active_sessions_probe=lambda: ["sess-live123"],
        )
        rc_branch, res_branch = updater.execute_update(
            script_path=git_script, lock_path=no_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            git_probe=lambda _r: {"commit": sha_a, "branch": "feat/x", "dirty": False, "error": None},
            git_finder=lambda: "/usr/bin/git",
            active_sessions_probe=lambda: [],
        )
        rc_none_br, res_none_br = updater.execute_update(
            script_path=git_script, lock_path=no_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            git_probe=lambda _r: {"commit": None, "branch": None, "dirty": False, "error": "git status exited with 128"},
            git_finder=lambda: "/usr/bin/git",
            active_sessions_probe=lambda: [],
        )

        nested_json_out = 'Fetching 1 source...\n{"updated": [], "skipped": [{"name": "other", "status": "up_to_date"}, {"name": "agent-controller", "status": "up_to_date"}]}'
        rc_other, res_other = updater.execute_update(
            script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            skills_runner_finder=lambda: ["/usr/local/bin/skills"],
            active_sessions_probe=lambda: [],
            command_runner=lambda _argv, _t, _e: (0, nested_json_out, ""),
        )
        rc_bad_json, res_bad_json = updater.execute_update(
            script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            skills_runner_finder=lambda: ["/usr/local/bin/skills"],
            active_sessions_probe=lambda: [],
            command_runner=lambda _argv, _t, _e: (0, "unexpected non-json output", ""),
        )
        rc_silent_fail, res_silent_fail = updater.execute_update(
            script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            skills_runner_finder=lambda: ["/usr/local/bin/skills"],
            active_sessions_probe=lambda: [],
            command_runner=lambda _argv, _t, _e: (0, "Failed to update 1 skill(s)\n", ""),
        )
        force_calls: list[list[str]] = []
        force_rebuilds: list[bool] = []
        rc_force, _ = updater.execute_update(
            force=True,
            script_path=cli_skill, lock_path=cli_lock,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_a},
            driver_probe=lambda: fake_driver,
            skills_runner_finder=lambda: ["/usr/local/bin/skills"],
            active_sessions_probe=lambda: [],
            command_runner=lambda argv, _t, _e: (force_calls.append(argv) or (0, "installed", "")),
            driver_rebuilder=lambda _p, _t, f: (force_rebuilds.append(f) or {"attempted": True, "ok": True, "rebuilt": True, "detail": "ok"}),
        )

        rebuild_forces: list[bool] = []

        def _fake_skills_runner(argv: list[str], _t: int, _e: dict[str, str] | None) -> tuple[int, str, str]:
            runner_calls.append(argv)
            cli_lock.write_text(json.dumps({"skills": {"agent-controller": {"commit": sha_b, "source": updater.UPSTREAM_REPO}}}), encoding="utf-8")
            return 0, '[{"name":"agent-controller","status":"updated"}]', ""

        rc_upd, res_upd = updater.execute_update(
            script_path=cli_skill, lock_path=cli_lock,
            run_self_test=True,
            remote_fetcher=lambda _t: {"status": "checked", "branch": "main", "commit": sha_b},
            driver_probe=lambda: fake_driver,
            skills_runner_finder=lambda: ["/usr/local/bin/skills"],
            active_sessions_probe=lambda: [],
            command_runner=_fake_skills_runner,
            driver_rebuilder=lambda _p, _t, f: (rebuild_forces.append(f) or {"attempted": True, "ok": True, "rebuilt": True, "detail": "ok"}),
            self_tester=lambda _p, _t: {"ok": True, "passed": 29, "total": 29},
        )

        a_chk = p_test_parser.parse_args(["check-version", "--timeout", "15", "--pretty"])
        a_upd = p_test_parser.parse_args(["update", "--check", "--force", "--no-rebuild", "--self-test", "--timeout", "90", "--pretty"])
        check(
            "update_modes_guards_and_delegation",
            m_git["mode"] == "git"
            and m_cli["mode"] == "skills_cli"
            and m_unm["mode"] == "unmanaged"
            and rc_skip == EXIT_OK
            and res_skip["updated"] is False
            and res_skip["method"] == "skipped_up_to_date"
            and rc_active == EXIT_ERROR
            and res_active.get("error_class") == "active_session"
            and res_active.get("retryable") is True
            and rc_dirty == EXIT_ERROR
            and res_dirty.get("error_class") == "dirty_worktree"
            and res_dirty.get("requires_human") is True
            and rc_branch == EXIT_ERROR
            and res_branch.get("requires_human") is True
            and rc_none_br == EXIT_ERROR
            and res_none_br.get("requires_human") is True
            and rep_feat["status"] == "non_main_branch"
            and "update_command" not in rep_feat
            and rc_other == EXIT_OK
            and res_other["updated"] is False
            and res_other["status"] == "up_to_date"
            and res_other.get("repo_head_ahead_other_skills") is True
            and rc_bad_json == EXIT_OK
            and res_bad_json["status"] == "update_available"
            and rc_silent_fail == EXIT_ERROR
            and res_silent_fail.get("error_class") == "update_failed"
            and rc_force == EXIT_OK
            and force_calls == [["/usr/local/bin/skills", "add", updater.UPSTREAM_REPO, "--skill", updater.SKILL_NAME, "-g", "-y"]]
            and force_rebuilds == [True]
            and rc_upd == EXIT_OK
            and res_upd["updated"] is True
            and res_upd["before_commit"] == sha_a
            and res_upd["after_commit"] == sha_b
            and res_upd["driver_rebuilt"] is True
            and res_upd["self_test"]["ok"] is True
            and rebuild_forces == [False]
            and runner_calls == [["/usr/local/bin/skills", "update", "agent-controller", "-g", "-y", "--json"]]
            and a_chk.command == "check-version"
            and a_chk.timeout == 15
            and is_pretty(a_chk)
            and a_upd.command == "update"
            and a_upd.check is True
            and a_upd.force is True
            and a_upd.no_rebuild is True
            and a_upd.self_test is True
            and a_upd.timeout == 90
            and is_pretty(a_upd),
        )

    # 11e. Locks 1-3: early plain-JSON session.sqlite bind, duplicate-title rank locator, immutable sid + drift recovery
    with tempfile.TemporaryDirectory(prefix="ac_locks_test_") as td:
        td_path = Path(td)
        molten_dir = td_path / "molten"
        molten_dir.mkdir()
        grok_dir = td_path / "grok_daemon"
        cproj_dir = td_path / "empty_cproj"
        cproj_dir.mkdir()
        with _env_override(CURSOR_MOLTEN_DIR=str(molten_dir), GROK_DAEMON_DIR=str(grok_dir), CURSOR_PROJECTS_DIR=str(cproj_dir)):
            def _make_grok_sqlite_session(sid: str, title: str, ws: str, updated_ms: int, prompt_text: str) -> None:
                sdir = grok_dir / "sessions" / sid
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "meta.json").write_text(
                    json.dumps({"sessionId": sid, "title": title, "workspacePaths": [ws], "updatedAtMs": updated_ms}),
                    encoding="utf-8",
                )
                con = sqlite3.connect(sdir / "session.sqlite")
                con.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
                con.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
                con.execute(
                    "INSERT INTO ItemTable VALUES (?, ?)",
                    ("agentHost:listingProjection", json.dumps({"title": title, "updatedAtMs": updated_ms})),
                )
                blob_bytes = bytes.fromhex("ab" * 32)
                con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("agentHost:prompt:000000000000", blob_bytes))
                con.execute(
                    "INSERT INTO cursorDiskKV VALUES (?, ?)",
                    (
                        f"agentKv:blob:{blob_bytes.hex()}",
                        json.dumps({"role": "user", "content": [{"type": "text", "text": f"<user_query>\n{prompt_text}\n</user_query>"}]}).encode("utf-8"),
                    ),
                )
                con.commit()
                con.close()

            sid_target = "45c10310-87fd-4627-a44e-2ffae11adef2"
            sid_newer_dup = "7c90bac4-1111-2222-3333-444444444444"
            sid_concurrent = "596043b8-9999-8888-7777-666666666666"
            _make_grok_sqlite_session(
                sid_target, "SPD-60 Product Harness", "/Users/me/projects/agentic-product-harness-test", 1700000001000,
                "Let's start discovery for SPD-60 with product-harness",
            )
            _make_grok_sqlite_session(
                sid_newer_dup, "SPD-60 Product Harness", "/Users/me/projects/agentic-product-harness-test", 1700000009000,
                "Duplicate second attempt for SPD-60",
            )
            _make_grok_sqlite_session(
                sid_concurrent, "pm-evaluator seamless updates", "/Users/me/projects/pm-evaluator", 1700000010000,
                "Implement seamless updates in pm-evaluator",
            )
            (molten_dir / "molten.log").write_text(f"updated session {sid_concurrent}\n", encoding="utf-8")

            bound_hit = session_reader.resolve_cursor_session_id(
                prompt_needle="Let's start discovery for SPD-60",
                workspace_name="agentic-product-harness-test",
            )
            bound_wrong_ws = session_reader.resolve_cursor_session_id(
                prompt_needle="Let's start discovery for SPD-60",
                workspace_name="pm-evaluator",
            )
            bound_miss = session_reader.resolve_cursor_session_id(
                prompt_needle="Nonexistent prompt that must never hijack molten.log",
                workspace_name="agentic-product-harness-test",
            )
            check("lock1_session_sqlite_early_bind_no_blind_guess", bound_hit == sid_target and bound_wrong_ws is None and bound_miss is None)

            loc_newer = session_reader.resolve_session_locator(target="cursor", session_id=sid_newer_dup)
            loc_older = session_reader.resolve_session_locator(target="cursor", session_id=sid_target)
            check(
                "lock3_resolve_session_locator_duplicate_title_rank",
                loc_newer.get("title") == "SPD-60 Product Harness"
                and loc_newer.get("workspace_name") == "agentic-product-harness-test"
                and loc_newer.get("rank") == 0
                and loc_newer.get("duplicate_count") == 2
                and loc_older.get("rank") == 1
                and loc_older.get("duplicate_count") == 2,
            )

            tdir_ok = grok_dir / "projects" / "test-proj" / "agent-transcripts" / sid_target
            tdir_ok.mkdir(parents=True)
            (tdir_ok / f"{sid_target}.jsonl").write_text(
                json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nLet's start discovery for SPD-60\n</user_query>"}]}}) + "\n"
                + json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "Authoritative SPD-60 reply from store."}]}}) + "\n",
                encoding="utf-8",
            )
            rec_ok: dict[str, Any] = {
                "target": "cursor",
                "window": "Cursor",
                "workspace": "agentic-product-harness-test",
                "target_session_id": sid_target,
                "chat_title": "SPD-60 Product Harness",
                "pending": {"needle": "Let's start discovery for SPD-60", "before_turns": 0},
            }
            drift_res = {
                "ok": False,
                "driftedWhileWaiting": True,
                "errorClass": "session_drifted",
                "expectedChat": "SPD-60 Product Harness",
                "actualChat": "pm-evaluator seamless updates",
                "latestReply": "",
            }
            d_turn = DEFAULT_RECONCILER.recover_from_wait_drift(rec_ok, dict(drift_res))

            rec_miss: dict[str, Any] = {
                "target": "cursor",
                "window": "Cursor",
                "workspace": "agentic-product-harness-test",
                "target_session_id": sid_newer_dup,
                "chat_title": "SPD-60 Product Harness",
                "pending": {"needle": "Duplicate second attempt for SPD-60", "before_turns": 0},
            }
            orig_open = desktop_transport.desktop_open_chat
            try:
                desktop_transport.desktop_open_chat = lambda **_kw: (EXIT_ERROR, {"ok": False, "error": "row not visible", "errorClass": "session_drifted"})
                f_turn = DEFAULT_RECONCILER.recover_from_wait_drift(rec_miss, dict(drift_res))
            finally:
                desktop_transport.desktop_open_chat = orig_open

            check(
                "lock2_immutable_sid_and_drift_recovery",
                d_turn.exit_code == EXIT_OK
                and d_turn.reply == "Authoritative SPD-60 reply from store."
                and d_turn.reply_source.startswith("store:")
                and d_turn.turn_error == ""
                and rec_ok["target_session_id"] == sid_target
                and f_turn.exit_code == EXIT_ERROR
                and f_turn.reply == ""
                and f_turn.reply_source == "dom_drifted"
                and driver_error_class(f_turn.driver_res) == "session_drifted"
                and rec_miss["target_session_id"] == sid_newer_dup
                and rec_miss["chat_title"] == "SPD-60 Product Harness",
            )

    with tempfile.TemporaryDirectory(prefix="ac_drv_status_") as td, _env_override(AGENT_CONTROLLER_CACHE_DIR=td):
        drv_st = desktop_transport.driver_build_status()
        is_darwin = platform.system() == "Darwin"
        check(
            "driver_build_status_readonly_probe",
            drv_st["platform"] == platform.system().lower()
            and drv_st["built"] is False
            and drv_st["needs_rebuild"] is is_darwin
            and isinstance(drv_st["swiftc_available"], bool)
            and not list(Path(td).iterdir()),
        )

    # 12. Optional live macOS desktop engine check
    if live and platform.system() == "Darwin":
        rc, res = desktop_transport.desktop_discover()
        apps = res.get("apps", []) if isinstance(res, dict) else []
        running = [a["app"] for a in apps if a.get("running")]
        check("live_desktop_discover", rc == 0 and bool(res.get("ok")), f"running={running}")

    passed = sum(1 for c in checks if c["passed"])
    ok = passed == len(checks)
    emit_json({"ok": ok, "passed": passed, "total": len(checks), "checks": checks}, pretty=pretty)
    return EXIT_OK if ok else EXIT_ERROR
