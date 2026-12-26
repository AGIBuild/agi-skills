# Workflow C: Channel or Group-Chat Link Intake

Use this workflow when the user provides a **team channel link, channel thread, or general group chat link** (for example, a Teams `/l/channel/...` URL, Slack channel/thread URL, or general project group chat) rather than a single meeting-bound link.

## Core Reality

A channel is a **multi-topic collaboration stream**, not a single call. It may contain:
- One or more **embedded live meetings** (meeting cards, recording posts, recap summaries, or follow-up threads after a live call), OR
- A **purely async decision / alignment thread** spanning hours or days.

## Structured Discovery Sequence

1. **Bound the Scope & Fetch Messages**
   - If the link points to a specific thread, pull the full thread (root post + all replies, plus system messages and attachments).
   - If the link points to a channel root, fetch recent channel posts/system cards (within the user's date window if given, otherwise the latest coherent activity window) and state the exact date window covered.

2. **Detect & Retrieve Embedded Live Calls**
   - Inspect posts, replies, system messages, and attachments for any sign of a live call: meeting start/end cards, recording/transcript links, recap posts ("summary from today's call"), or references to an earlier live review.
   - **When multiple distinct live meetings exist in the channel** (do NOT treat stopped/restarted recording segments of the **same** call as separate meetings — combine those into one meeting):
     - If the user already narrowed the target (e.g., named a meeting, date, "latest", or "all"), proceed without asking.
     - If one recent meeting is clearly the active focus (e.g., active follow-up replies while older recordings are stale from earlier cycles) OR the host is running non-interactively without a user-input channel, state which meeting you selected and proceed.
     - Otherwise, **before pulling full transcripts**, list the discovered meetings concisely (date/time, title, brief topic/host clue) and **ask the user** — using the host's ask-question / interactive prompt tool when available, or a concise numbered choice in chat, in the locked Target Output Language — whether to analyze **one specific meeting**, **selected meetings**, or **all of them** (if many meetings appear, suggest narrowing to a date window or the latest few so analysis stays sharp).
   - **For each selected embedded live call**:
     1. Collect every transcript segment and the full calendar event record (scheduled length, required/optional roles). Even the full event response often inlines only the first short VTT preview and keeps a singular top-level transcript field — inspect the event's complete metadata/escaped JSON fields for plural transcript URL arrays and fetch every distinct URL separately. Stick to native workspace sources before mentioning any third-party note app. Without role data, label people `Invited (role unspecified)`.
     2. Stage that meeting's transcript(s) in `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`) and run `<skill_dir>/scripts/transcript_stats.py` on **that single call's synchronous transcript(s) only** with `--roster`, `--optional-roster`, `--scheduled-minutes <N>`, `--output "<run_dir>/stats.json"`, and `--summary-only`. Re-run over the complete set when you recover another segment, and check `sources` so two exports of one recording are not both counted. **Never mix different meetings into one speaker-stats table.**
     3. Apply the **Coverage Rule** in `SKILL.md` (if triggered, stop and wait for user choice).
     4. Read the transcript in full when it fits cleanly in context (use `--chunk <id>` on demand only if truncated or too large for one read), and treat later channel replies to that meeting as a separate async layer that tracks progress and superseded decisions. Never mix them into live talk share, and never call a participant "silent" for not replying in the channel.
     5. If analyzing **multiple or all** meetings, produce separate per-meeting stats/summaries in chronological order and follow the cross-meeting delta reference linked in `SKILL.md` Step 2 to highlight commitment fulfillment and stance drift across them. **Always delete `<run_dir>` before sending your reply — even in chat-only mode.**

3. **Handle Purely Async Channel Threads**
   - If verified that no live call is attached to the discussion:
     - Treat the thread as an **Async Alignment / Decision Stream**.
     - Build a strict chronological view (`Initial Proposal -> Debate / Counter-Proposals -> Latest Settled State`) using locatable anchors (`[Chat YYYY-MM-DD HH:MM]`) — never bare `[Chat]`.
     - If posting balance is useful for Track B, you may compute it with `transcript_stats.py --format <layout>` labeled explicitly as **Async Chat Activity (not live talk share)**; never mark silent channel members as "absent" or "disengaged" unless they were directly pinged/assigned an action and failed to reply.
   - Delete `<run_dir>` once synthesis (and optional file export) is complete.
