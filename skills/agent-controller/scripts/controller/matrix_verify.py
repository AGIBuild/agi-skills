"""Encapsulated 4-scenario macOS desktop window verification harness using Scenario Strategies.

Tests a target desktop IDE (cursor | vscode) across real window states without ad-hoc scripts:
  1. top       — window on top of all windows (foreground_top)
  2. behind    — window completely behind another app window (behind_other_windows)
  3. minimized — window minimized to Dock (minimized), verifying automatic recovery & re-minimize
  4. occluded  — window non-maximized and partially occluded (partially_occluded, maximized=false)

Always snapshots and restores original window geometry/minimization state and clipboard via a
context manager guard.
"""

from __future__ import annotations

import platform
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from . import desktop_transport

ALL_SCENARIOS = ("top", "behind", "minimized", "occluded")


def _log(msg: str) -> None:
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
    bounds = geom.get("bounds")
    if isinstance(bounds, dict) and all(k in bounds for k in ("x", "y", "w", "h")):
        width, height = int(bounds["w"]), int(bounds["h"])
        if width > 50 and height > 50:
            return (int(bounds["x"]), int(bounds["y"]), width, height)
    return None


@dataclass(frozen=True)
class WindowScenario:
    """Strategy defining how to arrange and verify one desktop window geometry scenario."""

    name: str
    requires_coverer: bool
    arrange: Callable[[str, str | None, str, str | None], tuple[int, dict[str, Any]]]
    verify_arranged: Callable[[str, float, bool, bool], bool]
    requires_minimized_restore: bool = False


SCENARIO_REGISTRY: dict[str, WindowScenario] = {
    "top": WindowScenario(
        name="top",
        requires_coverer=False,
        arrange=lambda target, win, _other, _owin: desktop_transport.desktop_window_op(target=target, op="raise", window=win),
        verify_arranged=lambda state, _occ, _mx, _mn: state == "foreground_top",
    ),
    "behind": WindowScenario(
        name="behind",
        requires_coverer=True,
        arrange=lambda target, win, other, owin: desktop_transport.desktop_window_op(
            target=target, op="cover-with", window=win, other_app=other, other_window=owin, mode="full"
        ),
        verify_arranged=lambda state, occ, _mx, _mn: state == "behind_other_windows" or occ >= 0.85,
    ),
    "minimized": WindowScenario(
        name="minimized",
        requires_coverer=False,
        arrange=lambda target, win, _other, _owin: desktop_transport.desktop_window_op(target=target, op="minimize", window=win),
        verify_arranged=lambda state, _occ, _mx, mn: mn and state == "minimized",
        requires_minimized_restore=True,
    ),
    "occluded": WindowScenario(
        name="occluded",
        requires_coverer=True,
        arrange=lambda target, win, other, owin: desktop_transport.desktop_window_op(
            target=target, op="cover-with", window=win, other_app=other, other_window=owin, mode="partial"
        ),
        verify_arranged=lambda _state, occ, mx, mn: (not mx) and (not mn) and (0.05 <= occ < 0.90),
    ),
}


@contextmanager
def _restore_desktop_state(
    *,
    target: str,
    window: str | None,
    orig_target: dict[str, Any],
    other: str,
    other_window: str | None,
    orig_other: dict[str, Any] | None,
) -> Iterator[None]:
    target_frame = _extract_frame(orig_target)
    target_min = bool(orig_target.get("minimized", False))
    other_frame = _extract_frame(orig_other) if orig_other else None
    other_min = bool(orig_other.get("minimized", False)) if orig_other else False
    saved_clipboard = _pb_read()
    try:
        yield
    finally:
        if target_frame:
            desktop_transport.desktop_window_op(target=target, op="set-frame", window=window, frame=target_frame)
        if target_min:
            desktop_transport.desktop_window_op(target=target, op="minimize", window=window)
        if orig_other is not None:
            if other_frame:
                desktop_transport.desktop_window_op(target=other, op="set-frame", window=other_window, frame=other_frame)
            if other_min:
                desktop_transport.desktop_window_op(target=other, op="minimize", window=other_window)
        if saved_clipboard is not None:
            _pb_write(saved_clipboard)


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
    has_other = rc_o == 0 and bool(orig_o.get("ok"))
    needs_coverer = any(
        (spec := SCENARIO_REGISTRY.get(name)) is not None and spec.requires_coverer for name in selected
    )
    if not has_other and needs_coverer:
        return False, {
            "ok": False,
            "error": f"Coverer app '{norm_other}' is unavailable for behind/occluded scenarios: {orig_o.get('error')}",
        }

    results: list[dict[str, Any]] = []
    _log(f"{norm_target}: {len(selected)} scenarios ({', '.join(selected)}), worst case ~{len(selected) * timeout_sec}s")

    with _restore_desktop_state(
        target=norm_target,
        window=window,
        orig_target=orig_t,
        other=norm_other,
        other_window=other_window,
        orig_other=orig_o if has_other else None,
    ):
        if new_chat:
            desktop_transport.desktop_new_chat(target=norm_target, window=window, restore_focus=True)
            time.sleep(0.4)

        for scen_name in selected:
            spec = SCENARIO_REGISTRY.get(scen_name)
            if spec is None:
                results.append({"scenario": scen_name, "passed": False, "error": f"Unknown scenario '{scen_name}'"})
                continue

            token = f"AC_{norm_target.upper()}_{scen_name.upper()}_{uuid.uuid4().hex[:6]}"
            sentinel = f"CLIP_SENTINEL_{uuid.uuid4().hex[:8]}"
            _pb_write(sentinel)

            _, arrange = spec.arrange(norm_target, window, norm_other, other_window)
            observed_state = str(arrange.get("windowState") or "")
            observed_occ = float(arrange.get("occlusionRatio") or 0.0)
            observed_max = bool(arrange.get("maximized", False))
            observed_min = bool(arrange.get("minimized", False))
            arranged_ok = spec.verify_arranged(observed_state, observed_occ, observed_max, observed_min)

            _log(f"{scen_name}: arranged_ok={arranged_ok} state={observed_state} occlusion={observed_occ}")
            if not arranged_ok:
                results.append({
                    "scenario": scen_name,
                    "passed": False,
                    "arranged_ok": False,
                    "state_before": observed_state,
                    "occlusion": observed_occ,
                    "error": "window could not be arranged into this scenario",
                })
                _log(f"{scen_name}: FAIL (not arranged)")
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
            clip_ok = _pb_read() == sentinel
            state_after = str(send_res.get("windowStateAfter") or "")
            min_restored_ok = True if not spec.requires_minimized_restore else (state_after == "minimized")

            passed = bool(arranged_ok and rc_s == 0 and send_res.get("ok") and token_matched and clip_ok and min_restored_ok)
            entry: dict[str, Any] = {
                "scenario": scen_name,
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
            if spec.requires_minimized_restore:
                entry["minimized_restored"] = min_restored_ok
            if not passed:
                entry["error"] = send_res.get("error") or f"reply_preview={reply_text[:120]}"
            results.append(entry)
            _log(f"{scen_name}: {'PASS' if passed else 'FAIL'} in {elapsed_ms / 1000:.1f}s")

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
