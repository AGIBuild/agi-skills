# Workflow B: Meeting Link or Meeting-Thread Intake

Use this workflow when the user provides a **meeting URL, calendar event link, or meeting-bound chat thread** (for example, a Teams `19:meeting_...` thread link, Zoom/Meet/Lark meeting link, or meeting recap link).

## Goal

A meeting link is a container. Before drafting anything, collect:

1. **Every transcript segment** of the live call.
2. **The calendar record**: scheduled length and each invitee's required/optional role.
3. **The chat timeline**, during and after the call, including system and recording events.

## Where To Look

Start with the chat thread to get the title, date, and participants, then read the **full calendar event record**. **Important**: even the full event response often exposes a singular top-level transcript URL and inlines only the first short VTT preview — scan the event's complete metadata/escaped JSON fields for plural transcript URL arrays (and full attendee `isOptional`/RSVP details) and fetch every distinct transcript URL separately. Use whatever else the workspace offers until the goal is met: a meeting-transcript API, workspace search for text transcript documents, or drive search for text files. Stick to native workspace sources and do not detour to unconnected third-party note apps when native recordings exist.

If the record gives no attendee roles, check `To:`/`Cc:` in the invite body; otherwise label people `Invited (role unspecified)`. Pass required invitees to `--roster` and only truly optional/CC invitees to `--optional-roster`.

## Parse And Check

- Stage transcripts in a single `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`) and run the script on **synchronous call transcripts only**:
  ```bash
  python3 "<skill_dir>/scripts/transcript_stats.py" "<segment_1>" ["<segment_2>" ...] \
    --roster "<required>" --optional-roster "<optional>" \
    --scheduled-minutes <N> --output "<run_dir>/stats.json" --summary-only
  ```
- Re-run it over the complete set whenever you recover another segment.
- When it concatenates more than one input, check `sources`: two exports of the same recording must not both be counted, so keep the fuller one and re-run.
- Apply the **Coverage Rule** in `SKILL.md` (if triggered, stop and wait for the user's choice rather than writing an unrequested chat-only report).
- Read the transcript in full when it fits cleanly in context; use `--chunk <id>` only if it is too large for a single read or truncated by host limits, reading every chunk sequentially so no middle section is skipped.
- Keep post-meeting chat as a separate timeline layer to reconcile progress and superseded decisions. **Always delete `<run_dir>` before sending your reply — even in chat-only delivery.**
