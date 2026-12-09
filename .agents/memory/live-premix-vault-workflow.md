# Live Pre-Mix v4.1 — Vault Rollout Memory

> Working memory for the `ribes recs (portable)` (`vault_id = 12`, `H:\live-recordings`) selectable-jam pre-mix workflow.

## 1. Campaign Status & Full-Vault Rollout Summary

- **Goal**: Make every cropped live multitrack cut immediately listenable and selectable with a generalized, topologically clean all-rounder Base sound and minimal per-cut deltas (`src-*` Sample Pre/Post Gain + `crop_start`/`crop_end`, plus automatic `grp-vocals` silence muting when no vocals/brass/flute exist).
- **Status**: **COMPLETE — Full `vault_id = 12` Rollout Finished (`83 / 83` projects, `539 / 539` snapshots at `live_premix_v4_1`)**:
  - **Pilot Batch (`4` projects, `42` cuts)**: `15706` (`chk-d5e215c1`), `15691` (`chk-a1e6feec`), `15659` (`chk-ac848a9f`), `15676` (`chk-1425dc51`).
  - **Vault Rollout Batch (`79` remaining projects, `497` cuts)**: Dispatched across 4 balanced `flash_lite` shard workers (`vault12_shard{1..4}.json`) + sequential `P14763` (`chk-0cc2821a`) fix for uneven stem duration summing in QA simulation (`Key` 637s vs others 711s -> padded in `simulate_effective_graph`).
  - **Aggregate QA & Audit (`83` projects / `539` cuts)**:
    - `0` graph invariant violations (`0` clippers/limiters on `ch-*`, `0` legacy `fader`/`pre`, Kick peak comp & `grp-drums` start clipper active where present, zero dangling connections).
    - `0` peak clips across all 539 cuts (`max_pk <= -1.0 dBFS`).
    - `93` cuts auto-muted `grp-vocals` across the 79-project batch (+`3` auto-muted on `15706` = `96` cuts total).
    - Quiet/sparse RMS `< -16.5 dBFS` occurred only on acoustic/ambient/no-drums/spoken cuts or quiet intros (e.g. `14712`, `14695`, `15594`, `15465`), and only `15644` reached `max_rms -8.94 dBFS` (limiter held at `-1.0 dBFS`).
    - Batch anomaly totals (79 remaining projects): `281` `rimshot_or_low_body_snare` (safely capped `<= +10 dB`), `371` `silent_stem` (guarded at `+0.0 dB`), `46` `bass_harsh_highs` (flagged without destructive auto-EQ).
  - **Native C++ `libsin_dsp` 10s Render Spot-Checks (Post-Rollout)**:
    - `P14676 song-01`: `RMS -10.8 dBFS, PK -1.00 dBFS, nan=False`
    - `P15465 song-01` (no drums): `RMS -21.2 dBFS, PK -4.13 dBFS, nan=False`
    - `P15503 song-01` (no vocals): `RMS -15.7 dBFS, PK -1.00 dBFS, nan=False`
    - `P15594 song-01` (vocals only): `RMS -18.4 dBFS, PK -4.27 dBFS, nan=False`
    - `P15864 song-01` (18 stems, MULTI PER ELIO): `RMS -11.2 dBFS, PK -1.00 dBFS, nan=False`

### Verified v4.1 Pilot Projects

| Project | Title | Cuts / Runtime | Checkpoint | Master RMS / Peak | Highlights & Preserved Human Edits |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`15706`** | `2026-10-22 23-04` (Dekap Ref) | `15` cuts (`6.35s`) | `chk-d5e215c1` | `-13.0..-17.7` / `-1.0 dBFS` | Preserved `song-01` human vocal mute, `song-06` Bass EQ (`ch-1982`), `song-11` Guitar mute (`ch-1983`). Auto-muted `VocBus` on `song-02/03/05`. Restored `song-13` sparse vocals (`OPEN`). C++ 10s renders: `song-02 -13.5 dB` (`grp-vocals -120.0`), `song-05 -16.5`, `song-11 -14.8`, `song-13 -13.1`, all `PK -1.00`. |
| **`15691`** | `2026-10-22 20-42` (Dekap) | `18` cuts (`8.03s`) | `chk-a1e6feec` | `-12.1..-16.1` / `-1.0..-2.4` | Generalized across 4 vocal mics; `ch=0, bus=0` everywhere; zero Guitar auto-mutes. |
| **`15659`** | `2026-10-16 00-31` (Ribes Jam) | `4` cuts (`1.51s`) | `chk-ac848a9f` | `-12.8..-15.4` / `-1.0 dBFS` | Legacy `fader`/empty-`src` graph & `/Volumes/Crucial X10/...` paths cleanly upgraded; 3 OHs routed via `grp-ohs` (`post -8.5 dB`); missing `Tom`/`Seq`/`Guitar 2` muted in Base; `song-01` silent Keys/Bass guarded at `+0.0 dB`. C++ `song-02` 10s render: `RMS -11.8 dBFS, PK -1.00 dBFS`. |
| **`15676`** | `2026-10-16 00-31 (Take 2)` | `5` cuts (`1.90s`) | `chk-1425dc51` | `-12.2..-13.7` / `-1.0 dBFS` | Legacy graph & 3 OHs cleanly upgraded; `VocBus=OPEN` all 5 cuts; missing `Tom`/`Seq`/`Guitar 2` muted in Base. C++ `song-03` 10s render: `RMS -10.9 dBFS, PK -1.00 dBFS`. |

### Reported Spectral & File Anomalies (No Destructive Auto-EQ)

- **`15706`**:
  - `song-05`: `rimshot_or_low_body_snare` (`Snare Top` raw `-47.5 dBFS`, sample boost safely capped `<= +10 dB`); `bass_harsh_highs` (`Bass` `hf_med=-46.4 vs sess=-61.2 dB`, `hf_p90=-16.1 dB`).
  - `song-06`: `bass_harsh_highs` (`hf_med=-51.8 vs sess=-61.2 dB`; manual `ch-1982` EQ override preserved).
  - `song-15`: `rimshot_or_low_body_snare` (`Snare Top` raw `-39.4 dBFS`, capped `<= +10 dB`).
- **`15691`**: `song-01`: `rimshot_or_low_body_snare` (`Snare Top` raw `-39.6 dBFS`, capped `<= +10 dB`).
- **`15659`**: `missing_file` (`Tom`, `Seq`, `Guitar 2` muted in Base); `song-01` `silent_stem` (`Keys` `-99.5`, `Bass` `-97.0 dBFS`); `song-01, 04` `rimshot_or_low_body_snare`.
- **`15676`**: `missing_file` (`Tom`, `Seq`, `Guitar 2` muted in Base); `song-04, 05` `rimshot_or_low_body_snare`.

---

## 2. v4.1 Generalized Base Schema & Targets

- **Topological Rule**: Individual `ch-*` channels are clean **stem collectors** (no `clipper`/`limiter`, no `fader`). Group buses (`OHs`, `grp-drums`, `grp-melodics`, `grp-vocals`) and `master` own soft clipping, bus glue, and broad low-end control.

| Role / Bus | Base Chain Summary | Staged Target RMS | `max_gain_db` / Guard |
| :--- | :--- | :--- | :--- |
| `kick` | EQ → `Body 79 Hz +8.5 dB` → **`Peak Ctrl Comp (4:1, 2.8/80 ms, thr -7)`** → `Post +0.5` | `-28.0 dBFS` | `+12.0 dB` (`p99 -4.5 / pk -1.8`) |
| `snare` | EQ → `Body 176 Hz +2.5` → `Peak Tamer (5:1, thr -22, mk +2)` → `Post -4.5` | `-24.5 dBFS` | **`+10.0 dB` Rimshot Cap** (`pre=0`) |
| `overhead_l / r / m` | Mud/harshness EQ → `Utility (pan -0.5 / +0.5 / 0.0, track pan=0)` → `Post -3.0` | `-33.0 / -29.0 / -31.5` | `+10.0 dB` (`p99 -6.5 / pk -2.0`) |
| `OHs` (`grp-ohs`/`n-38`) | `Pre +1.5` → `Comp (4:1, 10/100 ms, thr -35)` → `Post -7.0` (`-8.5` for 3+ OHs) | — | — |
| `bass` | EQ → `Body 108 Hz +1.2, 809 Hz +3.5` → `Comp (4.2:1, thr -19.5)` → `Post -1.0` | `-25.0 dBFS` | `+8.0 dB` |
| `guitar` | EQ (`HPF 165, LPF 9.5k`) → `Post -6.0` (**NEVER auto-muted**) | `-26.5 dBFS` | `+8.0 dB` |
| `snare_btm` | EQ (`b3 <= 0, b4 <= -1.5`) → `Comp (3.5:1, thr -32)` → **`Utility (Phase Invert L/R=1)`** → **`Post -19.0`** | `-27.5 dBFS` | `Snare Top` sits cleanly above |
| `keys` | EQ → `Comp (4:1, thr -23.5)` → `Utility (Mono)` → **`Post -3.0`** | `-27.0 dBFS` | `+12.0 dB` |
| `vocal_main` / `sec` | EQ → `Comp (3.5:1)` → `Post -5.0 / -3.7` | `-19.5 / -20.5` (phrase `p90`) | `+16.0 dB` |
| `grp-drums` | **`clipper_en2ux (Soft, ceil -6.8, soft 0.90)`** → `HPF 32, LowShelf 115 Hz -1.5, 165 Hz -2.5` → `Glue (mk +2.0)` | — | — |
| `grp-melodics` | `HPF 34, LowShelf 110 Hz -1.5 dB` → `Glue (2.0:1, mk +1.0)` | — | — |
| `grp-vocals` | `HPF 100` → `Glue (2.2:1, thr -30.2, mk +2.4)` (**Auto-muted `post=-36 dB` when empty**) | — | — |
| `master` | `Soft Clipper (drive +9.4, ceil 0, soft 0.70)` → `Safety Limiter (ceil -1.0 dB)` | — | `-1.0 dBFS` |


---

## 3. Post-Rollout Calibration & Export Refinements

- **Keys `-3.0 dB` Trim (`apply_keys_trim.py`)**: Across all `83` projects (`78` `keys` channels), lowered `post_gain_*` from `0.0 dB` to `-3.0 dB` (`0.707946`) with GAIA checkpoints (`-3.0000 dB` bus-tap verified on `P14676 song-01`).
- **Snare Bottom Phase Invert & Attenuation (`analyze_and_fix_snare_bottom.py`)**: Raw `snare_btm` had `+12 dB` pre-gain, HF EQ boost (`+1.5 dB @ 2.8k`, `+1.0 dB @ 8.5k`), `post_gain -9.0 dB`, and no phase invert — causing negative correlation (`-0.4` to `-0.72` vs `Snare Top`) and blown brightness on `180` cuts (`82` after 22:50, `98` before 22:50) across `23` projects. Fixed in DB with `utility` (`invert_l=1, invert_r=1`), `post_gain -19.0 dB`, and tamed EQ HF (`b3 <= 0.0, b4 <= -1.5`), and exported all `180` fixed cuts to `H:\live-recordings\Exports\Snare_Bottom_Fixed` preserving original vault-wide filenames.
- **Vault MP3 128 kbps Export (`export_vault_mp3.py`)**: Exported all `539 / 539` chronological cuts (`001`–`539`, `3.43 GiB` / `63.94h`) to `H:\live-recordings\Exports` via `libsin_dsp` + `ffmpeg` (`libmp3lame -b:a 128k`), auto-registering `track` items in `gaia.db` and syncing `H:\live-recordings\.gaia\vault.json`.
- **Keys vs Vocals Per-Cut Overrides (`audit_and_fix_keys_vocals.py`)**: Audited `325` active `Keys + Vocals` cuts (`keys_minus_voc_db` median `-4.28 dB`); applied per-snapshot overrides to `59` cuts where `Keys >= Vocals` (`36` after 22:50, `23` before 22:50) across `28` projects (`moderate`: Keys `-4.5` / Vocals `+2.0`; `serious`: `-6.0` / `+3.0`; `severe`: `-7.5` / `+3.5`), and exported all `59` cuts (including `Snare Bottom` fixes) to `H:\live-recordings\Exports\Keys_Vocals_Fixed`.
- **All-Rounder Surgical Polish (`audit_and_fix_allrounder.py`)**: Audited all `539` cuts and applied per-snapshot overrides to `263` cuts (`147` after 22:50, `116` before 22:50) across `68` projects (`bright_bass`: `29`, `loud_ohs`: `59`, `snare_polish`: `183`, `kick_vs_bass`: `42`); exported the top `90` after-22:50 cuts (prioritizing `bright_bass`, `kick_vs_bass`, `loud_ohs`, and quiet `snare_polish`) to `H:\live-recordings\Exports\AllRounder_Top90`.
