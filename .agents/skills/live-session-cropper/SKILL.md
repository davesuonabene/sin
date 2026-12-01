---
name: live-session-cropper
description: Conservative live multitrack song-boundary detection, 0.1s edge transient refinement, and non-destructive SIN snapshot cropping for GAIA projects.
---

# Live Session Cropper Skill

Use this skill to analyze long continuous live multitrack recordings in GAIA/SIN projects, detect every distinct song or musical interlude conservatively, refine cut edges to `~0.1s` precision, and write validated `sin-snapshot` crop boundaries without altering raw audio files.

## Core Cropping Rules

1. **Conservative Retention (`>= 30s`)**: Keep every musical segment of at least `30.0` seconds so short intros, transitions, and interludes are never silently dropped.
2. **Split Only on True Full-Band Stops (`>= 15s` Gap)**: Bridge internal breakdowns, drum stops, or brief vocal pauses shorter than `15.0` seconds. Never artificially chop an unbroken live jam mid-groove.
3. **High-Precision Edge Refinement (`0.1s`)**: After coarse `1.0s` strided scanning (`os.pread` on POSIX, `soundfile.SoundFile` fallback on Windows) with transitive sub-bus group resolution (`OHs -> grp-drums`), refine each segment's start and end with `0.1s` RMS scanning (`±4.0s` window) to anchor cuts to the exact first and last musical transient.
4. **Generous Non-Overlapping Padding (`3.0s` Pre-Roll / `5.0s` Tail)**:
   - Subtract `3.0s` before the refined onset to preserve count-ins, pickups, and breath.
   - Add `5.0s` after the refined offset to preserve room reverb decay and applause tails.
   - Clamp cleanly to `[0.0, take_duration]` and enforce non-overlapping midpoints if two boundaries ever approach each other.
5. **End-Aligned Late-Armed Stem Safety**: For shorter late-armed stems (`offset = max_duration - stem_duration > 0`), translate cut timestamps into local `crop_start`/`crop_end`. If `offset > cut_start + 5.0`, mute the channel in that snapshot so it never plays early/out-of-sync.
6. **Non-Destructive & Checkpointed**:
   - Never modify external or managed WAV files on disk.
   - Always create a GAIA checkpoint (`checkpoints.create_checkpoint`) before writing updated snapshots to `project.json`.
   - Validate every emitted snapshot with `ermes.py.snapshot.validate_snapshot` and `apply_snapshot` before saving.

## CLI Workflow

Run from the workspace root with `PYTHONPATH=.`:

```bash
# 1. Dry-run analysis & inspect detected song boundaries (no DB/file writes)
PYTHONPATH=. .venv/bin/python .agents/skills/live-session-cropper/scripts/crop_session.py \
  --project-id 2873 2887 --dry-run

# 2. Apply refined crop snapshots to GAIA projects (creates safety checkpoint first)
PYTHONPATH=. .venv/bin/python .agents/skills/live-session-cropper/scripts/crop_session.py \
  --project-id 2873 2887 --apply

# Optional: write JSON cut report for downstream live-premix processing
PYTHONPATH=. .venv/bin/python .agents/skills/live-session-cropper/scripts/crop_session.py \
  --project-id 2873 2887 --dry-run --out scratch/cuts_report.json
```

## Handoff to `live-premix`

After cropping is finalized (or as Stage 1 of a combined workflow), run the **`live-premix` v4.0** skill ([SKILL.md](file:///c:/web-projects/sin/.agents/skills/live-premix/SKILL.md)) on the same `--project-id` targets to build or extend the generalized selectable-jam Pre-Mix (`promote_reference_mix.py` / `premix_project.py`).
