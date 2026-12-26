# Lens: Product / Technical / Architecture Review

**True Core Goal**: De-risk a concrete design or PRD before engineering investment; surface fatal edge cases, non-functional trade-offs, and ownership gaps early.

## High-Value Signals to Hunt

1. **Rubber-Stamp Approval**: Fast "LGTM / looks good" without anyone questioning failure modes, migration, rollback, performance, or edge cases. Often masks lack of pre-read rather than genuine endorsement.
2. **Unowned Tech Debt / Operational Orphan**: Everyone agrees "we need monitoring / data backfill / alert handling / security review," yet no one claims ownership.
3. **Hidden Scope Creep**: Phrases like "while we're in there, could we also support X?" that silently double complexity without adjusting estimates.
4. **Silent Dissent from Implementers**: When Product or Architecture carries most of the airtime while the senior engineers who must build and maintain the system speak very little, appear in `chunk_silent_speakers`, or drop off in the second half, check whether quietness reflects unvoiced risk rather than agreement.
5. **Premature Solutioning vs. Unvalidated Problem**: Heavy debate over implementation details when the underlying user problem, metric, or acceptance criteria was never agreed upon.
6. **Soft Risk Minimization**: "Edge case only / unlikely to happen / we can patch it later" without quantifying blast radius or rollback cost.

## Lens-Specific Output Additions

- **In Track A (Public)**: Explicitly list **Approved Decisions**, **Deferred / Phase-2 Scope**, **Technical Risks & Rollback/Mitigation Owner**, and **Open Technical Questions blocking sign-off**.
- **In Track B (Private)**:
  - Audit **Pre-read & Rigor Health**: Were tough questions actually answered, or deferred to "offline"?
  - Highlight **Implementer Buy-in Gap**: Who has to build/maintain this, and did they genuinely sign off?
  - Provide **Technical De-risking Probes**: Specific questions to resolve unstated NFRs (scale, latency, migration, permissions, failure recovery).

## Calibration Counterexample

- **Avoid**: Treating vigorous architectural pushback from a Staff Engineer as "personal hostility."
- **Instead**: Separate **risk-driven technical rigor** (benign alternative: protecting system reliability) from **territorial resistance** (evidenced only if they reject every alternative without offering workable criteria).
