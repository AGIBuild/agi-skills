# Workflow A: Local File or Pasted Transcript Intake

Use this workflow when the user provides local transcript file(s) (`.vtt`, `.srt`, `.txt`, `.md`, or saved connector exports) or pastes transcript text directly.

## Steps

1. **Compute Deterministic Stats (When Shell/Python Is Available)**
   - Concatenate multiple files into one run **only** when they are restarted segments of the **same** call. If local files come from **multiple distinct sessions/dates**, run `transcript_stats.py` separately per session into `<run_dir>/<YYYY-MM-DD>-<slug>/stats.json` with `--session-date "<YYYY-MM-DD>"` — never mix separate days into one talk-share table.
   - Run `<skill_dir>/scripts/transcript_stats.py` on each session's synchronous transcript file(s) only (never mix async chat into call talk share; exact/subset repeats are dropped and distinct same-call segments are concatenated):
     ```bash
     python3 "<skill_dir>/scripts/transcript_stats.py" "<transcript_path>" ["<segment_2>" ...] \
       --roster "<required_attendees_if_known>" \
       --optional-roster "<optional_or_cc_attendees>" \
       --scheduled-minutes "<scheduled_duration_if_known>" \
       [--session-date "<YYYY-MM-DD>"] \
       --output "<run_dir>/stats.json" \
       --summary-only
     ```
   - Create `<run_dir>` (`mktemp -d /tmp/mi-XXXXXX`, outside the skill directory) only when you need to save `stats.json` for `--chunk` reads or stage multiple files. For a small pasted snippet that fits in one read, pipe directly to `--stdin --summary-only` with no temp directory.
   - Only VTT and SRT are detected automatically. For other layouts, read the first lines yourself and name one with `--format inline|block|colon`. Leave it unset for notes: in `Decision: ...` or `Risk: ...` the prefix is a label, not a person.
   - **Hard parse gate**: Exit code `1` means the transcript envelope could not be parsed faithfully. Inspect and fix the source — never synthesize from a broken parse.
   - **No-shell fallback**: If the host environment cannot run Python/shell commands, read the transcript directly, omit numeric talk-share percentages (never eyeball them), and state transparently that exact speaker ratios were not computed.

2. **Inspect JSON Facts Before Reading Full Text**
   - Read `speaker_metrics` (render your own table directly in the locked Target Output Language; never estimate shares from memory), `has_speaker_labels`, `has_timestamps`, `duration_formatted`, `sources`, `deduplicated_sources`, and `quality_warnings`.
   - Review `silence_alerts` (required attendees with 0 turns), `optional_silent` (informational only, never a risk alert on its own), `chunk_silent_speakers`, and each speaker's `first_half_units` / `second_half_units`. These are raw facts: decide from the text whether anything is drop-off, dominance, or conflict.

3. **Read the Full Transcript Without Skipping the Middle**
   - Read the transcript directly in full when it fits cleanly in context (preferred — preserves cross-meeting attention between early promises and late reversals).
   - Use `--chunk <id|range>` on demand **only** when the transcript is too large for a single read or gets truncated by host tool limits, reading every chunk sequentially from `<run_dir>/stats.json` so no middle section is skipped (repeatable and supports ranges like `--chunk 1-4` or `--chunk 1,2`):
     ```bash
     python3 "<skill_dir>/scripts/transcript_stats.py" "<run_dir>/stats.json" --chunk <id|range>
     ```
   - If `has_speaker_labels: false`, do not fabricate speaker names — cluster by viewpoint/topic and cap all L3 confidence at `Low`.

4. **Preserve Optional Multi-Source Context**
   - Keep any supplied calendar invite (`[Calendar]`), post-meeting chat (`[Chat YYYY-MM-DD HH:MM]`), rough personal notes (`[User Note]`), user POV, or prior minutes separate from call talk share so synthesis can reconcile timeline updates and superseded decisions.
   - **Always delete `<run_dir>` (if created) before sending your reply — even in chat-only mode.**
