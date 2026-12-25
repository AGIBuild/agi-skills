# Workflow C: Channel or Group-Chat Link Intake

Use this workflow when the user provides a **team channel link, channel thread, or general group chat link** (for example, a Teams `/l/channel/...` URL, Slack channel/thread URL, or general project group chat) rather than a single meeting-bound link.

## Core Reality

A channel is a **multi-topic collaboration stream**, not a single call. It may contain:
- One or more **embedded live meetings** (meeting cards, recording posts, recap summaries, or follow-up threads after a live call), OR
- A **purely async decision / alignment thread** spanning hours or days.

## Structured Discovery Sequence

1. **Bound the Scope & Fetch Messages**
   - If the link points to a specific thread, pull the full thread (root post + all replies, plus system messages and attachments).
   - If the link points to a busy channel root with no date range specified, scope to the latest coherent discussion/meeting cycle (or ask only if multiple unrelated active threads are equally plausible) and state the exact date window covered.

2. **Detect & Retrieve Embedded Live Calls (Ordered Discovery Ladder)**
   - Inspect posts, replies, system messages, and attachments for any sign of a live call: meeting start/end cards, recording/transcript links, recap posts ("summary from today's call"), or references to an earlier live review.
   - **If an embedded live call is detected**:
     1. Extract the call's title, date(s), organizer, and participants. Always prioritize native workspace connectors before mentioning any unconnected third-party note app.
     2. **Calendar Lookup → Expand Full Event Document First**: Locate the matching calendar event and **read the full calendar event document/record itself** (not just the search/lookup summary, which often truncates plural transcript arrays to a single short stub and drops attendee `isOptional`/RSVP flags). Extract **all** transcript URLs and true attendee roles (if roles are still absent, check invite `To:`/`Cc:` or label `Invited (role unspecified)`). If full calendar-event access is unavailable/unauthorized, carry any candidate transcript URL from the lookup summary into step 3 (run `transcript_stats.py` first to verify coverage) and then walk step 4's fallback ladder if missing or incomplete.
     3. **Read All Segments & Run Stats**: Stage retrieved transcript(s) in `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`) and run `<skill_dir>/scripts/transcript_stats.py` on the **synchronous call transcript(s) only** with `--roster`, `--optional-roster`, `--scheduled-minutes <N>`, and `--output-lang "<locked_target_language>"`. Verify `INCOMPLETE_TRANSCRIPT_DURATION`, `COVERAGE_UNVERIFIABLE`, and `PARTIAL_COVERAGE_CHECK` against calendar/recording metadata (and against chat/recap-implied call length when no scheduled duration baseline is available).
     4. **Incomplete-Coverage Fallback + Re-Run on Recovery**: If transcript is missing or coverage is incomplete/unverified, check native platform meeting-transcript API (if licensed) → Enterprise Search for **text transcript documents** (`Transcript` + title/date) → Cloud Drive for standalone **text** files (`.vtt`, `.srt`, `.docx`, `.txt`). Whenever fallback search recovers additional segment(s), fetch them into `<run_dir>` and **re-run `transcript_stats.py` over the complete recovered set**. **Video-file anti-trap**: Never treat a Cloud Drive `.mp4` `FILE_TOO_LARGE` error or video metadata flag (e.g., `isTranscriptionAllowed: false`) as proof no text transcript exists, and never open an unauthenticated headless browser to an SSO video page unless asked.
     5. **Hard Stop Gate**: After exhausting native text-transcript sources, **STOP** if ANY of these holds: (a) live transcript is missing, (b) `INCOMPLETE_TRANSCRIPT_DURATION`, (c) unresolved `COVERAGE_UNVERIFIABLE` (untimed or absent duration baseline that cannot be verified complete from calendar/recording/chat cues), or (d) unresolved `PARTIAL_COVERAGE_CHECK` (`< 60%` span without evidence the call ended early). Report checked sources, duration gap, and concrete unblock steps in the locked Target Output Language, and ask whether to wait for the full transcript or explicitly summarize the channel posts only.
     6. **Reconcile Follow-Ups**: When sufficient transcript coverage is obtained, read long-call chunks via `--chunk <id>` and treat subsequent channel replies as a separate async follow-up layer tracking execution progress and superseded decisions.

3. **Handle Purely Async Channel Threads**
   - If verified that no live call is attached to the discussion:
     - Treat the thread as an **Async Alignment / Decision Stream**.
     - Build a strict chronological view (`Initial Proposal -> Debate / Counter-Proposals -> Latest Settled State`) using locatable anchors (`[Chat YYYY-MM-DD HH:MM]`) — never bare `[Chat]`.
     - If posting balance is useful for Track B, you may compute it with `transcript_stats.py` labeled explicitly as **Async Chat Activity (not live talk share)**; never mark silent channel members as "absent" or "disengaged" unless they were directly pinged/assigned an action and failed to reply.
   - Delete `<run_dir>` once synthesis (and optional file export) is complete.

## Channel-Intake Anti-Patterns

- **Chat-only tunnel vision**: Assuming no call happened because the chat connector only exposes message tools — always scan for recap/recording clues and expand the matching calendar event document.
- **Mixing call and channel activity**: Never combine async channel replies into live speaker talk share or treat a call participant who did not reply in chat as "silent."
- **Partial-stub synthesis**: Never fabricate call-level L3 subtext when only a `< 25%` opening stub was retrieved — stop and ask first.
