---
name: live-premix
description: Closed-loop live multitrack Pre-Mix calibration (v4.0) for GAIA/SIN projects: native SIN Sample Pre/Post Gain staging and generalized all-rounder Base graph (minimal per-snapshot deltas, Sample Pre/Post Gain + crops only), OHs sub-bus with Utility stereo pan (-0.5 / +0.5, track pan 0.0), Mono Keys Utility + Compressor, fuller Bass & Keys foundation, heavy individual Vocal/Brass/Flute compression + Vocals Bus Glue, drastic Kick Body Restore, Master Soft Clipper + Safety Limiter, never auto-muting Guitar, and numeric QA telemetry.
---

# Live Multitrack Pre-Mix Skill (v4.0)

Prepare raw live multitrack recordings so every cut is immediately **listenable and selectable** with a punchy all-rounder Base mix and minimal per-cut snapshot deltas, leaving ad-hoc fine mixing and selective Guitar muting to humans after selection.

> Active campaign status & Track 11 reference values: [live-premix-vault-workflow.md](file:///c:/web-projects/sin/.agents/memory/live-premix-vault-workflow.md).

## Non-Negotiable Rules

1. **Safety Checkpoint First**: Always call `checkpoints.create_checkpoint` before saving via `session_service.save_project_session` + `project_service.sync_project_manifest`.
2. **Never Auto-Mute Guitar**: Keep Guitar unmuted in Base and all generated cuts (`muted=False`, `mute.enabled=False`), except dead hardware (`p99 < -64 dB` session-wide) or exact duplicates (`|corr| >= 0.995`). Preserve manual Guitar mutes only on explicitly designated reference cuts.
3. **Minimal Snapshot Deltas (Sample Gains + Crops Only)**:
   - Store `src-*` `crop_start`/`crop_end` and `src-*` `pre_gain_src_*`/`post_gain_src_*` only (`ch=0, bus=0` overrides on generalized cuts).
   - Stage active stems to role targets (peak-guarded `p99 <= -4.0..-6.0`, hard peak `<= -1.5..-2.0 dBFS`).
4. **No Double-Panning**: Pan Overheads via `Utility` (`mode: 0`, `pan: -0.5` / `+0.5`) with track `properties.pan = 0.0`. Mono Keys via `Utility` (`mode: 1`, `pan: 0.0`).
5. **Vocals, Brass & Flute Parity**: Treat every vocal/stage mic identically (heavy channel comp + `grp-vocals` glue). Tuck idle bleed-only mics on Sample gain (`pre=0.0`, `post <= -3.0 dB`) instead of boosting room bleed or muting channels.

## v4.0 Reference Topology & Base Chain

- **Overheads → `OHs` Sub-Bus → `grp-drums`**: `OH L/R` (broad mud/harshness Clean-up EQ → `Utility pan -0.5/+0.5` → `Post -2.6/-2.4 dB`) → `OHs` (`Pre +2.4` → `Comp 4:1, thr -38` → `Post -6.2`).
- **Drums**: `Kick` (`Clean-up EQ` → drastic `Body Restore ~79 Hz +11 dB Q0.4, 212 Hz -3.5, 3.6 kHz +1.5` → `Post +0.5`); `Snare Top` (`Clean-up EQ` → `Body Restore` → `Peak Tamer 5:1, 12/70 ms, thr -22, mk +2` → `Post -5.0`); `Toms` (`HPF24`, `Post -19.0`, `pan ±0.3`).
- **Melodics**: `Bass` (`Body Restore 108 Hz +1.5 LowShelf, 200 Hz -1.5, 809 Hz +3.5` → `Comp 4.2:1, thr -19.5` → `Post -1.0`); `Keys` (`Comp 4:1, thr -23.5` → `Utility Mono` → `Post 0.0`); `Guitar` (`Clean-up EQ` → `Post -5.0`, unmuted).
- **Vocals**: `Vocal Main` (`3.5:1, 8/95 ms, thr -22, mk +1.5` → `Post -5.0`); `Vocal 1..N` (`3.5:1, 0.4/95 ms, thr -22.5, mk +2.7` → `Post -3.7`).
- **Buses & Master**: `grp-drums` (`HPF 30, 157 Hz -3 dB` → `3.5:1, thr -25.5, mk +1.5`), `grp-melodics` (`HPF 32` → `2:1, thr -22.5`), `grp-vocals` (`HPF 100` → `2.2:1, thr -30.2, mk +2.4`), `master` (`Soft Clipper drive +9.6 dB, softness 0.67` → `Safety Limiter -1.0 dB`).

## CLI Workflows

```bash
# 1. Promote an edited reference snapshot (e.g. Track 11) to Base and extend across projects or a full vault
PYTHONPATH=. .venv/bin/python .agents/skills/live-premix/scripts/promote_reference_mix.py \
  --ref-project 15706 --ref-snapshot song-11 --target-project 15706 15691 --dry-run

# Whole-vault rollout after review (use --apply to checkpoint and write)
PYTHONPATH=. .\.venv\Scripts\python.exe .agents/skills/live-premix/scripts/promote_reference_mix.py \
  --ref-project 15706 --ref-snapshot song-11 --vault-id 12 --dry-run

# 2. Standalone closed-loop calibration for a fresh cropped project without a reference snapshot
PYTHONPATH=. .venv/bin/python .agents/skills/live-premix/scripts/premix_project.py \
  --project-id 15706 --inspect-song glitter --dry-run
```
