---
name: meeting-intelligence
description: "Analyze meeting transcripts, meeting links, or channel/chat threads (VTT/SRT, Teams, Zoom, Lark/Feishu, DingTalk, Slack, or raw notes in any language) into two separated outputs: shareable Public Minutes and an eyes-only Private Intelligence & Subtext Brief covering core goals, topic-by-speaker viewpoints, explicit vs. latent intent, evidence-backed subtext, deterministic speaker stats, pseudo-commitments, and follow-up probes. Use when summarizing meetings or channel discussions, extracting decisions/actions, reading between the lines, spotting pushback or hidden objections, fusing rough notes with transcripts, or tracking cross-meeting commitments — including implicit asks like 'what signals came out of that call?' or 'who is actually blocking this?'. Do NOT use for article/PDF summaries, audio ASR, agenda drafting, verbatim translation, or email polishing."
metadata:
  short-description: Modular dual-track meeting minutes + grounded subtext & intent intelligence
---

# Meeting Intelligence

Route every request through structured intake first, load only the matching workflow and domain references, and deliver chief-of-staff grade dual-track intelligence: **what was decided, what each stakeholder explicitly wants, what latent signals surfaced, which commitments are real vs. hollow, and what to do next.**

Built on an **Agent-Native split**: one thin, language-agnostic script (`scripts/transcript_stats.py`, Python 3 stdlib) does protocol parsing, exact arithmetic, and long-meeting chunking, and reports facts only. The model owns every judgement: routing, discovery, coverage, dissent and drop-off, pragmatics, rendering, and audience.

## Step 0: Structured Intake & Language Lock (Do This First)

Before calling any tool, classify the request along four dimensions and hold them fixed for the entire run:

1. **Lock Target Output Language (Anti-Drift Priority #1):**
   - An explicit language instruction wins (including per-track choices).
   - Otherwise, **match the language of the user's own prompt words** — even 1–2 words in another language override everything else. Ignore `/meeting-intelligence`, URLs, file paths, this English skill text, English tool outputs, and English transcripts.
   - Fall back to the transcript's dominant language **only** when the user gave zero natural-language words (bare command + path/URL).
   - **Start Anchor (prevents drift across long tool chains):** Emit your very first visible line directly **in the locked Target Output Language** before calling retrieval tools (never emit English self-talk or meta-corrections). Never copy English headings from this skill or its references verbatim when the target language is non-English.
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
- **Only when prior minutes exist, multiple meetings are analyzed together, OR a live call has post-call async follow-up chat**: [references/cross-meeting-diff.md](references/cross-meeting-diff.md)
- **Canonical deliverable templates** (always follow Track A's structured professional template even in chat; use Track B's clear, plain-spoken brief layout): [assets/template-public-minutes.md](assets/template-public-minutes.md) and [assets/template-private-intel.md](assets/template-private-intel.md)

## Non-Negotiable Contracts

1. **Language Lock**: Every heading, table header, label, and prose line matches the locked Target Output Language (no bilingual slash headers or stray English labels); short verbatim quotes stay in their original language.
2. **Dual-Track Isolation & Tone Split**:
   - **Track A (Shareable Public Minutes)** MUST follow the structured professional template (`assets/template-public-minutes.md`) — crisp, scannable, forwardable verbatim to any attendee or client CFO (never unstructured prose paragraphs; zero subtext, confidence tags, or internal framing).
   - **Track B (Eyes-Only Brief)** MUST combine **clear numbered structure** with **plain, everyday, easy-to-read language** (direct chief-of-staff voice — zero bureaucratic jargon or unreadable 9-column tables).
3. **Grounded Subtext (4-Tuple in Plain Language)**: Every latent-intent / subtext claim in Track B MUST pair inline: **plain-spoken takeaway + locatable anchor (`[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]` + short quote) + calibrated confidence + genuine benign alternative**. Never omit anchors or follow-up questions even in chat-only mode.
4. **Hard Commitments, Verbatim Year & Single-Timezone Consistency**: `Confirmed` requires **single attending Owner + observable Deliverable + concrete `YYYY-MM-DD` date (`>= meeting date`)**; use `Completed` when follow-up proves it already shipped, and `Unconfirmed` for everything else. **Copy the exact `YYYY` year verbatim from calendar/chat tool timestamps** — never "correct" it to a prior year from memory (resolve Nov–Jan deadlines to `YYYY + 1`). Pick **one explicit timezone** across all header times and `[Chat YYYY-MM-DD HH:MM TZ]` anchors (always include `HH:MM` and TZ; never mix UTC+8 headers with unlabeled UTC chat times).
5. **One-Session-Per-Unit Rule (No Blended Multi-Session Summaries)**: Concatenate multiple recordings **only** when they are restarted segments of the **same** call. When multiple distinct sessions or recurring occurrences exist (under a recurring `19:meeting_...` link, channel link, or multi-date local files), **never merge them into one `transcript_stats.py` run, one speaker-stats table, or one blended summary**. Before pulling full transcripts on `>= 2` discovered sessions (unless the user already narrowed scope), ask the user using **explicit date/time + title anchors** on every choice option (e.g., `2026-12-23 10:00 UTC+8 — Daily Standup (latest)` — **never bare ordinal labels like "Session 1" or "#2"**). Summarize each selected session separately in chronological order with dated turn anchors (`[YYYY-MM-DD T# 00:00]`), followed by a thin cross-session delta layer.
6. **Deterministic Arithmetic & Zero Tooling Leakage**: Use `scripts/transcript_stats.py` for stats (never eyeball); if the host environment has no shell/Python runtime, state transparently that exact numeric talk-share metrics could not be computed and give qualitative participation observations only. **Never** mention script names, `scripts/`, temp paths, CLI commands, internal chunk IDs (`chunk 5`), or meta-notes about tooling in outputs; never write temp files inside this skill's directory.

## Coverage Rule (Blocking for Link Discovery)

When retrieving a live call from a **meeting or channel link**, never write call-level minutes or subtext when most of the call is missing: the conclusions come out inverted. (If the user intentionally pasted or supplied a local excerpt in Workflow A, analyze what they gave and state the partial scope transparently.)

- Compare what you captured with how long the call actually ran. Recording metadata and chat cues come first; the scheduled length is the fallback (`--scheduled-minutes` reports the ratios).
- **Stop and ask** if there is no live-call transcript, or it holds less than about a quarter of the call. **Do NOT bypass this stop to generate an unrequested chat-only report** — wait for the user's choice first.
- Otherwise judge. A meeting may simply have ended early, and a single speaker is not a failure. If you cannot tell whether material content is missing, say so and ask.
- When you stop, reply in the Target Output Language with what you checked, the gap, how to unblock it, and the option to proceed with a **chat-only summary** (no call-level conclusions). If the user explicitly chooses chat-only, still follow Track A's structured template (marked Chat-Only Scope) and Track B's clear plain-spoken structure with `[Chat YYYY-MM-DD HH:MM]` anchors, inline evidence/benign checks, and first-person follow-up questions.

## Gotchas (Facts You Cannot Guess)

- **Chat & channel APIs hide calls**: Message APIs rarely return transcripts, default to 20–50 newest root posts (omitting thread replies), and collapse recording cards into empty `<systemEventMessage/>` entries. On a channel link, always build a 3-plane inventory (posts + replies, workspace search, and Team `/Recordings` folder as a count/span inventory) before concluding what meetings exist.
- **2-hop calendar discovery & escaped plural URLs**: Direct calendar `get_event` APIs usually omit transcript URLs; query indexed workspace/meeting-lookup connectors early alongside calendar metadata, and remember lookup results are **summaries** even when they look complete — always do a 2nd hop by reading `event.url` with the document reader / full get-event tool. Even that response often exposes a singular top-level transcript URL and inlines only a short opening VTT preview while hiding full segment URLs inside double-escaped JSON metadata; pipe dense event payloads to `scripts/transcript_stats.py --extract-urls --stdin` so every segment URL, attendee optionality record, and verbatim `YYYY-MM-DD` date is extracted losslessly, and fetch every distinct transcript URL.
- **Video folders are inventory, not text**: Recording folders often hold only `.mp4` files. An unreadable video (`FILE_TOO_LARGE`) or video metadata flag (`isTranscriptionAllowed: false`) says nothing about whether a text transcript exists on the calendar/meeting record.
- **Connector circuit breaker**: If any tool in a connector suite fails with a license, entitlement, or account-setup error, immediately skip that entire suite for the rest of the run rather than retrying sibling tools or unconnected third-party note apps; do not open an unauthenticated browser to an SSO video player unless the user offers to sign in.
- Long English tool output pulls replies back to English. Recheck the locked language before sending.

## Step 3: 4-Gate Pre-Delivery Check

Before responding (for high-stakes executive or client calls, run via a fresh-context Critic subagent when available):

1. **Language Gate (Blocking)**: Does your first sentence, every heading (translated — never copied verbatim from English references), and all body prose match the locked Target Output Language (honoring any explicit per-track language split) with zero stray English labels? If you drifted to English on a non-English prompt, rewrite completely before sending.
2. **Coverage Gate (Blocking)**: Did you inspect the full calendar event's complete metadata/escaped fields for plural transcript URLs and verify the Coverage Rule allows synthesis (or stop and wait for user choice without generating an unrequested chat-only summary)?
3. **Structure, Evidence & Chronology Gate**: Does Track A follow the structured professional template (audience-safe, no active speaker or duplicate email alias listed under "Did Not Speak", superseded decisions explicitly marked, and strictly separated by date when `>= 2` sessions were analyzed)? Is Track B clearly structured in plain, easy-to-read language with full per-session computed stats, inline subtext 4-tuples, and one consolidated set of first-person follow-up questions? Do every date, `[YYYY-MM-DD T# 00:00]` multi-session anchor, and `[Chat YYYY-MM-DD HH:MM TZ]` anchor preserve the verbatim `YYYY` year and a single consistent timezone (zero year rollback, zero bare `[Chat]`, `??`, or `chunk N`)?
4. **Cleanup & Hygiene Gate**: **Always delete any temporary `/tmp/mi-*` directory you created before sending your reply — even in chat-only mode.** If files were requested and saved, run `python3 "<skill_dir>/scripts/transcript_stats.py" --check-hygiene <public_file> <private_file>` and fix any exit-code-`2` finding. If Track A's language differs from the meeting's spoken language, add one brief line offering a meeting-language version before forwarding.

