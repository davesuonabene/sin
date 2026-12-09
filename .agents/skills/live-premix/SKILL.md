---
name: live-premix
description: Closed-loop live multitrack Pre-Mix calibration (v4.1) for GAIA/SIN projects: strict Stem (`ch-*`) vs Group Bus (`grp-*`) separation (no clippers/limiters on stems), Kick Peak Controller comp, Drum Bus start Soft Clipper, broad LowShelf bus control on Drums & Melodics, OHs sub-bus with Utility stereo pan (-0.5/+0.5), calmer Bass/Guitar/OH staging, Rimshot sample-gain cap (<= +10 dB), sparse Vocal/Brass/Flute staging, empty Vocal-Bus auto-mute, portable-path + legacy-graph upgrades, never auto-muting Guitar, and spectral anomaly reporting.
---

# Live Multitrack Pre-Mix Skill (v4.1)

Prepare raw live multitrack recordings so every cut is immediately **listenable and selectable** with a topologically clean all-rounder Base mix and minimal per-cut snapshot deltas, keeping individual stems (`ch-*`) clean for later DAW export and leaving creative edits (e.g., selective Guitar muting, surgical broken-high EQ) to humans.

> Active campaign status & verified pilot metrics: [live-premix-vault-workflow.md](file:///c:/web-projects/sin/.agents/memory/live-premix-vault-workflow.md).

## Non-Negotiable Architecture & Rules

1. **Safety Checkpoint First**: Always call `checkpoints.create_checkpoint` before saving via `session_service.save_project_session` + `project_service.sync_project_manifest`.
2. **Stem Collector (`ch-*`) vs Group Bus (`grp-*` / `OHs` / `master`) Separation**:
   - Individual channel tracks (`ch-*`) are **stem collectors**: apply safe cleanups, Body Restore, and Peak Controller / Peak Tamer compression ONLY — **NEVER put clippers or limiters on `ch-*`**, and never leave legacy `fader` / `pre` gain modules or empty `src-*` chains.
   - Aggressive/colored peak control (`Clipper`, bus glue, broad low-end shelves, master safety limiter) lives exclusively on group buses (`OHs`, `grp-drums`, `grp-melodics`, `grp-vocals`) and `master`.
3. **Never Auto-Mute Guitar**: Keep Guitar unmuted in Base (`muted=False`, `mute.enabled=False`) and all generated cuts unless its underlying file is physically missing on disk (`missing_file`). Preserve manual Guitar mutes only on explicitly designated cuts (`--preserve-ref-mutes` / `--preserve-human-override`).
4. **Minimal Snapshot Deltas (Sample Gains + Crops + Vocal-Bus Silence Mute)**:
   - Store `src-*` `crop_start`/`crop_end` and `src-*` `pre_gain_src_*`/`post_gain_src_*` only (`ch=0` on generalized cuts).
   - **Empty Vocal-Bus Auto-Mute (`grp-vocals`)**: Using fast `16 x 0.5s` strided scan + 300–3500 Hz excursion (`dV`) & `p95` thresholds (`is_active = (dV >= 14.5 and p95 >= -40.0 and pk >= -24.0) or (p95 >= -29.0 and pk >= -16.0)`), if ZERO vocal mics have foreground content, mute the vocal bus via `grp-vocals.chain.post_gain_vocals.params.gain_db = -36.0` (`gain = 0.0`).
   - **Sparse Vocal Phrase Staging**: On active vocal cuts (including sparse vocals/brass/flute like `15706 song-13`), stage each active vocal mic using `max(active_rms_db, phrase_rms_p90)` so intermittent phrases aren't lost under background floor; tuck genuinely idle sibling mics on `src-*` gain (`-3.0 dB`, `pre=0.0`).
5. **Rimshot, Silent-Stem, & Missing-File Safety Guards**:
   - **Rimshot Cap**: Cap `snare` sample gain lift at **`<= +10.0 dB`** (with `pre=0.0`) so quiet rimshots never receive `+19 dB` click boost.
   - **Silent / Unplugged Guard**: Any stem with `active_rms < -62.0` and `peak < -48.0` in a cut receives `+0.0 dB` (never boosted).
   - **Missing-File Guard**: Projects with deleted unused stems (e.g., `Tom`/`Seq`/`Guitar 2`) mute those missing channels cleanly in Base instead of crashing, while resolving cross-OS `/Volumes/...` and `volume://` paths via `core.portable_paths.resolve_portable_path`.
6. **No Double-Panning**: Pan Overheads via `Utility` (`mode: 0`, `pan: -0.5` / `+0.5` / `0.0`) with track `properties.pan = 0.0`. Mono Keys via `Utility` (`mode: 1`, `pan: 0.0`).
7. **Report-Only Spectral Anomalies**: Never auto-apply destructive EQ for damaged hardware stems; detect and report `bass_harsh_highs`, `rimshot_or_low_body_snare`, `missing_file`, and `silent_stem` in QA output.

## v4.1 Generalized Base Topology & Targets

- **Overheads → `grp-ohs` (`OHs`) → `grp-drums`**: `OH L/R[/M]` (`Utility pan -0.5 / +0.5 / 0.0` → `Post -3.0 dB`) → `OHs` (`Pre +1.5` → `Comp 4:1, thr -35` → `Post -7.0 dB` for 2 OHs or `-8.5 dB` for 3+ OHs).
- **Drums**: `Kick` (`Clean-up EQ` → `Body Restore ~79 Hz +8.5 dB` → `Peak Controller Comp 4:1, 2.8/80 ms, thr -7.0` → `Post +0.5 dB`, target `-28.0`); `Snare Top` (`Clean-up EQ` → `Body` → `Peak Tamer 5:1, thr -22` → `Post -4.5`, target `-24.5`, `max_gain_db=10.0`); `Snare Bottom` (`Clean-up EQ` with `b3 <= 0.0`, `b4 <= -1.5` → `Comp` → **`Utility (invert_l=1, invert_r=1)`** → **`Post -19.0 dB`** so `Snare Top` sits cleanly above it without blown brightness).
- **Melodics**: `Bass` (`Body 108 Hz +1.2 LowShelf, 809 Hz +3.5` → `Comp 4.2:1, thr -19.5` → `Post -1.0`, target `-25.0`, `max_gain_db=8.0`); `Keys` (`Comp 4:1, thr -23.5` → `Utility Mono` → **`Post -3.0`**, target `-27.0`); `Guitar` (`Clean-up EQ` → `Post -6.0`, target `-26.5`, `max_gain_db=8.0`, unmuted).
- **Vocals**: `Vocal Main` / `Vocal 1..N` (`3.5:1` channel comp → `Post -5.0 / -3.7`, target `-19.5 / -20.5`, `max_gain_db=16.0`).
- **Group Buses & Master**:
  - `grp-drums`: `Pre 0.0` → **`clipper_en2ux` (Soft, ceiling `-6.8 dB`, softness `0.90`)** → `bus_eq_drums` (`HPF 32 Hz`, `LowShelf 115 Hz -1.5 dB`, `165 Hz -2.5 dB`) → `Bus Glue (3.5:1, thr -25.5, mk +2.0)`.
  - `grp-melodics`: `bus_eq_melodics` (`HPF 34 Hz`, `LowShelf 110 Hz -1.5 dB`) → `Bus Glue (2.0:1, thr -22.5, mk +1.0)`.
  - `grp-vocals`: `HPF 100 Hz` → `Bus Glue (2.2:1, thr -30.2, mk +2.4)`.
  - `master`: `Soft Clipper (drive +9.4 dB, ceil 0.0, soft 0.70)` → `Safety Limiter (ceil -1.0 dB)`.

## CLI Workflows

```powershell
# 1. Promote reference snapshot to v4.1 Base and extend across pilot projects (--apply to checkpoint & save)
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe .agents\skills\live-premix\scripts\promote_reference_mix.py `
  --ref-project 15706 --ref-snapshot song-11 --target-project 15706 15691 15659 15676 `
  --preserve-human-override 15706:song-01:grp-vocals `
  --preserve-human-override 15706:song-06:ch-1982 --dry-run

# Whole-vault rollout after pilot validation (currently ON HOLD pending user verification)
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe .agents\skills\live-premix\scripts\promote_reference_mix.py `
  --ref-project 15706 --ref-snapshot song-11 --vault-id 12 --dry-run

# 2. Standalone closed-loop calibration for fresh cropped projects
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe .agents\skills\live-premix\scripts\premix_project.py `
  --project-id 15706 --inspect-song glitter --dry-run

# 3. Vault-wide Keys trim, Snare Bottom phase/level fix, and sequential MP3 128 kbps export (auto-syncs GAIA + .gaia/vault.json)
.\.venv\Scripts\python.exe .agents\skills\live-premix\scripts\apply_keys_trim.py --vault-id 12 --target-post-db -3.0 --apply
.\.venv\Scripts\python.exe .agents\skills\live-premix\scripts\analyze_and_fix_snare_bottom.py --vault-id 12 --target-post-db -19.0 --apply
.\.venv\Scripts\python.exe .agents\skills\live-premix\scripts\export_vault_mp3.py --vault-id 12 --out-dir "H:\live-recordings\Exports" --workers 6 --skip-existing
```
