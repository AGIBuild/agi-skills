# Workflow B: Meeting Link or Meeting-Thread Intake

Use this workflow when the user provides a **meeting URL, calendar event link, or meeting-bound chat thread** (for example, a Teams `19:meeting_...` thread link, Zoom/Meet/Lark meeting link, or meeting recap link).

## Core Reality

A meeting link is a **three-part container**: (1) **Live Recording / Transcript**, (2) **Calendar Invite** (scheduled duration and required vs. optional roster), and (3) **In-Meeting & Post-Meeting Chat**.

**Critical connector rule:** Chat APIs almost never return meeting recordings or transcripts directly. Finding only chat tools in the chat connector does NOT mean no transcript exists.

## Mandatory 4-Step Discovery & Coverage Sequence

Complete Steps 1–3 **before** drafting anything.

1. **Pull Chat, Thread Metadata & System Events First (for Lookup Clues)**
   - Retrieve thread metadata (topic/title, creation date, participants) and all messages across the thread — **including system events / recording cards** (which often reveal restarted recordings or multiple transcript artifacts).
   - Extract lookup keys: exact meeting title/topic, meeting date(s), organizer and active participants, and any cues that a live call happened (recap messages, "as discussed", action checklists, multi-day follow-ups).

2. **Cross-Connector Discovery Across Native Ecosystem First (Required)**
   - Always prioritize connectors native to the meeting's own platform/workspace (Calendar, Enterprise/Workspace Search, Cloud Drive/SharePoint/OneDrive) before mentioning any third-party note-taking app. Never treat an unconnected third-party note tool as a prerequisite for a native meeting recording.
   - Whenever Calendar, Enterprise/Workspace Search, or Cloud Drive connectors exist, actively query **all available layers** using the extracted meeting title, date window, and participant names:
     - **Calendar connector**: Fetch the event for scheduled duration (`scheduled_minutes`) and attendee roles. **Honest attendee-role rule**: if the calendar API returns a flat attendee list without required/optional metadata, inspect the invite body (`To:` vs. `Cc:`); if still unspecified, label them `Invited (role unspecified)` — never assume everyone is `Required`.
     - **Enterprise / Workspace Search & Meeting-Lookup connectors**: Search by meeting title, date, or participants for transcript URLs, recording files, and meeting documents.
     - **Cloud Drive / SharePoint / OneDrive connectors**: Search recordings folders for **all** transcript/recording files matching the meeting title and date.

3. **Duration-Mismatch Re-Search (Multi-Segment Recording Trap)**
   - Calendar meeting-lookup APIs often expose only a **single** `transcriptUrl` field — which can point to a brief opening/restarted stub (e.g., 1–2 minutes when recording was stopped and restarted for the main call).
   - **Trigger**: Check captured transcript duration against the scheduled (or chat-implied) call duration (pass `--scheduled-minutes <N>` to `transcript_stats.py` and check `INCOMPLETE_TRANSCRIPT_DURATION`). Note: a single speaker label alone is NOT an error (a solo presentation or collapsed diarization can still have full duration) — **duration mismatch is the trigger**.
   - **Required action on duration mismatch**: Do NOT stop at the first transcript URL. Enumerate **all** recording and transcript artifacts for that meeting date/title across Enterprise Search, Cloud Drive `/Recordings`, and chat recording system events; compare creation/update spans to locate the main segment(s); pass all retrieved segments to `transcript_stats.py` (it unwraps escaped envelopes, de-duplicates repeated exports, and concatenates distinct segments).

4. **Coverage Sufficiency Stop Gate (Stop-Before-Synthesize)**
   - **Sufficient-coverage path (full or multi-segment transcript retrieved)**:
     - Stage transcript(s) in `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`).
     - Run `<skill_dir>/scripts/transcript_stats.py` **only on the synchronous call transcript(s)** with `--roster`, `--optional-roster`, `--scheduled-minutes <N>`, and `--output-lang "<locked_target_language>"`. Never mix async chat into call talk share.
     - For long calls (`recommended_map_reduce: true`), read chunks via `--chunk <id>`.
     - Keep post-meeting chat as a separate timeline layer to reconcile execution progress and superseded decisions.
   - **Hard Stop on Missing or Truncated Primary Transcript**:
     - If after exhausting native Calendar, Enterprise Search, and Cloud Drive connectors, the live call transcript is still **missing** OR its captured duration is **severely truncated (`< 25%` of scheduled duration, e.g., `INCOMPLETE_TRANSCRIPT_DURATION`)**:
       - **STOP immediately.** Do **NOT** generate a full Track A/B report or speculative L3 subtext on an incomplete meeting — missing the bulk of a call produces inverted conclusions.
       - Reply concisely **in the locked Target Output Language** with:
         1. Exact sources & search keys checked, and the duration gap (e.g., captured `00:01:23` vs. scheduled `60m`).
         2. Concrete ways the user can unblock full analysis (granting access to the native recording/transcript or exporting the full `.vtt` locally).
         3. One clear choice: wait for the full transcript before analyzing, or explicitly proceed with a **chat-only summary** (no call-level conclusions or subtext claims about the call).
       - **Forbidden**: Skipping calendar/search/drive checks and writing "I did not check the calendar invite," or blaming an unrelated third-party note app when native recordings exist.
   - Delete `<run_dir>` once done.
