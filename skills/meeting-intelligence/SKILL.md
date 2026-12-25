---
name: meeting-intelligence
description: "Analyze meeting transcripts, meeting links, or channel/chat threads (VTT/SRT, Teams, Zoom, Lark/Feishu, DingTalk, Slack, or raw notes in any language) into two separated outputs: shareable Public Minutes and an eyes-only Private Intelligence & Subtext Brief covering core goals, topic-by-speaker viewpoints, explicit vs. latent intent, evidence-backed subtext, deterministic speaker stats, pseudo-commitments, and follow-up probes. Use when summarizing meetings or channel discussions, extracting decisions/actions, reading between the lines, spotting pushback or hidden objections, fusing rough notes with transcripts, or tracking cross-meeting commitments — including implicit asks like 'what signals came out of that call?' or 'who is actually blocking this?'. Do NOT use for article/PDF summaries, audio ASR, agenda drafting, verbatim translation, or email polishing."
metadata:
  short-description: Modular dual-track meeting minutes + grounded subtext & intent intelligence
---

# Meeting Intelligence

Route every request through structured intake first, load only the matching workflow and domain references, and deliver chief-of-staff grade dual-track intelligence: **what was decided, what each stakeholder explicitly wants, what latent signals surfaced, which commitments are real vs. hollow, and what to do next.**

Built on an **Agent-Native split**: one thin, language-agnostic script (`scripts/transcript_stats.py`, Python 3 stdlib) handles protocol parsing, exact arithmetic, and long-meeting chunking; the model owns routing, discovery, pragmatics, multilingual rendering, and audience judgment.

## Step 0: Structured Intake & Language Lock (Do This First)

Before calling any tool, classify the request along four dimensions and hold them fixed for the entire run:

1. **Lock Target Output Language (Anti-Drift Priority #1):**
   - An explicit language instruction wins (including per-track choices).
   - Otherwise, **match the language of the user's own prompt words** — even 1–2 words in another language override everything else. Ignore `/meeting-intelligence`, URLs, file paths, this English skill text, English tool outputs, and English transcripts.
   - Fall back to the transcript's dominant language **only** when the user gave zero natural-language words (bare command + path/URL).
   - **Start Anchor (prevents drift across long tool chains):** Emit your first brief progress update **in the locked Target Output Language** before calling retrieval tools, and pass `--output-lang "<target language>"` when running `scripts/transcript_stats.py`. Never copy English headings from this skill or its references verbatim when the target language is non-English.
2. **Determine User Intent & Scope:**
   - Default: **Track A (Shareable Public Minutes) + Track B (Private Eyes-Only Brief)**.
   - Honor narrower asks (e.g., Public Minutes only, or a focused diagnostic question).
3. **Determine Delivery Mode (Chat-First Default):**
   - Default: **Deliver in chat only — do NOT write files to disk.**
   - Write `<meeting-slug>-minutes-public.md` and `<meeting-slug>-intel-private.md` **only** when the user asks to save/export files (or when a correction turn refreshes previously saved files in place).
4. **Classify Input Type → Load ONLY ONE Intake Workflow:**

| Input Class | Signals | Load This Workflow (One Level Deep) |
| :--- | :--- | :--- |
| **A. Local / Pasted Transcript** | `.vtt`, `.srt`, `.txt`, `.md` path(s) or pasted transcript/notes | [references/workflow-transcript.md](references/workflow-transcript.md) |
| **B. Meeting Link / Meeting Thread** | Meeting URL, calendar event link, or meeting-bound thread (e.g., Teams `19:meeting_...`, Zoom/Meet/Lark meeting link) | [references/workflow-meeting-link.md](references/workflow-meeting-link.md) |
| **C. Channel / Group-Chat Link** | Team channel URL (e.g., Teams `/l/channel/...`, Slack channel/thread, general group chat) | [references/workflow-channel-link.md](references/workflow-channel-link.md) |
| **D. Raw Audio / Video Only** | `.mp3`, `.wav`, `.mp4`, `.m4a` with no transcript | Stop and ask the user to transcribe first (or run an available local ASR tool). |

## Step 1: Execute the Matched Intake Workflow

Follow the single loaded intake workflow to gather complete sources (discovering calendar invites and live transcripts across connectors for links, never stopping at a chat-only API) and run `scripts/transcript_stats.py` where applicable.

**Correction turns are full refreshes:** If a later turn supplies a missed transcript or corrects a fact, re-run intake, stats, and synthesis over the full source set (and update any saved files in place if files were written earlier).

## Step 2: Load Synthesis + Only Needed Domain References

Load strictly on demand (every link is one level deep from this file):

- **Always for synthesis & delivery**: [references/workflow-synthesize.md](references/workflow-synthesize.md)
- **When drafting Track B**: [references/subtext-playbook.md](references/subtext-playbook.md) (L1–L4 ladder, 7 pragmatic dimensions, confidence rubric, Steelman counterexamples, L4 probes)
- **Load ONLY 1 matching meeting lens** (+ at most 1 secondary if clearly hybrid) and include its *Lens-Specific Output Additions*:
  - Product / Technical / Architecture Review → [references/lens-review.md](references/lens-review.md)
  - Cross-Functional Alignment / Resource Negotiation → [references/lens-alignment.md](references/lens-alignment.md)
  - Client / Sales / Commercial Negotiation → [references/lens-client.md](references/lens-client.md)
  - 1-on-1 / Postmortem / Recurring Sync → [references/lens-other.md](references/lens-other.md)
- **Only when prior minutes exist OR a live call has post-call async follow-up chat**: [references/cross-meeting-diff.md](references/cross-meeting-diff.md)
- **Canonical full templates** (load when exporting files or producing full formal minutes): [assets/template-public-minutes.md](assets/template-public-minutes.md) and [assets/template-private-intel.md](assets/template-private-intel.md)

## Non-Negotiable Contracts

1. **Language Lock**: Every heading, table header, label, and prose line matches the locked Target Output Language (no bilingual slash headers); short verbatim quotes stay in their original language.
2. **Dual-Track Isolation**: Track A must pass a strict **Audience Test** (safe to forward verbatim to every attendee, absent invitee, or client CFO — zero subtext, confidence tags, or internal framing). Track B is eyes-only.
3. **Grounded L3 Subtext (4-Tuple)**: Every L3 claim in Track B MUST pair inline: **inference + locatable anchor (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]` + quote) + calibrated confidence + genuine benign alternative (Steelman)**.
4. **Hard Commitments & Chronology**: `Confirmed` requires **single attending Owner + observable Deliverable + concrete `YYYY-MM-DD` date (`>= meeting date`)**; everything else (absent owner, vague timeline) is `Unconfirmed`. Anchor every `[Chat YYYY-MM-DD]` to its true source message date and resolve future deadlines explicitly against the real meeting date (including Nov–Jan year rollover; never drift back a year).
5. **Deterministic Arithmetic & Zero Tooling Leakage**: Use `scripts/transcript_stats.py` for stats (never eyeball); **never** mention script names, `scripts/`, temp paths, CLI commands, preprocessing steps, or meta-notes like "not a script" in outputs; never write temp files inside this skill's directory.

## Production Gotchas (Sanitized Anti-Patterns From Real Runs)

Avoid these recurring failure modes before acting:

| Anti-Pattern (Do NOT Do) | Failure Mode | Required Alternative |
| :--- | :--- | :--- |
| Stopping at the chat connector on a meeting/channel link | Misses a multi-hour live call and inverts speaker dominance and decisions | Always cross-query native Calendar and Enterprise Search for the live call |
| Trusting a calendar search's singular `transcriptUrl` or flat attendee list | Recording restarts leave a 1–2 min stub in `[0]` while the full call sits in `[1]`, and optional invitees get mislabeled `Required` | **Read the full calendar event document itself** to extract plural transcript URLs and explicit optional/RSVP roles |
| Treating Cloud Drive `.mp4` errors (`FILE_TOO_LARGE` / `isTranscriptionAllowed: false`) as "no transcript" or opening SSO video links in an unauthenticated browser | Falsely declares transcription off while a readable VTT sits on the calendar event, or stalls on corporate MFA | Exhaust full calendar-event & text-transcript sources first; never judge text availability from `.mp4` metadata |
| Synthesizing full Track A/B & L3 subtext from a `< 25%` opening stub | Produces confident, inverted conclusions from <5% of the conversation | Trigger the Coverage Sufficiency Stop Gate and ask the user before analyzing |
| Letting long English tool chains overwrite a 1–2 word non-English prompt (or copying English reference headings verbatim) | Delivers English output for a non-English request | Emit the first progress line in the locked language, pass `--output-lang`, and translate every heading |
| Mixing async chat into live talk share, leaving stale saved files after a correction turn, or leaking `02:??` / bare `[Chat]` / `"not a script"` | Distorts participation metrics, leaves contradictory artifacts, and breaks hygiene | Keep live call stats separate from async follow-ups, refresh saved files on corrections, and run `--check-hygiene` |

## Step 3: 4-Gate Pre-Delivery Check

Before responding (for high-stakes executive or client calls, run via a fresh-context Critic subagent when available):

1. **Language Gate (Blocking)**: Does your first sentence, every heading (translated — never copied verbatim from English references), and all body prose match the locked Target Output Language (honoring any explicit per-track language split)? If you drifted to English on a non-English prompt, rewrite completely before sending.
2. **Coverage & Discovery Gate (Blocking for Links)**: If a live call exists, did you expand the **full calendar event document** for plural transcript URLs and verify captured duration matches the scheduled/actual call (without misreading `.mp4` video metadata as proof of no transcript)? If the full text transcript is still missing or covers `< 25%` of the scheduled call, **STOP** — do not synthesize speculative Track A/B or L3 subtext; ask the user for access or the full transcript first.
3. **Structure, Evidence & Chronology Gate**: Are requested scope/tracks strictly isolated (with Track A audience-safe), continuously covering all topics, with active lens additions included, every `[Chat YYYY-MM-DD]` anchored to its true source date and every deadline verified against the meeting date (including Nov–Jan rollover), zero bare `[Chat]` or `??` anchors, honest attendee roles (never label everyone `Required` when the invite lacks role metadata), inline L3 4-tuples, first-person L4 probes targeting other people (never calling the user by third-person name), and no escalated optional/CC silence?
4. **Hygiene & Cleanup Gate**: If files were requested and saved, run `python3 "<skill_dir>/scripts/transcript_stats.py" --check-hygiene <public_file> <private_file>` and fix any exit-code-`2` finding. Delete `<run_dir>` before finishing. If Track A's language differs from the meeting's spoken language, add one brief line offering a meeting-language version before forwarding.

