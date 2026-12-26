# Subtext & Latent Intent Playbook

## Table of Contents

1. [Epistemic Evidence Ladder (L1–L4)](#1-epistemic-evidence-ladder-l1l4)
2. [Seven Pragmatic Signal Categories](#2-seven-pragmatic-signal-categories)
3. [Confidence Calibration Rubric](#3-confidence-calibration-rubric)
4. [Anti-Hallucination & Anti-Politics Guardrails](#4-anti-hallucination--anti-politics-guardrails)
5. [Low-Friction Verification Probe Patterns](#5-low-friction-verification-probe-patterns)

---

## 1. Epistemic Evidence Ladder (L1–L4)

Never collapse fact, explicit intent, and psychological speculation into one sentence. Separate every analytical claim into four auditable layers:

| Layer | Name | Definition | Evidence Requirement | Allowed in Track A? |
| :--- | :--- | :--- | :--- | :--- |
| **L1** | Verbatim Fact | Explicitly stated decision, number, deadline, or owner | `[T#]` / timestamp / line + short source-language quote | Yes |
| **L2** | Explicit Intent | Directly stated preference, objection, request, or condition | `[T#]` / timestamp + speaker attribution | Yes (neutral phrasing) |
| **L3** | Latent Intent / Subtext | Inferred underlying concern, goal, resistance, or boundary move | **Mandatory 4-tuple:** Inference + Evidence Anchor + Confidence (`High`/`Medium`/`Low`) + Benign Alternative (Steelman) | **NEVER** |
| **L4** | Verification Probe | Non-confrontational follow-up question or check to confirm/falsify L3 | Tied directly to a specific L3 risk and target person | **NEVER** |

---

## 2. Seven Pragmatic Signal Categories

Evaluate these seven universal pragmatic dimensions directly in the transcript's native language and conversational context (what was asked right before, who interrupted, whether the speaker answered or dodged, and who went silent per chunk or dropped off in the second half). Do not limit yourself to literal keyword matches — recognize sarcasm, indirect hedging, cultural politeness norms, and contextual omissions across any language.

### 1. Polite Pushback / False Consensus
- **Linguistic cues**: "Makes sense in principle, but...", "Love the direction, though...", "Not against it, just worried about..."
- **Diagnostic test**: Did the speaker attach a concrete condition, owner, and date to resolve their "but"? If not, treat apparent agreement as **conditional non-commitment**, not consensus.

### 2. Blame Pre-emption / Dependency Shielding
- **Linguistic cues**: "Assuming team X delivers on time...", "We're fine on our side, it depends on...", "That's really upstream's call."
- **Diagnostic test**: Speaker establishes an escape clause before committing. Flag the unverified external dependency and note whether the named upstream party was even in the room to accept it.

### 3. Scope Guarding / Resource Signaling
- **Linguistic cues**: "Our sprint is fully loaded", "That's a bigger lift than it looks", "Maybe Phase 2", "What should we deprioritize?"
- **Diagnostic test**: Repeated emphasis on workload or complexity usually signals one of three latent goals: (a) requesting headcount/time, (b) forcing an explicit priority trade-off from leadership, or (c) protecting existing KPIs from uncredited work.

### 4. Deflection / Topic Hijacking
- **Behavioral cue**: Asked a concrete question (date, cost, metric, bug root cause, owner) → responds with abstract vision, historical excuses, or a side-topic.
- **Diagnostic test**: Inspect the 2–3 turns immediately following any direct question. If the concrete question remained unanswered by meeting end, log both the **unanswered question** and the **deflection pattern**.

### 5. Strategic Silence / Missing Voices
- **Behavioral cue**: A decision impacts Stakeholder X's system, budget, or team, yet X had `0` turns on that topic, spoke very little, or dropped out in the second half (compare first/second-half volume and `chunk_silent_speakers`).
- **Diagnostic test**: Silence in a group call rarely means enthusiastic buy-in. Check whether silence came from: (a) disagreement the speaker felt unsafe voicing, (b) confusion/disengagement, or (c) waiting to veto offline via their manager.

### 6. Authority Override / HiPPO Effect
- **Behavioral cue**: Junior or specialist participants voice concrete concerns early; a senior voice states a strong preference or impatience; prior critics abruptly fall silent or switch to short backchannels ("OK", "got it", "sure").
- **Diagnostic test**: Look for sudden turn-length drops right after a dominant speaker's longest run. A two-word "No" or "I disagree" is still dissent; judge by meaning, not length. Flag execution risk: surface compliance often turns into silent delay.

### 7. Weasel Commitments / Pseudo-Actions
- **Linguistic cues**: "I'll look into it", "Let's circle back", "Try to get it done soon", "We should all keep an eye on this", "Take it offline."
- **Diagnostic test**: A real Action requires **all 3**: a single named attending Owner + an observable Deliverable + a concrete Due Date (or explicit trigger event). Anything missing 1+ element MUST be classified as a **Pseudo-Commitment / Unconfirmed Action**, never silently invented with a fake deadline.

---

## 3. Confidence Calibration Rubric

Assign confidence strictly by evidence weight — never default everything to "High":

| Rating | Criteria | Required Action |
| :--- | :--- | :--- |
| **High** | 2+ independent signals across different turns (e.g., repeated hedging + unanswered direct question + talk-share anomaly) with clean transcript text | Highlight in top Track B takeaways with a targeted L4 verification probe |
| **Medium** | 1 clear pragmatic cue supported by surrounding turn context, with a plausible benign alternative | Include in Topic × Speaker matrix; explicitly pair with Steelman alternative |
| **Low** | Weak cue, single ambiguous phrase, noisy ASR, or missing speaker diarization | Either omit if noise, or mark `Low` and warn not to act on it without direct confirmation |

---

## 4. Anti-Hallucination & Anti-Politics Guardrails

### Counterexamples: Bad ("Office Politics Fiction") vs. Good ("Grounded Intelligence")

- **Example 1 — Delayed estimate**
  - **BAD**: *"Alex is deliberately sabotaging the launch because he doesn't want to work with the product team."* (Mind-reading, accusatory, zero benign check.)
  - **GOOD**: *"L2: Requests 3 days to assess API impact `[T18 00:12:04]` \"we still need to test the API impact\". L3 (Medium): Possible reluctance to commit under current sprint load without explicit trade-off sign-off (also noted tight capacity at `[T09]`). Benign alternative: Genuine technical uncertainty on a legacy dependency not yet inspected. L4 Probe: Ask Alex offline which specific dependency is unknown and offer to swap out a lower-priority ticket if needed."*

- **Example 2 — Short agreement after senior push**
  - **BAD**: *"Sarah is angry and secretly plans to ignore the VP's decision."*
  - **GOOD**: *"L2: Agreed to proceed (`[T44]` \"OK, got it\") after raising data-migration risk twice (`[T31]`, `[T38]`). L3 (High): Unresolved technical concern suppressed after executive direction; risk of late-stage discovery during rollout. Benign alternative: Sarah accepted the risk appetite once the VP explicitly owned the timeline trade-off. L4 Probe: Send a 2-line DM confirming whether she needs a written risk sign-off or a fallback rollback plan."*

- **Example 3 — ASR noise or speakerless text**
  - **Rule**: If `has_speaker_labels: false` or ASR garbles key words, **cap all L3 inferences at `Low`** and state explicitly that tone/attribution cannot be verified from the raw text.

---

## 5. Low-Friction Verification Probe Patterns

Never advise the user to confront someone with *"My AI says you had a hidden agenda."* Always frame L4 probes as constructive alignment checks:

1. **Turning polite pushback into explicit constraints**:
   - *"Earlier you mentioned the timeline feels tight — to make sure we don't set you up to fail, which single piece is the biggest risk right now?"*
2. **Converting a pseudo-action into a hard commitment**:
   - *"To lock this in for the minutes: are you comfortable owning X, and would Wednesday EOD or Friday noon be realistic?"*
3. **Activating a silent key stakeholder**:
   - *"We didn't get much time to hear your team's side on Topic B — before we lock the plan, is there any edge case we missed?"*
4. **Exposing an unowned cross-team dependency**:
   - *"Team A's timeline assumes Team B's API lands by May 10 — let's confirm directly with Team B today whether that date is real."*
