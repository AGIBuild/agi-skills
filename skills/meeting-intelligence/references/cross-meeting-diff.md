# Cross-Meeting Memory & Delta Analysis Protocol

Load this reference when the user supplies **prior meeting minutes, a previous Action tracker, or historical project context**, or when a live meeting is followed by **async chat or follow-up updates** (Section 3).

## 1. Four Mandatory Delta Checks

Compare the previous record(s) against the current meeting along four deterministic axes:

### A. Commitment Fulfillment Audit
For every open Action from the prior meeting:
- **Completed / Verified**: Explicitly confirmed done with observable output (`[T#]` anchor).
- **Slipped — Explained**: Not done, new concrete date and cause given.
- **Slipped — Vague / Re-weaseled**: Still promised with vague wording ("still looking into it / try next week") — escalate visibility in Track B.
- **Silently Dropped**: Never mentioned at all in the current meeting despite being due. **Always surface silently dropped actions** — this is one of the highest-value insights of cross-meeting intelligence.

### B. Stance Drift Detection
Track any stakeholder whose position shifted between meetings:
- **Agree → Hedge/Reverse**: Previously signed off, now introduces new conditions or questions scope.
- **Object → Silent**: Previously raised strong blockers, now stops commenting (verify whether blocker was truly solved or suppressed).
- **Supportive → Urgent/Escalating**: Sudden shift in urgency often reflects external pressure from leadership, clients, or another deadline.
For every drift detected, apply the same **L3 4-tuple** (Inference + Both Meeting Anchors + Confidence + Benign Alternative, e.g., new data emerged between meetings).

### C. Spinning / Zombie Topics
Flag any topic discussed across 2+ consecutive meetings without producing a binding decision, new data, or a completed milestone. Diagnose the likely structural cause:
- Missing decision-maker in the room
- Unresolved upstream dependency
- Ambiguous ownership / competing KPIs
- Lack of concrete options on the table

### D. Scope & Timeline Creep Ledger
Log any quiet changes to target dates, deliverables, or acceptance criteria compared to prior minutes—especially when no one explicitly acknowledged the slip.

## 2. Output Integration Rules

- **In Track A (Public Minutes)**: Include a clean, neutral **Prior Action Status** subsection (only factual status: Completed / In Progress / Rescheduled / Needs Follow-up). Zero commentary on "silent dropping" motives or stance-drift speculation.
- **In Track B (Private Intelligence Brief)**: Add a **Cross-Meeting Delta** section containing:
  1. Commitment Fulfillment Table (highlighting silently dropped & repeatedly slipped items)
  2. Stance Drift & Spinning Topics Watchlist (with before/after quotes and L4 probes)
  3. Concrete recommendation on whether to change the meeting cadence, invite a missing decision-maker, or force an explicit written trade-off.

## 3. Live Meeting + Async Follow-Up Reconciliation

Apply when a call is followed by recaps, chat threads, or execution updates (no prior minutes needed):

1. **Separate the dynamics.** Speaker stats describe the call only. Describe follow-up activity separately; silence in chat never makes a call participant "silent" or "disengaged".
2. **Build one timeline:** call → written recap → follow-up/execution, each entry with its date.
3. **Anchor on the latest state.** For every decision and action from the call, state whether it still holds, was **superseded** (cite both the original and the replacing message), was completed, or is still open. Track A lists superseded decisions as such, never as current.
4. **Flag overrides that bypassed the call's participants** in Track B (e.g., a design changed in chat without the person who raised the original concern), with the usual L3 4-tuple.
