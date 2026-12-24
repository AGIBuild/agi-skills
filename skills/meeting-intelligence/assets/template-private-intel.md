<!--
TRACK B: PRIVATE / EYES-ONLY INTELLIGENCE BRIEF
Rules:
1. NEVER distribute raw Track B to general attendees.
2. Write in the transcript's dominant source language unless the user explicitly requested another language; keep verbatim quotes in their original language.
3. Every L3 subtext/latent-intent claim MUST include: Evidence Anchor + Confidence (High/Medium/Low or 高/中/低) + Benign Alternative (Steelman).
4. If input lacks speaker labels or has heavy ASR noise, state limitations upfront and cap L3 confidence at Low/低.
-->

# [Meeting Title] — Private Intelligence & Subtext Brief / 会议情报与潜台词内参

> **Classification / 保密提示**: Eyes-Only Internal Analysis / 仅供个人与决策参考，请勿直接转发会议群。
> **Analysis Lens / 分析镜头**: [Primary Lens] (+ [Optional Secondary Lens])
> **User POV / 分析视角**: [User role & objective if provided, otherwise Neutral Chief-of-Staff]
> **Transcript Quality / 输入质量**: [Format, duration, speaker-label status, any warnings from `parse_transcript.py`]

## 1. Core Goal Audit / 核心目标审计

- **Stated Agenda / 表面议程**: [What the invite/opening claimed the meeting was for]
- **Real Underlying Stakes / 真实核心诉求**: [What each key party actually tried to secure, block, or defer]
- **Alignment & Drift Assessment / 偏航与达成评估**: [Did the meeting solve the real problem, or produce polite pseudo-alignment?]
- **Elephant in the Room / 未说破的关键问题**: [Critical issue everyone skirted around, backed by evidence, or "None detected"]

*(If user provided handwritten notes / Granola-style anchors, address each user note explicitly first in a short "User Priority Focus / 重点关注回应" callout.)*

## 2. Conversation Dynamics Snapshot / 对话动力学速览

*(Sourced directly from `scripts/analyze_dynamics.py` — do not fabricate numbers.)*

| Speaker / 发言人 | Tier / 参与层级 | Turns / 轮次 | Talk Share / 发言占比 | Questions / 提问轮次 | Longest Monologue / 最长独白 | Notable Signal / 异常信号 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| [Name] | dominant / active / low / silent | [#] | [XX.X%] | [#] | [# units @ T#] | [e.g. Disengagement in 2nd half / Silent on Topic 2] |

- **Tension / Rapid-Exchange Hotspots / 密集交锋片段**: [e.g., `T14–T23` between Alice & Bob]
- **Silence / Missing-Voice Alerts / 沉默与缺席预警**: [Expected roster members with 0 turns, or absent decision-makers]

## 3. Topic × Speaker Stance & Intent Matrix / 分主题立场与意图矩阵

| Topic / 主题 | Speaker / 发言人 | Stance / 立场 | Surface Viewpoint (L1) / 表面观点 | Explicit Intent (L2) / 直接意图 | Latent Intent & Subtext (L3) / 潜在意图与潜台词 | Evidence Anchor / 证据锚点 | Confidence / 置信度 | Benign Alternative (Steelman) / 良性替代解释 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| [Topic 1] | [Speaker A] | Support / Conditional / Pushback / Neutral / Silent | [What they said] | [Direct ask/condition] | [Inferred concern, goal, or boundary move] | `[T#, 00:00]`「原话短引」 | High / Medium / Low (高/中/低) | [Plausible non-political explanation] |

## 4. Pseudo-Commitments & Hidden Blockers / 伪行动项与隐性阻塞拆穿

| Item / 事项 | Raw Phrase / 原话定位 | Why It's a Pseudo-Commitment / 为何未闭环 | Likely Blocker / 潜在卡点 | Required Fix / 固化动作 |
| :--- | :--- | :--- | :--- | :--- |
| [Item] | `[T#, 00:00]`「尽量这周看一下」 | Missing concrete deliverable & hard DDL | [e.g. Unconfirmed upstream dependency] | [Confirm owner + exact artifact + date] |

<!-- Optional: Include only when prior minutes/actions were provided -->
## 5. Cross-Meeting Delta / 跨会议追踪对比（可选）

- **Fulfillment Audit / 历史承诺履约**: [Completed / Slipped / Silently Dropped items]
- **Stance Drift / 立场漂移**: [Who shifted from Agree → Hedge, or Object → Silent]
- **Spinning Topics / 空转议题**: [Topics repeating without decision + structural reason]

## 6. Next-Step Strategy & Verification Probes (L4) / 会后策略与探测话术

Prioritized actions within the next 24–48 hours (framed as constructive alignment, never accusatory):

1. **[Priority 1 — Target: Name | Timing: Within 24h]**
   - **Goal / 目的**: [Verify L3 hypothesis or lock down pseudo-action]
   - **Suggested Probe / 推荐话术**: "[Exact low-friction phrasing in source language]"
   - **Watch For / 观察信号**: [What answer confirms vs. refutes the risk]
2. **[Priority 2 — Target: Name | Timing: ...]**
   - ...
