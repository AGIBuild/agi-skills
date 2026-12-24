---
name: meeting-intelligence
description: "Convert meeting transcripts (VTT/SRT, Teams, Zoom, Lark/Feishu, DingTalk, meeting or chat-thread links, or raw notes in any language) into two separated deliverables: shareable Public Minutes and an eyes-only Private Intelligence & Subtext Brief covering core goals, topic-by-speaker viewpoints, explicit vs. latent intent, evidence-backed subtext, deterministic speaker stats, pseudo-commitments, and follow-up probes. Use when summarizing meetings, extracting decisions/actions, reading between the lines, spotting pushback or hidden objections, fusing rough notes with transcripts, or tracking cross-meeting commitments — including implicit asks like 'what signals came out of that call?' or 'who is actually blocking this?'. Do NOT use for article/PDF summaries, audio ASR, agenda drafting, verbatim translation, or email polishing."
metadata:
  short-description: Dual-track meeting minutes + grounded subtext & intent intelligence
---

# Meeting Intelligence

Turn raw meeting transcripts (plus optional calendar context, chat threads, personal notes, and prior minutes) into chief-of-staff grade intelligence: **what was decided, what each stakeholder explicitly wants, what latent signals surfaced, which commitments are real vs. hollow, and what to do next.**

Built on an **Agent-Native split**: one thin, language-agnostic script handles protocol parsing, exact arithmetic, and long-meeting chunking; the model owns all semantic, pragmatic, multilingual, and audience-judgment work.

## Outcome Contracts (Non-Negotiable)

Enforce these six contracts on every run:

1. **Physical Dual-Track Isolation (Zero Leakage):** Always separate **Track A (Public / Shareable Minutes)** from **Track B (Private / Eyes-Only Intelligence Brief)** into distinct blocks and distinct files. Track A must pass a strict **Audience Test**: safe to forward verbatim to every attendee, absent invitee, or client with zero subtext speculation, office-politics framing, confidence tags, or internal deal labels.
2. **Epistemic Evidence Ladder (Anti-Hallucination):** Never invent psychological motives. every L3 latent-intent / subtext claim in Track B must include all four elements: **inference + verbatim anchor (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]` + short original quote) + confidence (`High`/`Medium`/`Low`, localized to the output language) + benign alternative (Steelman check)**.
3. **Deterministic Arithmetic First:** Use `scripts/transcript_stats.py` (Python 3 stdlib only, language-agnostic across any script) for speaker talk shares, durations, turn counts, longest monologues, and silence alerts. Never eyeball percentages or replace computed numbers with `—`.
4. **Output Language Follows the Request:**
   - An explicit language instruction wins (including per-track choices).
   - Otherwise write the chat reply **and both files** in the language of the user's request (Chinese request → Chinese; English request → English; any other language likewise). Judge by the user's own words, not the skill name, links, paths, or pasted transcript.
   - Only when there is no natural-language request (bare command + file/link) use the transcript's dominant language.
   - Localize all headings, table headers, and labels into that single language (no bilingual slash headers). Keep verbatim quotes in their original language (add a brief gloss if it differs) and mark obvious ASR typos (e.g., `"right [write] explicitly"`).
5. **Hard-Commitment Discipline:** A `Confirmed` Action requires a **single named attending Owner + observable Deliverable + concrete `YYYY-MM-DD` Due Date**. Classify anything missing these — including tasks assigned to **absent** invitees or vague timelines (`starting ...`, `direction`, `early next year`, `TBD`) — as `Unconfirmed`.
6. **Output Hygiene & Safe Storage:** Final output files are for human readers. **NEVER** mention internal script names, `scripts/`, temp JSON files, CLI commands, or transcript preprocessing/repair steps inside either output file. Never write outputs or temp files inside this skill's directory.

## Workflow

Stay in the user's current working directory so relative `<transcript_path>` arguments resolve cleanly, and invoke `<skill_dir>/scripts/transcript_stats.py` via `python3`. Put every downloaded or intermediate file in one per-run directory: `mktemp -d /tmp/mi-XXXXXX` (`<run_dir>` below).

**Corrections are full refreshes.** When a later turn adds a missed source or corrects a fact, re-run Steps 2–5 over the complete source set and update both saved files in place. A chat-only patch that leaves stale files on disk is a failure.

### Step 1: Discover All Sources & Check Audio Boundary

A meeting link or thread is a **container**, not a single source. It may hold (a) recording/live transcript(s), (b) a calendar invite (scheduled time, required vs. optional roster), and (c) in-meeting and post-meeting chat. With a collaboration connector, check all three before drafting.

- Never state that a recording or transcript does not exist unless you queried for it and got an empty result; otherwise report it as *not checked* or *no access*.
- If chat refers to a live discussion (recap, "as discussed", follow-ups) but no transcript was retrieved, look it up via the meeting/calendar entry. If still unavailable, mark both tracks **Partial input** at the top and do not label people who did not post in chat as silent or absent.

Preserve source attribution:
- **Primary transcript**: `.vtt`, `.srt`, `.txt`, `.md`, connector exports, or pasted text (any language).
- **Optional Multi-Source Context**: Calendar invite (`[Calendar]`), chat (`[Chat]`), Granola-style rough personal notes (`[User Note]` — answer upfront in Track B), user role/goal (User POV), prior minutes/action tracker, or speaker alias map.
- **Scope**: Default to **Track A + Track B**. If the user explicitly asks for Public Minutes only, skip Track B references and template.

> **Audio boundary**: If only raw audio/video (`.mp3`, `.wav`, `.mp4`, `.m4a`) is provided without a transcript, ask the user to transcribe it first (or run an available local ASR tool) before continuing.

### Step 2: Parse & Compute Deterministic Speaker Stats

Run the stats script on the **synchronous transcript(s) only** (never mix async chat into talk share). It handles Teams/connector export quirks, drops duplicate exports of the same transcript, and concatenates distinct segments:

```bash
python3 "<skill_dir>/scripts/transcript_stats.py" "<transcript_path>" ["<more_segments>" ...] \
  --roster "<required_attendees_if_known>" \
  --optional-roster "<optional_or_cc_attendees>" \
  --output "<run_dir>/stats.json" \
  --summary-only
```

For pasted text, pass `--stdin`. Exit code `1` means the input could not be parsed faithfully — fix the source; never proceed on a partial parse. Inspect:
- `has_speaker_labels`, `has_timestamps`, `duration_formatted`, `deduplicated_sources`, and `quality_warnings`
- `stats_markdown_table` (paste directly into Track B, localized to the output language; never estimate or retype shares from memory)
- `silence_alerts`, `optional_silent` (not a risk signal by itself), `chunk_silent_speakers`, `disengagement_alerts`, and `rapid_exchange_hotspots` (leads to read, not proof of tension)
- `recommended_map_reduce` and `chunks` — for long meetings, extract one chunk at a time via:
  ```bash
  python3 "<skill_dir>/scripts/transcript_stats.py" "<run_dir>/stats.json" --chunk <id>
  ```

### Step 3: Load Only the Needed References

Load references strictly on demand (one level deep):

- **Load when drafting Track B**: [references/subtext-playbook.md](references/subtext-playbook.md) — L1–L4 evidence ladder, 7 pragmatic signal dimensions (apply across any language), confidence calibration, anti-politics counterexamples, and L4 probe patterns.
- **Load ONLY the 1 matching meeting lens** (+ at most 1 secondary lens if clearly hybrid), and add its *Lens-Specific Output Additions* to the templates:
  - Product / Technical / Architecture Review → [references/lens-review.md](references/lens-review.md)
  - Cross-Functional Alignment / Resource Negotiation → [references/lens-alignment.md](references/lens-alignment.md)
  - Client / Sales / Commercial Negotiation → [references/lens-client.md](references/lens-client.md)
  - 1-on-1 / Postmortem / Recurring Sync → [references/lens-other.md](references/lens-other.md)
- **Load ONLY when prior minutes/actions are supplied, or a live meeting is followed by async chat/follow-ups**: [references/cross-meeting-diff.md](references/cross-meeting-diff.md).

### Step 4: Synthesize Dual-Track Deliverables

Use [assets/template-public-minutes.md](assets/template-public-minutes.md) (Track A) and [assets/template-private-intel.md](assets/template-private-intel.md) (Track B) as structural guides.

- **Core Goal Audit**: Stated agenda vs. real underlying stakes, alignment vs. pseudo-alignment, and the elephant in the room.
- **Topic × Speaker Matrix**: Cover every major topic (`[T#–T#]`) with stance, L1 surface point, L2 explicit intent, L3 latent intent (full 4-tuple), and silent stakeholders. If the user attended with low airtime, add a brief **User POV Check** instead of forcing yourself into the subtext matrix.
- **Action Split**: Put hard commitments (`Confirmed`) and unclosed promises (`Unconfirmed`) cleanly in Track A with `[T# 00:00]` / `[Chat YYYY-MM-DD HH:MM]` refs; dissect pseudo-commitments and handoff fragilities in Track B without duplicating Track A's neutral tables.
- **Reality Anchoring**: When follow-ups happen after the call, report the current state, not just the meeting: what was agreed → what changed later (mark superseded decisions) → what is still open now.
- **Graceful Degradation**: If `has_speaker_labels: false`, never invent speaker names — group by topic/viewpoint clusters and cap all L3 confidence at `Low`. For long meetings (`recommended_map_reduce: true`), summarize per chunk first, then synthesize cross-chunk contradictions globally.

### Step 5: Semantic Pre-Delivery Audit + Minimal Hygiene Gate

Save outputs to the user's workspace (`<meeting-slug>-minutes-public.md` and `<meeting-slug>-intel-private.md`; for chat-only requests, stage in `<run_dir>`). Before delivering, perform a strict **4-part audit** (for high-stakes executive or client calls, run this audit via a fresh-context Critic subagent when available):

1. **Track A Test**: Safe to forward to every attendee, absent invitee, and (for commercial calls) the client's CFO? Is the output language right? Are all dates, including parenthetical targets, on or after the meeting date (check year rollover for Nov–Jan)? Do topics cover the whole meeting with no silently skipped middle section?
2. **Track B Test**: Every L3 claim has a locatable anchor (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]`, never a bare `[Chat]`), calibrated confidence, and a genuine benign alternative; computed speaker metrics are populated; lens additions are present; L4 probes target other people, not the user; optional/CC silence is not escalated.
3. **Action Consistency Test**: Does every `Confirmed` Action have a single attending Owner, observable Deliverable, and concrete due date?
4. **Mechanical Hygiene Check**: Run the check, fix any exit-code-`2` issue, then delete `<run_dir>`:
   ```bash
   python3 "<skill_dir>/scripts/transcript_stats.py" --check-hygiene \
     "<out_dir>/<meeting-slug>-minutes-public.md" \
     "<out_dir>/<meeting-slug>-intel-private.md"
   ```

### Step 6: Deliver Clearly

Present a concise executive summary upfront in chat, clearly separated Track A and Track B sections (or highlights + links for long calls), and confirm the two distinct file paths on disk. If Track A's language differs from the meeting's spoken language, say so and offer a meeting-language version before it is forwarded.

## Gotchas

- **Do not over-interpret normal technical skepticism**: Tough failure-mode questions in a review usually protect reliability, not signal hostility. Always steelman the benign explanation first.
- **Do not confuse talk volume with authority**: The quietest executive in the room often holds final veto power.
- **Keep Track A and Track B razor-sharp**: Track A is a neutral operational record; Track B is strategic decision support.
