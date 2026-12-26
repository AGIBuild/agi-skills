# Workflow C: Channel or Group-Chat Link Intake

Use this workflow when the user provides a **team channel link, channel thread, or general group chat link** (for example, a Teams `/l/channel/...` URL, Slack channel/thread URL, or general project group chat) rather than a single meeting-bound link.

## Core Reality & Channel API Blind Spots

A channel is a **multi-topic collaboration stream**, not a single call. It may hold **multiple distinct live meetings** (each potentially with multiple restarted recording segments) alongside async discussions.

**Three silent blind spots in channel-message APIs (why models miss channel recordings):**
1. **Short page limits & omitted replies**: Channel-message tools typically return only the newest 20–50 top-level posts (often without pagination) and **omit thread replies** where meeting recaps and recording posts live.
2. **Empty system events**: Chat/Graph APIs routinely strip meeting-started / recording-ready cards down to an empty `<systemEventMessage/>` with zero attachments — **seeing no recording card in messages does NOT mean no video meeting happened**.
3. **Channel recordings live in Team storage, not always personal calendar**: Channel meetings usually save recordings in the **Team's SharePoint / Shared Drive folder (`/<Channel Name>/Recordings`)** and may not appear in the user's personal calendar lookup.

## Structured Discovery Sequence

### 1. Build a 3-Plane Meeting Inventory (Before Concluding "No Calls" or Asking the User)
- **If the link points to a specific thread**: pull the root post **and all replies** (`list_message_replies` / thread reader), plus system events and attachments.
- **If the link points to a channel root**: query **all three native planes** within the requested date window (or the latest coherent activity window if none was given) and state the exact window covered:
  1. **Plane 1 — Channel posts + replies**: fetch top-level posts (maximize page size / paginate if supported) AND fetch replies on any thread mentioning a call, recap, agenda, or empty `<systemEventMessage/>`.
  2. **Plane 2 — Workspace / Enterprise Search**: search by **channel name / team name** (plus date window if given) across calendar events, transcripts, and recordings — catches meetings pushed past the message-page cap or hidden behind `<systemEventMessage/>`.
  3. **Plane 3 — Team Drive / SharePoint `/<Channel Name>/Recordings`**: list recording files strictly as a **completeness inventory** (exact meeting titles, dates, timestamps, and segment counts). Never read `.mp4` bytes or treat video metadata as proof no text transcript exists.
- **Group segments into distinct meetings**: combine stopped/restarted recording segments of the **same** call (same title/date, adjacent timestamps) into **one** meeting — never present two segments of one call as two meetings.

### 2. Scope Selection When Multiple Distinct Meetings Exist
- If the user already narrowed the target (named a date/meeting, "latest", or "all"), proceed without asking.
- If one recent meeting is clearly the active focus (e.g., active follow-up replies while older recordings are stale from earlier cycles) OR the host is running non-interactively without a user-input channel, analyze that **single active/latest meeting**, state its explicit date and title, and list the remaining dated meetings so the user can ask for any of them next — never silently merge multiple meetings.
- Otherwise, **before pulling full transcripts**, list all discovered meetings from the 3-plane inventory and **ask the user** — via the host's ask-question tool when available, or explicit choices in chat, in the locked Target Output Language — following `SKILL.md`'s date-anchored choice rule (e.g., `2026-12-23 09:00 UTC+8 — Release Check (~30m)`, `All 3 meetings (2026-12-19 to 2026-12-23, separately)`). If the combined recording span is too large for one clean, un-truncated reply, offer chronological batches or separate per-session saved files.

### 3. Retrieve, Reconcile & Parse Each Selected Live Call
For **each** selected meeting:
1. **2-Hop Calendar Event Discovery (Mandatory — Do Not Stop at Lookup Summaries)**:
   - **Hop 1**: Query **indexed workspace/enterprise search and meeting-lookup connectors first** (alongside direct calendar APIs) using the exact meeting title, date, and organizer (from Plane 1–3; channel meetings missing from personal calendar are often indexed in workspace calendar search or the organizer's calendar, whereas direct calendar `get_event` APIs usually omit transcript links). Treat any lookup result as a **summary** even when it returns description, attendees, and one `transcriptUrl`. If any connector suite returns a license, entitlement, or account-setup error, immediately skip that entire suite for the rest of the run.
   - **Hop 2**: Call the document reader / full get-event tool on the event's own `event.url` / `event.id`. If the full response contains dense/escaped metadata or inlines only a short opening VTT, run:
     ```bash
     python3 "<skill_dir>/scripts/transcript_stats.py" --extract-urls --stdin
     ```
     (or pass a saved payload file) to extract **every** deduplicated `transcript_urls` entry, verbatim `iso_dates`, and `optional_attendees` / `non_optional_attendees` losslessly. Fetch every distinct transcript URL separately.
2. **Recording-vs-Transcript Reconciliation**: Compare `recording segments observed` (from Plane 1–3) against `transcript segments fetched`. If recordings outnumber fetched transcripts or captured transcript duration is far shorter than the recording span, fetch any remaining URLs from `transcript_urls` and search workspace text-transcript documents by exact recording title/date/organizer (stick to native workspace sources; skip unconnected third-party note apps).
3. **Run Stats Per Meeting Separately**: Run `<skill_dir>/scripts/transcript_stats.py` directly on that single meeting's synchronous transcript file(s) with `--roster`, `--optional-roster`, `--scheduled-minutes <N>`, `--session-date "<YYYY-MM-DD>"` (when analyzing `>= 2` meetings), and `--summary-only`. Create `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`) and `--output` a unique per-meeting `stats.json` (e.g., `<run_dir>/<YYYY-MM-DD>-<slug>/stats.json`) **only** when `--chunk` reads or staging are needed. Re-run over the full recovered set when another segment is added, and check `sources` so two exports of one recording are not double-counted. **Never mix different meetings into one speaker-stats table.**
4. **Apply Coverage Rule & Read Content**: Apply the **Coverage Rule** in `SKILL.md` per meeting. Read each transcript in full when it fits cleanly in context (if truncated or too large, read its saved `stats.json` via `--chunk <id|range>`, e.g., `--chunk 1-4`), and treat later channel replies to that meeting as a separate async layer (never mix into live talk share).
5. **Multi-Meeting Synthesis & Cleanup**: When analyzing `>= 2` meetings, follow `references/cross-meeting-diff.md` Section 4. **Always delete `<run_dir>` (if created) before sending your reply.**

### 4. Handle Purely Async Channel Threads
- Only after the 3-Plane Inventory confirms no live call is attached to the discussion:
  - Treat the thread as an **Async Alignment / Decision Stream**.
  - Build a strict chronological view (`Initial Proposal -> Debate / Counter-Proposals -> Latest Settled State`) using locatable anchors (`[Chat YYYY-MM-DD HH:MM]`) — never bare `[Chat]`.
  - If posting balance is useful for Track B, you may compute it with `transcript_stats.py --format <layout>` labeled explicitly as **Async Chat Activity (not live talk share)**; never mark silent channel members as "absent" or "disengaged" unless they were directly pinged/assigned an action and failed to reply.
- **Always delete `<run_dir>` (if created) before sending your reply.**
