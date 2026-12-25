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
     - Run cross-connector discovery across native **Calendar**, **Enterprise / Workspace Search**, and **Cloud Drive** connectors to locate **all** recording/transcript segments and the attendee list (do not stop at the chat API, and do not treat unrelated third-party note apps as prerequisites).
     - Stage retrieved transcript(s) in `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`) and run `<skill_dir>/scripts/transcript_stats.py` on the **synchronous call transcript(s) only** with `--scheduled-minutes <N>` and `--output-lang "<locked_target_language>"`.
     - **Duration-mismatch re-search & stop gate**: If captured duration is `< 25%` of the scheduled call (even if only 1 transcript URL came back from calendar lookup), re-search native recordings/system events for additional segments. If the full call transcript remains missing or `< 25%` of scheduled duration after exhausting native sources, **STOP** — report the checked sources and duration gap in the locked Target Output Language, and ask whether to wait for the full transcript or explicitly summarize the channel posts only.
     - When full transcript coverage is obtained, treat subsequent channel replies as async follow-up execution and decision overrides.

3. **Handle Purely Async Channel Threads**
   - If verified that no live call is attached to the discussion:
     - Treat the thread as an **Async Alignment / Decision Stream**.
     - Build a strict chronological view (`Initial Proposal -> Debate / Counter-Proposals -> Latest Settled State`) using locatable anchors (`[Chat YYYY-MM-DD HH:MM]`) — never bare `[Chat]`.
     - If posting balance is useful for Track B, you may compute it with `transcript_stats.py` labeled explicitly as **Async Chat Activity (not live talk share)**; never mark silent channel members as "absent" or "disengaged" unless they were directly pinged/assigned an action and failed to reply.
   - Delete `<run_dir>` once synthesis (and optional file export) is complete.
