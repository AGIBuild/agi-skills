<!--
TRACK B: PRIVATE / EYES-ONLY INTELLIGENCE BRIEF (English-First Canonical Template)
Rules:
1. NEVER distribute raw Track B to general attendees.
2. Write in the locked language of the user's request (explicit instruction wins; never drift to English on a non-English prompt; fall back to the transcript's dominant language only for a bare command). Localize headings/labels naturally (never emit bilingual slash headers). Keep verbatim quotes in their original language and mark obvious ASR typos like "right [write] ...".
3. Every L3 subtext/latent-intent claim MUST include inline: Evidence Anchor ([T# 00:00] or [Chat YYYY-MM-DD HH:MM] + short quote; never a bare [Chat] or '??') + Confidence (High/Medium/Low) + Benign Alternative (Steelman). Never dump generic benign alternatives at the bottom.
4. NEVER mention internal helper scripts, filenames, CLI commands, temp JSON files, preprocessing/repair steps, or meta-notes about tooling anywhere in the rendered output.
5. Render ALL computed speaker stats numbers from `speaker_metrics` (`Turns`, `Talk Share`, `Longest Uninterrupted Run`) directly in the locked Target Output Language; never replace real metrics with '—'. `Notable Signal` is your own judgement from reading the turns. For explicitly requested chat-only runs, label as Async Chat Activity.
6. Do NOT duplicate Track A's neutral handoff/action tables — only audit hidden risks, unconfirmed assumptions, and strategic gaps.
7. L4 probes target other people in first person ("I / my / we", never referring to the user by third-person name); questions the user must answer for themself belong in "User POV Check". Keep section numbers sequential if an optional section is omitted. Deliver in chat by default (using compact per-topic blocks instead of the wide 9-column matrix when narrow chat panes make wide tables unreadable; state "No material subtext detected" rather than inventing rows); save to disk only when asked.
-->

# [Meeting Title] — Private Intelligence & Subtext Brief

> **Classification**: Eyes-Only Internal Analysis — do not forward directly to general attendees.
> **Analysis Lens**: [Primary Lens] (+ [Optional Secondary Lens])
> **User POV**: [User role & objective if provided, otherwise Neutral Chief-of-Staff]
> **Input Coverage**: [Source type, duration, turn count, speaker-label completeness, and any audio/diarization limitations — zero tooling/script names]

## 1. Core Goal Audit

- **Stated Agenda**: [What the invite/opening claimed the meeting was for]
- **Real Underlying Stakes**: [What each key party actually tried to secure, block, or defer]
- **Alignment & Drift Assessment**: [Did the meeting solve the real problem, or produce polite pseudo-alignment?]
- **Elephant in the Room**: [Critical issue everyone skirted around, backed by evidence, or "None detected"]

*(If the user supplied handwritten notes, answer each note upfront in a "User Priority Focus" callout. If the user attended with low airtime or deferred topics, add a 2-line "User POV Check" rather than forcing yourself into the subtext matrix below.)*

## 2. Conversation Dynamics Snapshot

| Speaker | Turns | Talk Share | Longest Uninterrupted Run | Notable Signal |
| :--- | :--- | :--- | :--- | :--- |
| [Name] | [#] | [XX.X%] | [# @ T#] | [e.g. 2nd-half drop-off / Silent on Topic 2] |

- **Tension Points**: [e.g., `[T14–T23, 00:15:18–00:22:10]` between Alice & Bob — only where reading the turns confirms real tension]
- **Silence / Missing-Voice Alerts**: [Required attendees with 0 turns, absent decision-makers, or absent assignees; optional/CC silence is not a risk on its own]

## 3. Topic × Speaker Stance & Intent Matrix

| Topic | Speaker | Stance | Surface Viewpoint (L1) | Explicit Intent (L2) | Latent Intent & Subtext (L3) | Evidence Anchor | Confidence | Benign Alternative (Steelman) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| [Topic 1] | [Speaker A] | Support / Conditional / Pushback / Neutral / Silent | [What they said] | [Direct ask/condition] | [Inferred concern, goal, or boundary move] | `[T# 00:00]` "short quote" | High / Medium / Low | [Plausible non-political explanation] |

## 4. Pseudo-Commitments & Hidden Blockers

| Item | Raw Anchor | Why It's Unclosed | Likely Blocker | Required Fix |
| :--- | :--- | :--- | :--- | :--- |
| [Item] | `[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]` "short quote" | Missing owner sign-off, concrete deliverable, or hard DDL | [e.g. Assignee absent / unconfirmed upstream dependency] | [Confirm single owner + exact artifact + YYYY-MM-DD] |

## 5. Next-Step Strategy & Verification Probes (L4)

Prioritized actions within the next 24–48 hours (framed as constructive alignment, never accusatory):

1. **[Priority 1 — Target: Name | Timing: Within 24h]**
   - **Goal**: [Verify L3 hypothesis or lock down pseudo-action]
   - **Suggested Probe**: "[Exact low-friction phrasing in the meeting/target language]"
   - **Watch For**: [What answer confirms vs. refutes the risk]
2. **[Priority 2 — Target: Name | Timing: ...]**
   - ...

<!-- Optional: Include only when prior minutes/actions were provided or a call has async follow-ups -->
## 6. Cross-Meeting & Follow-Up Delta (Optional)

- **Fulfillment Audit**: [Completed / Slipped / Silently Dropped items]
- **Superseded Decisions**: [Original → replacement, with both anchors]
- **Stance Drift**: [Who shifted from Agree → Hedge, or Object → Silent]
- **Spinning Topics**: [Topics repeating without decision + structural reason]
