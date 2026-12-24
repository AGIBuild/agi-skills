#!/usr/bin/env python3
"""Language-agnostic transcript parser, deterministic speaker stats, and chunk reader.

Handles only what code does strictly better than an LLM:
1. Lossless protocol parsing (WebVTT including blank-line-free Teams VTT with UUID
   cue IDs, SubRip SRT, block/inline timestamps, Speaker: text, or unlabeled text).
2. Deterministic arithmetic: speaker talk ratios (Unicode-aware volume + duration),
   turn counts, longest monologues, full-meeting and per-chunk silence alerts,
   second-half disengagement drops, and rapid back-and-forth hotspots.
3. Low-token chunk extraction (`--summary-only` / `--chunk <id>`) for long meetings.
4. Minimal output-hygiene check (`--check-hygiene`) ensuring no internal script
   filenames or temp paths leaked into final human-facing Markdown files.

Zero semantic regexes. Zero locale packs. Zero external dependencies (Python 3 stdlib).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any


VTT_TIME_RE = re.compile(
    r"(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})"
)
VTT_CUE_ID_RE = re.compile(
    r"^(?:\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:/\d+-\d+)?|[A-Za-z0-9_.-]+/\d+-\d+)$",
    re.IGNORECASE,
)
VTT_VOICE_TAG_RE = re.compile(r"^<v(?:\.[^>\s]+)?\s+([^>]+)>(.*?)(?:</v>)?$", re.DOTALL)
HTML_TAG_RE = re.compile(r"<[^>]+>")

# Universal punctuation-aware transcript header patterns (ASCII + Unicode fullwidth colon)
BLOCK_SPEAKER_TS_RE = re.compile(
    r"^(?P<speaker>[^\s:\uff1a\[\]()\uff08\uff09][^:\uff1a\n]{0,40}?)\s+(?P<ts>(?:\d{1,2}:)?\d{2}:\d{2})(?:\s*[:\uff1a\-–—]\s+(?P<text>.+)|\s*)$"
)
BLOCK_TS_SPEAKER_RE = re.compile(
    r"^[\[(]?(?P<ts>(?:\d{1,2}:)?\d{2}:\d{2})[\])]?\s+(?P<speaker>[^:\uff1a\n]{1,40})$"
)
INLINE_TS_SPEAKER_RE = re.compile(
    r"^[\[(]?(?P<ts>(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?)[)\]]?\s*(?:[-–—]\s*)?(?P<speaker>[^:\uff1a\n]{1,40}?)\s*[:\uff1a]\s*(?P<text>.+)$"
)
INLINE_SPEAKER_TS_RE = re.compile(
    r"^(?P<speaker>[^:\uff1a\[\]()\uff08\uff09\n]{1,40}?)\s*[\[(](?P<ts>(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?)[)\]]\s*[:\uff1a]?\s*(?P<text>.+)$"
)
# Never split clock times or host:port ratios like "10:30" or "localhost:8080"
SPEAKER_COLON_RE = re.compile(
    r"^(?P<speaker>(?!https?://)(?!\d{1,2}:\d{2})[^\s:\uff1a\n][^:\uff1a\n]{0,36}?)\s*(?:(?<!\d)[:\uff1a]\s*|(?<=\d)[:\uff1a]\s+)(?P<text>.+)$"
)

HYGIENE_FORBIDDEN_RE = re.compile(
    r"(?:transcript_stats\.py|parse_transcript\.py|analyze_dynamics\.py|validate_output\.py|scripts/transcript_stats|/tmp/mi-[a-z0-9_-]+\.json)",
    re.IGNORECASE,
)


def ts_to_seconds(ts: str | None) -> float | None:
    if not ts:
        return None
    parts = ts.strip().replace(",", ".").split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
    except ValueError:
        return None
    return None


def format_ts(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    total = max(0, int(round(seconds)))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def count_speech_units(text: str) -> int:
    """Language-agnostic speech volume using Unicode categories.

    Counts East Asian ideographic/syllabic characters individually (Chinese, Japanese
    kanji/kana, Korean hangul) and space-delimited alphanumeric words for all other scripts.
    """
    units = 0
    in_word = False
    for ch in text:
        cat = unicodedata.category(ch)
        if cat == "Lo" and unicodedata.east_asian_width(ch) in ("W", "F"):
            if in_word:
                in_word = False
            units += 1
        elif cat[0] in ("L", "N"):
            if not in_word:
                units += 1
                in_word = True
        elif ch in ("'", "’", "-") and in_word:
            continue
        else:
            in_word = False
    return units


def normalize_speaker(name: str | None, alias_map: dict[str, str]) -> str:
    if not name:
        return "UNKNOWN"
    cleaned = re.sub(r"\s+", " ", name.strip()).strip("*_`")
    if not cleaned:
        return "UNKNOWN"
    if cleaned in alias_map:
        return alias_map[cleaned]
    lower_map = {k.lower(): v for k, v in alias_map.items()}
    return lower_map.get(cleaned.lower(), cleaned)


def looks_like_speaker_name(candidate: str) -> bool:
    c = candidate.strip()
    if not c or len(c) > 40 or c.startswith(("#", "-", "*", ">", "•")):
        return False
    if any(p in c for p in ("!", "?", ";", "\u3002", "\uff01", "\uff1f", "\uff1b", "http", "www.")):
        return False
    if len(c.split()) > 5 or re.fullmatch(r"\d+(?:\.\d+)?", c):
        return False
    return True


def parse_vtt_or_srt(lines: list[str], alias_map: dict[str, str]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    i, n = 0, len(lines)
    while i < n:
        m = VTT_TIME_RE.search(lines[i].strip())
        if not m:
            i += 1
            continue
        start_sec, end_sec = ts_to_seconds(m.group("start")), ts_to_seconds(m.group("end"))
        line_start = i + 1
        i += 1
        if (
            i < n
            and lines[i].strip() == ""
            and (i + 1) < n
            and lines[i + 1].strip() != ""
            and not VTT_TIME_RE.search(lines[i + 1])
            and not VTT_CUE_ID_RE.match(lines[i + 1].strip())
            and not lines[i + 1].strip().upper().startswith("NOTE")
            and not ((i + 2) < n and VTT_TIME_RE.search(lines[i + 2]))
        ):
            i += 1
        payload: list[str] = []
        while i < n:
            cur = lines[i].strip()
            if cur == "":
                i += 1
                break
            if VTT_TIME_RE.search(cur):
                if payload and VTT_CUE_ID_RE.match(payload[-1]):
                    payload.pop()
                break
            if VTT_CUE_ID_RE.match(cur) and (i + 1) < n and VTT_TIME_RE.search(lines[i + 1]):
                i += 1
                break
            payload.append(cur)
            i += 1
        if not payload:
            continue
        raw = " ".join(payload).strip()
        vm = VTT_VOICE_TAG_RE.match(raw)
        if vm:
            speaker = normalize_speaker(vm.group(1), alias_map)
            text = HTML_TAG_RE.sub("", vm.group(2)).strip()
        else:
            cleaned = HTML_TAG_RE.sub("", raw).strip()
            sm = SPEAKER_COLON_RE.match(cleaned)
            if sm and looks_like_speaker_name(sm.group("speaker")):
                speaker = normalize_speaker(sm.group("speaker"), alias_map)
                text = sm.group("text").strip()
            else:
                speaker, text = "UNKNOWN", cleaned
        if text:
            turns.append(
                {
                    "line_start": line_start,
                    "line_end": i,
                    "start_ts": format_ts(start_sec),
                    "end_ts": format_ts(end_sec),
                    "start_sec": start_sec,
                    "end_sec": end_sec,
                    "speaker": speaker,
                    "text": text,
                }
            )
    return turns


def detect_and_parse(text: str, suffix: str, alias_map: dict[str, str]) -> tuple[str, list[dict[str, Any]]]:
    lines = text.splitlines()
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    if not non_empty:
        return "empty", []

    first = non_empty[0].lstrip("\ufeff")
    tc_hits = sum(1 for ln in non_empty if VTT_TIME_RE.search(ln))
    if suffix == ".vtt" or first.upper().startswith("WEBVTT") or (
        tc_hits >= 2 and any("." in ln for ln in non_empty if VTT_TIME_RE.search(ln))
    ):
        return "vtt", parse_vtt_or_srt(lines, alias_map)
    if suffix == ".srt" or tc_hits >= 2:
        return "srt", parse_vtt_or_srt(lines, alias_map)

    inline_hits = sum(
        1 for ln in non_empty
        if (m := (INLINE_TS_SPEAKER_RE.match(ln) or INLINE_SPEAKER_TS_RE.match(ln)))
        and looks_like_speaker_name(m.group("speaker"))
    )
    block_matches = [
        m for ln in non_empty
        if (m := (BLOCK_SPEAKER_TS_RE.match(ln) or BLOCK_TS_SPEAKER_RE.match(ln)))
        and looks_like_speaker_name(m.group("speaker"))
    ]
    ts_vals = [v for m in block_matches if (v := ts_to_seconds(m.group("ts"))) is not None]
    block_monotonic = True if len(ts_vals) < 2 else (
        sum(1 for a, b in zip(ts_vals, ts_vals[1:]) if b >= a) / (len(ts_vals) - 1) >= 0.7
    )
    colon_hits = sum(
        1 for ln in non_empty
        if (m := SPEAKER_COLON_RE.match(ln)) and looks_like_speaker_name(m.group("speaker"))
    )

    if inline_hits >= 2 and inline_hits >= len(block_matches):
        turns: list[dict[str, Any]] = []
        for idx, raw in enumerate(lines, 1):
            ln = raw.strip()
            if not ln:
                continue
            m = INLINE_TS_SPEAKER_RE.match(ln) or INLINE_SPEAKER_TS_RE.match(ln)
            if m and looks_like_speaker_name(m.group("speaker")):
                sec = ts_to_seconds(m.group("ts"))
                turns.append({"line_start": idx, "line_end": idx, "start_ts": format_ts(sec), "end_ts": None, "start_sec": sec, "end_sec": None, "speaker": normalize_speaker(m.group("speaker"), alias_map), "text": m.group("text").strip()})
            elif turns:
                turns[-1]["text"] = f"{turns[-1]['text']} {ln}".strip()
                turns[-1]["line_end"] = idx
        return "inline_timestamp", turns

    if len(block_matches) >= 2 and block_monotonic:
        turns, cur = [], None
        for idx, raw in enumerate(lines, 1):
            ln = raw.strip()
            if not ln:
                continue
            m1 = BLOCK_SPEAKER_TS_RE.match(ln)
            m = m1 or BLOCK_TS_SPEAKER_RE.match(ln)
            if m and looks_like_speaker_name(m.group("speaker")):
                if cur and cur["text"]:
                    turns.append(cur)
                sec = ts_to_seconds(m.group("ts"))
                trailing = m1.group("text").strip() if (m1 and m1.group("text")) else ""
                cur = {"line_start": idx, "line_end": idx, "start_ts": format_ts(sec), "end_ts": None, "start_sec": sec, "end_sec": None, "speaker": normalize_speaker(m.group("speaker"), alias_map), "text": trailing}
            elif cur is not None:
                cur["text"] = f"{cur['text']} {ln}".strip() if cur["text"] else ln
                cur["line_end"] = idx
        if cur and cur["text"]:
            turns.append(cur)
        return "block_timestamp", turns

    if colon_hits >= 2 and colon_hits / max(1, len(non_empty)) >= 0.2:
        turns = []
        for idx, raw in enumerate(lines, 1):
            ln = raw.strip()
            if not ln:
                continue
            m = SPEAKER_COLON_RE.match(ln)
            if m and looks_like_speaker_name(m.group("speaker")):
                turns.append({"line_start": idx, "line_end": idx, "start_ts": None, "end_ts": None, "start_sec": None, "end_sec": None, "speaker": normalize_speaker(m.group("speaker"), alias_map), "text": m.group("text").strip()})
            elif turns:
                turns[-1]["text"] = f"{turns[-1]['text']} {ln}".strip()
                turns[-1]["line_end"] = idx
        return "speaker_colon", turns

    turns, buf, start_ln = [], [], 1
    for idx, raw in enumerate(lines, 1):
        ln = raw.strip()
        if not ln:
            if buf:
                turns.append({"line_start": start_ln, "line_end": idx - 1, "start_ts": None, "end_ts": None, "start_sec": None, "end_sec": None, "speaker": "UNKNOWN", "text": " ".join(buf)})
                buf = []
        else:
            if not buf:
                start_ln = idx
            buf.append(ln)
    if buf:
        turns.append({"line_start": start_ln, "line_end": len(lines), "start_ts": None, "end_ts": None, "start_sec": None, "end_sec": None, "speaker": "UNKNOWN", "text": " ".join(buf)})
    return "plain_unlabeled", turns


def merge_consecutive(turns: list[dict[str, Any]], max_gap_sec: float = 5.0) -> list[dict[str, Any]]:
    if not turns:
        return []
    out = [dict(turns[0])]
    for t in turns[1:]:
        prev = out[-1]
        same = prev["speaker"] == t["speaker"] and prev["speaker"] != "UNKNOWN"
        gap_ok = True
        if prev["end_sec"] is not None and t["start_sec"] is not None:
            gap_ok = (t["start_sec"] - prev["end_sec"]) <= max_gap_sec
        elif prev["start_sec"] is not None and t["start_sec"] is not None:
            gap_ok = (t["start_sec"] - prev["start_sec"]) <= max_gap_sec
        if same and gap_ok:
            prev["text"] = f"{prev['text']} {t['text']}".strip()
            prev["line_end"] = t["line_end"]
            if t["end_sec"] is not None:
                prev["end_sec"], prev["end_ts"] = t["end_sec"], t["end_ts"]
        else:
            out.append(dict(t))
    return out


def build_chunks(turns: list[dict[str, Any]], chunk_minutes: int, max_units: int = 1800) -> list[dict[str, Any]]:
    if not turns:
        return []
    has_ts = any(t["start_sec"] is not None for t in turns)
    chunks: list[dict[str, Any]] = []
    bucket: list[dict[str, Any]] = []
    if has_ts and chunk_minutes > 0:
        win, start = chunk_minutes * 60.0, None
        for t in turns:
            sec = t["start_sec"]
            if bucket and start is not None and sec is not None and (sec - start) >= win:
                chunks.append(_chunk_meta(len(chunks) + 1, bucket))
                bucket, start = [], sec
            if start is None and sec is not None:
                start = sec
            bucket.append(t)
    else:
        acc = 0
        for t in turns:
            if bucket and acc + t["units"] > max_units:
                chunks.append(_chunk_meta(len(chunks) + 1, bucket))
                bucket, acc = [], 0
            bucket.append(t)
            acc += t["units"]
    if bucket:
        chunks.append(_chunk_meta(len(chunks) + 1, bucket))
    return chunks


def _chunk_meta(cid: int, bucket: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "chunk_id": cid,
        "start_turn": bucket[0]["turn_id"],
        "end_turn": bucket[-1]["turn_id"],
        "start_ts": bucket[0]["start_ts"],
        "end_ts": bucket[-1]["end_ts"] or bucket[-1]["start_ts"],
        "turn_count": len(bucket),
        "units": sum(t["units"] for t in bucket),
        "speakers": sorted({t["speaker"] for t in bucket if t["speaker"] != "UNKNOWN"}),
    }


def format_chunk_text(data: dict[str, Any], chunk_id: int) -> tuple[bool, str]:
    chunks = data.get("chunks", [])
    target = next((c for c in chunks if c.get("chunk_id") == chunk_id), None)
    if target is None:
        return False, f"Error: chunk {chunk_id} not found. Valid chunk IDs: {[c.get('chunk_id') for c in chunks]}."
    lines = [
        f"=== Chunk {chunk_id}/{len(chunks)} | Turns T{target['start_turn']}-T{target['end_turn']} | "
        f"Time {target.get('start_ts') or 'N/A'}-{target.get('end_ts') or 'N/A'} | "
        f"Speakers: {', '.join(target.get('speakers', [])) or 'UNKNOWN'} ==="
    ]
    for t in data.get("turns", []):
        tid = t["turn_id"]
        if target["start_turn"] <= tid <= target["end_turn"]:
            loc = f" {t['start_ts']}" if t.get("start_ts") else f" L{t['line_start']}"
            lines.append(f"[T{tid}{loc}] {t['speaker']}: {t['text']}")
    return True, "\n".join(lines)


def compute_stats(
    turns: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    roster: list[str],
    silent_roster: list[str],
) -> dict[str, Any]:
    total_units = sum(t["units"] for t in turns)
    midpoint = len(turns) // 2
    early_u: dict[str, int] = defaultdict(int)
    late_u: dict[str, int] = defaultdict(int)
    per_sp: dict[str, dict[str, Any]] = {}
    total_dur, has_dur = 0.0, False

    for idx, t in enumerate(turns):
        sp, u = t["speaker"], t["units"]
        st = per_sp.setdefault(sp, {"speaker": sp, "turns": 0, "units": 0, "duration_sec": 0.0, "longest_monologue_units": 0, "longest_monologue_turn_id": None})
        st["turns"] += 1
        st["units"] += u
        if u > st["longest_monologue_units"]:
            st["longest_monologue_units"], st["longest_monologue_turn_id"] = u, t["turn_id"]
        if t["start_sec"] is not None and t["end_sec"] is not None:
            dur = max(0.0, t["end_sec"] - t["start_sec"])
            if dur > 0:
                has_dur, total_dur = True, total_dur + dur
                st["duration_sec"] += dur
        (early_u if idx < midpoint else late_u)[sp] += u

    for name in silent_roster:
        per_sp.setdefault(name, {"speaker": name, "turns": 0, "units": 0, "duration_sec": 0.0, "longest_monologue_units": 0, "longest_monologue_turn_id": None})

    speaker_metrics: list[dict[str, Any]] = []
    disengagement_alerts: list[dict[str, Any]] = []
    for sp, st in sorted(per_sp.items(), key=lambda kv: (-kv[1]["units"], kv[0])):
        share = round((st["units"] / total_units) * 100, 1) if total_units > 0 else 0.0
        dur_share = round((st["duration_sec"] / total_dur) * 100, 1) if (has_dur and total_dur > 0) else None
        tier = "silent" if st["turns"] == 0 else ("dominant" if share >= 35.0 else ("low" if share < 5.0 and sp != "UNKNOWN" else "active"))
        if sp != "UNKNOWN" and early_u[sp] >= 80 and late_u[sp] <= early_u[sp] * 0.25 and len(turns) >= 12:
            disengagement_alerts.append({"speaker": sp, "early_half_units": early_u[sp], "late_half_units": late_u[sp]})
        speaker_metrics.append({
            "speaker": sp,
            "participation_tier": tier,
            "turns": st["turns"],
            "units": st["units"],
            "talk_share_pct": share,
            "duration_sec": round(st["duration_sec"], 1) if has_dur else None,
            "duration_share_pct": dur_share,
            "longest_monologue_units": st["longest_monologue_units"],
            "longest_monologue_turn_id": st["longest_monologue_turn_id"],
        })

    # Rapid 2-speaker alternating exchanges (potential debate/tension)
    hotspots: list[dict[str, Any]] = []
    i, n = 0, len(turns)
    while i < n:
        sp_a = turns[i]["speaker"]
        if sp_a == "UNKNOWN":
            i += 1
            continue
        j, pair, alts, prev = i + 1, {sp_a}, 1, sp_a
        while j < n and turns[j]["speaker"] != "UNKNOWN":
            sp = turns[j]["speaker"]
            if sp not in pair:
                if len(pair) < 2:
                    pair.add(sp)
                else:
                    break
            if sp != prev:
                alts, prev = alts + 1, sp
            j += 1
        if len(pair) == 2 and alts >= 4:
            sl = turns[i:j]
            hotspots.append({"speakers": sorted(pair), "turn_range": [sl[0]["turn_id"], sl[-1]["turn_id"]], "start_ts": sl[0]["start_ts"], "end_ts": sl[-1]["end_ts"] or sl[-1]["start_ts"], "alternations": alts})
            i = j
        else:
            i += 1

    # Per-chunk silence alerts
    all_people = sorted({sp for sp in per_sp if sp != "UNKNOWN"} | set(roster))
    chunk_silent: list[dict[str, Any]] = []
    if len(all_people) >= 2:
        for ch in chunks:
            present = {s.lower() for s in ch["speakers"]}
            missing = [p for p in all_people if p.lower() not in present]
            if missing:
                chunk_silent.append({"chunk_id": ch["chunk_id"], "turn_range": [ch["start_turn"], ch["end_turn"]], "silent_speakers": missing})

    disengaged = {a["speaker"] for a in disengagement_alerts}
    md_rows = [
        "| Speaker | Tier | Turns | Talk Share | Longest Monologue | Notable Signal |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for m in speaker_metrics:
        share = f"{m['talk_share_pct']}%" + (f" ({m['duration_share_pct']}% time)" if m["duration_share_pct"] is not None else "")
        mono = f"{m['longest_monologue_units']} @ T{m['longest_monologue_turn_id']}" if m["longest_monologue_units"] > 0 else "0"
        notes = [n for cond, n in ((m["participation_tier"] == "silent", "0 turns (silent/absent)"), (m["speaker"] in disengaged, "2nd-half drop-off")) if cond]
        md_rows.append(f"| {m['speaker']} | {m['participation_tier']} | {m['turns']} | {share} | {mono} | {'; '.join(notes) or '—'} |")

    return {
        "speaker_metrics": speaker_metrics,
        "stats_markdown_table": "\n".join(md_rows),
        "silence_alerts": silent_roster,
        "chunk_silent_speakers": chunk_silent,
        "disengagement_alerts": disengagement_alerts,
        "rapid_exchange_hotspots": hotspots,
    }


def run_hygiene_check(paths: list[str]) -> int:
    issues: list[dict[str, Any]] = []
    for raw_p in paths:
        p = Path(raw_p)
        if not p.exists() or not p.is_file():
            issues.append({"file": raw_p, "code": "FILE_MISSING", "message": f"Output file not found: {raw_p}"})
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if not text.strip():
            issues.append({"file": raw_p, "code": "FILE_EMPTY", "message": f"Output file is empty: {raw_p}"})
            continue
        for ln_no, line in enumerate(text.splitlines(), 1):
            for m in HYGIENE_FORBIDDEN_RE.finditer(line):
                issues.append({"file": raw_p, "line": ln_no, "code": "INTERNAL_TOOLING_LEAKAGE", "matched": m.group(0), "message": f"Internal script/temp path '{m.group(0)}' leaked at line {ln_no}."})
    passed = len(issues) == 0
    print(json.dumps({"passed": passed, "issue_count": len(issues), "issues": issues}, ensure_ascii=False, indent=2))
    print(f"Hygiene check {'PASSED' if passed else 'FAILED'}: {len(issues)} issue(s).", file=sys.stderr)
    return 0 if passed else 2


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Language-agnostic transcript parser, deterministic speaker stats, chunk reader, and output hygiene check.",
        epilog=(
            "Examples:\n"
            "  python3 scripts/transcript_stats.py meeting.vtt --roster 'Alice,Bob,Carol' --output /tmp/mi-stats.json --summary-only\n"
            "  python3 scripts/transcript_stats.py /tmp/mi-stats.json --chunk 2\n"
            "  python3 scripts/transcript_stats.py --check-hygiene minutes-public.md intel-private.md\n\n"
            "Exit codes: 0=success, 1=input/argument error, 2=hygiene check failed."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input", nargs="?", help="Transcript file (.vtt/.srt/.txt/.md) or saved stats JSON (with --chunk)")
    parser.add_argument("--stdin", action="store_true", help="Read transcript text from stdin")
    parser.add_argument("--roster", default="", help="Comma/semicolon-separated expected attendee names")
    parser.add_argument("--alias-map", default="", help='JSON map of raw speaker labels to canonical names')
    parser.add_argument("--merge-consecutive", action="store_true", help="Force merging adjacent same-speaker turns within 5s (auto-enabled for VTT/SRT)")
    parser.add_argument("--no-merge", action="store_true", help="Disable automatic VTT/SRT consecutive cue merging")
    parser.add_argument("--chunk-minutes", type=int, default=15, help="Chunk window in minutes (default: 15)")
    parser.add_argument("--summary-only", action="store_true", help="Print stats + chunk index (without turns) to stdout; full JSON still saved if --output is set")
    parser.add_argument("--markdown", action="store_true", help="Print pre-rendered Markdown stats table to stdout")
    parser.add_argument("--chunk", type=int, default=0, help="Extract 1-based chunk ID in compact '[T# ts] Speaker: text' format")
    parser.add_argument("--output", "-o", default="", help="Save full JSON output to file")
    parser.add_argument("--check-hygiene", nargs="+", metavar="FILE", help="Verify final Markdown files exist, are non-empty, and leak no internal script/temp filenames")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if args.check_hygiene:
        return run_hygiene_check(args.check_hygiene)
    if not args.stdin and not args.input:
        print("Error: provide a transcript file path, --stdin, or --check-hygiene. Run with --help for usage.", file=sys.stderr)
        return 1

    alias_map: dict[str, str] = {}
    if args.alias_map:
        try:
            loaded = json.loads(args.alias_map)
            if not isinstance(loaded, dict):
                raise ValueError("must be a JSON object")
            alias_map = {str(k): str(v) for k, v in loaded.items()}
        except Exception as exc:
            print(f"Error: invalid --alias-map JSON ({exc}).", file=sys.stderr)
            return 1

    source, suffix = "<stdin>", ""
    if args.stdin:
        raw_text = sys.stdin.read()
    else:
        path = Path(args.input)
        if not path.exists() or not path.is_file():
            print(f"Error: input file not found: {path}", file=sys.stderr)
            return 1
        source, suffix = str(path), path.suffix.lower()
        raw_text = path.read_text(encoding="utf-8-sig", errors="replace")

    if not raw_text.strip():
        print(f"Error: input is empty ({source}).", file=sys.stderr)
        return 1

    if suffix == ".json" and (args.chunk > 0 or args.summary_only or args.markdown):
        try:
            existing = json.loads(raw_text)
            if isinstance(existing, dict) and "turns" in existing and "chunks" in existing:
                if args.chunk > 0:
                    ok, out = format_chunk_text(existing, args.chunk)
                    if not ok:
                        print(out, file=sys.stderr)
                        return 1
                    print(out)
                    return 0
                if args.markdown and "stats_markdown_table" in existing:
                    print(existing["stats_markdown_table"])
                    return 0
                print(json.dumps({k: v for k, v in existing.items() if k != "turns"}, ensure_ascii=False, indent=2))
                return 0
        except json.JSONDecodeError:
            pass

    fmt, turns = detect_and_parse(raw_text, suffix, alias_map)
    should_merge = args.merge_consecutive or (fmt in ("vtt", "srt") and not args.no_merge)
    if should_merge:
        turns = merge_consecutive(turns)

    for idx, t in enumerate(turns, 1):
        t["turn_id"] = idx
        t["units"] = count_speech_units(t["text"])
    for i, t in enumerate(turns):
        if t["start_sec"] is not None and t["end_sec"] is None and i + 1 < len(turns):
            nxt = turns[i + 1]["start_sec"]
            if nxt is not None and nxt >= t["start_sec"]:
                t["end_sec"], t["end_ts"] = nxt, format_ts(nxt)

    speakers = sorted({t["speaker"] for t in turns if t["speaker"] != "UNKNOWN"})
    has_speakers = len(speakers) > 0
    has_ts = any(t["start_sec"] is not None for t in turns)
    ts_vals = [v for t in turns for v in (t["start_sec"], t["end_sec"]) if v is not None]
    dur_sec = round(max(ts_vals) - min(ts_vals), 2) if len(ts_vals) >= 2 else None
    roster = [normalize_speaker(n, alias_map) for n in re.split(r"[,;\uff0c\uff1b\u3001]", args.roster) if n.strip()]
    silent_roster = [r for r in roster if r.lower() not in {s.lower() for s in speakers}]
    total_units = sum(t["units"] for t in turns)
    chunks = build_chunks(turns, args.chunk_minutes)

    warnings: list[str] = []
    if not has_speakers:
        warnings.append("NO_SPEAKER_LABELS: Degrade speaker attribution to topic clusters and cap subtext confidence at Low.")
    elif len(speakers) == 1:
        warnings.append("SINGLE_SPEAKER_DETECTED: Verify whether diarization collapsed multiple participants.")
    if not has_ts:
        warnings.append("NO_TIMESTAMPS: Use line numbers and [T<turn_id>] anchors.")
    if total_units > 12000 or (dur_sec is not None and dur_sec > 5400):
        warnings.append("LONG_MEETING: Process chunk-by-chunk via --chunk <id> to prevent middle-section drop.")

    stats = compute_stats(turns, chunks, roster, silent_roster)
    result = {
        "schema_version": "2.0",
        "source_file": source,
        "detected_format": fmt,
        "merged_consecutive": should_merge,
        "has_speaker_labels": has_speakers,
        "has_timestamps": has_ts,
        "turn_count": len(turns),
        "total_units": total_units,
        "duration_seconds": dur_sec,
        "duration_formatted": format_ts(dur_sec) if dur_sec is not None else None,
        "speaker_count": len(speakers),
        "speakers": speakers,
        "expected_roster": roster,
        "recommended_map_reduce": len(chunks) >= 4 or total_units > 12000,
        "quality_warnings": warnings,
        **stats,
        "chunks": chunks,
        "turns": turns,
    }

    encoded = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded + "\n", encoding="utf-8")
        print(f"Parsed {len(turns)} turns ({fmt}, merged={should_merge}) -> {out_path}", file=sys.stderr)

    if args.chunk > 0:
        ok, out = format_chunk_text(result, args.chunk)
        if not ok:
            print(out, file=sys.stderr)
            return 1
        print(out)
    elif args.markdown:
        print(result["stats_markdown_table"])
    elif args.summary_only:
        print(json.dumps({k: v for k, v in result.items() if k != "turns"}, ensure_ascii=False, indent=2))
    elif not args.output:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
