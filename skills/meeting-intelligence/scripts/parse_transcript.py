#!/usr/bin/env python3
"""Parse meeting transcripts into normalized, line- and timestamp-anchored JSON.

Supports WebVTT (.vtt, including Teams <v Speaker> tags and Zoom VTT),
SubRip (.srt), Feishu/Lark/DingTalk block formats, inline timestamped logs,
Speaker: text transcripts, and unlabeled plain text (graceful degradation).

Zero external dependencies (Python 3 stdlib only). Non-interactive.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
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

# Format: "张三 00:01:23" (standalone header) or "张三 00:01:23: 内容" (explicit separator)
BLOCK_SPEAKER_TS_RE = re.compile(
    r"^(?P<speaker>[^\s:：\[\]()（）][^:：\n]{0,40}?)\s+(?P<ts>(?:\d{1,2}:)?\d{2}:\d{2})(?:\s*[:：\-–—]\s+(?P<text>.+)|\s*)$"
)
# Format: "00:01:23 张三" or "[00:01:23] 张三" (header line, content on next lines)
BLOCK_TS_SPEAKER_RE = re.compile(
    r"^[\[(]?(?P<ts>(?:\d{1,2}:)?\d{2}:\d{2})[\])]?\s+(?P<speaker>[^:：\n]{1,40})$"
)
# Format: "[00:01:23] 张三: 内容" or "(01:23) Alice: text" or "00:01:23 - Alice: text"
INLINE_TS_SPEAKER_RE = re.compile(
    r"^[\[(]?(?P<ts>(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?)[\])]?\s*(?:[-–—]\s*)?(?P<speaker>[^:：\n]{1,40}?)\s*[:：]\s*(?P<text>.+)$"
)
# Format: "张三 [00:01:23]: 内容" or "Alice (00:01:23): text"
INLINE_SPEAKER_TS_RE = re.compile(
    r"^(?P<speaker>[^:：\[\]()（）\n]{1,40}?)\s*[\[(](?P<ts>(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?)[\])]\s*[:：]?\s*(?P<text>.+)$"
)
# Format: "张三：内容" or "Speaker 1: text" (never split clock times/ratios like "10:30" or "localhost:8080")
SPEAKER_COLON_RE = re.compile(
    r"^(?P<speaker>(?!https?://)(?!\d{1,2}:\d{2})[^\s:：\n][^:：\n]{0,36}?)\s*(?:(?<!\d)[:：]\s*|(?<=\d)[:：]\s+)(?P<text>.+)$"
)

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
LATIN_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")


def ts_to_seconds(ts: str | None) -> float | None:
    if not ts:
        return None
    cleaned = ts.strip().replace(",", ".")
    parts = cleaned.split(":")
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
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def count_speech_units(text: str) -> int:
    """Count CJK characters + Latin/numeric words as unified speech volume."""
    cjk = len(CJK_RE.findall(text))
    latin = len(LATIN_WORD_RE.findall(text))
    return cjk + latin


def detect_dominant_language(texts: list[str]) -> str:
    joined = "\n".join(texts)
    cjk = len(CJK_RE.findall(joined))
    latin_words = len(LATIN_WORD_RE.findall(joined))
    total = cjk + latin_words
    if total == 0:
        return "unknown"
    cjk_ratio = cjk / total
    if cjk_ratio >= 0.65:
        return "zh"
    if cjk_ratio <= 0.15:
        return "en"
    return "mixed"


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
    if not c or len(c) > 40:
        return False
    # Reject sentences or markdown headings/bullets that happen to contain a colon
    if c.startswith(("#", "-", "*", ">", "•")):
        return False
    if any(p in c for p in ("。", "！", "？", "!", "?", ";", "；", "http", "www.")):
        return False
    # Reject overly long English phrases (>5 words)
    if len(c.split()) > 5:
        return False
    # Reject pure numbers
    if re.fullmatch(r"\d+(?:\.\d+)?", c):
        return False
    return True


def parse_vtt_or_srt(lines: list[str], is_vtt: bool, alias_map: dict[str, str]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        m = VTT_TIME_RE.search(line)
        if not m:
            i += 1
            continue
        start_sec = ts_to_seconds(m.group("start"))
        end_sec = ts_to_seconds(m.group("end"))
        line_start = i + 1
        i += 1
        # Tolerate a single stray blank line between timecode and cue text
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
        payload_lines: list[str] = []
        while i < n:
            cur = lines[i].strip()
            if cur == "":
                i += 1
                break
            if VTT_TIME_RE.search(cur):
                # Next cue started without a separating blank line (common in Teams VTT)
                if payload_lines and VTT_CUE_ID_RE.match(payload_lines[-1]):
                    payload_lines.pop()
                break
            # Look ahead: if current line is a cue ID / SRT index directly before a timecode, stop here
            if VTT_CUE_ID_RE.match(cur) and (i + 1) < n and VTT_TIME_RE.search(lines[i + 1]):
                i += 1
                break
            payload_lines.append(cur)
            i += 1
        line_end = i
        if not payload_lines:
            continue
        raw_payload = " ".join(payload_lines).strip()
        speaker = "UNKNOWN"
        text = raw_payload

        vm = VTT_VOICE_TAG_RE.match(raw_payload)
        if vm:
            speaker = normalize_speaker(vm.group(1), alias_map)
            text = HTML_TAG_RE.sub("", vm.group(2)).strip()
        else:
            cleaned = HTML_TAG_RE.sub("", raw_payload).strip()
            sm = SPEAKER_COLON_RE.match(cleaned)
            if sm and looks_like_speaker_name(sm.group("speaker")):
                speaker = normalize_speaker(sm.group("speaker"), alias_map)
                text = sm.group("text").strip()
            else:
                text = cleaned

        if text:
            turns.append(
                {
                    "line_start": line_start,
                    "line_end": line_end,
                    "start_ts": format_ts(start_sec),
                    "end_ts": format_ts(end_sec),
                    "start_sec": start_sec,
                    "end_sec": end_sec,
                    "speaker": speaker,
                    "text": text,
                }
            )
    return turns


def parse_inline_timestamped(lines: list[str], alias_map: dict[str, str]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        m = INLINE_TS_SPEAKER_RE.match(line) or INLINE_SPEAKER_TS_RE.match(line)
        if m and looks_like_speaker_name(m.group("speaker")):
            sec = ts_to_seconds(m.group("ts"))
            turns.append(
                {
                    "line_start": idx,
                    "line_end": idx,
                    "start_ts": format_ts(sec),
                    "end_ts": None,
                    "start_sec": sec,
                    "end_sec": None,
                    "speaker": normalize_speaker(m.group("speaker"), alias_map),
                    "text": m.group("text").strip(),
                }
            )
        elif turns:
            turns[-1]["text"] = f"{turns[-1]['text']} {line}".strip()
            turns[-1]["line_end"] = idx
    return turns


def parse_block_timestamped(lines: list[str], alias_map: dict[str, str]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        m1 = BLOCK_SPEAKER_TS_RE.match(line)
        m2 = BLOCK_TS_SPEAKER_RE.match(line) if not m1 else None
        m = m1 or m2
        if m and looks_like_speaker_name(m.group("speaker")):
            if current and current["text"]:
                turns.append(current)
            sec = ts_to_seconds(m.group("ts"))
            trailing = ""
            if m1 and m1.group("text"):
                trailing = m1.group("text").strip()
            current = {
                "line_start": idx,
                "line_end": idx,
                "start_ts": format_ts(sec),
                "end_ts": None,
                "start_sec": sec,
                "end_sec": None,
                "speaker": normalize_speaker(m.group("speaker"), alias_map),
                "text": trailing,
            }
        elif current is not None:
            current["text"] = f"{current['text']} {line}".strip() if current["text"] else line
            current["line_end"] = idx

    if current and current["text"]:
        turns.append(current)
    return turns


def parse_speaker_colon(lines: list[str], alias_map: dict[str, str]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        m = SPEAKER_COLON_RE.match(line)
        if m and looks_like_speaker_name(m.group("speaker")):
            turns.append(
                {
                    "line_start": idx,
                    "line_end": idx,
                    "start_ts": None,
                    "end_ts": None,
                    "start_sec": None,
                    "end_sec": None,
                    "speaker": normalize_speaker(m.group("speaker"), alias_map),
                    "text": m.group("text").strip(),
                }
            )
        elif turns:
            turns[-1]["text"] = f"{turns[-1]['text']} {line}".strip()
            turns[-1]["line_end"] = idx
    return turns


def parse_plain_unlabeled(lines: list[str]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    buf: list[str] = []
    start_line = 1
    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            if buf:
                turns.append(
                    {
                        "line_start": start_line,
                        "line_end": idx - 1,
                        "start_ts": None,
                        "end_ts": None,
                        "start_sec": None,
                        "end_sec": None,
                        "speaker": "UNKNOWN",
                        "text": " ".join(buf),
                    }
                )
                buf = []
        else:
            if not buf:
                start_line = idx
            buf.append(line)
    if buf:
        turns.append(
            {
                "line_start": start_line,
                "line_end": len(lines),
                "start_ts": None,
                "end_ts": None,
                "start_sec": None,
                "end_sec": None,
                "speaker": "UNKNOWN",
                "text": " ".join(buf),
            }
        )
    return turns


def detect_and_parse(
    text: str, suffix: str, alias_map: dict[str, str]
) -> tuple[str, list[dict[str, Any]]]:
    lines = text.splitlines()
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    if not non_empty:
        return "empty", []

    first_line = non_empty[0].lstrip("\ufeff")
    timecode_hits = sum(1 for ln in non_empty if VTT_TIME_RE.search(ln))
    if suffix == ".vtt" or first_line.upper().startswith("WEBVTT") or (
        timecode_hits >= 2 and any("." in ln for ln in non_empty if VTT_TIME_RE.search(ln))
    ):
        return "vtt", parse_vtt_or_srt(lines, is_vtt=True, alias_map=alias_map)

    if suffix == ".srt" or timecode_hits >= 2:
        return "srt", parse_vtt_or_srt(lines, is_vtt=False, alias_map=alias_map)

    inline_hits = sum(
        1
        for ln in non_empty
        if (m := (INLINE_TS_SPEAKER_RE.match(ln) or INLINE_SPEAKER_TS_RE.match(ln)))
        and looks_like_speaker_name(m.group("speaker"))
    )
    block_matches = [
        m
        for ln in non_empty
        if (m := (BLOCK_SPEAKER_TS_RE.match(ln) or BLOCK_TS_SPEAKER_RE.match(ln)))
        and looks_like_speaker_name(m.group("speaker"))
    ]
    block_hits = len(block_matches)
    block_ts_vals = [ts_to_seconds(m.group("ts")) for m in block_matches]
    block_ts_valid = [v for v in block_ts_vals if v is not None]
    block_monotonic_ok = True
    if len(block_ts_valid) >= 2:
        non_dec = sum(1 for a, b in zip(block_ts_valid, block_ts_valid[1:]) if b >= a)
        block_monotonic_ok = (non_dec / (len(block_ts_valid) - 1)) >= 0.7

    colon_hits = sum(
        1
        for ln in non_empty
        if (m := SPEAKER_COLON_RE.match(ln)) and looks_like_speaker_name(m.group("speaker"))
    )

    if inline_hits >= 2 and inline_hits >= block_hits:
        return "inline_timestamp", parse_inline_timestamped(lines, alias_map)
    if block_hits >= 2 and block_monotonic_ok:
        return "block_timestamp", parse_block_timestamped(lines, alias_map)
    if colon_hits >= 2 and colon_hits / max(1, len(non_empty)) >= 0.2:
        return "speaker_colon", parse_speaker_colon(lines, alias_map)

    return "plain_unlabeled", parse_plain_unlabeled(lines)


def merge_adjacent_same_speaker(turns: list[dict[str, Any]], max_gap_sec: float = 5.0) -> list[dict[str, Any]]:
    if not turns:
        return []
    merged: list[dict[str, Any]] = [dict(turns[0])]
    for t in turns[1:]:
        prev = merged[-1]
        same_speaker = prev["speaker"] == t["speaker"] and prev["speaker"] != "UNKNOWN"
        gap_ok = True
        if prev["end_sec"] is not None and t["start_sec"] is not None:
            gap_ok = (t["start_sec"] - prev["end_sec"]) <= max_gap_sec
        elif prev["start_sec"] is not None and t["start_sec"] is not None:
            gap_ok = (t["start_sec"] - prev["start_sec"]) <= max_gap_sec
        if same_speaker and gap_ok:
            prev["text"] = f"{prev['text']} {t['text']}".strip()
            prev["line_end"] = t["line_end"]
            if t["end_sec"] is not None:
                prev["end_sec"] = t["end_sec"]
                prev["end_ts"] = t["end_ts"]
        else:
            merged.append(dict(t))
    return merged


def build_chunks(
    turns: list[dict[str, Any]], chunk_minutes: int, target_units_per_chunk: int = 1800
) -> list[dict[str, Any]]:
    if not turns:
        return []
    has_ts = any(t["start_sec"] is not None for t in turns)
    chunks: list[dict[str, Any]] = []
    if has_ts and chunk_minutes > 0:
        window = chunk_minutes * 60.0
        bucket: list[dict[str, Any]] = []
        bucket_start: float | None = None
        for t in turns:
            sec = t["start_sec"]
            if bucket and bucket_start is not None and sec is not None and (sec - bucket_start) >= window:
                chunks.append(_summarize_chunk(len(chunks) + 1, bucket))
                bucket = []
                bucket_start = sec
            if bucket_start is None and sec is not None:
                bucket_start = sec
            bucket.append(t)
        if bucket:
            chunks.append(_summarize_chunk(len(chunks) + 1, bucket))
        return chunks

    # Fallback: chunk by speech volume units
    bucket = []
    units_acc = 0
    for t in turns:
        if bucket and units_acc + t["units"] > target_units_per_chunk:
            chunks.append(_summarize_chunk(len(chunks) + 1, bucket))
            bucket = []
            units_acc = 0
        bucket.append(t)
        units_acc += t["units"]
    if bucket:
        chunks.append(_summarize_chunk(len(chunks) + 1, bucket))
    return chunks


def _summarize_chunk(chunk_id: int, bucket: list[dict[str, Any]]) -> dict[str, Any]:
    speakers = sorted({t["speaker"] for t in bucket if t["speaker"] != "UNKNOWN"})
    return {
        "chunk_id": chunk_id,
        "start_turn": bucket[0]["turn_id"],
        "end_turn": bucket[-1]["turn_id"],
        "start_ts": bucket[0]["start_ts"],
        "end_ts": bucket[-1]["end_ts"] or bucket[-1]["start_ts"],
        "turn_count": len(bucket),
        "units": sum(t["units"] for t in bucket),
        "speakers": speakers,
    }


def format_chunk_text(parsed: dict[str, Any], chunk_id: int) -> tuple[bool, str]:
    chunks: list[dict[str, Any]] = parsed.get("chunks", [])
    target = next((c for c in chunks if c.get("chunk_id") == chunk_id), None)
    if target is None:
        valid_ids = [c.get("chunk_id") for c in chunks]
        return False, f"Error: chunk {chunk_id} not found. Valid chunk IDs: {valid_ids}."
    start_t = target["start_turn"]
    end_t = target["end_turn"]
    lines: list[str] = [
        f"=== Chunk {chunk_id}/{len(chunks)} | Turns T{start_t}–T{end_t} | "
        f"Time {target.get('start_ts') or 'N/A'}–{target.get('end_ts') or 'N/A'} | "
        f"Speakers: {', '.join(target.get('speakers', [])) or 'UNKNOWN'} ==="
    ]
    for t in parsed.get("turns", []):
        tid = t.get("turn_id", 0)
        if start_t <= tid <= end_t:
            ts = f" {t['start_ts']}" if t.get("start_ts") else f" L{t.get('line_start', '?')}"
            lines.append(f"[T{tid}{ts}] {t.get('speaker', 'UNKNOWN')}: {t.get('text', '')}")
    return True, "\n".join(lines)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse meeting transcripts (VTT/SRT/Teams/Zoom/Feishu/DingTalk/plain text) into normalized JSON.",
        epilog=(
            "Examples:\n"
            "  python3 scripts/parse_transcript.py meeting.vtt --output parsed.json --summary-only\n"
            "  python3 scripts/parse_transcript.py parsed.json --chunk 2\n"
            "  python3 scripts/parse_transcript.py notes.txt --roster 'Alice,Bob,Carol' --output parsed.json\n"
            "  cat transcript.txt | python3 scripts/parse_transcript.py --stdin\n\n"
            "Exit codes: 0=success, 1=input/argument error."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input", nargs="?", help="Path to transcript file (.vtt, .srt, .txt, .md) or parsed.json (with --chunk)")
    parser.add_argument("--stdin", action="store_true", help="Read transcript text from stdin")
    parser.add_argument("--roster", default="", help="Comma-separated expected attendee names")
    parser.add_argument(
        "--alias-map",
        default="",
        help='JSON object mapping raw speaker labels to canonical names (e.g. \'{"Speaker 1":"Alice"}\')',
    )
    parser.add_argument(
        "--merge-consecutive",
        action="store_true",
        help="Force merging adjacent turns from the same speaker within 5 seconds (auto-enabled for VTT/SRT)",
    )
    parser.add_argument(
        "--no-merge",
        action="store_true",
        help="Disable automatic consecutive-turn merging for VTT/SRT caption cues",
    )
    parser.add_argument(
        "--chunk-minutes",
        type=int,
        default=15,
        help="Chunk size in minutes for long-meeting indexing (default: 15)",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help="Print compact metadata + chunk index (without turns) to stdout; if --output is set, full JSON is still saved to disk",
    )
    parser.add_argument(
        "--chunk",
        type=int,
        default=0,
        help="Extract a single chunk (1-based ID) in compact '[T# ts] Speaker: text' format for Map-Reduce",
    )
    parser.add_argument("--output", "-o", default="", help="Write full JSON output to file instead of stdout")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)

    if not args.stdin and not args.input:
        print(
            "Error: provide a transcript file path or pass --stdin. Run with --help for usage.",
            file=sys.stderr,
        )
        return 1

    alias_map: dict[str, str] = {}
    if args.alias_map:
        try:
            loaded = json.loads(args.alias_map)
            if not isinstance(loaded, dict):
                raise ValueError("must be a JSON object")
            alias_map = {str(k): str(v) for k, v in loaded.items()}
        except Exception as exc:
            print(f"Error: invalid --alias-map JSON ({exc}). Expected object like '{{\"S1\":\"Alice\"}}'.", file=sys.stderr)
            return 1

    source_label = "<stdin>"
    suffix = ""
    if args.stdin:
        raw_text = sys.stdin.read()
    else:
        path = Path(args.input)
        if not path.exists() or not path.is_file():
            print(f"Error: input file not found: {path}", file=sys.stderr)
            return 1
        source_label = str(path)
        suffix = path.suffix.lower()
        raw_text = path.read_text(encoding="utf-8-sig", errors="replace")

    if not raw_text.strip():
        print(f"Error: transcript input is empty ({source_label}).", file=sys.stderr)
        return 1

    # Fast path: reading an already-parsed JSON file with --chunk or --summary-only
    if suffix == ".json" and (args.chunk > 0 or args.summary_only):
        try:
            existing = json.loads(raw_text)
            if isinstance(existing, dict) and "turns" in existing and "chunks" in existing:
                if args.chunk > 0:
                    ok, text_out = format_chunk_text(existing, args.chunk)
                    if not ok:
                        print(text_out, file=sys.stderr)
                        return 1
                    print(text_out)
                    return 0
                summary = {k: v for k, v in existing.items() if k != "turns"}
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                return 0
        except json.JSONDecodeError:
            pass

    detected_format, turns = detect_and_parse(raw_text, suffix, alias_map)
    should_merge = args.merge_consecutive or (detected_format in ("vtt", "srt") and not args.no_merge)
    if should_merge:
        turns = merge_adjacent_same_speaker(turns)

    for idx, t in enumerate(turns, start=1):
        t["turn_id"] = idx
        t["units"] = count_speech_units(t["text"])

    known_speakers = sorted({t["speaker"] for t in turns if t["speaker"] != "UNKNOWN"})
    has_speaker_labels = len(known_speakers) > 0
    has_timestamps = any(t["start_sec"] is not None for t in turns)

    # Infer missing end_sec from next turn start_sec when timestamps exist
    for i, t in enumerate(turns):
        if t["start_sec"] is not None and t["end_sec"] is None and i + 1 < len(turns):
            nxt = turns[i + 1]["start_sec"]
            if nxt is not None and nxt >= t["start_sec"]:
                t["end_sec"] = nxt
                t["end_ts"] = format_ts(nxt)

    duration_sec: float | None = None
    ts_values = [v for t in turns for v in (t["start_sec"], t["end_sec"]) if v is not None]
    if len(ts_values) >= 2:
        duration_sec = round(max(ts_values) - min(ts_values), 2)

    roster = [
        normalize_speaker(name, alias_map)
        for name in re.split(r"[,，;；]", args.roster)
        if name.strip()
    ]
    known_lower = {s.lower() for s in known_speakers}
    silent_roster = [r for r in roster if r.lower() not in known_lower]

    total_units = sum(t["units"] for t in turns)
    quality_warnings: list[str] = []
    if not has_speaker_labels:
        quality_warnings.append(
            "NO_SPEAKER_LABELS: Transcript lacks speaker diarization; degrade speaker attribution to topic clusters and lower subtext confidence."
        )
    elif len(known_speakers) == 1:
        quality_warnings.append(
            "SINGLE_SPEAKER_DETECTED: Only one speaker label found; verify whether diarization collapsed multiple participants."
        )
    if not has_timestamps:
        quality_warnings.append(
            "NO_TIMESTAMPS: Use line numbers and [T<turn_id>] anchors instead of timecodes."
        )
    if total_units > 12000 or (duration_sec is not None and duration_sec > 5400):
        quality_warnings.append(
            "LONG_MEETING: Exceeds single-pass sweet spot; process via chunk index (Map-Reduce) to prevent middle-section drop."
        )

    chunks = build_chunks(turns, args.chunk_minutes)

    result: dict[str, Any] = {
        "schema_version": "1.0",
        "source_file": source_label,
        "detected_format": detected_format,
        "merged_consecutive": should_merge,
        "dominant_language": detect_dominant_language([t["text"] for t in turns]),
        "has_speaker_labels": has_speaker_labels,
        "has_timestamps": has_timestamps,
        "turn_count": len(turns),
        "total_units": total_units,
        "duration_seconds": duration_sec,
        "duration_formatted": format_ts(duration_sec) if duration_sec is not None else None,
        "speaker_count": len(known_speakers),
        "speakers": known_speakers,
        "expected_roster": roster,
        "absent_or_silent_from_roster": silent_roster,
        "recommended_map_reduce": len(chunks) >= 4 or total_units > 12000,
        "quality_warnings": quality_warnings,
        "chunks": chunks,
        "turns": turns,
    }

    encoded = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded + "\n", encoding="utf-8")
        print(
            f"Parsed {len(turns)} turns ({detected_format}, merged={should_merge}, lang={result['dominant_language']}) -> {out_path}",
            file=sys.stderr,
        )

    if args.chunk > 0:
        ok, text_out = format_chunk_text(result, args.chunk)
        if not ok:
            print(text_out, file=sys.stderr)
            return 1
        print(text_out)
    elif args.summary_only:
        summary = {k: v for k, v in result.items() if k != "turns"}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif not args.output:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
