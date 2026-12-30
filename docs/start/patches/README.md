# Workspace Patches & Presets

How to open, save, and author SIN workspace JSON patches alongside built-in `presets/`.

> **Note:** Pre-baked JSON tutorial patches are not bundled in `docs/start/patches/` yet—build each graph in lessons [02](../02-first-sound.md)–[05](../05-arranging-and-exporting.md) or load your own workspace JSON from `saves/` or disk. Built-in presets live under `presets/drums/` and `presets/field_loops/`.

---

## Opening & Saving a Patch

1. In SIN (`:8000`), open **`File → Open…`** (`Ctrl/Cmd + O`).
2. Pick a workspace from `saves/` or click **`Browse local file…`** to load any `.json` workspace file.
3. Press **`Space`** to play, **`Ctrl/Cmd + S`** to save, or **`File → New`** to reset.

## Hybrid Audio Assets (GAIA + Local Files)

- **With GAIA:** Import audio in [01 — First Vault in GAIA](../01-first-vault-in-gaia.md) and drag hits/loops from the Library panel (`L`).
- **Without GAIA:** Load or drop local `.wav`/audio files directly onto `Sample` nodes—no GAIA connection is required.

## Patch Authoring Conventions

- Save directly openable LiteGraph workspace JSON (`{ "graph": ... }`).
- Use standard callable node types (`Sample`, `Sequence`, `Track`, `Arrangement`, `Asset Pool`, `Random`).
- Space nodes cleanly left-to-right without overlaps and keep rendered peaks `< 0 dBFS`.

---

**Back:** [Beginner First Start Guide](../README.md) · **Home:** [Documentation Index](../../README.md)
