#!/usr/bin/env python3
"""Validate Meeting Intelligence outputs for dual-track isolation and evidence grounding.

Checks:
1. Track A (Public Minutes) contains ZERO leaked private/subtext/political markers.
2. Track A Action table has structured Owner/DDL fields and flags vague owners explicitly.
3. Track B (Private Intelligence Brief) backs every L3 subtext/latent-intent row with
   an evidence anchor, confidence rating, and benign alternative (Steelman check).

Zero external dependencies (Python 3 stdlib only). Non-interactive.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


# Terms that MUST NEVER leak into Track A (Public/Shareable Minutes)
PUBLIC_LEAKAGE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "subtext_term",
        re.compile(
            r"(?:潜台词|潜在意图|真实意图|隐性意图|内参|宫斗|房间里的大象|伪共识|探测话术|验证话术|博弈话术|暗中抵制|甩锅)",
            re.IGNORECASE,
        ),
    ),
    (
        "subtext_term_en",
        re.compile(
            r"\b(?:subtext|latent intent|hidden agenda|eyes[- ]only|private intelligence|steelman|benign alternative|verification probe|office politics|false consensus|blame pre-?emption)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "confidence_tag",
        re.compile(
            r"(?:置信度\s*[:：]?\s*[高中低]|confidence\s*[:：]?\s*(?:high|medium|low))",
            re.IGNORECASE,
        ),
    ),
]

# Extra strict client-safe leakage terms enforced when --lens client is set
CLIENT_LEAKAGE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "client_internal_label_en",
        re.compile(
            r"(?:\b(?:economic buyer|buying committee|silent blocker|internal champion|our champion|happy ears|deal health|walk[- ]away price|internal margin|concession floor|churn risk)\b|\(\s*champion\s*\)|\bchampion\s*[:：])",
            re.IGNORECASE,
        ),
    ),
    (
        "client_internal_label_zh",
        re.compile(
            r"(?:内部推动者|预算拍板人|隐性反对者|盲目乐观|内部底价|利润率|商务底线|让步底线|成交概率|客户博弈)",
            re.IGNORECASE,
        ),
    ),
]

# Internal helper script / tooling names that MUST NEVER appear in human-facing output files (Track A or Track B)
INTERNAL_TOOLING_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "script_filename",
        re.compile(
            r"(?:parse_transcript\.py|analyze_dynamics\.py|validate_output\.py|scripts/(?:parse_transcript|analyze_dynamics|validate_output)|mi-parsed\.json|mi-dynamics\.json)",
            re.IGNORECASE,
        ),
    ),
    (
        "script_execution_narration",
        re.compile(
            r"(?:python3\s+[^\n]*(?:parse_transcript|analyze_dynamics|validate_output)|(?:来自|经|通过|运行|由)\s*[`\"']?(?:脚本|空白行修复|预处理|脚本修复|parse_transcript|analyze_dynamics|validate_output)|(?:sourced|generated|parsed|computed|preprocessed)\s+(?:directly\s+)?(?:from|by|via)\s+[`\"']?(?:scripts?/|parse_transcript|analyze_dynamics|validate_output)|blank[- ]line\s+repair)",
            re.IGNORECASE,
        ),
    ),
]

NO_SUBTEXT_DECL_RE = re.compile(
    r"(?:无明显潜台词|本次会议无潜台词|no subtext detected|no latent intent detected)",
    re.IGNORECASE,
)

ACTION_SECTION_RE = re.compile(r"^#{1,4}\s+.*(?:Action|行动项|待办|Next Steps)", re.IGNORECASE)
NO_ACTION_RE = re.compile(r"(?:无新增\s*Action|无明确行动项|no new action items|none identified)", re.IGNORECASE)
VAGUE_OWNER_RE = re.compile(r"^(?:大家|所有人|团队|相关方|待定|TBD|All|Team|Everyone|Various|Unassigned|-|—|\?)$", re.IGNORECASE)
UNCONFIRMED_MARK_RE = re.compile(r"(?:待确认|待固化|伪承诺|unconfirmed|pseudo|tentative|tbd)", re.IGNORECASE)
CONFIRMED_STATUS_RE = re.compile(r"^(?:confirmed|已确认|确认|locked|agreed)$", re.IGNORECASE)
VAGUE_DDL_RE = re.compile(
    r"(?:待确认|待定|未给|未定|方向|明年初|下个?季度|下周再看|回头|尽量|后续|(?:\d{1,2}/\d{1,2}|\d{1,2}月\d{1,2}[日号]?)\s*起|\btbd\b|\bsoon\b|\basap\b|\bnext\s+(?:year|quarter)\b|\bstarting\b|\bdirection\b|\bto be confirmed\b|^[-—?]$)",
    re.IGNORECASE,
)
MULTI_OWNER_SPLIT_RE = re.compile(r"(?:/|、|&|\band\b|,|，)", re.IGNORECASE)
ABSENT_HEADER_RE = re.compile(
    r"^\s*[-*>]?\s*(?:\*\*)?(?:参会[（(]未发言[^）)]*[）)]|受邀未发言[^:\n：]*|未发言|缺席|Absent|Not Attending|Invited\s*[-–—/]\s*Silent)[^:\n：]*?(?:\*\*)?\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
PLACEHOLDER_DASH_RE = re.compile(r"^(?:-|—|--|n/a|\s)*$", re.IGNORECASE)

EVIDENCE_ANCHOR_RE = re.compile(
    r"(?:\[T\d+|\[?\b\d{1,2}:\d{2}(?::\d{2})?\b\]?|行\s*\d+|L\d+|「[^」]{2,}」|“[^”]{2,}”|\"[^\"]{2,}\")"
)
CONFIDENCE_VALUE_RE = re.compile(r"(?:[高中低](?:置信)?|\b(?:high|medium|low)\b)", re.IGNORECASE)
BENIGN_ALT_HEADER_RE = re.compile(r"(?:良性|替代解释|benign|alternative|steelman)", re.IGNORECASE)
SUBTEXT_TABLE_HEADER_RE = re.compile(r"(?:潜台词|潜在意图|subtext|latent intent)", re.IGNORECASE)
PROBE_SECTION_RE = re.compile(r"^#{1,4}\s+.*(?:探测|验证|下一步|会后策略|会后博弈|Verification|Follow-?up Strategy|Next-?Step Strategy|Recommended Moves)", re.IGNORECASE)
GOAL_SECTION_RE = re.compile(r"^#{1,4}\s+.*(?:核心目标|目标审计|Objective|Goal Audit|Agenda vs)", re.IGNORECASE)


def extract_markdown_tables(text: str) -> list[dict[str, Any]]:
    """Extract markdown tables with header cells, data rows, and 1-based line numbers."""
    lines = text.splitlines()
    tables: list[dict[str, Any]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if line.startswith("|") and line.endswith("|") and i + 1 < n:
            sep = lines[i + 1].strip()
            if re.fullmatch(r"\|[\s:|-]+\|", sep):
                headers = [c.strip() for c in line.strip("|").split("|")]
                rows: list[tuple[int, list[str]]] = []
                j = i + 2
                while j < n and lines[j].strip().startswith("|") and lines[j].strip().endswith("|"):
                    cells = [c.strip() for c in lines[j].strip().strip("|").split("|")]
                    rows.append((j + 1, cells))
                    j += 1
                tables.append({"header_line": i + 1, "headers": headers, "rows": rows})
                i = j
                continue
        i += 1
    return tables


def check_internal_tooling_leakage(
    text: str,
    track: str,
    allow_terms: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Reject any internal script filename or script-execution description in human-facing files."""
    allowed_lower = {t.strip().lower() for t in (allow_terms or set()) if t.strip()}
    blockers: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        seen_spans: list[tuple[int, int]] = []
        for code, pat in INTERNAL_TOOLING_PATTERNS:
            for m in pat.finditer(line):
                span = m.span()
                if any(not (span[1] <= s[0] or span[0] >= s[1]) for s in seen_spans):
                    continue
                matched = m.group(0)
                if matched.lower() in allowed_lower or any(a in matched.lower() for a in allowed_lower):
                    continue
                seen_spans.append(span)
                blockers.append(
                    {
                        "track": track,
                        "code": "INTERNAL_TOOLING_LEAKAGE",
                        "line": line_no,
                        "matched": matched,
                        "message": (
                            f"Internal script/tooling reference '{matched}' found in Track {'A' if track == 'public' else 'B'} "
                            f"at line {line_no}. Remove all script names and execution descriptions from final output files."
                        ),
                    }
                )
    return blockers


def extract_absent_attendees(text: str, explicit_absent: set[str] | None = None) -> set[str]:
    names: set[str] = {n.strip() for n in (explicit_absent or set()) if n.strip()}
    for line in text.splitlines()[:25]:
        m = ABSENT_HEADER_RE.match(line)
        if m:
            raw_list = re.sub(r"[（(][^）)]*[）)]", "", m.group(1))
            for part in re.split(r"[,，、;；/]", raw_list):
                cleaned = part.strip().strip("*_`")
                if cleaned and not re.fullmatch(r"(?:无|none|n/a|-|—)", cleaned, re.IGNORECASE):
                    names.add(cleaned)
    return names


def validate_public(
    text: str,
    lens: str = "default",
    allow_terms: set[str] | None = None,
    absent_attendees: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    allowed_lower = {t.strip().lower() for t in (allow_terms or set()) if t.strip()}

    if not text.strip():
        blockers.append({"track": "public", "code": "EMPTY_PUBLIC", "message": "Track A (Public Minutes) is empty."})
        return blockers, warnings

    # 0. Internal tooling/script description leakage check
    blockers.extend(check_internal_tooling_leakage(text, track="public", allow_terms=allow_terms))

    active_patterns = list(PUBLIC_LEAKAGE_PATTERNS)
    if lens == "client":
        active_patterns.extend(CLIENT_LEAKAGE_PATTERNS)

    # 1. Leakage check
    for line_no, line in enumerate(text.splitlines(), start=1):
        for code, pat in active_patterns:
            for m in pat.finditer(line):
                matched = m.group(0)
                if matched.lower() in allowed_lower or any(a in matched.lower() for a in allowed_lower):
                    continue
                blockers.append(
                    {
                        "track": "public",
                        "code": f"PUBLIC_LEAKAGE_{code.upper()}",
                        "line": line_no,
                        "matched": matched,
                        "message": (
                            f"Private/subtext marker '{matched}' leaked into Track A (Public Minutes) at line {line_no}. "
                            "Move it to Track B, or pass --allow-term if it is a verbatim domain term from the meeting."
                        ),
                    }
                )

    # 2. Action items check
    has_action_heading = any(ACTION_SECTION_RE.match(ln.strip()) for ln in text.splitlines())
    if not has_action_heading:
        warnings.append(
            {
                "track": "public",
                "code": "MISSING_ACTION_SECTION",
                "message": "Track A has no explicit Action Items / 行动项 heading.",
            }
        )

    tables = extract_markdown_tables(text)
    action_tables = [
        t
        for t in tables
        if any(re.search(r"(?:Owner|负责人|担当|Assignee)", h, re.IGNORECASE) for h in t["headers"])
    ]
    if not action_tables and not NO_ACTION_RE.search(text):
        warnings.append(
            {
                "track": "public",
                "code": "MISSING_ACTION_TABLE",
                "message": "No structured Action table with Owner column found in Track A (and no explicit 'no new action items' note).",
            }
        )

    detected_absent = extract_absent_attendees(text, absent_attendees)
    absent_lower = {n.lower() for n in detected_absent}

    for tbl in action_tables:
        headers = tbl["headers"]
        owner_idx = next(
            (idx for idx, h in enumerate(headers) if re.search(r"(?:Owner|负责人|担当|Assignee)", h, re.IGNORECASE)),
            None,
        )
        ddl_idx = next(
            (idx for idx, h in enumerate(headers) if re.search(r"(?:Due|DDL|截止|时间|Deadline)", h, re.IGNORECASE)),
            None,
        )
        status_idx = next(
            (idx for idx, h in enumerate(headers) if re.search(r"(?:Status|状态)", h, re.IGNORECASE)),
            None,
        )
        for row_line, cells in tbl["rows"]:
            owner_val = cells[owner_idx] if (owner_idx is not None and owner_idx < len(cells)) else ""
            ddl_val = cells[ddl_idx] if (ddl_idx is not None and ddl_idx < len(cells)) else ""
            status_val = cells[status_idx] if (status_idx is not None and status_idx < len(cells)) else ""
            is_confirmed = bool(CONFIRMED_STATUS_RE.match(status_val.strip()))

            if owner_val and VAGUE_OWNER_RE.match(owner_val) and not UNCONFIRMED_MARK_RE.search(owner_val + " " + status_val):
                blockers.append(
                    {
                        "track": "public",
                        "code": "UNMARKED_VAGUE_OWNER",
                        "line": row_line,
                        "message": f"Action row at line {row_line} has vague owner '{owner_val}' without marking status as 待确认/Unconfirmed.",
                    }
                )

            if is_confirmed and ddl_val and VAGUE_DDL_RE.search(ddl_val.strip()):
                blockers.append(
                    {
                        "track": "public",
                        "code": "CONFIRMED_ACTION_VAGUE_DDL",
                        "line": row_line,
                        "matched": ddl_val,
                        "message": (
                            f"Action row at line {row_line} has vague/unconfirmed due date '{ddl_val}' "
                            f"but status is '{status_val}'. Change status to 待确认/Unconfirmed."
                        ),
                    }
                )

            owner_core = re.sub(r"[（(][^）)]*[）)]", "", owner_val).strip()
            if is_confirmed and owner_core and MULTI_OWNER_SPLIT_RE.search(owner_core):
                warnings.append(
                    {
                        "track": "public",
                        "code": "SHARED_ACTION_OWNER",
                        "line": row_line,
                        "matched": owner_val,
                        "message": (
                            f"Action row at line {row_line} assigns multiple owners '{owner_val}' with status '{status_val}'. "
                            "Name a single primary owner or mark status as 待确认/Unconfirmed."
                        ),
                    }
                )

            if is_confirmed and owner_core and absent_lower:
                owner_parts = [p.strip() for p in MULTI_OWNER_SPLIT_RE.split(owner_core) if p.strip()]
                matched_absent = None
                for a in detected_absent:
                    a_low = a.lower()
                    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", a))
                    for part in owner_parts:
                        p_low = part.lower()
                        if p_low == a_low:
                            matched_absent = a
                            break
                        if has_cjk and len(a) >= 2 and a_low in p_low:
                            matched_absent = a
                            break
                        if not has_cjk and len(a) >= 4 and re.search(rf"\b{re.escape(a_low)}\b", p_low):
                            matched_absent = a
                            break
                    if matched_absent:
                        break
                if matched_absent:
                    blockers.append(
                        {
                            "track": "public",
                            "code": "ABSENT_ASSIGNEE_CONFIRMED",
                            "line": row_line,
                            "matched": matched_absent,
                            "message": (
                                f"Action row at line {row_line} assigns '{matched_absent}' (absent/silent in this meeting) "
                                f"with status '{status_val}'. Mark as 待确认/Unconfirmed until the assignee confirms."
                            ),
                        }
                    )

    return blockers, warnings


def validate_private(
    text: str,
    allow_terms: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    if not text.strip():
        blockers.append({"track": "private", "code": "EMPTY_PRIVATE", "message": "Track B (Private Intelligence Brief) is empty."})
        return blockers, warnings

    # 0. Internal tooling/script description leakage check
    blockers.extend(check_internal_tooling_leakage(text, track="private", allow_terms=allow_terms))

    lines = text.splitlines()
    if not any(GOAL_SECTION_RE.match(ln.strip()) for ln in lines):
        warnings.append(
            {
                "track": "private",
                "code": "MISSING_GOAL_AUDIT",
                "message": "Track B is missing an explicit Core Goal Audit / 核心目标审计 heading.",
            }
        )
    if not any(PROBE_SECTION_RE.match(ln.strip()) for ln in lines):
        warnings.append(
            {
                "track": "private",
                "code": "MISSING_VERIFICATION_PROBES",
                "message": "Track B is missing a Next-Step / Verification Probe strategy section.",
            }
        )

    tables = extract_markdown_tables(text)

    # Check dynamics table for lazy placeholder dashes in computed metric columns
    for tbl in tables:
        headers = tbl["headers"]
        turns_idx = next((i for i, h in enumerate(headers) if re.search(r"(?:Turns|轮次)", h, re.IGNORECASE)), None)
        q_idx = next((i for i, h in enumerate(headers) if re.search(r"(?:Questions|提问)", h, re.IGNORECASE)), None)
        mono_idx = next((i for i, h in enumerate(headers) if re.search(r"(?:Monologue|独白)", h, re.IGNORECASE)), None)
        if turns_idx is not None and (q_idx is not None or mono_idx is not None):
            active_rows = []
            for row_line, cells in tbl["rows"]:
                t_val = cells[turns_idx].strip() if turns_idx < len(cells) else ""
                m_num = re.search(r"\d+", t_val)
                if m_num and int(m_num.group(0)) > 0:
                    active_rows.append((row_line, cells))
            if active_rows:
                for col_name, col_idx in (("Questions/提问轮次", q_idx), ("Longest Monologue/最长独白", mono_idx)):
                    if col_idx is not None:
                        col_vals = [c[col_idx].strip() if col_idx < len(c) else "" for _, c in active_rows]
                        if all(PLACEHOLDER_DASH_RE.match(v) for v in col_vals):
                            blockers.append(
                                {
                                    "track": "private",
                                    "code": "DYNAMICS_PLACEHOLDER_DASHES",
                                    "line": tbl["header_line"],
                                    "message": (
                                        f"Dynamics table at line {tbl['header_line']} has placeholder dashes for all active speakers in '{col_name}'. "
                                        "Populate real computed metrics from the dynamics report instead of '—'."
                                    ),
                                }
                            )

    subtext_tables = [
        t for t in tables if any(SUBTEXT_TABLE_HEADER_RE.search(h) for h in t["headers"])
    ]

    if not subtext_tables and not NO_SUBTEXT_DECL_RE.search(text):
        blockers.append(
            {
                "track": "private",
                "code": "MISSING_SUBTEXT_MATRIX_TABLE",
                "message": (
                    "Track B lacks a structured Topic × Speaker Subtext/Latent-Intent Markdown table "
                    "(required so every L3 claim is auditable for anchor, confidence, and benign alternative; "
                    "or state explicitly '无明显潜台词 / No subtext detected')."
                ),
            }
        )

    for tbl in subtext_tables:
        headers = tbl["headers"]
        subtext_idx = next((i for i, h in enumerate(headers) if SUBTEXT_TABLE_HEADER_RE.search(h)), None)
        evidence_idx = next(
            (i for i, h in enumerate(headers) if re.search(r"(?:证据|锚点|Evidence|Anchor|Citation)", h, re.IGNORECASE)),
            None,
        )
        conf_idx = next(
            (i for i, h in enumerate(headers) if re.search(r"(?:置信度|Confidence)", h, re.IGNORECASE)),
            None,
        )
        benign_idx = next((i for i, h in enumerate(headers) if BENIGN_ALT_HEADER_RE.search(h)), None)

        if benign_idx is None:
            blockers.append(
                {
                    "track": "private",
                    "code": "MISSING_STEELMAN_COLUMN",
                    "line": tbl["header_line"],
                    "message": f"Subtext table at line {tbl['header_line']} lacks a Benign Alternative / 良性替代解释 column (required to prevent mind-reading hallucination).",
                }
            )

        for row_line, cells in tbl["rows"]:
            row_joined = " | ".join(cells)
            subtext_val = cells[subtext_idx] if (subtext_idx is not None and subtext_idx < len(cells)) else ""
            # Skip rows explicitly marked as having no subtext ("无" / "None" / "-")
            if re.fullmatch(r"(?:无|暂无|无明显潜台词|none|n/a|-|—)", subtext_val.strip(), re.IGNORECASE):
                continue

            evidence_text = cells[evidence_idx] if (evidence_idx is not None and evidence_idx < len(cells)) else row_joined
            if not EVIDENCE_ANCHOR_RE.search(evidence_text):
                blockers.append(
                    {
                        "track": "private",
                        "code": "UNANCHORED_SUBTEXT",
                        "line": row_line,
                        "message": f"Subtext row at line {row_line} lacks an evidence anchor ([T#], timestamp, line ref, or verbatim quote).",
                    }
                )

            conf_text = cells[conf_idx] if (conf_idx is not None and conf_idx < len(cells)) else evidence_text
            if not CONFIDENCE_VALUE_RE.search(conf_text):
                blockers.append(
                    {
                        "track": "private",
                        "code": "MISSING_CONFIDENCE",
                        "line": row_line,
                        "message": f"Subtext row at line {row_line} lacks an explicit confidence rating (高/中/低 or High/Medium/Low).",
                    }
                )

            if benign_idx is not None:
                benign_val = cells[benign_idx].strip() if benign_idx < len(cells) else ""
                if not benign_val or re.fullmatch(r"(?:-|—|n/a|none|无)", benign_val, re.IGNORECASE):
                    blockers.append(
                        {
                            "track": "private",
                            "code": "EMPTY_STEELMAN_CELL",
                            "line": row_line,
                            "message": f"Subtext row at line {row_line} has an empty Benign Alternative / 良性替代解释 cell.",
                        }
                    )

    return blockers, warnings


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate Meeting Intelligence dual-track Markdown outputs for leakage and evidence grounding.",
        epilog=(
            "Examples:\n"
            "  python3 scripts/validate_output.py --public minutes-public.md --private intel-private.md\n"
            "  python3 scripts/validate_output.py --public minutes-public.md --private intel-private.md --lens client\n"
            "  python3 scripts/validate_output.py --public minutes-public.md --allow-term 'confidence: high'\n\n"
            "Exit codes: 0=passed, 1=input/argument error, 2=blocking validation failure."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--public", default="", help="Path to Track A Public Minutes Markdown file")
    parser.add_argument("--private", default="", help="Path to Track B Private Intelligence Brief Markdown file")
    parser.add_argument(
        "--lens",
        choices=("default", "review", "alignment", "client", "other"),
        default="default",
        help="Meeting lens for extra Track A safety checks (use 'client' for commercial calls)",
    )
    parser.add_argument(
        "--absent",
        default="",
        help="Comma-separated absent/silent attendees (flags confirmed actions assigned to absent people)",
    )
    parser.add_argument(
        "--allow-term",
        action="append",
        default=[],
        help="Repeatable whitelist for verbatim meeting domain terms that would otherwise trigger leakage checks",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if not args.public and not args.private:
        print("Error: specify at least one of --public or --private. Run with --help for usage.", file=sys.stderr)
        return 1

    all_blockers: list[dict[str, Any]] = []
    all_warnings: list[dict[str, Any]] = []
    explicit_absent = {n.strip() for n in re.split(r"[,，;；]", args.absent) if n.strip()}
    allow_terms = set(args.allow_term)

    if args.public:
        p = Path(args.public)
        if not p.exists():
            print(f"Error: public file not found: {p}", file=sys.stderr)
            return 1
        b, w = validate_public(
            p.read_text(encoding="utf-8", errors="replace"),
            lens=args.lens,
            allow_terms=allow_terms,
            absent_attendees=explicit_absent,
        )
        all_blockers.extend(b)
        all_warnings.extend(w)

    if args.private:
        p = Path(args.private)
        if not p.exists():
            print(f"Error: private file not found: {p}", file=sys.stderr)
            return 1
        b, w = validate_private(
            p.read_text(encoding="utf-8", errors="replace"),
            allow_terms=allow_terms,
        )
        all_blockers.extend(b)
        all_warnings.extend(w)

    passed = len(all_blockers) == 0
    report = {
        "schema_version": "1.0",
        "passed": passed,
        "blocking_count": len(all_blockers),
        "warning_count": len(all_warnings),
        "blocking_errors": all_blockers,
        "warnings": all_warnings,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(
        f"Validation {'PASSED' if passed else 'FAILED'}: {len(all_blockers)} blocker(s), {len(all_warnings)} warning(s).",
        file=sys.stderr,
    )
    return 0 if passed else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
