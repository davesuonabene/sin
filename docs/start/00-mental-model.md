# 00 — Launch & Mental Model

Get SIN and GAIA running, learn what each app owns, and understand how audio flows across the canvas in two minutes.

---

## 1. Launch the Stack

- **macOS / Linux:** `./start_mac.sh`
- **Windows:** `.\start_win.ps1`
- Services opened in your browser:
  - **SIN Node Editor:** `http://127.0.0.1:8000`
  - **GAIA Library Manager:** `http://127.0.0.1:8001`

## 2. Two Apps, Clear Boundary

- **GAIA** owns library management: importing, vaults, folders, metadata analysis, playlists, and projects.
- **SIN** is a read-only consumer of GAIA assets: browse vaults, audition sounds, and wire them into generative audio graphs.
- **Standalone local files:** SIN `Sample` nodes also accept local audio files directly when running without GAIA.

## 3. Left-to-Right Signal Flow

Audio flows left-to-right from sources into sequencers/arrangers and out to a Master `Track`. Modifiers attach directly to an owning node:

- **Audio Nodes:** `Sample` → `Sequence` → `Arrangement` → `Track`
- **Attached Modifiers:** `Asset Pool` (feeds sample choices) and `Random` (modulates parameters)

See [Nodes Reference](../sin/nodes-reference.md) for every node parameter.

## 4. Essential Shortcuts

- `Space` — Play / Pause
- `L` — Toggle Library panel
- `P` — Toggle Properties / Inspector panel
- `Ctrl/Cmd + O` / `Ctrl/Cmd + S` — Open / Save workspace

---

**Next:** [01 — First Vault in GAIA](./01-first-vault-in-gaia.md) · **Index:** [First Start Guide](./README.md)
