# 02 — First Sound

Load a loop, use playback and the Inspector (`P`), and stretch or transpose it to fit your project tempo and key.

---

## What You'll Learn

- Wiring a `Sample` node (`Loop` mode) into a Master `Track`.
- Using the global transport (`Space`) and Inspector (`P`).
- Cropping audio and adjusting `Target BPM`, `Key Matching`, and `Transpose`.

## Build & Play

1. In SIN (`:8000`), start with **`File → New`**.
2. Add a `Sample` node (set to `Loop` mode) and wire its output into the Master `Track` node.
3. Drag a loop from the Library panel (`L`)—or drop a local audio file—onto the `Sample` node, then press `Space`.

## Read the Graph

```text
[ Sample (Loop) ] ──▶ [ Master Track ]
```

## Hands-On Tweaks

1. Open the Inspector (`P`) on `Sample` and drag `Crop Start` / `Crop End` handles on the waveform.
2. Change `Target BPM` (or the project BPM) to hear Rubber Band time-stretching keep the loop locked.
3. Adjust `Transpose` (semitones) or `Key Matching` (`Off` / `Follow` / `Lead`).

## Try It Yourself

Swap the audio file for another loop from your Library (`L`) or disk and trim a 1-bar slice using `Crop Start` and `Crop End`.

---

**Prev:** [01 — First Vault in GAIA](./01-first-vault-in-gaia.md) · **Next:** [03 — First Beat](./03-first-beat.md) · **Reference:** [Nodes Reference](../sin/nodes-reference.md)
