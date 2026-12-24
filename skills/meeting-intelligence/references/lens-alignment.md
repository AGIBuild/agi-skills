# Lens: Cross-Functional Alignment & Resource Negotiation（跨团队对齐会）

**True Core Goal**: Resolve conflicting priorities across teams (Product, Eng, Design, Data, Ops, Legal, GTM), lock hard handoff contracts, and expose real resource trade-offs.

## High-Value Signals to Hunt

1. **KPI / Incentive Misalignment（目标函数冲突）**: Team A is measured on shipping speed; Team B is measured on stability or revenue. Surface the structural tension instead of framing it as "poor collaboration."
2. **Boundary Ping-Pong（边界踢皮球）**: Both sides agree a task matters, yet each defines its boundary just short of owning the messy integration seam ("接口规范你们出 / 联调看业务方").
3. **Polite False Consensus（和气收场型伪对齐）**: Meeting ends on time with "太好了，大方向对齐了 / great, we're aligned," while actual delivery dates, API contracts, or priority order remain unstated.
4. **Absent Gatekeeper Trap（缺席拍板人陷阱）**: Attending reps verbally lean yes, but repeatedly say "我回去跟我们 leader / 老板确认一下" — meaning no binding decision actually happened.
5. **Unfunded Dependency & Absent-Assignee Trap（空头依赖 / 缺席派活）**: Team A puts Team B on its critical path without Team B committing sprint capacity — or assigns an Action to an absent person (`Jared/Gerard` not on the call) and marks it "Confirmed." Always downgrade absent-assignee items to `Unconfirmed / 待确认`.
6. **Vendor vs. Internal Team / SOW Incentive Split（外包/咨询与内部团队激励差）**: During vendor handovers or SOW closure, the vendor optimizes for freezing MVP scope and clean sign-off, while the internal product/engineering owner optimizes for long-term maintainability and full backlog visibility. Frame this as structural incentive alignment, not personal friction.
7. **Multi-Source Backlog Conflict（多套真相源并存）**: When spreadsheets, Epics, and Project boards coexist without a declared single source of truth, shadow backlogs and duplicate triage inevitably emerge.
8. **Strategic Escalation Signaling（借会施压/向上要背书）**: Dropping leadership names ("VP 很关注这个 / Leadership expects Q3") to bypass normal prioritization without negotiating what gets cut.

## Lens-Specific Output Additions

- **In Track A (Public)**: Add a **Cross-Team Handoff & Dependency Table** (`Deliverable | Providing Team | Consuming Team | Contract/Format | Hard Date (YYYY-MM-DD) | Confirmation Status`).
- **In Track B (Private)** *(do NOT duplicate Track A's neutral handoff table — audit only the fragilities)*:
  - **Incentive & Friction Map**: Explicitly map each team/organization's visible goal vs. latent constraint (SOW boundary, bandwidth, KPI risk, backlog ownership).
  - **Handoff Fragility & Authority Audit**: Flag decisions or actions assigned to absent people, unconfirmed external dependencies, and competing backlog systems.
  - **Escalation & Trade-off Strategy**: Which conflict can be resolved peer-to-peer in a 10-min sync, and which requires an explicit executive priority trade-off ("If X moves up, what drops?")?
