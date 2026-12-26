# Workflow D: Dual-Track Synthesis, Audit & Delivery

Use this workflow after completing one of the Intake Workflows (A, B, or C).

## 1. Lock Output Language First

- Write the **entire response** (executive summary, requested track(s), every heading, table header, confidence rating, and action status) in the locked **Target Output Language** determined in Step 0 of `SKILL.md` — honoring any explicit per-track language split requested by the user (e.g., Track A in English, Track B in Spanish).
- **Anti-Drift Rule**: Do NOT switch to English just because this skill, the templates, tool outputs, or the meeting transcript are in English. If the user wrote even 1–2 non-English prompt words (e.g., a single verb asking to summarize), keep 100% of prose and headings in that language (unless the user explicitly requested a different language for a specific track).
- Preserve short verbatim quotes inside evidence anchors in their original language (add a brief gloss in parentheses when different from the output language). Mark obvious ASR typos transparently (e.g., `"right [write] explicitly"`).

## 2. Deliverable Structure & Tone Split (Track A vs. Track B)

Deliver both Track A and Track B by default, or only the narrower scope explicitly requested by the user (e.g., Public Minutes only, or a focused diagnostic answer). If the user explicitly chose a **chat-only summary**, still apply the exact Track A structure (marked Chat-Only Scope, no call-level claims) and Track B structure below using `[Chat YYYY-MM-DD HH:MM]` anchors.

### Track A — Shareable Public Minutes (Strict Professional Template)
Always follow the clean, scannable layout in `assets/template-public-minutes.md` — **in both chat and saved files**. Never collapse Track A into messy walls of prose:
- **Structured Header**: Meeting title, Date (copy the exact `YYYY` year verbatim from tool data; note scheduled vs. actual duration), Participants (Spoke), Required — Did Not Speak (only when invite provides role metadata; otherwise `Invited — Did Not Speak (role unspecified)`), Optional / CC — Did Not Speak, Meeting Type, Core Objective & Status. **Never list anyone who actually spoke — or their duplicate/external email aliases — under any "Did Not Speak" line.**
- **1. Executive Summary**: 3–5 concise, strictly factual bullets.
- **2. Decisions**: Clean Markdown table (`# | Decision | Scope & Boundary | Basis | Status | Ref`) with locatable anchors (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]`). When a follow-up flipped or replaced an earlier call decision (e.g., changing how test questions are sourced), explicitly mark the original **Superseded** and cite both anchors.
- **3. Topic Breakdown**: Continuous chronological numbered topics from start to finish — never silently drop a middle block.
- **4. Action Items**: Clean Markdown table (`ID | Action | Owner | Deliverable | Due Date | Dependencies | Status | Ref`).
  - Use `Completed` when follow-up evidence confirms it is already done.
  - `Confirmed` requires **single attending Owner + observable Deliverable + concrete `YYYY-MM-DD` date (`>= meeting date`)**.
  - Anything missing any of these (absent assignee, multiple owners, vague/unanchored timeline) MUST be `Unconfirmed`. Resolve Nov–Jan rollover explicitly to `YYYY + 1`.
- **5. Risks, Dependencies & Open Questions** + **Active Lens Track A Additions** (e.g., Cross-Team Handoff Table for Alignment Lens; Approved/Deferred Scope & Rollback Owners for Review Lens).

### Track B — Private Eyes-Only Intelligence Brief (Clear Structure + Plain, Easy-to-Read Language)
Follow the clear numbered structure in `assets/template-private-intel.md`, written in **plain, direct, natural everyday language** — like a sharp chief-of-staff briefing you in person. Avoid robotic jargon, untranslated stray English labels, internal codes (`L1`/`L2`/`L3`/`Steelman`, `chunk 5`), or wide 9-column tables that break in chat:
- **1. Core Read (What's Really Going On)**: Stated agenda vs. real stakes, real alignment vs. surface agreement, elephant in the room, and a concise second-person **Your POV** note if you had low/zero airtime or supplied `[User Note]` priorities.
- **2. Participation Snapshot**: Clean compact table rendered from `speaker_metrics` (`Speaker | Turns | Talk Share | Longest Run | Note` — include all computed numbers; never replace with `—`, never estimate, and if no shell runtime was available, state that exact ratios were not computed and keep observations qualitative). Label explicitly chosen chat-only runs as **Async Chat Activity**. Note tension or drop-off only where reading the turns supports it, and required-attendee silence only (never escalate optional/CC silence).
- **3. Key Tensions & Subtext by Topic**: Use clean, scannable **per-topic structured blocks** (NOT a 9-column table). Keep every subtext claim grounded with its full 4-tuple expressed in natural, plain words localized to the target language: **What they said** → **What's really going on** → **Evidence (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]` + short quote) & Confidence** → **Other plausible explanation**. Never pool generic explanations at the bottom; if the meeting was straightforward with no meaningful subtext, say so plainly instead of padding.
- **4. Unclosed Commitments & Hidden Risks**: Plain-spoken audit of hollow promises, absent-assignee traps, and handoff fragilities without duplicating Track A's neutral tables. Include **Active Lens Track B Additions** (e.g., Incentive & Friction Map / Authority Audit / Buying Committee & MEDDIC) concisely.
- **5. What to Ask Next (24–48h)**: Prioritized, conversational **first-person** (`I / my / we`) questions targeting **other stakeholders** (ready to send in a real DM — never referring to the user by third-person name), each with Timing, Goal, plain wording, and What to Watch For.
- **6. Cross-Meeting / Follow-Up Delta (Optional — always last section)** so section numbers stay contiguous when omitted.

## 3. Multi-Session Delivery Layout (When Analyzing `>= 2` Distinct Sessions)

Never blend multiple distinct sessions (different dates, recurring standup occurrences, or separate channel meetings) into one shared participant header, one merged talk-share table, or one blended decisions/actions list:

- **Top Navigation Index (5–8 lines max)**: List each analyzed session by **explicit date/time + TZ + title**, duration, and a 1-line headline — zero blended conclusion tables.
- **Track A — Strictly Separated Per-Session Minutes**:
  - Give each session its own standalone block headed by its **explicit date + title** (`## YYYY-MM-DD — [Title]`, adding `HH:MM TZ` if two sessions occur on the same date — **never bare ordinals like "Session 1"**) with `### 1.`–`### 5.`, **that session's own actual speakers/absentees**, and date-prefixed turn anchors (`[YYYY-MM-DD T# 00:00]`).
  - Cross-reference earlier decisions/actions by explicit date + ID (e.g., `Supersedes 2026-12-21 D2`), so each session block can be copied and forwarded cleanly on its own.
  - Add one concise **Latest Settled State Index** table at the end of Track A **only** when decisions or actions changed across sessions (reference `Date + ID -> Current Status -> Replacing Anchor`; never rewrite full prose).
- **Track B — Per-Session Diagnostics + Unified Closing Delta**:
  - Present each session's **own Core Read**, **own Participation Snapshot** (from that session's isolated `stats.json`), and **own Key Tensions & Subtext** under explicit date headings (`## YYYY-MM-DD — [Title]`) using `[YYYY-MM-DD T# 00:00]` anchors.
  - After all per-session blocks, close with **one unified Cross-Session Delta** (Commitment Fulfillment Audit, Stance Drift & Spinning Topics from `references/cross-meeting-diff.md`) and **one consolidated 24–48h Next-Step Probes list** grounded in the latest post-series state (never emit N conflicting follow-up lists).
- **Single-Timezone Consistency**: Choose **one** explicit timezone (prefer the meeting's local TZ, otherwise `UTC`) and display every header time and `[Chat YYYY-MM-DD HH:MM TZ]` anchor in that same timezone.

## 4. Delivery Mode (Chat-First Default)

- **Default (No Disk Write)**: Deliver the requested track(s) directly in chat under clearly separated headers, preceded by a brief executive summary (or navigation index for `>= 2` sessions). Do **NOT** create files on disk unless the user explicitly asks to save/export files. **Still delete any temporary `/tmp/mi-*` directory before replying.**
- **When File Saving Is Requested** (or during a correction turn updating previously saved files):
  - For a single session, write `<meeting-slug>-minutes-public.md` and `<meeting-slug>-intel-private.md`.
  - For `>= 2` distinct sessions, write **separate per-session files** (`<YYYY-MM-DD>-<slug>-minutes-public.md` and `<YYYY-MM-DD>-<slug>-intel-private.md` per session) plus `<series-slug>-cross-meeting-delta.md` so each session's Track A is independently shareable and passes contiguous section-numbering checks.
  - Run `<skill_dir>/scripts/transcript_stats.py --check-hygiene <saved_file(s)>` and fix any exit-code-`2` issue before finishing.
  - Delete `<run_dir>` after checks pass.
- **Cross-Language Forwarding Note**: If Track A's output language differs from the meeting's spoken language, add one brief closing line offering a meeting-language version of Track A before forwarding.

## Final Recency Check (Read Immediately Before Generating Your Response)

- **STOP AND CHECK OUTPUT LANGUAGE NOW**: Look back at the user's original prompt words (even 1–2 non-English words) and any explicit per-track language override. Your very first sentence, every section heading, every table column header, and all prose MUST match the locked target language for each track — **translate every English heading above; NEVER copy English reference headings verbatim or leave stray English labels/internal `chunk N` mentions in a non-English response.**
- **STOP AND CHECK YEARS, TIMEZONES & ISOLATION**: Copy the exact `YYYY` year verbatim from calendar/chat tool timestamps (never shift it back a year from memory; resolve Nov–Jan deadlines to `YYYY + 1`). Verify every `[Chat YYYY-MM-DD HH:MM TZ]` uses the **same explicit timezone** as header times, every multi-session turn anchor carries its session date (`[YYYY-MM-DD T# 00:00]`), distinct sessions are never merged into one stats table, and no active speaker (or duplicate/external email alias of an active speaker) is listed under "Did Not Speak".
- **STOP AND CHECK CLEANUP**: Confirm every temporary `/tmp/mi-*` directory created in this run has been deleted before replying.
