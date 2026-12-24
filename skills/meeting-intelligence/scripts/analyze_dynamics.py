#!/usr/bin/env python3
"""Compute deterministic conversation intelligence metrics from parsed transcript JSON.

Calculates speaker talk ratios, monologues, question rates, silence/drop-off alerts,
rapid back-and-forth hotspots, and bilingual (ZH/EN) pragmatic signal phrase hits.

Zero external dependencies (Python 3 stdlib only). Non-interactive.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


QUESTION_RE = re.compile(
    r"[?？]|(?:吗|呢|是不是|能不能|可不可以|怎么看|什么想法|什么时候|谁来|能否)(?:[？?。！!，,\s]|$)|(?:^|[.!?]\s+)(?:who|what|when|where|why|how|can we|could you|would you|do we|does\s+\w+|is there|are we|should we|will you)\b",
    re.IGNORECASE,
)

BACKCHANNEL_RE = re.compile(
    r"^(?:嗯+|哦+|好(?:的|吧)?|行|对(?:对对)?|是的|明白|收到|了解|可以|ok|okay|yeah|yep|yup|sure|right|got it|makes sense|uh-huh|mm-hmm)[\s。，,!！.?？]*$",
    re.IGNORECASE,
)

SIGNAL_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "weasel_commitments": [
        re.compile(
            r"(?:回头(?:再)?看|尽量|原则上|再评估|再对齐|再讨论|大家一起|看情况|争取|有空看一下|后续跟进|找时间聊|线下对齐|先这样看看)",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:circle back|touch base|look into it|try to|in principle|align offline|take (?:this|it) offline|asap|when i get a chance|we should all|keep an eye on|play it by ear)\b",
            re.IGNORECASE,
        ),
    ],
    "polite_pushback": [
        re.compile(
            r"(?:大方向.*?(?:认可|没问题|同意|不错).*?(?:但|不过|就是|只是|前提)|原则上.*?(?:但|不过|就是|只是|前提|否则)|理解.*?(?:但|不过)|想法很好.*?(?:但|不过)|理论上.*?(?:但|不过)|倒不是反对)",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:makes sense,?\s+(?:but|however)|agree in principle|love the idea,?\s+but|great point,?\s+(?:but|however)|not against it,?\s+but|good direction,?\s+though|hesitant to)\b",
            re.IGNORECASE,
        ),
    ],
    "dependency_or_blame_shift": [
        re.compile(
            r"(?:前提是|得看.{0,12}(?:那边|团队|接口)|取决于|上游|下游|不是我们这边|只要.{0,12}按时|我们这边没问题(?:，|,)?主要看|超出.{0,6}范围)",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:depends on|blocked by|assuming .{1,25} delivers|out of our (?:control|scope)|on their side|waiting on|upstream|not owned by us)\b",
            re.IGNORECASE,
        ),
    ],
    "scope_or_resource_defense": [
        re.compile(
            r"(?:人手不够|排期(?:很|太)?满|排期紧|优先级|带宽|加需求|成本太高|工作量|来不及|腾不出|砍(?:掉|需求)|二期|下个版本)",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:bandwidth|capacity|headcount|out of scope|trade-?off|deprioritize|tight timeline|phase\s*2|next quarter|too risky|scope creep|can't commit)\b",
            re.IGNORECASE,
        ),
    ],
    "commercial_or_risk_signals": [
        re.compile(
            r"(?:预算|报价|折扣|竞品|友商|合规|安全审计|法务|老板|拍板|采购|续约|ROI|性价比|审批|合同|上线风险|兜底|灰度|回滚)",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:budget|pricing|discount|competitor|procurement|legal|security review|compliance|sign-?off|decision maker|executive sponsor|renewal|churn|roi|rollback|sla)\b",
            re.IGNORECASE,
        ),
    ],
    "hard_commitment_candidates": [
        re.compile(
            r"(?:周[一二三四五六日天]|礼拜[一二三四五六日天]|明天|后天|今天(?:下班前|晚上)?|下周[一二三四五]?|\d{1,2}月\d{1,2}[日号]|Q[1-4]\s*底?)",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:by\s+(?:monday|tuesday|wednesday|thursday|friday|eod|eow|tomorrow|next week|\w+\s+\d{1,2})|on\s+(?:monday|tuesday|wednesday|thursday|friday)|before\s+(?:launch|release|friday))\b",
            re.IGNORECASE,
        ),
    ],
}


def excerpt(text: str, max_len: int = 140) -> str:
    cleaned = re.sub(r"\s+", " ", text.strip())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


def find_rapid_exchanges(turns: list[dict[str, Any]], min_alternations: int = 4) -> list[dict[str, Any]]:
    """Detect concentrated back-and-forth exchanges between 2 speakers (potential tension/debate)."""
    hotspots: list[dict[str, Any]] = []
    if len(turns) < min_alternations:
        return hotspots

    i = 0
    n = len(turns)
    while i < n:
        sp_a = turns[i]["speaker"]
        if sp_a == "UNKNOWN":
            i += 1
            continue
        j = i + 1
        pair = {sp_a}
        alternations = 1
        prev_sp = sp_a
        while j < n:
            sp = turns[j]["speaker"]
            if sp == "UNKNOWN":
                break
            if sp not in pair:
                if len(pair) < 2:
                    pair.add(sp)
                else:
                    break
            if sp != prev_sp:
                alternations += 1
                prev_sp = sp
            j += 1

        if len(pair) == 2 and alternations >= min_alternations:
            slice_turns = turns[i:j]
            hotspots.append(
                {
                    "speakers": sorted(pair),
                    "turn_range": [slice_turns[0]["turn_id"], slice_turns[-1]["turn_id"]],
                    "start_ts": slice_turns[0]["start_ts"],
                    "end_ts": slice_turns[-1]["end_ts"] or slice_turns[-1]["start_ts"],
                    "alternations": alternations,
                    "turn_count": len(slice_turns),
                }
            )
            i = j
        else:
            i += 1
    return hotspots


def render_dynamics_markdown(
    speaker_metrics: list[dict[str, Any]],
    disengagement_alerts: list[dict[str, Any]],
    dominant_language: str,
) -> str:
    """Render a ready-to-paste Markdown dynamics table with all computed metrics populated."""
    disengaged_set = {a["speaker"] for a in disengagement_alerts}
    use_zh = dominant_language == "zh"
    if use_zh:
        header = "| 发言人 | 参与层级 | 轮次 | 发言占比 | 提问轮次 | 最长独白 | 备注信号 |"
    else:
        header = "| Speaker | Tier | Turns | Talk Share | Questions | Longest Monologue | Notable Signal |"
    sep = "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |"
    rows = [header, sep]
    for m in speaker_metrics:
        sp = m["speaker"]
        tier = m["participation_tier"]
        turns = m["turns"]
        share = f"{m['talk_share_pct']}%"
        if m.get("duration_share_pct") is not None:
            share = f"{m['talk_share_pct']}% ({m['duration_share_pct']}% time)"
        q_turns = str(m["question_turns"])
        if m["longest_monologue_units"] > 0 and m["longest_monologue_turn_id"] is not None:
            mono = f"{m['longest_monologue_units']} @ T{m['longest_monologue_turn_id']}"
        else:
            mono = "0"
        notes: list[str] = []
        if tier == "silent":
            notes.append("0 turns (silent/absent)" if not use_zh else "全程 0 发言（缺席/沉默）")
        if sp in disengaged_set:
            notes.append("2nd-half drop-off" if not use_zh else "后半程发言骤降")
        note_str = "; ".join(notes) if notes else "—"
        rows.append(f"| {sp} | {tier} | {turns} | {share} | {q_turns} | {mono} | {note_str} |")
    return "\n".join(rows)


def analyze(parsed: dict[str, Any], max_hits_per_category: int = 25) -> dict[str, Any]:
    turns: list[dict[str, Any]] = parsed.get("turns", [])
    total_units = sum(t.get("units", 0) for t in turns)
    midpoint = len(turns) // 2

    per_speaker: dict[str, dict[str, Any]] = {}
    early_units: dict[str, int] = defaultdict(int)
    late_units: dict[str, int] = defaultdict(int)

    has_durations = False
    total_dur = 0.0

    for idx, t in enumerate(turns):
        sp = t.get("speaker", "UNKNOWN")
        units = int(t.get("units", 0))
        text = t.get("text", "")
        st = per_speaker.setdefault(
            sp,
            {
                "speaker": sp,
                "turns": 0,
                "units": 0,
                "duration_sec": 0.0,
                "longest_monologue_units": 0,
                "longest_monologue_turn_id": None,
                "question_turns": 0,
                "backchannel_turns": 0,
                "first_turn_id": t["turn_id"],
                "last_turn_id": t["turn_id"],
            },
        )
        st["turns"] += 1
        st["units"] += units
        st["last_turn_id"] = t["turn_id"]

        if units > st["longest_monologue_units"]:
            st["longest_monologue_units"] = units
            st["longest_monologue_turn_id"] = t["turn_id"]

        if QUESTION_RE.search(text):
            st["question_turns"] += 1
        if BACKCHANNEL_RE.match(text.strip()):
            st["backchannel_turns"] += 1

        if t.get("start_sec") is not None and t.get("end_sec") is not None:
            dur = max(0.0, float(t["end_sec"]) - float(t["start_sec"]))
            if dur > 0:
                has_durations = True
                st["duration_sec"] += dur
                total_dur += dur

        if idx < midpoint:
            early_units[sp] += units
        else:
            late_units[sp] += units

    # Include roster members who spoke 0 times
    for attendee in parsed.get("absent_or_silent_from_roster", []):
        per_speaker.setdefault(
            attendee,
            {
                "speaker": attendee,
                "turns": 0,
                "units": 0,
                "duration_sec": 0.0,
                "longest_monologue_units": 0,
                "longest_monologue_turn_id": None,
                "question_turns": 0,
                "backchannel_turns": 0,
                "first_turn_id": None,
                "last_turn_id": None,
            },
        )

    speaker_metrics: list[dict[str, Any]] = []
    disengagement_alerts: list[dict[str, Any]] = []
    silence_alerts: list[str] = list(parsed.get("absent_or_silent_from_roster", []))

    for sp, st in sorted(per_speaker.items(), key=lambda kv: (-kv[1]["units"], kv[0])):
        share = round((st["units"] / total_units) * 100, 1) if total_units > 0 else 0.0
        dur_share = round((st["duration_sec"] / total_dur) * 100, 1) if (has_durations and total_dur > 0) else None
        q_rate = round(st["question_turns"] / st["turns"], 2) if st["turns"] > 0 else 0.0

        if st["turns"] == 0:
            tier = "silent"
        elif share >= 35.0:
            tier = "dominant"
        elif share < 5.0 and sp != "UNKNOWN":
            tier = "low"
        else:
            tier = "active"

        e_u = early_units.get(sp, 0)
        l_u = late_units.get(sp, 0)
        if sp != "UNKNOWN" and e_u >= 80 and l_u <= e_u * 0.25 and len(turns) >= 12:
            disengagement_alerts.append(
                {
                    "speaker": sp,
                    "early_half_units": e_u,
                    "late_half_units": l_u,
                    "note": "Significant drop in second-half participation (verify possible disengagement or authority override).",
                }
            )

        speaker_metrics.append(
            {
                "speaker": sp,
                "participation_tier": tier,
                "turns": st["turns"],
                "units": st["units"],
                "talk_share_pct": share,
                "duration_sec": round(st["duration_sec"], 1) if has_durations else None,
                "duration_share_pct": dur_share,
                "longest_monologue_units": st["longest_monologue_units"],
                "longest_monologue_turn_id": st["longest_monologue_turn_id"],
                "question_turns": st["question_turns"],
                "question_rate": q_rate,
                "backchannel_turns": st["backchannel_turns"],
                "first_turn_id": st["first_turn_id"],
                "last_turn_id": st["last_turn_id"],
            }
        )

    signal_hits: dict[str, list[dict[str, Any]]] = {k: [] for k in SIGNAL_PATTERNS}
    signal_totals: dict[str, int] = {k: 0 for k in SIGNAL_PATTERNS}

    for t in turns:
        text = t.get("text", "")
        for cat, patterns in SIGNAL_PATTERNS.items():
            matched_phrases: list[str] = []
            for pat in patterns:
                for m in pat.finditer(text):
                    matched_phrases.append(m.group(0))
            if matched_phrases:
                signal_totals[cat] += 1
                if len(signal_hits[cat]) < max_hits_per_category:
                    signal_hits[cat].append(
                        {
                            "turn_id": t["turn_id"],
                            "ts": t["start_ts"],
                            "line": t["line_start"],
                            "speaker": t["speaker"],
                            "matched": sorted(set(matched_phrases)),
                            "excerpt": excerpt(text),
                        }
                    )

    rapid_exchanges = find_rapid_exchanges(turns)

    # Per-chunk silence detection: surface participants active elsewhere who went 0-turn in a chunk
    all_known_participants = sorted(
        {sp for sp in per_speaker if sp != "UNKNOWN"}
        | set(parsed.get("expected_roster", []))
    )
    chunk_silent_speakers: list[dict[str, Any]] = []
    if len(all_known_participants) >= 2:
        for ch in parsed.get("chunks", []):
            ch_speakers_lower = {s.lower() for s in ch.get("speakers", [])}
            silent_in_chunk = [
                p for p in all_known_participants if p.lower() not in ch_speakers_lower
            ]
            if silent_in_chunk:
                chunk_silent_speakers.append(
                    {
                        "chunk_id": ch.get("chunk_id"),
                        "turn_range": [ch.get("start_turn"), ch.get("end_turn")],
                        "start_ts": ch.get("start_ts"),
                        "end_ts": ch.get("end_ts"),
                        "silent_speakers": silent_in_chunk,
                    }
                )

    dynamics_markdown_table = render_dynamics_markdown(
        speaker_metrics,
        disengagement_alerts,
        str(parsed.get("dominant_language") or "en"),
    )

    return {
        "schema_version": "1.0",
        "source_file": parsed.get("source_file"),
        "dominant_language": parsed.get("dominant_language"),
        "has_speaker_labels": parsed.get("has_speaker_labels"),
        "has_timestamps": parsed.get("has_timestamps"),
        "turn_count": len(turns),
        "total_units": total_units,
        "duration_formatted": parsed.get("duration_formatted"),
        "quality_warnings": parsed.get("quality_warnings", []),
        "speaker_metrics": speaker_metrics,
        "dynamics_markdown_table": dynamics_markdown_table,
        "silence_alerts": silence_alerts,
        "chunk_silent_speakers": chunk_silent_speakers,
        "disengagement_alerts": disengagement_alerts,
        "rapid_exchange_hotspots": rapid_exchanges,
        "signal_totals": signal_totals,
        "signal_hits": signal_hits,
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compute speaker dynamics and bilingual pragmatic signal hits from parse_transcript.py JSON.",
        epilog=(
            "Examples:\n"
            "  python3 scripts/parse_transcript.py meeting.vtt | python3 scripts/analyze_dynamics.py --stdin\n"
            "  python3 scripts/analyze_dynamics.py parsed.json --output dynamics.json --markdown\n\n"
            "Exit codes: 0=success, 1=input/argument error."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input", nargs="?", help="Path to parsed transcript JSON")
    parser.add_argument("--stdin", action="store_true", help="Read parsed JSON from stdin")
    parser.add_argument(
        "--max-hits-per-category",
        type=int,
        default=25,
        help="Maximum signal hit examples stored per category (default: 25)",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Print pre-rendered Markdown dynamics table to stdout (full JSON still written when --output is set)",
    )
    parser.add_argument("--output", "-o", default="", help="Write JSON output to file instead of stdout")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if not args.stdin and not args.input:
        print(
            "Error: provide a parsed JSON file path or pass --stdin. Run with --help for usage.",
            file=sys.stderr,
        )
        return 1

    try:
        if args.stdin:
            parsed = json.loads(sys.stdin.read())
        else:
            path = Path(args.input)
            if not path.exists():
                print(f"Error: input JSON file not found: {path}", file=sys.stderr)
                return 1
            parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"Error: failed to load parsed transcript JSON ({exc}).", file=sys.stderr)
        return 1

    if not isinstance(parsed, dict) or "turns" not in parsed:
        print("Error: input JSON does not look like parse_transcript.py output (missing 'turns').", file=sys.stderr)
        return 1

    report = analyze(parsed, max_hits_per_category=max(1, args.max_hits_per_category))
    encoded = json.dumps(report, ensure_ascii=False, indent=2)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded + "\n", encoding="utf-8")
        print(f"Wrote conversation dynamics report -> {out_path}", file=sys.stderr)

    if args.markdown:
        print(report["dynamics_markdown_table"])
    elif not args.output:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
