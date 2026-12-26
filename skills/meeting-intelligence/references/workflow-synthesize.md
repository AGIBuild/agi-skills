# Workflow D: Dual-Track Synthesis, Audit & Delivery

Use this workflow after completing one of the Intake Workflows (A, B, or C).

## 1. Lock Output Language First

- Write the **entire response** (executive summary, requested track(s), every heading, table header, confidence rating, and action status) in the locked **Target Output Language** determined in Step 0 of `SKILL.md` — honoring any explicit per-track language split requested by the user (e.g., Track A in English, Track B in Spanish).
- **Anti-Drift Rule**: Do NOT switch to English just because this skill, the templates, tool outputs, or the meeting transcript are in English. If the user wrote even 1–2 non-English prompt words (e.g., a single verb asking to summarize), keep 100% of prose and headings in that language (unless the user explicitly requested a different language for a specific track).
- Preserve short verbatim quotes inside evidence anchors in their original language (add a brief gloss in parentheses when different from the output language). Mark obvious ASR typos transparently (e.g., `"right [write] explicitly"`).

## 2. Epistemic Structure & Adaptive Layout for Requested Track(s)

Deliver both Track A and Track B by default, or only the narrower scope explicitly requested by the user (e.g., Public Minutes only, or a focused diagnostic answer).

**Contracts over rigid layout**: Hold every epistemic contract (strict Track A/B isolation, exact computed metrics when available, verifiable anchors, hard vs. unconfirmed actions, inline 4-tuples for every L3 claim), while **scaling depth and layout to signal density and delivery medium**:
- In **chat delivery** (default), prefer scannable per-topic/per-speaker structured blocks or compact tables over ultra-wide 9-column tables that wrap poorly in narrow chat panes; reserve the full multi-column matrix in `assets/template-private-intel.md` for saved file exports or wide formal documents.
- **Never manufacture subtext to fill a table**: If a meeting or async thread is genuinely straightforward and aligned, state explicitly *"No material subtext detected"* rather than padding Track B with speculative L3 rows.

### Track A — Shareable Public Minutes
- **Header**: Date (scheduled vs. actual duration if known), Participants (Spoke), Required Silent/Absent (only when the invite provides role metadata; otherwise label `Invited — Did Not Speak (role unspecified)`), Optional/CC Did Not Speak, Meeting Type, Core Objective & Status.
- **Executive Summary**: 3–5 strictly factual bullets.
- **Decisions**: Table or concise list with Scope/Boundary, Rationale, and locatable anchors (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]`). Explicitly mark any decision **superseded** by later follow-ups and cite both anchors. Verify every `[Chat YYYY-MM-DD]` anchor matches its true source message date (never drift back a year).
- **Topic Breakdown**: Continuous chronological coverage from start to finish — never silently drop a middle block of turns/messages.
- **Action Items**: `ID | Action | Owner | Deliverable | Due Date | Dependencies | Status | Ref`.
  - `Confirmed` requires **single attending Owner + observable Deliverable + concrete `YYYY-MM-DD` date (`>= meeting date`)**.
  - Anything missing any of these (absent assignee, multiple owners, vague/unanchored timeline) MUST be `Unconfirmed`. Resolve year rollover explicitly for Nov–Jan meetings.
- **Risks, Dependencies & Open Questions** + **Active Lens Track A Additions** (e.g., Cross-Team Handoff Table for Alignment Lens; Approved/Deferred Scope & Rollback Owners for Review Lens).

### Track B — Private Eyes-Only Intelligence Brief
- **Core Goal Audit**: Stated agenda vs. real underlying stakes, alignment vs. pseudo-alignment, and elephant in the room. Add a concise **User POV Check** (consistent second person) if the user had low/zero airtime or supplied rough `[User Note]` priorities.
- **Conversation Dynamics Snapshot**: Exact numbers rendered from `speaker_metrics` (never replace with `—`, never estimate from memory, never add meta-comments about tooling; if no shell runtime was available, state that exact ratios were not computed and keep observations qualitative). For explicitly requested chat-only runs, label as **Async Chat Activity**. Note tension or drop-off only where reading the turns supports it, and required-attendee silence only (never escalate optional/CC silence).
- **Topic × Speaker Stance & Intent**: Render as compact per-topic structured blocks in chat (or the formal matrix when exporting files). Every L3 claim MUST include its own inline 4-tuple: **Inference + Locatable Verbatim Anchor (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]`) + Calibrated Confidence + Genuine Benign Alternative (Steelman)**. Never pool generic benign alternatives at the bottom of the brief; if no material subtext surfaced, state so explicitly.
- **Pseudo-Commitments & Hidden Blockers**: Audit unclosed promises, absent-assignee traps, and handoff fragilities without duplicating Track A's neutral tables.
- **Active Lens Track B Additions** (e.g., Incentive & Friction Map / Authority Audit / Buying Committee & MEDDIC).
- **Prioritized L4 Verification Probes**: Target **other stakeholders** (self-reflection stays in User POV Check), drafted in **first person** (`I / my / we`, never referring to the user by third-person name), each with Timing, Goal, low-friction phrasing in the target language, and Watch For signal.
- **Cross-Meeting / Follow-Up Delta (Optional — always last section)** so section numbers stay contiguous when omitted.

## 3. Delivery Mode (Chat-First Default)

- **Default (No Disk Write)**: Deliver the requested track(s) directly in chat under clearly separated headers, preceded by a brief executive summary. Do **NOT** create files on disk unless the user explicitly asks to save/export files.
- **When File Saving Is Requested** (or during a correction turn updating previously saved files):
  - Write the requested deliverable file(s) in the user's workspace (by default `<meeting-slug>-minutes-public.md` and `<meeting-slug>-intel-private.md`).
  - Run `<skill_dir>/scripts/transcript_stats.py --check-hygiene <saved_file(s)>` and fix any exit-code-`2` issue before finishing.
  - Delete `<run_dir>` after checks pass.
- **Cross-Language Forwarding Note**: If Track A's output language differs from the meeting's spoken language, add one brief closing line offering a meeting-language version of Track A before forwarding.

## Final Recency Check (Read Immediately Before Generating Your Response)

- **STOP AND CHECK OUTPUT LANGUAGE NOW**: Look back at the user's original prompt words (even 1–2 non-English words) and any explicit per-track language override. Your very first sentence, every section heading, every table column header, and all prose MUST match the locked target language for each track — **translate every English heading above; NEVER copy English reference headings verbatim into a non-English section.**
- **STOP AND CHECK YEARS**: Confirm every `[Chat YYYY-MM-DD]` anchor matches its true source message date and every due/target date resolves cleanly against the real meeting date (including next year for Nov–Jan rollover), never drifting back to an outdated prior year.
