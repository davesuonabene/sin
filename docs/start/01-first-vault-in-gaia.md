# 01 — First Vault in GAIA

Set up a playable library in GAIA (or load local samples directly in SIN) before building your first patch.

---

## 1. Create or Pick a Vault in GAIA (`:8001`)

- Open **`Vault → Create vault`** (e.g., `tutorial`) or select an existing vault from the vault picker.
- Each vault maps 1-1 to its folder under `assets/vaults/<storage_key>/`.

## 2. Import Audio

- Click **Import assets** (`File → Import assets`, or drag & drop files/folders onto the asset list).
- Import a small folder containing 1–2 loops and a few drum one-shots (kick, snare, hi-hat).
- Wait for registration and metadata analysis (BPM, key, duration) to complete.

## 3. Preview & Confirm in SIN (`:8000`)

- Click any item in GAIA and press `Space` (or the bottom transport `▶`) to audition it.
- Switch to SIN (`:8000`) and press `L` (`Library → Open Library`) to browse the same vault read-only.

## 4. Standalone Local Assets (Without GAIA)

You can also load or drop local `.wav`/audio files directly onto a SIN `Sample` node's `Asset File` field—no GAIA connection is required.

---

**Prev:** [00 — Launch & Mental Model](./00-mental-model.md) · **Next:** [02 — First Sound](./02-first-sound.md) · **Go Deeper:** [Vaults & Mirrors](../gaia/vaults-and-mirrors.md)
