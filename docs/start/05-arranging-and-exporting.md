# 05 — Arranging & Exporting

Structure multi-bar sections with an `Arrangement` node, render cleanly, save your workspace, and export a WAV master.

---

## What You'll Learn

- Splitting a timeline into sections inside `Arrangement` and addressing upstream `[0][1]` slots per section.
- Using `Quantize`, `Anchor`, and `Probability` per section for turnarounds and fills.
- Rendering and exporting via the `EXPORT` tab, `Render` menu, Save, and WAV download.

## Build & Play

1. Create a multi-slot `Sequence` (`[0]` main groove, `[1]` fill), wire it into an `Arrangement` node, and wire `Arrangement` into `Master Track`.
2. Press `Space` and watch the playhead step across sections.

## Read the Graph

```text
[ Multi-Slot Sequence [0][1] ] ──▶ [ Arrangement (Sections) ] ──▶ [ Master Track ]
```

## Hands-On Tweaks

1. Select `Arrangement` (`P`) and inspect section `Slot` (`section_slots`), `Probability`, `Quantize` (`Continuous` / `1 Bar` / `½ Bar` / `Beat` / `Once`), and `Anchor` (`Start` / `End`).
2. Toggle `Edit` mode on the timeline to split a 1-bar turnaround at the end of the loop and point it to slot `1` or `rand`.
3. Open the `EXPORT` tab (`Pattern`, `Variables`, `Render`), try the top `Render` menu (`Render Flagged Nodes`, `Render Selected Nodes`, `Render Most Parent Nodes`, `Render All Nodes`), then save with `File → Save As…` (`Ctrl/Cmd+S`) or `File → Download selected audio`.

## Try It Yourself & Next Steps

Combine a `Sample` loop, a 3-part beat balanced via `CHAIN` Gain Staging, and a 2-section `Arrangement`, then export a clean `< 0 dBFS` WAV.

- **Library workflows:** [GAIA Library Guide](../gaia/README.md)
- **Full references:** [Nodes Reference](../sin/nodes-reference.md) · [Field Operators](../sin/fieldoperators.md) · [CLI Reference](../cli.md)

---

**Prev:** [04 — Slots, Pools & Variation](./04-slots-pools-and-variation.md) · **Index:** [First Start Guide](./README.md) · **Home:** [Documentation Index](../README.md)
