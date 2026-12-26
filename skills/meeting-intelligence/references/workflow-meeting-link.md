# Workflow B: Meeting Link or Meeting-Thread Intake

Use this workflow when the user provides a **meeting URL, calendar event link, or meeting-bound chat thread** (for example, a Teams `19:meeting_...` thread link, Zoom/Meet/Lark meeting link, or meeting recap link).

## Goal

A meeting link is a container. Before drafting anything, collect:

1. **Every transcript segment** of the live call.
2. **The calendar record**: scheduled length and each invitee's required/optional role.
3. **The chat timeline**, during and after the call, including system and recording events.

## Where To Look (2-Hop Discovery + Reconciliation)

1. **Chat Timeline First**: Pull all messages in the meeting thread for title, date, participants, and post-call follow-ups. Remember Graph/chat APIs often collapse call/recording cards into empty `<systemEventMessage/>` entries with no attachments — empty system events confirm call activity happened even when no recording link appears in chat.
2. **2-Hop Calendar Event Discovery (Mandatory — Do Not Stop at Lookup Summaries)**:
   - **Hop 1**: Query **indexed workspace/enterprise search and meeting-lookup connectors first** (alongside direct calendar APIs) using the title, date, and participants to get `event.url` / `event.id` and `scheduled_minutes`. Direct calendar `get_event` APIs typically return schedule and attendee roles *without* transcript links, whereas indexed meeting/search connectors expose the full event record carrying transcript URLs. **Never treat a lookup response as the full event record**, even when it already shows description, attendees, and a single `transcriptUrl`.
   - **Connector-Suite Circuit Breaker**: If any tool in a connector suite fails with a license, entitlement, or account-setup error, immediately skip that entire connector suite for the rest of the run instead of retrying sibling tools or detouring to empty mail/drive searches.
   - **Hop 2**: Call the document reader / full get-event tool on `event.url` / `event.id`. Because full event responses frequently still expose a singular top-level transcript URL and inline only a short opening VTT preview while hiding additional segment URLs inside double-escaped JSON metadata, run:
     ```bash
     python3 "<skill_dir>/scripts/transcript_stats.py" --extract-urls --stdin
     ```
     (or pass a saved payload file) to extract every deduplicated `transcript_urls` entry, verbatim `iso_dates`, and `optional_attendees` / `non_optional_attendees` losslessly. Fetch **every** distinct URL in `transcript_urls` separately.
3. **Recording-vs-Transcript Reconciliation**: Cross-check workspace search / `/Recordings` purely as a **recording inventory** (how many recording segments & total span exist — never read `.mp4` bytes or treat video metadata flags as proof no text transcript exists). If you observe more recording segments (or a much longer recording span) than the transcripts you fetched, verify you fetched every URL from Step 2 and search native text-transcript sources before ever considering the Coverage Rule stop. Stick to native workspace sources and skip unconnected third-party note apps when native recordings exist.

If the full event still omits attendee roles, check `To:`/`Cc:` in the invite body; otherwise label people `Invited (role unspecified)`. Pass required invitees to `--roster` and only truly optional/CC invitees to `--optional-roster`.

## Recurring Series / Multiple Occurrences Gate (Before Pulling Full Transcripts)

A single `19:meeting_...` thread is often reused across a **recurring meeting series** spanning multiple dates:
- Combine restarted segments of the **same** calendar occurrence, but treat distinct dates/occurrences as **separate sessions** (never merge separate days into one stats run or blended summary).
- When `>= 2` distinct occurrences exist and the user has not already narrowed scope (e.g., named a date, "latest", or "all"), ask before fetching full transcripts — via the host's ask-question tool when available, or explicit choices in chat, in the locked Target Output Language — following `SKILL.md`'s date-anchored choice rule (put the **latest occurrence** first as the recommended default; e.g., `2026-12-23 10:00 UTC+8 — Daily Standup (latest, ~39m)`).
- If the combined recording span is too large for one clean, un-truncated reply, offer chronological batches or separate per-session saved files. In non-interactive hosts, analyze the **single latest occurrence** and list the remaining dated occurrences.

## Parse And Check

- Run the script **per selected session separately** directly on that session's synchronous transcript file(s) (pass `--session-date "<YYYY-MM-DD>"` when analyzing `>= 2` sessions; never mix different days into one call). Create a `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`) and save a unique per-session `stats.json` (e.g., `<run_dir>/<YYYY-MM-DD>-<slug>/stats.json`) **only** when you need `--chunk` reads or staging:
  ```bash
  python3 "<skill_dir>/scripts/transcript_stats.py" "<segment_1>" ["<segment_2>" ...] \
    --roster "<required>" --optional-roster "<optional>" \
    --scheduled-minutes <N> [--session-date "<YYYY-MM-DD>"] \
    [--output "<run_dir>/<YYYY-MM-DD>-<slug>/stats.json"] --summary-only
  ```
- Re-run over the complete set whenever you recover another segment of that session, and check `sources` so two exports of the same recording are not double-counted.
- Apply the **Coverage Rule** in `SKILL.md` per session. Read each transcript in full when it fits cleanly in context; if truncated or too large, read its saved `stats.json` via `--chunk <id|range>` sequentially so no middle section is skipped.
- Keep post-meeting chat as a separate timeline layer to reconcile progress and superseded decisions. For `>= 2` occurrences, follow `references/cross-meeting-diff.md` Section 4. **Always delete `<run_dir>` (if created) before sending your reply.**
