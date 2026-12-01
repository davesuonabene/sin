# Live Pre-Mix v4.0 — Vault Rollout Memory

> Working memory for the `ribes recs (portable)` (`vault_id = 12`, `H:\live-recordings`) selectable-jam pre-mix workflow.

## 1. Campaign Status & Hold Gate

- **Goal**: Make every cropped live multitrack cut immediately listenable and selectable with a generalized, punchy all-rounder Base sound and minimal per-cut snapshot deltas (`src-*` Sample Pre/Post Gain + `crop_start`/`crop_end` only), leaving ad-hoc fine mixing and selective Guitar muting to humans after selection.
- **Dekap Pilot (Completed & Saved)**:
  - **Project `15706`** (`2026-10-22 23-04`, 15 cuts; reference cut = `song-11` *Jam + Vocals + Glitter*; checkpoint `chk-a46786d6`): Promoted `song-11` topology/DSP into Base with `Utility` OH panning (`-0.5 / +0.5`, track `pan = 0.0`). `M_RMS -11.3..-14.4 dBFS`, `M_PK -1.0 dBFS`, `ch=0, bus=0` overrides on all 14 generalized cuts; `song-11` human Guitar mute preserved (`ch=1`).
  - **Project `15691`** (`2026-10-22 20-42`, 18 cuts, 4 vocal mics; checkpoint `chk-a62a7b25`): Extended Track 11 schema across all 18 cuts (`M_RMS -11.1..-13.5 dBFS`, `M_PK -1.0 dBFS`, `ch=0, bus=0` on all 18 cuts, Guitar unmuted everywhere).
- **Current Gate**: **HOLD** before whole-vault rollout (`vault_id = 12`). Waiting for user review and parameter adjustments on the Dekap tracks.

---

## 2. v4.0 Reference Topology & Role Targets (Track 11 Anchor)

```text
Kick / Snare Top / Tom 1 / Tom 2 ──────────────────────┐
Overhead L (Util pan -0.5) ─┐                          ▼
Overhead R (Util pan +0.5) ─┴─► OHs sub-bus ─────► grp-drums ────┐
Bass / Guitar / Keys (Mono Util + Comp) ─────────► grp-melodics ─┼─► Master (Soft Clipper -> -1 dB Limiter)
Vocal Main / Vocal 1..N (Vocals/Brass/Flute) ────► grp-vocals ───┘
```

| Role | Base Chain Summary | Target Staged Input RMS | Peak Guard (`p99` / `pk`) |
| :--- | :--- | :--- | :--- |
| `kick` | Clean-up EQ → drastic `Body Restore` (`~79 Hz +11.1 dB Q0.39`, `212 Hz -3.5 dB`, `3.6 kHz +1.5 dB`) → `Post +0.5 dB` | `-28.0 dBFS` | `-4.0` / `-1.5` |
| `snare` | Clean-up EQ → `Body Restore` (`176 Hz +2.5 dB`) → `Peak Tamer` (`5:1, 12/70 ms, thr -22, mk +2`) → `Post -5.0 dB` | `-23.7 dBFS` | `-4.0` / `-1.5` |
| `tom` / `tom_low` | Steep 24 dB/oct Clean-up EQ + LPF `6.5 kHz` → `Post -19.0 dB` (`pan ±0.3`) | bleed-capped (`<= +12 dB`) | `-6.0` / `-1.5` |
| `overhead_l` / `overhead_r` | Broad mud (`~500 Hz`) & harshness (`~4.5 kHz`) EQ → `Utility (mode=0, pan=-0.5 / +0.5)` → `Post -2.6/-2.4 dB` (track `pan=0.0`) | `-33.0` / `-27.5 dBFS` (bleed-capped `<= +12 dB`) | `-6.0` / `-1.5` |
| `OHs` sub-bus | `Pre +2.4 dB` → `Comp (4:1, 10/100 ms, thr -38)` → `Post -6.2 dB` | — | — |
| `bass` | Clean-up EQ → `Body Restore` (`108 Hz +1.5 LowShelf`, `200 Hz -1.5`, `809 Hz +3.5 Q0.57`) → `Comp (4.2:1, 19.4/95 ms, thr -19.5)` → `Post -1.0 dB` | `-23.6 dBFS` | `-6.0` / `-1.5` |
| `guitar` | Clean-up EQ → `Post -5.0 dB` (**NEVER auto-muted**) | `-25.0 dBFS` | `-6.0` / `-1.5` |
| `keys` | Clean-up EQ → `Comp (4:1, 10/100 ms, thr -23.5)` → `Utility (mode=1 Mono, pan=0)` → `Post 0.0 dB` | `-28.2 dBFS` | `-6.0` / `-1.5` |
| `vocal_main` | Clean-up EQ → `Peak Tamer (3.5:1, 8/95 ms, thr -22, mk +1.5)` → `Post -5.0 dB` | `-20.5 dBFS` | `-4.5` / `-2.0` |
| `vocal_sec` (`1..N`) | Clean-up EQ → `Peak Tamer (3.5:1, 0.4/95 ms, thr -22.5, mk +2.7)` → `Post -3.7 dB` | `-22.5 dBFS` | `-4.5` / `-2.0` |
| `grp-drums` | `Bus EQ (HPF 30 Hz, 157 Hz -3 dB)` → `Bus Glue (3.5:1, 23.6/75 ms, thr -25.5, mk +1.5)` | — | — |
| `grp-melodics` | `Bus EQ (HPF 32 Hz)` → `Bus Glue (2.0:1, 22.1/135 ms, thr -22.5, mk 0)` | — | — |
| `grp-vocals` | `Bus EQ (HPF 100 Hz)` → `Bus Glue (2.2:1, 12/110 ms, thr -30.2, mk +2.4)` | — | — |
| `master` | `Clipper (mode=1 Soft, drive +9.6 dB, ceil 0, soft 0.67)` → `Safety Limiter (ceil -1.0 dB)` | — | `-1.0 dBFS` |

---

## 3. Non-Negotiable Rules & Platform Notes

1. **Checkpoints & GAIA Persistence**: Always call `checkpoints.create_checkpoint(db, project_id, ...)` before saving via `session_service.save_project_session` + `project_service.sync_project_manifest`.
2. **Never Auto-Mute Guitar**: Keep Guitar unmuted in Base and all generated cuts; preserve manual Guitar mutes only on explicitly designated reference snapshots (`--preserve-ref-mutes`).
3. **Minimal Snapshot Deltas**: Emit `src-*` `crop_start`/`crop_end` and Sample `pre_gain_src_*`/`post_gain_src_*` only (`ch=0, bus=0` on generalized cuts).
4. **Vocals, Brass & Flute Parity**: Stage every foreground-active vocal mic (`active_rms >= -36 dB` or `peak >= -16 dB` or in `active_vocals`) identically into the heavy channel comp + `grp-vocals` glue. Tuck idle bleed-only mics on Sample gain (`pre=0.0`, `post=-3.0 dB` or `<= 0 dB`) without muting or touching channel Post Gain.
5. **Utility Pan Law & No Double-Pan**: `Utility` param index `3` is `pan` (`-1..+1`, matching `sin_dsp::pan_gains`). Keep track `properties.pan = 0.0` whenever `Utility` pans a channel.
6. **Windows Compatibility & Graph Hygiene**:
   - `crop_session.py` falls back to `soundfile.SoundFile` when `os.pread` is unavailable (Windows) and resolves group buses transitively through sub-buses (`OHs -> grp-drums`).
   - `premix_project.py` skips full-file envelope scans when `not recrop and orig_snaps`.
   - When promoting an editor-saved cut to Base, prune completely unreferenced orphan `asset_filter` nodes (0 connections, 0 attachments).
