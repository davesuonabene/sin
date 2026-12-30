# 04 — Slots, Pools & Variation

Turn static patterns into controlled generative variations using multi-slots, attached modifiers (`Asset Pool` and `Random`), Global Seed, and Field Operators.

---

## What You'll Learn

- Adding and switching multi-slots (`[0]`, `[1]`, …) on `Sample` and `Sequence` nodes.
- Attaching `Asset Pool` and `Random` modifiers without re-wiring audio cables.
- Using **Global Seed**, **Refresh (`↻`)**, **Global Seed Lock**, and **Global Freeze**.
- Writing **Field Operator** expressions in `Sample Slot` (`sample_slot`) and parameter fields.

## Build & Play

1. On a `Sample` node, click `+` to add a second slot (`[0]`, `[1]`) and load two different hits (or attach an `Asset Pool` modifier).
2. Wire `Sample` → `Sequence` → `Master Track`, and attach a `Random` modifier to `Sequence`.
3. Press `Space`, then click **Refresh (`↻`)** in the top toolbar to audition deterministic seed variations.

## Read the Graph

```text
[ Asset Pool ] ─ ─(pool)─ ─▶ [ Multi-Slot Sample [0][1] ] ──▶ [ Sequence (sample_slot) ] ──▶ [ Master Track ]
                                                                          ▲
                                                        [ Random ] ─ ─(mod)┘
```

## Hands-On Tweaks

1. Click slot pills `[0]` and `[1]` on `Sample`, then set `Sequence`'s `Sample Slot` expression (`0`, `0 1`, `<0 1>`, or `rand`).
2. Increment **Global Seed** (or click **Refresh `↻`**), then toggle **Global Seed Lock** and **Global Freeze** to keep chosen sounds locked while re-rolling random expressions.
3. Inspect the `Random` modifier's target ranges and try a Field Operator such as `[0 1]` or `<0 random>` (blue-tinted resolved preview vs click-to-edit raw expression).

## Try It Yourself

Drag multiple hits from the Library (`L`) onto `+` vs onto slot pill `[0]`: dropping onto `+` creates separate slots, while dropping onto a slot pill writes a space-separated cycle list (`hit_a.wav hit_b.wav`, wrap in `<...>` for per-event round-robin).

---

**Prev:** [03 — First Beat](./03-first-beat.md) · **Next:** [05 — Arranging & Exporting](./05-arranging-and-exporting.md) · **Deep Dive:** [Field Operators & Pseudo-Language](../sin/fieldoperators.md)
