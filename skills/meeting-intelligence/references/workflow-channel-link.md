# Workflow C: Channel or Group-Chat Link Intake

Use this workflow when the user provides a **team channel link, channel thread, or general group chat link** (for example, a Teams `/l/channel/...` URL, Slack channel/thread URL, or general project group chat) rather than a single meeting-bound link.

## Core Reality

A channel is a **multi-topic collaboration stream**, not a single call. It may contain:
- One or more **embedded live meetings** (meeting cards, recording posts, recap summaries, or follow-up threads after a live call), OR
- A **purely async decision / alignment thread** spanning hours or days.

## Structured Discovery Sequence

1. **Bound the Scope & Fetch Messages**
   - If the link points to a specific thread, pull the full thread (root post + all replies).
   - If the link points to a busy channel root with no date range specified, scope to the latest coherent discussion/meeting cycle (or ask only if multiple unrelated active threads are equally plausible) and state the exact date window covered.

2. **Detect Embedded Live Calls**
   - Inspect posts, replies, system messages, and attachments for any sign of a live call: meeting start/end cards, recording/transcript links, recap posts ("summary from today's call"), or references to an earlier live review.
   - **If an embedded live call is detected**:
     - Extract the call's title, date, and participants.
     - Run cross-connector discovery across **Calendar**, **Enterprise / Workspace Search**, and **Cloud Drive** connectors to locate the live transcript and required/optional invitee roster (do not stop just because the chat API has no transcript endpoint).
     - Stage any retrieved transcript in `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`), run `<skill_dir>/scripts/transcript_stats.py` on the **synchronous call transcript(s) only**, and treat channel replies as async follow-up execution and decision overrides.
     - If cross-connector lookups return empty or no access, mark both tracks **Partial input** and state which sources and search keys were queried.

3. **Handle Purely Async Channel Threads**
   - If verified that no live call is attached to the discussion:
     - Treat the thread as an **Async Alignment / Decision Stream**.
     - Build a strict chronological view (`Initial Proposal -> Debate / Counter-Proposals -> Latest Settled State`) using locatable anchors (`[Chat YYYY-MM-DD HH:MM]`) — never bare `[Chat]`.
     - If posting balance is useful for Track B, you may compute it with `transcript_stats.py` labeled explicitly as **Async Chat Activity (not live talk share)**; never mark silent channel members as "absent" or "disengaged" unless they were directly pinged/assigned an action and failed to reply.
   - Delete `<run_dir>` once synthesis (and optional file export) is complete.
