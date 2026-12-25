# Workflow A: Local File or Pasted Transcript Intake

Use this workflow when the user provides local transcript file(s) (`.vtt`, `.srt`, `.txt`, `.md`, or saved connector exports) or pastes transcript text directly.

## Steps

1. **Stage Per-Run Temp Directory**
   - Create a temporary directory outside the skill folder: `mktemp -d /tmp/mi-XXXXXX` (`<run_dir>`).
   - Keep working in the user's current directory so relative paths resolve cleanly.

2. **Run Deterministic Stats & Chunking**
   - Invoke `<skill_dir>/scripts/transcript_stats.py` on the synchronous transcript file(s) only (do not mix async chat into call talk share; multiple exports of the same call are de-duplicated automatically, and distinct segments are concatenated):
     ```bash
     python3 "<skill_dir>/scripts/transcript_stats.py" "<transcript_path>" ["<segment_2>" ...] \
       --roster "<required_attendees_if_known>" \
       --optional-roster "<optional_or_cc_attendees>" \
       --scheduled-minutes "<scheduled_duration_if_known>" \
       --output "<run_dir>/stats.json" \
       --summary-only
     ```
   - For pasted text, pass `--stdin` instead of file paths.
   - Only VTT and SRT are detected automatically. For other layouts, read the first lines yourself and name one with `--format inline|block|colon`. Leave it unset for notes: in `Decision: ...` or `Risk: ...` the prefix is a label, not a person.
   - **Hard parse gate**: Exit code `1` means the transcript envelope could not be parsed faithfully. Inspect and fix the source — never synthesize from a broken 1-turn parse.

3. **Inspect Signals Before Reading Full Text**
   - Check `has_speaker_labels`, `has_timestamps`, `duration_formatted`, `sources`, `deduplicated_sources`, and `quality_warnings`.
   - Record `stats_markdown_table` (localize column headers into the locked output language during synthesis; never estimate or retype shares from memory).
   - Review `silence_alerts` (required attendees with 0 turns), `optional_silent` (informational only, never a risk alert on its own), `chunk_silent_speakers`, and each speaker's first/second-half volume. These are raw facts: decide from the text whether anything is drop-off, dominance, or conflict.

4. **Handle Long Meetings Without Middle-Section Drop**
   - If `recommended_map_reduce: true`, read every chunk sequentially so middle sections are never skipped:
     ```bash
     python3 "<skill_dir>/scripts/transcript_stats.py" "<run_dir>/stats.json" --chunk <id>
     ```
   - Capture decisions, viewpoints, tensions, and open commitments per chunk before global synthesis.
   - If `has_speaker_labels: false`, do not fabricate speaker names — cluster by viewpoint/topic and cap all L3 confidence at `Low`.

5. **Preserve Optional Multi-Source Context**
   - Keep any supplied calendar invite (`[Calendar]`), post-meeting chat (`[Chat YYYY-MM-DD HH:MM]`), rough personal notes (`[User Note]`), user POV, or prior minutes separate from call talk share so synthesis can reconcile timeline updates and superseded decisions.
   - Delete `<run_dir>` once synthesis (and optional file export) is complete.
