# Workflow B: Meeting Link or Meeting-Thread Intake

Use this workflow when the user provides a **meeting URL, calendar event link, or meeting-bound chat thread** (for example, a Teams `19:meeting_...` thread link, Zoom/Meet/Lark meeting link, or meeting recap link).

## Core Reality

A meeting link is a **three-part container**: (1) **Live Recording / Transcript**, (2) **Calendar Invite** (scheduled duration and required vs. optional roster), and (3) **In-Meeting & Post-Meeting Chat**.

**Critical connector rule:** Chat APIs almost never return meeting recordings or transcripts directly. Finding only chat tools in the chat connector does NOT mean no transcript exists.

## Mandatory 3-Step Discovery Sequence

Complete Steps 1 and 2 **before** drafting anything.

1. **Pull Chat & Thread Metadata First (for Lookup Clues)**
   - Retrieve thread metadata (topic/title, creation date, participants) and all messages across the thread.
   - Extract lookup keys: exact meeting title/topic, meeting date(s), organizer and active participants, and any cues that a live call happened (recap messages, "as discussed", action checklists, multi-day follow-ups).

2. **Cross-Connector Discovery for Calendar Invite & Live Transcript (Required)**
   - Whenever Calendar, Enterprise/Workspace Search, or Cloud Drive connectors exist in the environment, actively query **all available layers** using the extracted meeting title, date window, and participant names:
     - **Calendar connector**: Fetch the event for scheduled vs. actual time and **required vs. optional attendee lists**.
     - **Enterprise / Workspace Search & Meeting-Lookup connectors**: Search by meeting title, date, or participants for a `transcriptUrl`, meeting transcript document, or recording artifact, then fetch its full content.
     - **Cloud Drive / SharePoint / OneDrive connectors** (if transcript still not found): Search for `.vtt` / transcript / recording files matching the meeting title and date.
   - If multiple transcript exports are returned, pass all of them to `transcript_stats.py` — it automatically unwraps escaped envelopes and de-duplicates identical exports.

3. **Gate Before Synthesis**
   - **Full-source path (transcript retrieved)**:
     - Stage downloaded transcript(s) in `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`).
     - Run `<skill_dir>/scripts/transcript_stats.py` **only on the synchronous call transcript(s)** with `--roster` (required) and `--optional-roster` (optional/CC). Never mix async chat into call talk share.
     - For long calls (`recommended_map_reduce: true`), read chunks via `--chunk <id>`.
     - Keep post-meeting chat as a separate timeline layer to reconcile execution progress and superseded decisions.
   - **Strict Partial-Input Fallback (last resort only)**:
     - Enter `Partial input` mode **only** if (a) no Calendar, Search, or Drive connectors exist in your environment, OR (b) you actually queried those connectors with the meeting title/date/participants and received empty or access-denied results.
     - **Forbidden**: Skipping calendar/search lookup and writing "I did not check the calendar invite."
     - At the top of both tracks, state clearly which sources and query keys were checked and why the live transcript could not be retrieved.
     - You may run `transcript_stats.py` on chat messages only if labeled explicitly as **Async Chat Activity (not live call talk share)**; never infer live-meeting silence or disengagement for people who did not post in chat.
   - Delete `<run_dir>` after synthesis (and optional file export).
