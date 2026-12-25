# Workflow B: Meeting Link or Meeting-Thread Intake

Use this workflow when the user provides a **meeting URL, calendar event link, or meeting-bound chat thread** (for example, a Teams `19:meeting_...` thread link, Zoom/Meet/Lark meeting link, or meeting recap link).

## Core Reality

A meeting link is a **three-part container**: (1) **Live Recording / Transcript**, (2) **Calendar Invite** (scheduled duration and required vs. optional roster), and (3) **In-Meeting & Post-Meeting Chat**.

**Two critical connector realities:**
- Chat APIs almost never return meeting recordings or transcripts directly. Finding only chat tools does NOT mean no transcript exists.
- Cloud Drive `/Recordings` folders typically store only the binary `.mp4` video — **not** standalone `.vtt` files. Text transcripts are frequently indexed as separate artifacts attached directly to the **calendar event / online meeting record**.

## Ordered Text-Transcript Discovery Ladder

Execute Steps 1–4 **in order** before drafting anything. Always prioritize connectors native to the meeting's own workspace before ever mentioning an unconnected third-party note app.

1. **Pull Chat, Thread Metadata & System Events First (Lookup Clues)**
   - Retrieve thread metadata (topic/title, creation date, participants) and all messages across the thread — **including system events / recording cards** (which often reveal restarted recordings or multiple segments).
   - Extract exact lookup keys: meeting title/topic, meeting date(s), organizer/active participants, and live-call cues (recaps, "as discussed", multi-day follow-ups).

2. **Calendar Lookup → Expand the FULL Calendar Event Document (Primary Default)**
   - Query the native Calendar or Meeting-Lookup connector using title, date window, and participants to locate the event (`event.url` / `event.id`, scheduled duration `scheduled_minutes`).
   - **CRITICAL — Never stop at the search/lookup summary projection**: Calendar-search and meeting-lookup APIs routinely collapse multi-segment recordings into a **single** `transcriptUrl` (often pointing to a 1–2 minute false-start stub before recording was restarted) and strip attendee role flags into a flat list.
   - **Required action**: Call the workspace/enterprise **document reader or full get-event tool on the calendar event's own URL/ID** to inspect the complete event payload:
     - Extract **every** transcript URL from any plural transcript array or attached transcript documents (not just the singular summary field).
     - Extract explicit **required vs. optional (`isOptional`) and RSVP** attendee fields. Only if the full event document still omits role flags should you inspect `To:` vs. `Cc:` in the invite body or label them `Invited (role unspecified)` — never assume everyone is `Required`.
   - **If full calendar-event access is unavailable or unauthorized**: Carry any candidate transcript URL already returned by the lookup summary into Step 3 (stage and run `transcript_stats.py` first so its coverage is measured), then walk Step 3's fallback ladder if missing or incomplete.

3. **Read All Transcript Segments & Verify Coverage (Fallback Ladder + Re-Run on Recovery)**
   - Read every distinct transcript URL obtained from Step 2, stage the raw transcript(s) in `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`), and run `<skill_dir>/scripts/transcript_stats.py` **only on synchronous call transcript(s)** with `--roster`, `--optional-roster`, `--scheduled-minutes <N>`, and `--output-lang "<locked_target_language>"` (the script unwraps single- or nested-escaped connector exports, drops only exact/subset duplicate copies, avoids double-counting overlapping near-duplicates, and concatenates distinct segments).
   - **Coverage verification**: Treat wall-clock duration as a minimum floor, not proof of completeness. Check `INCOMPLETE_TRANSCRIPT_DURATION` (span `< 25%` or explicit spoken content `< 10%` of scheduled duration), `COVERAGE_UNVERIFIABLE` (missing timestamps), and `PARTIAL_COVERAGE_CHECK` (span `< 60%`) against calendar/recording metadata — and when no scheduled duration baseline is available, verify completeness against recording duration or chat/recap cues before proceeding. Note: a single speaker label alone is NOT an error (solo talks and collapsed diarization are valid) — **incomplete or unverified coverage is the trigger**.
   - **If no transcript was found OR coverage is incomplete/unverified**, walk these fallbacks in order:
     1. Native platform meeting-transcript API (if authorized and licensed in the workspace).
     2. Enterprise / Workspace Search targeted at **text transcript documents** (`Transcript` + meeting title/date) rather than video files.
     3. Cloud Drive / SharePoint / OneDrive search for standalone **text** files (`.vtt`, `.srt`, `.docx`, `.txt`) only.
   - **Mandatory re-entry on recovery**: Whenever any fallback step uncovers additional transcript segment(s), fetch them into `<run_dir>` and **re-run `transcript_stats.py` over the complete recovered segment set** to recompute coverage before entering Step 4.
   - **Video-file anti-trap**: A `FILE_TOO_LARGE` read error on a Cloud Drive `.mp4` or video-item metadata flags (such as `isTranscriptionAllowed: false` on a DriveItem) does **NOT** prove no text transcript exists. Never conclude "transcription was disabled" from `.mp4` metadata alone without exhausting the full calendar event record and text-transcript search first.

4. **Coverage Sufficiency Stop Gate (Stop-Before-Synthesize)**
   - **Sufficient-coverage path**: For long calls (`recommended_map_reduce: true`), read every chunk sequentially via `--chunk <id>`. Keep post-meeting chat as a separate timeline layer to reconcile execution progress and superseded decisions. Delete `<run_dir>` once done.
   - **Hard Stop Conditions** (after exhausting Steps 1–3, **STOP immediately** if ANY applies):
     - Primary live-call transcript is **missing**;
     - `INCOMPLETE_TRANSCRIPT_DURATION` (span `< 25%` or explicit spoken content `< 10%`);
     - Unresolved `COVERAGE_UNVERIFIABLE` (untimed transcript or missing duration baseline where completeness cannot be verified from calendar/recording/chat cues); OR
     - Unresolved `PARTIAL_COVERAGE_CHECK` (span `< 60%` without calendar/recording/chat evidence confirming the call actually ended early).
   - **When stopped**: Do **NOT** generate a full Track A/B report or speculative L3 subtext on an incomplete/unverified call — missing the bulk of a call produces inverted conclusions. Reply concisely **in the locked Target Output Language** with:
       1. Exact sources & keys checked and the duration gap (e.g., captured `00:01:23` vs. scheduled `60m`).
       2. Concrete ways to unblock full analysis (granting access to the native transcript source or exporting/pasting the `.vtt`/transcript text).
       3. One clear choice: wait for the full transcript before analyzing, or explicitly proceed with a **chat-only summary** (no call-level conclusions or subtext claims).
     - **Forbidden**: Skipping calendar/event expansion and writing "I did not check the calendar invite," blaming an unconnected third-party note app, or opening an unauthenticated headless browser to an SSO/MFA-gated video player unless the user explicitly asks to sign in there.

## Link-Intake Anti-Patterns (Learned From Production Failures)

| Pitfall | Why It Fails | Correct Move |
| :--- | :--- | :--- |
| Stopping at the singular `transcriptUrl` from calendar search | Recording stop/restart creates a 1–2 min opening stub in `[0]` while the full call sits in `[1]` | Read the **full calendar event document** itself and fetch every URL in its plural transcript list |
| Jumping straight to Cloud Drive `/Recordings` `.mp4` files | `.mp4` triggers `FILE_TOO_LARGE`, and DriveItem flags like `isTranscriptionAllowed: false` falsely imply no transcript exists | Exhaust full calendar-event & text-transcript paths first; never treat video metadata as proof no text transcript exists |
| Synthesizing full Track A/B on a `< 25%` stub | Missing 95%+ of the call inverts who dominated and what was decided | Trigger Step 4 Hard Stop Gate and ask the user how to proceed |
| Opening an unauthenticated browser to a stream video URL | Hits corporate SSO/MFA wall and wastes a user turn | Stick to authorized text-transcript APIs; only use interactive browser capture if the user explicitly asks |
