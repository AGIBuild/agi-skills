---
name: meeting-intelligence
description: "Convert meeting transcripts (VTT/SRT, Teams, Zoom, Lark/Feishu, DingTalk, or raw notes in any language) into two separated deliverables: shareable Public Minutes and an eyes-only Private Intelligence & Subtext Brief covering core goals, topic-by-speaker viewpoints, explicit vs. latent intent, evidence-backed subtext, deterministic speaker stats, pseudo-commitments, and follow-up probes. Use when summarizing meetings, extracting decisions/actions, reading between the lines, spotting pushback or hidden objections, fusing rough notes with transcripts, or tracking cross-meeting commitments — including implicit asks like 'what signals came out of that call?' or 'who is actually blocking this?'. Do NOT use for article/PDF summaries, audio ASR, agenda drafting, verbatim translation, or email polishing."
metadata:
  short-description: Dual-track meeting minutes + grounded subtext & intent intelligence
---

# Meeting Intelligence

Turn raw meeting transcripts (plus optional calendar context, chat threads, personal notes, and prior minutes) into chief-of-staff grade intelligence: **what was decided, what each stakeholder explicitly wants, what latent signals surfaced, which commitments are real vs. hollow, and what to do next.**

Built on an **Agent-Native split**: one thin, language-agnostic script handles protocol parsing, exact arithmetic, and long-meeting chunking; the model owns all semantic, pragmatic, multilingual, and audience-judgment work.

## Outcome Contracts (Non-Negotiable)

Enforce these five contracts on every run:

1. **Physical Dual-Track Isolation (Zero Leakage):** Always separate **Track A (Public / Shareable Minutes)** from **Track B (Private / Eyes-Only Intelligence Brief)** into distinct blocks and distinct files. Track A must pass a strict **Audience Test**: safe to forward verbatim to every attendee, absent invitee, or client with zero subtext speculation, office-politics framing, confidence tags, or internal deal labels.
2. **Epistemic Evidence Ladder (Anti-Hallucination):** Never invent psychological motives. Every L3 latent-intent / subtext claim in Track B must include all four elements: **inference + verbatim anchor (`[T# 00:00]` or `[Chat]` + short original quote) + confidence (`High`/`Medium`/`Low`, localized to the output language) + benign alternative (Steelman check)**.
3. **Deterministic Arithmetic First:** Use `scripts/transcript_stats.py` (Python 3 stdlib only, language-agnostic across any script) for speaker talk shares, durations, turn counts, longest monologues, and silence alerts. Never eyeball percentages or replace computed numbers with `—`.
4. **Hard-Commitment Discipline & Source-Language Default:**
   - Write in the transcript's dominant source language unless the user explicitly specifies another language; localize headings cleanly into that single language (no bilingual slash headers). Preserve short verbatim quotes in their original language and mark obvious ASR typos transparently (e.g., `"right [write] explicitly"`).
   - A `Confirmed` Action requires a **single named attending Owner + observable Deliverable + concrete `YYYY-MM-DD` Due Date**. Classify anything missing these — including tasks assigned to **absent** invitees or vague timelines (`starting ...`, `direction`, `early next year`, `TBD`) — as `Unconfirmed`.
5. **Output Hygiene & Safe Storage:** Final output files are for human readers. **NEVER** mention internal script names, `scripts/`, temp JSON files, CLI commands, or transcript preprocessing/repair steps inside either output file. Never write outputs or temp files inside this skill's directory.

## Workflow

Stay in the user's current working directory so relative `<transcript_path>` arguments resolve cleanly, and invoke `<skill_dir>/scripts/transcript_stats.py` via `python3`.

### Step 1: Collect Inputs & Check Audio Boundary

Identify all supplied sources and preserve source attribution:
- **Primary transcript**: `.vtt`, `.srt`, `.txt`, `.md`, or pasted text (any language).
- **Optional Multi-Source Context**: Calendar invite (`[Calendar]` — scheduled duration & invited roster), meeting/post-meeting chat (`[Chat]`), Granola-style rough personal notes (`[User Note]` — answer upfront in Track B), user role/goal (User POV), prior minutes/action tracker, or speaker alias map.
- **Scope**: Default to **Track A + Track B**. If the user explicitly asks for Public Minutes only, skip Track B references and template.

> **Audio boundary**: If only raw audio/video (`.mp3`, `.wav`, `.mp4`, `.m4a`) is provided without a transcript, ask the user to transcribe it first (or run an available local ASR tool) before continuing.

### Step 2: Parse & Compute Deterministic Speaker Stats

Run the single language-agnostic stats script (handles blank-line-free Teams VTT, UUID cue IDs, consecutive caption merging via default auto-merge / `--no-merge`, and Unicode-aware speech volume):

```bash
python3 "<skill_dir>/scripts/transcript_stats.py" "<transcript_path>" \
  --roster "<comma_separated_attendees_if_known>" \
  --output "/tmp/mi-stats.json" \
  --summary-only
```

For pasted text, pass `--stdin`. Inspect:
- `has_speaker_labels`, `has_timestamps`, `duration_formatted`, and `quality_warnings`
- `stats_markdown_table` (paste directly into Track B, localizing column headers if the output language is non-English)
- `silence_alerts`, `chunk_silent_speakers`, `disengagement_alerts`, and `rapid_exchange_hotspots`
- `recommended_map_reduce` and `chunks` — for long meetings, extract one chunk at a time via:
  ```bash
  python3 "<skill_dir>/scripts/transcript_stats.py" "/tmp/mi-stats.json" --chunk <id>
  ```

### Step 3: Load Only the Needed References

Load references strictly on demand (one level deep):

- **Load when drafting Track B**: [references/subtext-playbook.md](references/subtext-playbook.md) — L1–L4 evidence ladder, 7 pragmatic signal dimensions (apply across any language), confidence calibration, anti-politics counterexamples, and L4 probe patterns.
- **Load ONLY the 1 matching meeting lens** (+ at most 1 secondary lens if clearly hybrid):
  - Product / Technical / Architecture Review → [references/lens-review.md](references/lens-review.md)
  - Cross-Functional Alignment / Resource Negotiation → [references/lens-alignment.md](references/lens-alignment.md)
  - Client / Sales / Commercial Negotiation → [references/lens-client.md](references/lens-client.md)
  - 1-on-1 / Postmortem / Recurring Sync → [references/lens-other.md](references/lens-other.md)
- **Load ONLY when prior minutes/actions are supplied**: [references/cross-meeting-diff.md](references/cross-meeting-diff.md).

### Step 4: Synthesize Dual-Track Deliverables

Use [assets/template-public-minutes.md](assets/template-public-minutes.md) (Track A) and [assets/template-private-intel.md](assets/template-private-intel.md) (Track B) as structural guides.

- **Core Goal Audit**: Stated agenda vs. real underlying stakes, alignment vs. pseudo-alignment, and the elephant in the room.
- **Topic × Speaker Matrix**: Cover every major topic (`[T#–T#]`) with stance, L1 surface point, L2 explicit intent, L3 latent intent (full 4-tuple), and silent stakeholders. If the user attended with low airtime, add a brief **User POV Check** instead of forcing yourself into the subtext matrix.
- **Action Split**: Put hard commitments (`Confirmed`) and unclosed promises (`Unconfirmed`) cleanly in Track A with `[T# 00:00]` / `[Chat]` refs; dissect pseudo-commitments and handoff fragilities in Track B without duplicating Track A's neutral tables.
- **Graceful Degradation**: If `has_speaker_labels: false`, never invent speaker names — group by topic/viewpoint clusters and cap all L3 confidence at `Low`. For long meetings (`recommended_map_reduce: true`), summarize per chunk first, then synthesize cross-chunk contradictions globally.

### Step 5: Semantic Pre-Delivery Audit + Minimal Hygiene Gate

Save outputs to the user's workspace (`<meeting-slug>-minutes-public.md` and `<meeting-slug>-intel-private.md`; for chat-only requests, stage in `/tmp/` and delete after checking). Before delivering, perform a strict **4-part audit** (for high-stakes executive or client calls, run this audit via a fresh-context Critic subagent when available):

1. **Track A Audience Test**: If you forwarded Track A right now to every attendee, every absent invitee, and (for commercial calls) the client's CFO, would any phrase leak internal judgment, commercial strategy, or assign a `Confirmed` task to someone who was absent or lacked a concrete `YYYY-MM-DD` date? Fix every violation.
2. **Track B Evidence Test**: Does every L3 subtext claim cite a real `[T# 00:00]` / `[Chat]` anchor, calibrated confidence, and a genuine (non-perfunctory) benign alternative? Are all computed speaker metrics populated?
3. **Action Consistency Test**: Does every `Confirmed` Action have a single attending Owner, observable Deliverable, and concrete due date?
4. **Mechanical Hygiene Check**: Run the minimal file/tooling check and delete temporary JSON files:
   ```bash
   python3 "<skill_dir>/scripts/transcript_stats.py" --check-hygiene \
     "<out_dir>/<meeting-slug>-minutes-public.md" \
     "<out_dir>/<meeting-slug>-intel-private.md"
   ```
   Fix any exit-code-`2` issue before delivering, then remove `/tmp/mi-stats.json`.

### Step 6: Deliver Clearly

Present a concise executive summary upfront in chat, clearly separated Track A and Track B sections (or highlights + links for long calls), and confirm the two distinct file paths on disk.

## Gotchas

- **Do not over-interpret normal technical skepticism**: Tough failure-mode questions in a review usually protect reliability, not signal hostility. Always steelman the benign explanation first.
- **Do not confuse talk volume with authority**: The quietest executive in the room often holds final veto power.
- **Keep Track A and Track B razor-sharp**: Track A is a neutral operational record; Track B is strategic decision support.
