# Beginner First Start Guide

A 6-step hands-on workshop taking you from launching SIN + GAIA to building generative beat variations and exporting a WAV arrangement in ~15 minutes.

- **Hybrid asset workflow:** Lesson `01` sets up a vault in **GAIA** and browses it inside SIN (`L`). You can also load or drop local audio files directly onto SIN `Sample` nodes without GAIA.
- **Format:** Each building lesson (`02`–`05`) follows one flow — **Build & Play → Read the Graph → Hands-On Tweaks → Try It Yourself**.

---

## Learning Path

| # | Lesson | Core Concepts |
| :--- | :--- | :--- |
| `00` | [Launch & Mental Model](./00-mental-model.md) | Launching SIN & GAIA, two-app boundary, left-to-right signal flow, core shortcuts |
| `01` | [First Vault in GAIA](./01-first-vault-in-gaia.md) | Creating a vault, importing audio, previewing, Library panel (`L`), local-sample option |
| `02` | [First Sound](./02-first-sound.md) | `Sample` (Loop) → `Track`, `Space` transport, BPM/Key sync, waveform crop |
| `03` | [First Beat](./03-first-beat.md) | `Sample` (One Shot), 16-step `Sequence`, velocity/offset/probability/subdivisions, `CHAIN` gain staging |
| `04` | [Slots, Pools & Variation](./04-slots-pools-and-variation.md) | Multi-slots `[0][1]`, `Asset Pool`, `Random`, Global Seed, Refresh (`↻`), Lock/Freeze, Field Operators |
| `05` | [Arranging & Exporting](./05-arranging-and-exporting.md) | `Arrangement` sections (`Slot`, `Quantize`, `Anchor`, `Probability`), `EXPORT` tab, `Render` menu, WAV export |

---

## Progression

```mermaid
flowchart LR
    P0["00–01: Setup & GAIA\nLaunch + First Vault"] --> P1["02: First Sound\nSample → Track"]
    P1 --> P2["03: First Beat\nSample → Sequence → Track"]
    P2 --> P3["04: Variation\nSlots + Pool + Random + Seed"]
    P3 --> P4["05: Mini Arrangement\nArrangement → Export WAV"]
```

---

## Next Steps

- **Opening & Saving Patches / Presets:** [patches/README.md](./patches/README.md)
- **Go Deeper in GAIA:** [GAIA Library Guide](../gaia/README.md)
- **Go Deeper in SIN:** [SIN Node Editor Reference](../sin/README.md)
- **Back to Home:** [Documentation Index](../README.md)
