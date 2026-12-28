"""Encapsulated 4-scenario macOS desktop window verification harness.

Tests a target desktop IDE (cursor | vscode) across real window states without ad-hoc scripts:
  1. top       — window on top of all windows (foreground_top)
  2. behind    — window completely behind another app window (behind_other_windows)
  3. minimized — window minimized to Dock (minimized), verifying automatic recovery & re-minimize
  4. occluded  — window non-maximized and partially occluded (partially_occluded, maximized=false)

Always snapshots and restores original window geometry/minimization state in a finally block,
and verifies clipboard preservation across every scenario.
"""

from __future__ import annotations

import platform
import subprocess
import sys
import time
import uuid
from typing import Any

from . import desktop_transport

ALL_SCENARIOS = ("top", "behind", "minimized", "occluded")


def _log(msg: str) -> None:
    """Progress heartbeat on stderr so a slow run is distinguishable from a dead one."""
    print(f"[matrix] {msg}", file=sys.stderr, flush=True)


def _pb_read() -> str | None:
    try:
        proc = subprocess.run(["pbpaste"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False)
        return proc.stdout if proc.returncode == 0 else None
    except Exception:
        return None


def _pb_write(text: str) -> None:
    try:
        subprocess.run(["pbcopy"], input=text, text=True, timeout=5, check=False)
    except Exception:
        pass


def _extract_frame(geom: dict[str, Any]) -> tuple[int, int, int, int] | None:
    b = geom.get("bounds")
    if isinstance(b, dict) and all(k in b for k in ("x", "y", "w", "h")):
        w, h = int(b["w"]), int(b["h"])
        if w > 50 and h > 50:
            return (int(b["x"]), int(b["y"]), w, h)
    return None


def run_desktop_matrix(
    *,
    target: str,
    window: str | None = None,
    other_app: str | None = None,
    other_window: str | None = None,
    scenarios: list[str] | None = None,
    new_chat: bool = True,
    timeout_sec: int = 90,
) -> tuple[bool, dict[str, Any]]:
    if platform.system() != "Darwin":
        return False, {"ok": False, "error": "verify-matrix requires macOS (Darwin)."}

    norm_target = desktop_transport.normalize_desktop_target(target)
    norm_other = desktop_transport.normalize_desktop_target(other_app) if other_app else ("vscode" if norm_target == "cursor" else "cursor")
    selected = list(scenarios) if scenarios else list(ALL_SCENARIOS)

    rc_t, orig_t = desktop_transport.desktop_window_op(target=norm_target, op="inspect", window=window)
    if rc_t != 0 or not orig_t.get("ok"):
        return False, {"ok": False, "error": f"Failed to inspect target '{norm_target}': {orig_t.get('error')}"}

    rc_o, orig_o = desktop_transport.desktop_window_op(target=norm_other, op="inspect", window=other_window)
    has_other = (rc_o == 0 and bool(orig_o.get("ok")))
    if not has_other and any(s in ("behind", "occluded") for s in selected):
        return False, {
            "ok": False,
            "error": f"Coverer app '{norm_other}' is unavailable for behind/occluded scenarios: {orig_o.get('error')}",
        }

    orig_t_frame = _extract_frame(orig_t)
    orig_t_min = bool(orig_t.get("minimized", False))
    orig_o_frame = _extract_frame(orig_o) if has_other else None
    orig_o_min = bool(orig_o.get("minimized", False)) if has_other else False
    saved_clipboard = _pb_read()

    results: list[dict[str, Any]] = []
    _log(f"{norm_target}: {len(selected)} scenarios ({', '.join(selected)}), worst case ~{len(selected) * timeout_sec}s")
    try:
        if new_chat:
            desktop_transport.desktop_new_chat(target=norm_target, window=window, restore_focus=True)
            time.sleep(0.4)

        for scen in selected:
            token = f"AC_{norm_target.upper()}_{scen.upper()}_{uuid.uuid4().hex[:6]}"
            sentinel = f"CLIP_SENTINEL_{uuid.uuid4().hex[:8]}"
            _pb_write(sentinel)

            # Arrange exact window scenario via native Swift window-op
            if scen == "top":
                _, arrange = desktop_transport.desktop_window_op(target=norm_target, op="raise", window=window)
            elif scen == "behind":
                _, arrange = desktop_transport.desktop_window_op(
                    target=norm_target,
                    op="cover-with",
                    window=window,
                    other_app=norm_other,
                    other_window=other_window,
                    mode="full",
                )
            elif scen == "minimized":
                _, arrange = desktop_transport.desktop_window_op(target=norm_target, op="minimize", window=window)
            elif scen == "occluded":
                _, arrange = desktop_transport.desktop_window_op(
                    target=norm_target,
                    op="cover-with",
                    window=window,
                    other_app=norm_other,
                    other_window=other_window,
                    mode="partial",
                )
            else:
                results.append({"scenario": scen, "passed": False, "error": f"Unknown scenario '{scen}'"})
                continue

            observed_state = str(arrange.get("windowState") or "")
            observed_occ = float(arrange.get("occlusionRatio") or 0.0)
            observed_max = bool(arrange.get("maximized", False))
            observed_min = bool(arrange.get("minimized", False))

            if scen == "top":
                arranged_ok = observed_state == "foreground_top"
            elif scen == "behind":
                arranged_ok = observed_state == "behind_other_windows" or observed_occ >= 0.85
            elif scen == "minimized":
                arranged_ok = observed_min and observed_state == "minimized"
            else:  # occluded
                arranged_ok = (not observed_max) and (not observed_min) and (0.05 <= observed_occ < 0.90)

            _log(f"{scen}: arranged_ok={arranged_ok} state={observed_state} occlusion={observed_occ}")
            if not arranged_ok:  # fail fast: do not burn the full send timeout on a mis-arranged window
                results.append({"scenario": scen, "passed": False, "arranged_ok": False, "state_before": observed_state, "occlusion": observed_occ, "error": "window could not be arranged into this scenario"})
                _log(f"{scen}: FAIL (not arranged)")
                continue

            t0 = time.monotonic()
            prompt = f"Reply with ONLY this exact token and nothing else: {token}"
            rc_s, send_res = desktop_transport.desktop_send(
                target=norm_target,
                prompt=prompt,
                window=window,
                verify=token,
                wait_sec=timeout_sec,
                restore_focus=True,
                allow_focus_fallback=True,
            )
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            reply_text = str(send_res.get("latestReply") or "")
            token_matched = token in reply_text
            clip_ok = (_pb_read() == sentinel)
            state_after = str(send_res.get("windowStateAfter") or "")
            min_restored_ok = True if scen != "minimized" else (state_after == "minimized")

            passed = bool(arranged_ok and rc_s == 0 and send_res.get("ok") and token_matched and clip_ok and min_restored_ok)
            entry: dict[str, Any] = {
                "scenario": scen,
                "passed": passed,
                "arranged_ok": arranged_ok,
                "state_before": observed_state,
                "state_after": state_after,
                "occlusion": observed_occ,
                "maximized": observed_max,
                "send_method": send_res.get("sendMethod"),
                "token_matched": token_matched,
                "clipboard_preserved": clip_ok,
                "elapsed_ms": elapsed_ms,
                "exit_code": rc_s,
            }
            if scen == "minimized":
                entry["minimized_restored"] = min_restored_ok
            if not passed:
                entry["error"] = send_res.get("error") or f"reply_preview={reply_text[:120]}"
            results.append(entry)
            _log(f"{scen}: {'PASS' if passed else 'FAIL'} in {elapsed_ms / 1000:.1f}s")
    finally:
        # Always restore both windows and user clipboard to exact original state
        if orig_t_frame:
            desktop_transport.desktop_window_op(target=norm_target, op="set-frame", window=window, frame=orig_t_frame)
        if orig_t_min:
            desktop_transport.desktop_window_op(target=norm_target, op="minimize", window=window)
        if has_other:
            if orig_o_frame:
                desktop_transport.desktop_window_op(target=norm_other, op="set-frame", window=other_window, frame=orig_o_frame)
            if orig_o_min:
                desktop_transport.desktop_window_op(target=norm_other, op="minimize", window=other_window)
        if saved_clipboard is not None:
            _pb_write(saved_clipboard)

    passed_count = sum(1 for r in results if r.get("passed"))
    all_ok = passed_count == len(results) and len(results) > 0
    return all_ok, {
        "ok": all_ok,
        "target": norm_target,
        "window": orig_t.get("window"),
        "coverer": norm_other if has_other else None,
        "passed": passed_count,
        "total": len(results),
        "scenarios": results,
    }
