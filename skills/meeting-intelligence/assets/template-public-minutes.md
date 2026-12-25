<!--
TRACK A: PUBLIC / SHAREABLE MINUTES (English-First Canonical Template)
Rules:
1. Write in the locked language of the user's request (explicit instruction wins; never drift to English on a non-English prompt; fall back to the transcript's dominant language only for a bare command); localize headings/labels naturally into that language (never emit bilingual slash headers).
2. Keep short verbatim citations in their original language; annotate obvious ASR typos transparently like "right [write] ...".
3. ZERO private analysis, ZERO subtext/political speculation, ZERO confidence tags, ZERO verification probes.
4. ZERO internal tooling/script mentions (never mention helper scripts, JSON files, parsing/repair steps, CLI commands, or meta-notes like "not a script"). Deliver in chat by default; save to disk only when asked.
5. Use ISO dates (YYYY-MM-DD) for cross-month/cross-year deadlines. Every due/target date must be on or after the meeting date, and every `[Chat YYYY-MM-DD]` anchor must match its true source message date (never drift back a year). Never mark an action Confirmed if the due date is vague or the owner was absent.
6. Every reference must be locatable: `[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]`, never a bare `[Chat]` or `??`. Do not synthesize a full meeting report if the live transcript is missing or covers `<25%` of the scheduled call — stop and ask the user first.
7. When follow-ups changed a decision, mark the original as superseded and cite both.
-->

# [Meeting Title] — Meeting Minutes

- **Date**: [YYYY-MM-DD HH:MM (TZ); note scheduled vs. actual duration if known]
- **Participants (Spoke)**: [Confirmed speakers]
- **Invited — Silent or Absent**: [Required attendees if invite specifies roles, else "Invited — Did Not Speak (role unspecified)", or None]
- **Optional / CC — Did Not Speak**: [Names, or omit this line]
- **Meeting Type**: [e.g. Technical Review / Cross-Functional Alignment / Client Commercial]
- **Core Objective**: [1 sentence stating what this meeting aimed to decide or align]
- **Objective Status**: [Achieved / Partially Achieved / Deferred] — [1-sentence factual reason]

## 1. Executive Summary

- [3–5 concise, strictly factual bullets covering outcomes and key blockers]

## 2. Decisions

| # | Decision | Scope & Boundary | Decision Basis | Reference |
| :--- | :--- | :--- | :--- | :--- |
| D1 | [Concrete decision] | [What is in/out of scope] | [Key rationale] | `[T# 00:00]` |

*(If no binding decision was reached, state explicitly: "No binding decision reached in this meeting.")*

## 3. Topic Breakdown

### Topic 1: [Topic Name] (`[T#–T#]`)
- **Context**: [1–2 lines]
- **Key Viewpoints**:
  - **[Speaker A]**: [Neutral, factual summary of point] `[T# 00:00]`
  - **[Speaker B]**: [Neutral, factual summary of point] `[T# 00:00]`
- **Outcome**: [Agreed / Open / Deferred to X]

### Topic 2: [Topic Name] (`[T#–T#]`)
...

## 4. Action Items

| ID | Action | Owner | Deliverable | Due Date | Dependencies | Status | Ref |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| A1 | [Concrete action] | [Single named attending owner] | [Observable output] | [YYYY-MM-DD] | [None or Team/Person] | Confirmed | `[T# 00:00]` |
| A2 | [Action lacking hard date or assigned to absent person] | [Named or TBD] | [Expected output] | [TBD] | [...] | Unconfirmed | `[T# 00:00]` or `[Chat YYYY-MM-DD HH:MM]` |

*(If none, state explicitly: "No new action items.")*

## 5. Risks, Dependencies & Open Questions

- **[Risk / Open Question]**: [Factual description] — **Next Owner**: [Name or Unassigned] `[T# 00:00]`

<!-- Optional: Include only when prior minutes were provided -->
## 6. Prior Action Status (Optional)

| Prior Action | Owner | Current Status | Factual Update |
| :--- | :--- | :--- | :--- |
| [...] | [...] | Completed / In Progress / Rescheduled / Needs Follow-up | [...] `[T# 00:00]` |
