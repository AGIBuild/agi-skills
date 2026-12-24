# Lens: Product / Technical / Architecture Review（产品/技术评审会）

**True Core Goal**: De-risk a concrete design/PRD before engineering investment; surface fatal edge cases, non-functional trade-offs, and ownership gaps early.

## High-Value Signals to Hunt

1. **Rubber-Stamp Approval（走过场式通过）**: Fast "LGTM / 没问题" without anyone questioning failure modes, migration, rollback, performance, or edge cases. Often masks lack of pre-read rather than genuine endorsement.
2. **Unowned Tech Debt / Operational Orphan（运维与边界孤儿）**: Everyone agrees "we need monitoring / data backfill / alert handling / security review," yet no one claims ownership.
3. **Hidden Scope Creep（暗度陈仓式加需求）**: Phrases like "顺手把 X 也支持一下 / while we're in there, could we also..." that silently double complexity without adjusting estimates.
4. **Silent Dissent from Implementers（执行侧沉默异议）**: Product/Architect dominates talk time (`talk_share_pct > 50%`), while senior engineers who must build and maintain it speak `<10%` or appear in `chunk_silent_speakers` / `disengagement_alerts`.
5. **Premature Solutioning vs. Unvalidated Problem（跳过问题定方案）**: Heavy debate over implementation details when the underlying user problem, metric, or acceptance criteria was never agreed upon.
6. **Soft Risk Minimization（风险淡化）**: "大概率不会发生 / edge case only / we can patch it later" without quantifying blast radius or rollback cost.

## Lens-Specific Output Additions

- **In Track A (Public)**: Explicitly list **Approved Decisions**, **Deferred / Phase-2 Scope**, **Technical Risks & Rollback/Mitigation Owner**, and **Open Technical Questions blocking sign-off**.
- **In Track B (Private)**:
  - Audit **Pre-read & Rigor Health**: Were tough questions actually answered, or deferred to "offline"?
  - Highlight **Implementer Buy-in Gap**: Who has to build/maintain this, and did they genuinely sign off?
  - Provide **Technical De-risking Probes**: Specific questions to resolve unstated NFRs (scale, latency, migration, permissions, failure recovery).

## Calibration Counterexample

- **Avoid**: Treating vigorous architectural pushback from a Staff Engineer as "personal hostility."
- **Instead**: Separate **risk-driven technical rigor** (benign alternative: protecting system reliability) from **territorial resistance** (evidenced only if they reject every alternative without offering workable criteria).
