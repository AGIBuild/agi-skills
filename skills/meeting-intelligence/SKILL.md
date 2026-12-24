---
name: meeting-intelligence
description: "Convert meeting transcripts (VTT/SRT, Teams/Zoom, Feishu/DingTalk, or raw notes) into separated Public Minutes and an eyes-only Private Intelligence & Subtext Brief covering core goals, topic-by-speaker viewpoints, explicit vs. latent intent, evidence-backed subtext, speaker dynamics, pseudo-commitments, and follow-up probes. Use when summarizing meetings, extracting actions, reading between the lines, spotting pushback or hidden objections, fusing rough notes with transcripts, or tracking cross-meeting commitments — including implicit asks like '帮我听听刚才的会释放了什么信号' or 'who is blocking this?'. Do NOT use for article/PDF summaries, audio ASR, agenda drafting, verbatim translation, or email polishing."
metadata:
  short-description: Dual-track meeting minutes + grounded subtext & intent intelligence
---

# Meeting Intelligence

Turn raw meeting transcripts (plus optional personal notes and prior minutes) into chief-of-staff grade intelligence: **what was decided, what each stakeholder explicitly wants, what latent signals surfaced, which actions are real vs. hollow, and what to do next.**

## Required Invariants

Enforce these six invariants on every run:

1. **Dual-Track Audience Isolation (Zero Leakage):** Always separate **Track A (Public / Shareable Minutes)** from **Track B (Private / Eyes-Only Intelligence Brief)**. Track A must contain **zero** subtext speculation, office-politics language, confidence ratings, or verification probes so it can be pasted straight into team channels or client emails.
2. **Evidence-Grounded Subtext Only (Anti-Hallucination):** Never do baseless mind-reading. Every L3 latent-intent / subtext claim in Track B must include all four elements: **inference + verbatim anchor (`[T# 00:00]` or `[Chat]` + short original quote) + confidence (`High`/`Medium`/`Low` or `高`/`中`/`低`) + benign alternative (Steelman check)**.
3. **Deterministic Dynamics Before Qualitative Inference:** Run `parse_transcript.py` and `analyze_dynamics.py` (Python 3 stdlib only, zero external packages) to compute speaker talk ratios, monologues, question rates, silence alerts, and signal phrase hits. Never eyeball percentages or leave computed columns as `—`.
4. **Source-Language Default + Original-Language Anchors:** Write both tracks in the transcript's dominant source language (`dominant_language`) unless the user explicitly specifies another output language. Preserve short verbatim quotes in their original language, and annotate obvious ASR typos transparently (e.g., `「right [write] explicitly」`).
5. **Anti-Fluff Action Discipline & Safe Storage:** A `Confirmed` Action requires a **single named attending Owner + observable Deliverable + concrete `YYYY-MM-DD` Due Date**. Classify anything missing these elements — including tasks assigned to **absent** invitees or vague dates (`起 / 方向 / early next year / TBD`) — as **Unconfirmed / 待确认**. Never write outputs or temp files inside this skill's directory.
6. **Output Hygiene (Zero Internal Script/Tooling Mentions):** Final output files (both Track A and Track B) are human-facing deliverables. **NEVER** mention internal helper script names (`parse_transcript.py`, `analyze_dynamics.py`, `validate_output.py`), `scripts/`, temp JSON files, CLI commands, or transcript preprocessing/repair steps anywhere inside the generated Markdown files.

## Workflow

Stay in the user's current working directory so relative `<transcript_path>` arguments resolve cleanly, and invoke scripts via this skill's directory path (`<skill_dir>/scripts/...`) using `python3`.

### Step 1: Collect Inputs & Handle Audio Boundary

Identify what the user supplied:
- **Primary input**: Transcript file (`.vtt`, `.srt`, `.txt`, `.md`) or pasted transcript text.
- **Optional Multi-Source Inputs** (attribute cleanly using explicit source tags):
  - **Calendar invite metadata** (`[Calendar]`): scheduled duration (to detect overruns) and invited roster (to detect silent/absent stakeholders).
  - **Meeting / post-meeting chat messages** (`[Chat]`): Teams/Zoom/Feishu chat links, `@mentions`, or follow-up threads.
  - **Granola-style personal notes** (`[User Note]`): user's rough in-meeting notes or questions (highest-priority focus items in Track B).
- **Optional User POV**: User's role and goal in the meeting (tailors Track B's L4 strategy and User POV Check).
- **Optional Cross-Meeting Context**: Prior minutes or open action tracker (triggers Step 3 delta reference).
- **Optional Alias Map**: Speaker renames (`Speaker 1` → `Alice`).
- **Requested Scope**: Default to **both Track A + Track B**. If the user explicitly requests only Public Minutes (Track A), skip Track B references and template.

> **Boundary check**: If the user provides only raw audio/video (`.mp3`, `.wav`, `.mp4`, `.m4a`) with no transcript, do not pretend to listen to it. Ask them to transcribe it first (or invoke an available local transcription tool) and then feed the resulting transcript into this workflow.

### Step 2: Parse Transcript & Compute Deterministic Dynamics

Run both scripts to normalize the transcript (Teams/Zoom VTT cues without blank lines and consecutive caption cues are handled automatically; pass `--no-merge` to disable merging) and generate both JSON metrics and a ready-to-paste Markdown dynamics table:

```bash
python3 "<skill_dir>/scripts/parse_transcript.py" "<transcript_path>" \
  --roster "<comma_separated_attendees_if_known>" \
  --output "/tmp/mi-parsed.json" \
  --summary-only

python3 "<skill_dir>/scripts/analyze_dynamics.py" "/tmp/mi-parsed.json" \
  --output "/tmp/mi-dynamics.json" \
  --markdown
```

For pasted transcript text, pass `--stdin` instead of `<transcript_path>`. Inspect the compact summary, the printed dynamics table, and `/tmp/mi-dynamics.json`:
- `dominant_language`, `has_speaker_labels`, `has_timestamps`, and `quality_warnings`
- `recommended_map_reduce` and `chunks` (for 2+ hour meetings, pull one chunk at a time with `python3 "<skill_dir>/scripts/parse_transcript.py" "/tmp/mi-parsed.json" --chunk <id>`)
- `dynamics_markdown_table`, `speaker_metrics`, `silence_alerts`, `chunk_silent_speakers`, `disengagement_alerts`, `rapid_exchange_hotspots`, and `signal_hits`

### Step 3: Load Only the Needed Reference Playbooks

Load references strictly on demand (one level deep — never bulk-read unused lenses):

- **Load when drafting Track B**: [references/subtext-playbook.md](references/subtext-playbook.md) — L1–L4 evidence ladder, 7 pragmatic signal categories, confidence rubric, anti-politics counterexamples, and L4 probe phrasing.
- **Load ONLY the 1 matching meeting lens** (+ at most 1 secondary lens if a meeting clearly spans two types):
  - Product / Technical / Architecture Review → [references/lens-review.md](references/lens-review.md)
  - Cross-Functional Alignment / Resource Negotiation → [references/lens-alignment.md](references/lens-alignment.md)
  - Client / Sales / Commercial Negotiation → [references/lens-client.md](references/lens-client.md)
  - 1-on-1 / Postmortem / Recurring Sync → [references/lens-other.md](references/lens-other.md)
- **Load ONLY when prior minutes/actions are supplied**: [references/cross-meeting-diff.md](references/cross-meeting-diff.md) for Commitment Fulfillment Audit, Stance Drift, and Spinning Topics.

### Step 4: Analyze & Draft Dual-Track Deliverables

Load only the template(s) needed for the requested track(s): [assets/template-public-minutes.md](assets/template-public-minutes.md) (Track A) and [assets/template-private-intel.md](assets/template-private-intel.md) (Track B).

**Analysis Checklist:**
- [ ] **Core Goal Audit**: Compare stated agenda vs. real underlying stakes; state whether the meeting achieved its true objective or produced polite pseudo-alignment.
- [ ] **Granola Note Fusion (if user notes provided)**: Answer every question/note the user jotted down upfront in Track B with exact transcript evidence.
- [ ] **Topic × Speaker Matrix**: Cover every major topic (`[T#–T#]`) in Track B's Markdown table — speaker, stance, surface point (L1), explicit intent (L2), latent intent/subtext (L3 with 4-tuple), and key stakeholders flagged in `silence_alerts` / `chunk_silent_speakers`.
- [ ] **Anti-Fluff Action Split**: Put verified hard commitments in Track A's Action table (`Confirmed`); flag vague promises (`回头看 / try to / circle back / 大家一起`) as `Unconfirmed` in Track A and dissect them in Track B's Pseudo-Commitments table.
- [ ] **L4 Verification Probes**: Write 2–5 prioritized, non-confrontational follow-up probes tailored to the user's POV (who to contact within 24–48h, exact wording, and what response confirms vs. refutes the risk).

**Graceful Degradation Rules:**
- **No speaker labels (`has_speaker_labels: false`)**: Never invent speaker names. Degrade the Topic × Speaker table to **Topic / Viewpoint Clusters**, cap all L3 confidence at `Low / 低`, and state this limitation at the top of Track B.
- **Noisy ASR / heavy code-switching**: Normalize obvious entity typos transparently, quote raw text verbatim, and downgrade ambiguous inferences to `Low / 低`.
- **Long meetings (`recommended_map_reduce: true`)**: Extract each chunk sequentially via `parse_transcript.py /tmp/mi-parsed.json --chunk <id>`, summarize topics/stances/candidate actions per chunk, then synthesize global cross-chunk contradictions and final outputs so middle sections are never dropped.

### Step 5: Validate Before Delivering (Mandatory Gate)

Save outputs to the user's workspace (default naming: `<meeting-slug>-minutes-public.md` and `<meeting-slug>-intel-private.md`; if the user requested chat-only output, stage temporarily in `/tmp/` to validate and delete immediately after), then run the deterministic validation gate:

```bash
python3 "<skill_dir>/scripts/validate_output.py" \
  --public "<out_dir>/<meeting-slug>-minutes-public.md" \
  --private "<out_dir>/<meeting-slug>-intel-private.md" \
  --lens "<default|review|alignment|client|other>" \
  --absent "<comma_separated_absent_invitees_if_known>"
```

- Always pass `--lens client` on commercial/sales calls to enforce client-safe leakage screening (`Champion`, `Economic Buyer`, `silent blocker`, `happy ears`, margins).
- If a meeting legitimately discusses a verbatim domain term flagged by leakage checks (e.g. an ML review discussing `"confidence: high"`), pass `--allow-term "<exact term>"` rather than distorting factual content.
- Exit code `0`: Passed — proceed to delivery.
- Exit code `2`: Blocking failure (Track A leakage, internal script/tooling mentions in either track, confirmed actions with vague DDL or absent assignees, placeholder dashes in Track B dynamics table, missing Track B matrix, or ungrounded L3 rows). **Fix every blocking error and re-run `validate_output.py` until it exits `0`.**
- Delete temporary `/tmp/mi-parsed.json` and `/tmp/mi-dynamics.json` files (and any chat-only `/tmp/` staging files) after validation unless the user asked to keep raw JSON.

### Step 6: Deliver Clearly

1. **In chat**: Present a concise executive summary upfront, followed by clearly demarcated **Track A (Shareable Public Minutes)** and **Track B (Eyes-Only Private Intelligence Brief)** blocks (or concise highlights + links to the saved files when the meeting is long).
2. **On disk (default when in a workspace)**: Confirm the two separate file paths (`*-minutes-public.md` and `*-intel-private.md`) so the user can safely share Track A without risking accidental disclosure of Track B.

## Gotchas

- **Do not over-interpret normal technical skepticism**: An engineer asking tough failure-mode questions in a review is usually protecting reliability, not "sabotaging." Always verify with a Steelman benign alternative before assigning `Medium`/`High` political subtext.
- **Do not confuse talk volume with authority**: The quietest executive in the room often holds final veto power (`participation_tier: low` + short decisive turns near the end).
- **Do not let Track A become a watered-down copy of Track B**: Track A is an operational system of record for attendees; Track B is strategic decision support for the user. Keep their tone and audience boundaries razor-sharp.
