# Concurrent Coworker and Codes

## Coworker

The Python host binds each agent to a display returned by the existing Android
provider. A session uses a FIFO queue for its operations. Separate sessions can
make progress concurrently. Closing a session rejects queued operations and
waits for its active operation before releasing the display. An agent cannot
close its own session from inside an operation.

The Android host remains responsible for creating and targeting a separate
display. A Python test with a fake provider does not establish that a particular
phone supports concurrent foreground use. Verify on a physical device with
two active agent displays while the user scrolls and types on the main display.
Check that each display receives only its own actions and that closing one
session leaves the others and the main display usable.

## Codes

Context selection prioritizes explicit paths and follows indexed references in
both directions. The generation prompt labels excerpts. A read can request a
1-based start line and line count, with a bounded excerpt size.

Use `pocket_gen_propose_segment` for one exact, unique text replacement.
Use `pocket_gen_propose_segments` with a JSON array of
`relative_path`, `old_text`, and `replacement_text` objects for coordinated
changes across files. Replacements are materialized against the original
content and passed through the existing preview and approval flow. Full-file
proposals for files seen only as excerpts are rejected.

Pocket job stop preserves terminal states and wins over a pause raised by a
step after stop has already been recorded. Job persistence still needs
device-level testing under concurrent calls and process interruption.

## Verification

Run `test_coding_concurrency_architecture.py` alongside the existing
`test_hidden_screen_parallel.py`, `test_coworker_hidden_parallel.py`, and
`test_pocket_generation_loop.py`. Android compilation and physical-device
validation remain separate steps.
