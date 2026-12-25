#!/usr/bin/env python3
"""Language-agnostic transcript parser, deterministic speaker stats, and chunk reader.

Handles only what code does strictly better than an LLM:
1. Lossless protocol parsing (WebVTT including blank-line-free Teams VTT with UUID
   cue IDs and JSON-escaped connector exports, SubRip SRT, block/inline timestamps,
   Speaker: text, or unlabeled text), plus de-duplication of repeated exports.
2. Deterministic arithmetic: speaker talk ratios (Unicode-aware volume + duration),
   turn counts, longest monologues, required/optional silence alerts, per-chunk
   silence, second-half disengagement drops, and rapid back-and-forth hotspots.
   Short interjections never break a monologue or create a hotspot.
3. Low-token chunk extraction (`--summary-only` / `--chunk <id>`) for long meetings.
4. Minimal output-hygiene check (`--check-hygiene`) ensuring no internal script
   filenames or temp paths leaked and numbered sections are contiguous.

Zero semantic regexes. Zero locale packs. Zero external dependencies (Python 3 stdlib).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import defaultdict
from json.decoder import scanstring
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
    r"(?:transcript_stats\.py|parse_transcript\.py|analyze_dynamics\.py|validate_output\.py|scripts/transcript_stats|/tmp/mi-[A-Za-z0-9_./-]*|\b(?:not\s+a\s+script|(?:from|via)\s+(?:a|the)\s+(?:helper\s+)?script)\b)",
    re.IGNORECASE,
)
UNRESOLVED_ANCHOR_RE = re.compile(r"(?:\b\d{1,2}:\?\?|\b\?\?:\d{2}|\[T#(?:\s|\b|\])|\[Chat\])")
NUMBERED_HEADING_RE = re.compile(r"^##\s+(\d+)[.\u3001\uff0e]")
ESCAPED_VTT_RE = re.compile(r'WEBVTT(?=[^\n"]{0,80}?\\+[rn])')

# Turns at or below this size are interjections ("yeah", "ok", "got it"): they are
# counted, but never break a monologue or contribute to a rapid-exchange hotspot.
BACKCHANNEL_MAX_UNITS = 3
MAX_HOTSPOTS = 8
MAX_MERGED_TURN_SECONDS = 300.0
MAX_MERGED_TURN_UNITS = 1200


def unwrap_escaped_vtt(text: str, max_depth: int = 3) -> list[str]:
    """Extract WebVTT payloads embedded as single- or nested-JSON-escaped strings."""
    payloads: list[str] = []
    for m in ESCAPED_VTT_RE.finditer(text):
        decoded: str | None = None
        for candidate, start in ((text, m.start()), (text[m.start():] + '"', 0)):
            try:
                decoded = scanstring(candidate, start, False)[0]
                break
            except ValueError:
                continue
        if decoded is None:
            continue
        for _ in range(max_depth - 1):
            if "\n" in decoded or not ESCAPED_VTT_RE.search(decoded):
                break
            nested: str | None = None
            for cand in (decoded, decoded + '"'):
                try:
                    nested = scanstring(cand, 0, False)[0]
                    break
                except ValueError:
                    continue
            if not nested or nested == decoded:
                break
            decoded = nested
        payloads.append(decoded)
    return payloads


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
            and (
                lines[i + 1].lstrip().startswith("<v")
                or (
                    lines[i + 1].strip() != ""
                    and not VTT_TIME_RE.search(lines[i + 1])
                    and not VTT_CUE_ID_RE.match(lines[i + 1].strip())
                    and not lines[i + 1].strip().upper().startswith("NOTE")
                    and not ((i + 2) < n and VTT_TIME_RE.search(lines[i + 2]))
                )
            )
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
        # Drop export-envelope text trailing the last voice span (e.g. `</v>","{...`)
        cut = raw.rfind("</v>")
        if cut >= 0 and raw[cut + 4:].lstrip().startswith(('"', ",", "}", "]")):
            raw = raw[: cut + 4]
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


def merge_consecutive(
    turns: list[dict[str, Any]],
    max_gap_sec: float = 5.0,
    max_turn_sec: float = MAX_MERGED_TURN_SECONDS,
    max_turn_units: int = MAX_MERGED_TURN_UNITS,
) -> list[dict[str, Any]]:
    if not turns:
        return []
    out = [dict(turns[0])]
    cur_units = count_speech_units(out[0]["text"])
    for t in turns[1:]:
        prev = out[-1]
        same = prev["speaker"] == t["speaker"] and prev["speaker"] != "UNKNOWN"
        gap_ok = True
        if prev["end_sec"] is not None and t["start_sec"] is not None:
            gap_ok = (t["start_sec"] - prev["end_sec"]) <= max_gap_sec
        elif prev["start_sec"] is not None and t["start_sec"] is not None:
            gap_ok = (t["start_sec"] - prev["start_sec"]) <= max_gap_sec
        nxt_units = count_speech_units(t["text"])
        span_end = t["end_sec"] if t["end_sec"] is not None else t["start_sec"]
        span_ok = True
        if prev["start_sec"] is not None and span_end is not None:
            span_ok = (span_end - prev["start_sec"]) <= max_turn_sec
        if same and gap_ok and span_ok and (cur_units + nxt_units) <= max_turn_units:
            prev["text"] = f"{prev['text']} {t['text']}".strip()
            prev["line_end"] = t["line_end"]
            if t["end_sec"] is not None:
                prev["end_sec"], prev["end_ts"] = t["end_sec"], t["end_ts"]
            cur_units += nxt_units
        else:
            out.append(dict(t))
            cur_units = nxt_units
    return out


def build_chunks(turns: list[dict[str, Any]], chunk_minutes: int, max_units: int = 1800) -> list[dict[str, Any]]:
    if not turns:
        return []
    has_ts = any(t["start_sec"] is not None for t in turns)
    chunks: list[dict[str, Any]] = []
    bucket: list[dict[str, Any]] = []
    if has_ts and chunk_minutes > 0:
        win, start, acc = chunk_minutes * 60.0, None, 0
        for t in turns:
            sec = t["start_sec"]
            if bucket and (
                (start is not None and sec is not None and (sec - start) >= win)
                or (acc + t["units"] > max_units * 2)
            ):
                chunks.append(_chunk_meta(len(chunks) + 1, bucket))
                bucket, start, acc = [], sec, 0
            if start is None and sec is not None:
                start = sec
            bucket.append(t)
            acc += t["units"]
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
        "segment": bucket[0]["segment"],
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
    seg_tag = f" | Segment {target['segment']}" if len(data.get("source_files", [])) > 1 and target.get("segment") else ""
    lines = [
        f"=== Chunk {chunk_id}/{len(chunks)}{seg_tag} | Turns T{target['start_turn']}-T{target['end_turn']} | "
        f"Time {target.get('start_ts') or 'N/A'}-{target.get('end_ts') or 'N/A'} | "
        f"Speakers: {', '.join(target.get('speakers', [])) or 'UNKNOWN'} ==="
    ]
    for t in data.get("turns", []):
        tid = t["turn_id"]
        if target["start_turn"] <= tid <= target["end_turn"]:
            loc = f" {t['start_ts']}" if t.get("start_ts") else f" L{t['line_start']}"
            lines.append(f"[T{tid}{loc}] {t['speaker']}: {t['text']}")
    return True, "\n".join(lines)


def _new_speaker_stats(name: str) -> dict[str, Any]:
    return {"speaker": name, "turns": 0, "substantive_turns": 0, "units": 0, "duration_sec": 0.0, "longest_monologue_units": 0, "longest_monologue_turn_id": None}


def find_hotspots(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rapid two-speaker exchanges among substantive turns, strongest first."""
    core = [t for t in turns if t["units"] > BACKCHANNEL_MAX_UNITS]
    hotspots: list[dict[str, Any]] = []
    i, n = 0, len(core)
    while i < n:
        sp_a, seg = core[i]["speaker"], core[i]["segment"]
        if sp_a == "UNKNOWN":
            i += 1
            continue
        j, pair, alts, prev = i + 1, {sp_a}, 1, sp_a
        while j < n and core[j]["speaker"] != "UNKNOWN" and core[j]["segment"] == seg:
            sp = core[j]["speaker"]
            if sp not in pair:
                if len(pair) < 2:
                    pair.add(sp)
                else:
                    break
            if sp != prev:
                alts, prev = alts + 1, sp
            j += 1
        if len(pair) == 2 and alts >= 4:
            sl = core[i:j]
            hotspots.append({"speakers": sorted(pair), "turn_range": [sl[0]["turn_id"], sl[-1]["turn_id"]], "start_ts": sl[0]["start_ts"], "end_ts": sl[-1]["end_ts"] or sl[-1]["start_ts"], "alternations": alts})
            i = j
        else:
            i += 1
    return sorted(hotspots, key=lambda h: (-h["alternations"], h["turn_range"][0]))


def compute_stats(
    turns: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    roster: list[str],
    silent_roster: list[str],
    optional_silent: list[str],
) -> dict[str, Any]:
    total_units = sum(t["units"] for t in turns)
    midpoint = len(turns) // 2
    early_u: dict[str, int] = defaultdict(int)
    late_u: dict[str, int] = defaultdict(int)
    per_sp: dict[str, dict[str, Any]] = {}
    total_dur, has_dur = 0.0, False
    run_key: tuple[str, int] | None = None
    run_units, run_start = 0, 0

    for idx, t in enumerate(turns):
        sp, u = t["speaker"], t["units"]
        st = per_sp.setdefault(sp, _new_speaker_stats(sp))
        st["turns"] += 1
        st["units"] += u
        if u > BACKCHANNEL_MAX_UNITS:
            st["substantive_turns"] += 1
        if u > st["longest_monologue_units"]:
            st["longest_monologue_units"], st["longest_monologue_turn_id"] = u, t["turn_id"]
        key = (sp, t["segment"])
        if u > BACKCHANNEL_MAX_UNITS or (run_key and key == run_key):
            if key != run_key or sp == "UNKNOWN":
                run_key, run_units, run_start = key, 0, t["turn_id"]
            run_units += u
            if run_units > st["longest_monologue_units"]:
                st["longest_monologue_units"], st["longest_monologue_turn_id"] = run_units, run_start
        if t["start_sec"] is not None and t["end_sec"] is not None:
            dur = max(0.0, t["end_sec"] - t["start_sec"])
            if dur > 0:
                has_dur, total_dur = True, total_dur + dur
                st["duration_sec"] += dur
        (early_u if idx < midpoint else late_u)[sp] += u

    for name in silent_roster + optional_silent:
        per_sp.setdefault(name, _new_speaker_stats(name))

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
            "optional": sp in optional_silent,
            "turns": st["turns"],
            "substantive_turns": st["substantive_turns"],
            "units": st["units"],
            "talk_share_pct": share,
            "duration_sec": round(st["duration_sec"], 1) if has_dur else None,
            "duration_share_pct": dur_share,
            "longest_monologue_units": st["longest_monologue_units"],
            "longest_monologue_turn_id": st["longest_monologue_turn_id"],
        })

    hotspots = find_hotspots(turns)

    # Per-chunk silence alerts
    all_people = sorted({sp for sp in per_sp if sp != "UNKNOWN" and sp not in optional_silent} | set(roster))
    chunk_silent: list[dict[str, Any]] = []
    if len(all_people) >= 2:
        for ch in chunks:
            present = {s.lower() for s in ch["speakers"]}
            missing = [p for p in all_people if p.lower() not in present]
            if missing:
                chunk_silent.append({"chunk_id": ch["chunk_id"], "turn_range": [ch["start_turn"], ch["end_turn"]], "silent_speakers": missing})

    disengaged = {a["speaker"] for a in disengagement_alerts}
    md_rows = [
        "| Speaker | Tier | Turns (Substantive) | Talk Share | Longest Monologue | Notable Signal |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for m in speaker_metrics:
        share = f"{m['talk_share_pct']}%" + (f" ({m['duration_share_pct']}% time)" if m["duration_share_pct"] is not None else "")
        mono = f"{m['longest_monologue_units']} @ T{m['longest_monologue_turn_id']}" if m["longest_monologue_units"] > 0 else "0"
        silent_note = "optional attendee, 0 turns" if m["optional"] else "0 turns (silent/absent)"
        notes = [n for cond, n in ((m["participation_tier"] == "silent", silent_note), (m["speaker"] in disengaged, "2nd-half drop-off")) if cond]
        md_rows.append(f"| {m['speaker']} | {m['participation_tier']} | {m['turns']} ({m['substantive_turns']}) | {share} | {mono} | {'; '.join(notes) or '—'} |")

    return {
        "speaker_metrics": speaker_metrics,
        "stats_markdown_table": "\n".join(md_rows),
        "silence_alerts": silent_roster,
        "optional_silent": optional_silent,
        "chunk_silent_speakers": chunk_silent,
        "disengagement_alerts": disengagement_alerts,
        "rapid_exchange_hotspots": sorted(hotspots[:MAX_HOTSPOTS], key=lambda h: h["turn_range"][0]),
        "rapid_exchange_hotspot_total": len(hotspots),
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
        in_fence, last_num = False, None
        for ln_no, line in enumerate(text.splitlines(), 1):
            for m in HYGIENE_FORBIDDEN_RE.finditer(line):
                issues.append({"file": raw_p, "line": ln_no, "code": "INTERNAL_TOOLING_LEAKAGE", "matched": m.group(0), "message": f"Internal script/temp path '{m.group(0)}' leaked at line {ln_no}."})
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
            elif not in_fence:
                for m in UNRESOLVED_ANCHOR_RE.finditer(line):
                    issues.append({"file": raw_p, "line": ln_no, "code": "UNRESOLVED_ANCHOR", "matched": m.group(0), "message": f"Unresolved or bare anchor '{m.group(0)}' at line {ln_no}; replace with a concrete [T# 00:00] or [Chat YYYY-MM-DD HH:MM]."})
                if h := NUMBERED_HEADING_RE.match(line):
                    num = int(h.group(1))
                    if last_num is not None and num != last_num + 1:
                        issues.append({"file": raw_p, "line": ln_no, "code": "BROKEN_SECTION_NUMBERING", "message": f"Section {num} follows section {last_num} at line {ln_no}; renumber sequentially."})
                    last_num = num
    passed = len(issues) == 0
    print(json.dumps({"passed": passed, "issue_count": len(issues), "issues": issues}, ensure_ascii=False, indent=2))
    print(f"Hygiene check {'PASSED' if passed else 'FAILED'}: {len(issues)} issue(s).", file=sys.stderr)
    return 0 if passed else 2


def parse_source(text: str, suffix: str, alias_map: dict[str, str], merge: bool | None) -> tuple[str, list[dict[str, Any]], bool, float | None]:
    """Parse one transcript payload; raise ValueError rather than silently dropping content."""
    fmt, raw_turns = detect_and_parse(text, suffix, alias_map)
    if not raw_turns:
        raise ValueError("EMPTY_PARSE: non-empty input yielded 0 parsed turns; verify transcript format or export envelope.")
    timecodes = len(VTT_TIME_RE.findall(text))
    if timecodes >= 3 and len(raw_turns) < timecodes * 0.5:
        raise ValueError(f"MALFORMED_TRANSCRIPT: found {timecodes} timecodes but parsed only {len(raw_turns)} cues; check the export encoding/line breaks.")
    # Measure true spoken time strictly from explicit cue [start_sec, end_sec] before merging or gap inference.
    raw_spoken_sec = merged_spoken_seconds(raw_turns)
    should_merge = (fmt in ("vtt", "srt")) if merge is None else merge
    turns = merge_consecutive(raw_turns) if should_merge else raw_turns
    for i, t in enumerate(turns):
        if t["start_sec"] is not None and t["end_sec"] is None and i + 1 < len(turns):
            nxt = turns[i + 1]["start_sec"]
            if nxt is not None and nxt >= t["start_sec"]:
                t["end_sec"], t["end_ts"] = nxt, format_ts(nxt)
    return fmt, turns, should_merge, raw_spoken_sec


def cue_signature(turns: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
    return {
        (
            round(t["start_sec"], 1) if t["start_sec"] is not None else None,
            round(t["end_sec"], 1) if t["end_sec"] is not None else None,
            t["speaker"],
            re.sub(r"\s+", " ", t["text"]).strip(),
        )
        for t in turns
    }


def timing_keys(turns: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
    return {
        (round(t["start_sec"], 1), t["speaker"])
        for t in turns
        if t["start_sec"] is not None
    }


def text_keys(turns: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {
        (t["speaker"], re.sub(r"\s+", " ", t["text"]).strip())
        for t in turns
        if t["text"].strip()
    }


def dedupe_sources(sources: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Drop only exact or strict-subset duplicate exports so unique cues are never discarded."""
    kept: list[dict[str, Any]] = []
    dropped: list[str] = []
    for src in sources:
        sig = cue_signature(src["turns"])
        src["sig"] = sig
        superset = next((k for k in kept if sig and k["sig"] and sig <= k["sig"]), None)
        if superset is not None:
            dropped.append(src["name"])
            continue
        subsets = [k for k in kept if sig and k["sig"] and k["sig"] < sig]
        for sub in subsets:
            dropped.append(sub["name"])
            kept.remove(sub)
        kept.append(src)

    # Order segments by time only when their ranges are disjoint; otherwise keep supplied order.
    spans = []
    for k in kept:
        vals = [t["start_sec"] for t in k["turns"] if t["start_sec"] is not None]
        spans.append((min(vals), max(vals)) if vals else None)
    if len(kept) > 1 and all(spans):
        order = sorted(range(len(kept)), key=lambda i: spans[i])
        if all(spans[a][1] <= spans[b][0] for a, b in zip(order, order[1:])):
            kept = [kept[i] for i in order]
    return kept, dropped


def merged_spoken_seconds(turns: list[dict[str, Any]]) -> float | None:
    """Union length of [start_sec, end_sec] intervals so overlapping cues are not double-counted."""
    intervals = sorted(
        (t["start_sec"], t["end_sec"])
        for t in turns
        if t["start_sec"] is not None and t["end_sec"] is not None and t["end_sec"] > t["start_sec"]
    )
    if not intervals:
        return None
    total, cur_s, cur_e = 0.0, intervals[0][0], intervals[0][1]
    for s, e in intervals[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    return round(total + (cur_e - cur_s), 2)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Language-agnostic transcript parser, deterministic speaker stats, chunk reader, and output hygiene check.",
        epilog=(
            "Examples:\n"
            "  python3 scripts/transcript_stats.py meeting.vtt --roster 'Alice,Bob,Carol' --optional-roster 'Dan' --output /tmp/mi-run/stats.json --summary-only\n"
            "  python3 scripts/transcript_stats.py part1.vtt part2.vtt --summary-only\n"
            "  python3 scripts/transcript_stats.py /tmp/mi-run/stats.json --chunk 2\n"
            "  python3 scripts/transcript_stats.py --check-hygiene minutes-public.md intel-private.md\n\n"
            "Exit codes: 0=success, 1=input/argument/parse error, 2=hygiene check failed."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input", nargs="*", help="Transcript file(s) (.vtt/.srt/.txt/.md, incl. JSON-escaped VTT exports) or saved stats JSON (with --chunk). Duplicate exports are dropped.")
    parser.add_argument("--stdin", action="store_true", help="Read transcript text from stdin")
    parser.add_argument("--roster", default="", help="Comma/semicolon-separated required attendee names")
    parser.add_argument("--optional-roster", default="", help="Comma/semicolon-separated optional/CC attendee names")
    parser.add_argument("--alias-map", default="", help='JSON map of raw speaker labels to canonical names')
    parser.add_argument("--merge-consecutive", action="store_true", help="Force merging adjacent same-speaker turns within 5s (auto-enabled for VTT/SRT)")
    parser.add_argument("--no-merge", action="store_true", help="Disable automatic VTT/SRT consecutive cue merging")
    parser.add_argument("--chunk-minutes", type=int, default=15, help="Chunk window in minutes (default: 15)")
    parser.add_argument("--scheduled-minutes", type=float, default=0.0, help="Optional scheduled meeting duration in minutes; warns if captured duration is <25%% of scheduled")
    parser.add_argument("--output-lang", default="", help="Optional target output language passthrough echoed in output as a recency reminder")
    parser.add_argument("--summary-only", action="store_true", help="Print stats + chunk index (without turns) to stdout; full JSON still saved if --output is set")
    parser.add_argument("--markdown", action="store_true", help="Print pre-rendered Markdown stats table to stdout")
    parser.add_argument("--chunk", type=int, default=0, help="Extract 1-based chunk ID in compact '[T# ts] Speaker: text' format")
    parser.add_argument("--output", "-o", default="", help="Save full JSON output to file")
    parser.add_argument("--check-hygiene", nargs="+", metavar="FILE", help="Verify final Markdown files exist, are non-empty, leak no internal script/temp paths, and number sections contiguously")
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

    if args.stdin:
        raw_inputs = [("<stdin>", "", sys.stdin.read())]
    else:
        raw_inputs = []
        for raw_path in args.input:
            path = Path(raw_path)
            if not path.exists() or not path.is_file():
                print(f"Error: input file not found: {path}", file=sys.stderr)
                return 1
            raw_inputs.append((str(path), path.suffix.lower(), path.read_text(encoding="utf-8-sig", errors="replace")))

    for name, _, raw_text in raw_inputs:
        if not raw_text.strip():
            print(f"Error: input is empty ({name}).", file=sys.stderr)
            return 1

    _, first_suffix, first_text = raw_inputs[0]
    if len(raw_inputs) == 1 and first_suffix == ".json" and (args.chunk > 0 or args.summary_only or args.markdown):
        try:
            existing = json.loads(first_text)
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

    merge = True if args.merge_consecutive else (False if args.no_merge else None)
    warnings: list[str] = []
    sources: list[dict[str, Any]] = []
    for name, suffix, raw_text in raw_inputs:
        payloads = unwrap_escaped_vtt(raw_text)
        if payloads:
            warnings.append(f"UNWRAPPED_ESCAPED_VTT: decoded {len(payloads)} JSON-escaped WebVTT payload(s) from {name}.")
        for k, payload in enumerate(payloads or [raw_text], 1):
            label = name if len(payloads) <= 1 else f"{name}#{k}"
            try:
                fmt, parsed, merged, raw_spoken = parse_source(payload, ".vtt" if payloads else suffix, alias_map, merge)
            except ValueError as exc:
                print(f"Error: {label}: {exc}", file=sys.stderr)
                return 1
            sources.append({"name": label, "format": fmt, "turns": parsed, "merged": merged, "raw_spoken_sec": raw_spoken})

    kept, deduplicated = dedupe_sources(sources)
    if deduplicated:
        warnings.append(f"DUPLICATE_SOURCES_DROPPED: {', '.join(deduplicated)} repeat another export of the same transcript.")
    if len(kept) > 1:
        warnings.append("MULTIPLE_SEGMENTS: distinct transcripts were concatenated; confirm order and whether they belong to the same meeting.")

    turns: list[dict[str, Any]] = []
    chunks: list[dict[str, Any]] = []
    dur_sec: float | None = None
    spoken_dur_sec: float | None = None
    counted_groups: list[dict[str, Any]] = []
    overlapping_variants = False
    for seg, src in enumerate(kept, 1):
        for t in src["turns"]:
            t["segment"] = seg
            t["turn_id"] = len(turns) + 1
            t["units"] = count_speech_units(t["text"])
            turns.append(t)
        for ch in build_chunks(src["turns"], args.chunk_minutes):
            ch["chunk_id"] = len(chunks) + 1
            chunks.append(ch)
        ts_vals = [v for t in src["turns"] for v in (t["start_sec"], t["end_sec"]) if v is not None]
        seg_span = round(max(ts_vals) - min(ts_vals), 2) if len(ts_vals) >= 2 else None
        seg_spoken = src["raw_spoken_sec"]
        tkeys = timing_keys(src["turns"])
        xkeys = text_keys(src["turns"])
        overlap_grp = next(
            (
                g for g in counted_groups
                if (tkeys and g["tkeys"] and len(tkeys & g["tkeys"]) >= 0.5 * min(len(tkeys), len(g["tkeys"])))
                or (xkeys and g["xkeys"] and len(xkeys & g["xkeys"]) >= 0.5 * min(len(xkeys), len(g["xkeys"])))
            ),
            None,
        )
        if overlap_grp is not None:
            overlapping_variants = True
            overlap_grp["tkeys"] |= tkeys
            overlap_grp["xkeys"] |= xkeys
            if seg_span is not None:
                overlap_grp["span"] = max(overlap_grp["span"] or 0.0, seg_span)
            if seg_spoken is not None:
                overlap_grp["spoken"] = max(overlap_grp["spoken"] or 0.0, seg_spoken)
        else:
            counted_groups.append({"tkeys": set(tkeys), "xkeys": set(xkeys), "span": seg_span, "spoken": seg_spoken})

    if overlapping_variants:
        warnings.append(
            "OVERLAPPING_NEAR_DUPLICATE_SOURCES: multiple inputs share >=50% cue timestamps/speakers; "
            "all unique turns were retained without double-counting overlapping duration."
        )
    spans_present = [g["span"] for g in counted_groups if g["span"] is not None]
    if spans_present:
        dur_sec = round(sum(spans_present), 2)
    spokens_present = [g["spoken"] for g in counted_groups if g["spoken"] is not None]
    if spokens_present:
        spoken_dur_sec = round(sum(spokens_present), 2)

    speakers = sorted({t["speaker"] for t in turns if t["speaker"] != "UNKNOWN"})
    has_speakers = len(speakers) > 0
    has_ts = any(t["start_sec"] is not None for t in turns)

    def split_roster(value: str) -> list[str]:
        return [normalize_speaker(n, alias_map) for n in re.split(r"[,;\uff0c\uff1b\u3001]", value) if n.strip()]

    spoke = {s.lower() for s in speakers}
    roster = split_roster(args.roster)
    required = {r.lower() for r in roster}
    optional_roster = [n for n in split_roster(args.optional_roster) if n.lower() not in required]
    silent_roster = [r for r in roster if r.lower() not in spoke]
    optional_silent = [n for n in optional_roster if n.lower() not in spoke]
    total_units = sum(t["units"] for t in turns)

    if not has_speakers:
        warnings.append("NO_SPEAKER_LABELS: Degrade speaker attribution to topic clusters and cap subtext confidence at Low.")
    elif len(speakers) == 1:
        warnings.append("SINGLE_SPEAKER_DETECTED: Verify whether diarization collapsed multiple participants.")
    if not has_ts:
        warnings.append("NO_TIMESTAMPS: Use line numbers and [T<turn_id>] anchors.")
    coverage_ratio_pct: float | None = None
    spoken_coverage_ratio_pct: float | None = None
    if args.scheduled_minutes > 0:
        sched_sec = args.scheduled_minutes * 60.0
        if dur_sec is None:
            warnings.append(
                f"COVERAGE_UNVERIFIABLE: Transcript lacks timestamps to verify coverage against scheduled "
                f"{args.scheduled_minutes:g}m; verify completeness against calendar/recording metadata before synthesizing full subtext."
            )
        else:
            coverage_ratio_pct = round((dur_sec / sched_sec) * 100.0, 1)
            if spoken_dur_sec is not None:
                spoken_coverage_ratio_pct = round((spoken_dur_sec / sched_sec) * 100.0, 1)
            if coverage_ratio_pct < 25.0 or (spoken_coverage_ratio_pct is not None and spoken_coverage_ratio_pct < 10.0):
                spoken_note = f", spoken {format_ts(spoken_dur_sec)} ({spoken_coverage_ratio_pct}%)" if spoken_coverage_ratio_pct is not None else ""
                warnings.append(
                    f"INCOMPLETE_TRANSCRIPT_DURATION: Captured span {format_ts(dur_sec)} ({coverage_ratio_pct}%{spoken_note}) of scheduled "
                    f"{args.scheduled_minutes:g}m; expand the full calendar event record for plural transcript URLs and check native text-transcript sources "
                    f"(do not treat video-file metadata as proof no transcript exists) before stopping to ask the user."
                )
            elif coverage_ratio_pct < 60.0:
                warnings.append(
                    f"PARTIAL_COVERAGE_CHECK: Captured span {format_ts(dur_sec)} ({coverage_ratio_pct}%) of scheduled "
                    f"{args.scheduled_minutes:g}m; verify against full calendar/recording metadata that no additional segments were missed."
                )
    if total_units > 12000 or (dur_sec is not None and dur_sec > 5400):
        warnings.append("LONG_MEETING: Process chunk-by-chunk via --chunk <id> to prevent middle-section drop.")

    stats = compute_stats(turns, chunks, roster, silent_roster, optional_silent)
    result = {
        "schema_version": "2.3",
        **({"target_output_language": args.output_lang.strip()} if args.output_lang.strip() else {}),
        "source_files": [k["name"] for k in kept],
        "deduplicated_sources": deduplicated,
        "detected_format": "+".join(sorted({k["format"] for k in kept})),
        "merged_consecutive": any(k["merged"] for k in kept),
        "has_speaker_labels": has_speakers,
        "has_timestamps": has_ts,
        "turn_count": len(turns),
        "total_units": total_units,
        "duration_seconds": dur_sec,
        "duration_formatted": format_ts(dur_sec) if dur_sec is not None else None,
        "spoken_duration_seconds": spoken_dur_sec,
        "scheduled_minutes": args.scheduled_minutes if args.scheduled_minutes > 0 else None,
        "coverage_ratio_pct": coverage_ratio_pct,
        "spoken_coverage_ratio_pct": spoken_coverage_ratio_pct,
        "speaker_count": len(speakers),
        "speakers": speakers,
        "expected_roster": roster,
        "optional_roster": optional_roster,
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
        print(f"Parsed {len(turns)} turns ({result['detected_format']}, merged={result['merged_consecutive']}) -> {out_path}", file=sys.stderr)
    if args.output_lang.strip():
        print(f"Target output language: {args.output_lang.strip()}", file=sys.stderr)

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
