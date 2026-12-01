---
name: live-premix
description: Closed-loop live multitrack Pre-Mix calibration (v3.1) for GAIA/SIN projects: native SIN Sample Pre/Post Gain input staging to -18 dBFS and Track Post Gain mix-fit (zero fader modules), steep 24 dB/oct drum-bleed low-mud Clean-up EQ (Overheads, Toms, Snare Bottom before fundamental), tight clean analog Body Restore EQ on Kick/Bass/Snare Top only, Kick vs Snare transient shaping (Snare ~1.8–2.0 dB lower overall RMS than Kick with sharper stick peaks slightly above Kick), present Melodics, equal-level Vocals, punchy Drum Bus glue with auto low-mid mud trim, safety-only Master, closed-loop 7-band reference matching, adaptive per-song snapshots with Post-Gain balance preservation, and numeric QA telemetry.
---

# Live Multitrack Pre-Mix Skill (v3.1)

Use this skill after `live-session-cropper` (or on any cropped GAIA/SIN multitrack project) to prepare raw live multitrack recordings for mixing—using SIN's native **Pre/Post Gain** architecture (no `fader` modules), aggressive low-end mud cleanup on drums/bleed mics, tight analog low-end weight restoration on Kick/Bass/Snare Top, Kick-vs-Snare transient/RMS shaping, present Melodics, equal-level Vocals, and zero creative FX (no reverb, delay, saturation, or clipper).

## Pre-Mix Engineering Rules (v3.1)

1. **Safety Checkpoint First**: Always call `gaia.editor.checkpoints.create_checkpoint(db, project_id, label="Pre-premix v3.1 baseline")` before modifying a project's graph or snapshots.
2. **Dead & Duplicate-Input Guard**: Permanently silent tracks (`p99 < -64 dB`), flagged clones, and automatically detected waveform-duplicate mono patches (`|corr| >= 0.995` against any channel of an active track) stay muted in Base (`properties.muted = True` synced with `chain.mute.enabled = True`) and are excluded from calibration.
3. **Native SIN Gain Staging — Sample Input (`-18 dBFS`) + Track Post Gain (ZERO `fader` Modules)**:
   - SIN does not expose a separate `fader` module in the UI; every node uses only its native fixed **`Pre Gain`** (`pre_gain_*`) and **`Post Gain`** (`post_gain_*`) endpoints (`[-36.0, +12.0] dB` each).
   - **Stage 1 — `Sample` Node (`src-<id>`)**: Uses `[pre_gain_src_<id>, post_gain_src_<id>]` to stage raw stem input to **`-18.0 dBFS` active RMS** before hitting the channel Track FX chain, guarded by `p99` 10ms peak `<= -4.0 dBFS` (drums) / `-6.0 dBFS` (non-drums) and hard true-peak `<= -1.5 dBFS`.
     - Primary gain lives on `post_gain_src_<id>` (immediately visible on the SIN Timeline/Mini-Graph strip); `pre_gain_src_<id>` stays at `0.0 dB` unless a clean active stem needs `+12..+24 dB` total lift.
     - Sparse/open bleed mics (`Tom`, `Snare Bottom`, `Hi-Hat`, `Overhead`) cap Sample lift at `<= +12.0 dB` (`pre_gain_src = 0.0 dB`) so constant room noise/bleed is never amplified.
   - **Stage 2 — Channel `Track` Node (`ch-<id>`)**:
     - Fixed **`pre_gain_<id>` (`Pre Gain`)** stays clean at **`0.0 dB`** (Sample already staged input to `-18 dBFS`).
     - Middle FX runs in series: `eq_<id>` → optional `body_<id>` → optional `comp_<id>`.
     - Fixed **`post_gain_<id>` (`Post Gain`)** fits the post-FX track cleanly into the mix:
       - **Drums & Bass Foundation**: `Kick (+4.0 dB)` and `Bass (+3.8 dB)` anchor the low end cleanly; Pass B low-end post bias is capped `<= +1.5 dB` so sub-weight comes primarily from clean analog `Body Restore` EQ without burying Melodics/Vocals.
       - **Snare vs Kick Rule**: Snare overall post-FX RMS is locked **`~1.8–2.0 dB` BELOW Kick** in both Base and per-song snapshots, while Snare's slow-attack transient peaks sit **slightly ABOVE Kick peaks (`~ +1.5..+2.7 dB`)**.
       - **Present Melodics**: `Guitar (+3.2 dB)`, `Keys (+3.2 dB)`, and `Horns (+3.0 dB)` sit confidently upfront right beside Snare/Vocals (`grp-melodics` RMS matches or slightly leads `grp-drums`), with gentle multi-melodic summing trim (`-0.4 dB`/extra mic, capped `-1.0 dB`).
       - **Equal-Level Vocals Rule**: ALL live vocal mics (`Vocal Main`, `Vocal 1`, `Vocal 2`, ...) share the **exact same target level (`+3.2 dB` + symmetric `-0.5 dB`/extra mic trim, capped `-1.5 dB`)** and are explicitly matched within **`<= 0.5 dB` spread** in both Base and every active per-song snapshot (idle silent vocal mics in a cut are tucked `-9 dB` to keep stage bleed clean).
       - **Bleed & Stereo Pair Guards**: Quiet open Toms stay tucked by hit peaks rather than lifting bleed RMS; stereo L/R pairs (`Overhead L/R`, `Keys L/R`) balance by lifting the quieter side first (`<= 6 dB` loud-side pull-down); uniform master headroom trim targets **`~ -6.0 dBFS` Master peak**.
   - **Never emit a `fader` module** on any node.
4. **Module 1 — Strictly Subtractive, Low-Mud-Focused Clean-up EQ (`eq_<id>`)**:
   - Compute Welch PSD across synchronized active windows and apply **1/3-octave smoothing** before baseline comparison so musical key notes are never falsely notched.
   - **Steep 24 dB/oct Cascaded Low Cut (`b1` + `b2` Low Cut, `Q 0.71`)** on bleed-heavy drum mics to eliminate low-end drum mud cleanly before each source's fundamental:
     - **`Overheads` (`L`/`R`/Mono)**: **`300–420 Hz`** (24 dB/oct — eliminates PA/room sub boom and snare/tom mud).
     - **`Snare Bottom`**: **`210–260 Hz`** (24 dB/oct — strictly above the snare fundamental; zero kick/tom mud, pure wire crispness).
     - **`Tom 1` (Rack)**: **`105–135 Hz`** (24 dB/oct) + `LPF 6500 Hz`.
     - **`Tom 2` / `Floor Tom`**: **`85–108 Hz`** (24 dB/oct) + `LPF 6500 Hz`.
     - **`Hi-Hat`**: **`340–440 Hz`** (24 dB/oct).
   - **Tight Pre-Fundamental Butterworth HPFs (`Q 0.71`)**:
     - **`Snare Top`**: Auto-tracked right below its measured fundamental (`fund * 0.72`, clamped **`110–145 Hz`**) so Kick bleed (`~120–130 Hz`) is cleared cleanly.
     - **`Kick`**: **`30–35 Hz`**, **`Bass`**: **`30–35 Hz`**, **`Guitar`**: **`125–165 Hz`** (clears stage bass bleed), **`Keys`**: **`95–135 Hz`**, **`Vocals`**: **`125–160 Hz`**.
   - **Measured Mud / Resonance Cuts**: 1/3-octave humps `>= +2.0 dB` (`Q 1.2–3.0`) or extreme narrow feedback/ring spikes `>= +7.5 dB` (`Q 4.2`), capped at **`-4.5 dB`**, **0 dB boosts** — including wide low-mid mud search (`115–480 Hz` on `Kick`, `130–420 Hz` on `Bass`, `170–520 Hz` on `Guitar`/`Keys`/`Vocals`).
5. **Module 2 — Tight Clean Analog Body Restore EQ (`body_<id>`, Kick / Bass / Snare Top ONLY)**:
   - Separate 1-click-bypassable `param_eq` module—**NEVER applied to Toms, Overheads, or Snare Bottom**:
     - **`Kick`**: Tight sub/punch bell on measured `[56–74 Hz]` (`Q 1.0`, `+2.0..+6.0 dB`), cardboard/boxiness carve strictly in `[210–360 Hz]` (`-1.5..-3.5 dB`, never double-cutting `Clean-up EQ`'s `115–160 Hz` mud cut), and clean beater click (`3.6 kHz`, `+1.5..+3.0 dB` if dark).
     - **`Bass`**: Lower-corner clean analog `LowShelf` at **`75–88 Hz`** (`Q 0.71`, `+1.5..+5.5 dB` — adds deep studio weight without clouding `120–220 Hz`), `200 Hz` kick-pocket cut (`-1.5..-4.0 dB`), and subtle `800 Hz` definition (`+1.0..+2.0 dB` if dark).
     - **`Snare Top`**: Tight fundamental chest bell (`165–220 Hz`, `Q 1.10`, `+2.0..+3.5 dB`) + subtle crack (`3.4 kHz`, `+1.0..+2.5 dB` if dark).
6. **Kick vs Snare Transient Shaping & Anchor Dynamics (`Peak Tamer`)**:
   - Channel `comp` engaged **only** on high-crest / dynamic anchors (`Kick`, `Snare`, `Bass`, `Vocals`, `Horns`); bleed/smooth channels (`Overheads`, `Hi-Hat`, `Toms`, `Guitars`, `Keys`) stay uncompressed at channel level.
   - **`Kick`**: Fast peak-controlling attack (**`0.5 ms`**, `7.5:1`, `65 ms` release, `2.0 dB` knee, **`7.5 dB` peak GR** + `+1.5 dB` punch makeup) — tames spiky live beater transients while keeping the `60–80 Hz` sub body dense and punchy.
   - **`Snare Top`**: Slow punch attack (**`30 ms`**, `5.0:1`, `55 ms` release, `2.0 dB` knee, **`5.5 dB` peak GR** + `+0.5 dB` punch makeup) — lets the crisp stick crack shoot slightly higher in peak than Kick while tightening sustain/ring so overall Snare RMS sits `~1.8–2.0 dB` below Kick.
   - **`Bass`**: `4.2:1`, `14 ms` attack, `95 ms` release, **`4.2 dB` peak GR**.
   - **`Vocals`**: `3.5:1`, `8 ms` attack, `95 ms` release, **`3.8 dB` peak GR**.
7. **Punchy Group Bus Glue + Auto Low-Mid Mud Trim + Safety-Only Master**:
   - **`Drums` Bus**: Clean `30 Hz` HPF (`Q 0.71`) + auto-measured **`190 Hz` `BusMud` trim** (`-1.0..-3.5 dB`, **zero muddy low-bus boost**) + SSL-style glue `comp` (`3.5:1`, `20 ms` attack, `75 ms` release, **`3.2 dB` GR**, `+1.5 dB` punch makeup).
   - **`Melodics` & `Vocals` Buses**: Clean HPF (`32 Hz` / `100 Hz`) + light `1.6–1.8 dB` glue `comp`.
   - **Master Output**: Clean pass-through with **`-1.0 dB` safety limiter only** (`input_gain_db = 0.0`). Zero Master EQ, Bus Comp, or Clipper.
8. **Closed-Loop 7-Band Reference Calibration (Sub+Bass Weight + LoMid Mud Guard)**:
   - Measure summed Master 7-band spectrum against direct `--reference` mixes or the learned Ribes Studio-Live curve (`1 Oct + 8 Oct` mean).
   - If `Sub+Bass` trails target (`> 0.8 dB`) OR `LoMid (120–250 Hz)` exceeds target (`> 1.0 dB`), Pass B refines ONLY clean Kick/Bass sub weight (`<= +2.5 dB` EQ), Kick/Bass/Drum-Bus low-mid mud cuts, and gentle Kick/Bass `Post Gain` (`<= +1.5 dB`) — never Master EQ.
9. **Adaptive Per-Song Snapshots, Post-Gain Balance Preservation & Numeric QA Telemetry (No WAV Renders)**:
   - Snapshots override `src-*` `crop_start`/`crop_end` & Sample `pre/post_gain_src_*`, `ch-*` `comp_*` & `post_gain_*` & `muted`/`chain.mute.enabled`, and `grp-*` Bus Glue Guard thresholds (`grp-drums` GR kept in `[1.0, 4.2] dB`).
   - **Per-Song Balance Preservation**: When a song's post-FX RMS drifts `>= 1.5 dB` from Base on an active non-bleed instrument (`±6 dB`) or vocal (`±10 dB`), Track `Post Gain` automatically compensates so Melodics never drop out, Snare stays `~1.8–2.0 dB` RMS below Kick (with higher peaks), and all active Vocals stay matched within `<= 0.5 dB`.
   - Use `--inspect-song <substr>` (e.g. `--inspect-song glitter`) to print full per-track `OutRMS`/`OutPk`, Kick-vs-Snare delta, Active Vocals spread, Group Bus RMS/GR, and 7-band breakdown.

## CLI Workflow

```bash
# Dry-run & inspect a specific song (e.g., Dekap Glitter) before applying
PYTHONPATH=. .venv/bin/python .agents/skills/live-premix/scripts/premix_project.py \
  --project-id 1985 --inspect-song glitter --dry-run

# Apply to Dekap projects (inferred Ribes Studio-Live target)
PYTHONPATH=. .venv/bin/python .agents/skills/live-premix/scripts/premix_project.py \
  --project-id 1970 1985 --inspect-song glitter --apply

# Direct reference calibration (e.g., 1 Oct or 8 Oct with mixed exports)
PYTHONPATH=. .venv/bin/python .agents/skills/live-premix/scripts/premix_project.py \
  --project-id 3272 --reference "/Users/dave/Documents/Projects/ribes jam/1ott_jam_*.mp3" --apply
```
