# Lens: Client / Sales / Commercial Negotiation（客户商务会）

**True Core Goal**: Advance deal/renewal/partnership clarity by uncovering the real buying committee, true decision criteria, unspoken objections, and concrete mutual next steps (adapted from Gong/Avoma conversation intelligence & MEDDIC).

## High-Value Signals to Hunt

1. **Buying Committee & Power Mapping（真实决策链识别）**:
   - **Champion（内部推动者）**: Shares internal context, coaches you on politics, advocates for your value.
   - **Economic Buyer（预算拍板人）**: Controls funds/ROI sign-off (often absent in early calls — flag if never engaged!).
   - **Technical / Security / Procurement Evaluator**: Focuses on integration, compliance, SLA, redlines.
   - **Silent Blocker / Skeptic（隐性反对者）**: Minimal questions, cold/brief responses, or sudden introduction of new compliance/migration hurdles.
2. **Masked Budget or Pricing Friction（隐蔽价格/预算异议）**:
   - Instead of saying "too expensive," buyers say: "我们需要再对比一下 ROI / 我们先从小范围试点开始 / 等下个财年预算明确 / 内部还要走几轮审批".
3. **Competitor Anchoring & Status-Quo Bias（竞品锚定与现状惯性）**:
   - Mentions of incumbent tools, custom in-house builds, or "we've always done it this way" — often means switching cost feels higher than perceived pain.
4. **Happy Ears vs. Real Buying Signals（警惕盲目乐观）**:
   - **Real buying signals**: Asking about onboarding timeline, data migration specifics, contract terms, security questionnaire, introducing Finance/IT/Legal, asking for customer references.
   - **Polite brush-offs ("Happy Ears" trap)**: "Demo 很不错，发我一份资料，我们内部讨论完联系你" with no calendar hold or named next step.
5. **Concession & Leverage Signals（让步试探与底线信号）**:
   - Watch what the client reacts strongly to (pricing structure, implementation speed, custom feature, lock-in period) vs. what they brush past.
6. **Talk-Ratio Coaching Check (Gong benchmark)**:
   - On discovery/commercial calls, if our team's `talk_share_pct > 60%`, flag **Over-pitching / Under-discovering Risk** — we likely talked past hidden client objections.

## Lens-Specific Output Additions & Validation Flag

- **Mandatory Validation Flag**: Always pass `--lens client` to `validate_output.py` on commercial calls to enforce extra client-safe leakage screening.
- **In Track A (Public / Client-Safe Recap)**:
  - Keep tone consultative, crisp, and value-focused. **Zero** internal pricing margins, competitor trash-talk, or `Champion / Economic Buyer / Silent Blocker / Happy Ears` labels.
  - Include **Confirmed Client Priorities**, **Agreed Solution/Commercial Scope**, and a **Mutual Action Plan (MAP)** with dates on both sides.
- **In Track B (Private / Internal Deal Brief)**:
  - **Stakeholder Power & Sentiment Matrix** (Buying Committee Role | Stance | Pain/Priority | Hidden Objection | Confidence).
  - **Deal Health & Risk Signals**: Missing Economic Buyer, competitor threat, procurement/security lead time, polite brush-off vs. genuine momentum.
  - **Commercial Follow-up Playbook**: Tailored email/call angle, what NOT to concede prematurely, and exact discovery questions to validate budget/timeline/decision process.
