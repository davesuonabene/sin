---
name: gaia-manager
description: Minimal CLI and HTTP workflow for inspecting GAIA vaults, searching assets, running safe folder/tag organization routines, and managing Virtual Trash, history/undo, and SIN metadata proposals.
---

# GAIA Manager CLI Skill

Use `gaia` (`python -m gaia.cli`) against the running GAIA server (`http://127.0.0.1:8001` or `GAIA_URL`). Pass `--actor <name>` (or `GAIA_ACTOR`) so changes appear with attribution in GAIA's live History & activity toast. Add `--json` for structured output or `--ids` for pipe-friendly IDs.

## 1. Orient & Search
- Check daemon health, vaults, trash count, and playlists:
  `python -m gaia.cli status`
- Inspect folder hierarchy cheaply:
  `python -m gaia.cli tree --depth 2`
- List root or folder contents (`vault_key:/rel/path` or folder ID):
  `python -m gaia.cli ls default-vault:/Drums`
- Filter assets (FTS5 + facets + pagination):
  `python -m gaia.cli search "kick" --vault default-vault --type sample --bpm 118..132 --untagged --limit 50`
  Useful flags: `--under <folder>`, `--tag`, `--any-tag`, `--exclude-tag`, `--key`, `--ext wav`, `--duplicates`, `--missing`, `--storage managed|external_reference`.

## 2. Single Commands & Batch Routines
- Folders & files:
  - `mkdir -p default-vault:/Drums/Kicks`
  - `mv <items...> default-vault:/Drums/Kicks` (or `--copy` / `--reference`; moves of `external_reference` items are DB-only)
  - `mv --reference <items...> default-vault:/Demos` (curates items into another virtual folder as visible, undoable aliases shown in `tree`, `ls`, `search --under`, and `inspect`; never touches disk and never blocks `rm` of the original; target a folder, not `vault:/`)
  - `unref <items...> default-vault:/Demos` (removes virtual-folder alias entries without touching the original items; undoable via `undo`)
  - `rename <folder_or_item> <new_name>` (renames managed folders 1-1 on disk)
  - `dissolve <folder>` (moves children and aliases up one level and removes the folder)
- Bulk tags & metadata:
  - `tag add <item_or_folder> Kick Drums --recursive`
  - `tag rm <item_or_folder> OldTag --recursive`
  - `meta set <items...> bpm=128 key=Am --recursive`
- **Multi-step organization in one turn (`batch`)**:
  Write a JSON array (or `{"operations": [...]}`), dry-run first, then execute:
  ```json
  [
    {"op": "mkdir", "name": "Kicks", "vault_id": 1, "parents": true, "ref": "$kicks"},
    {"op": "move", "item_ids": [12, 15], "target_folder_id": "$kicks"},
    {"op": "tag_add", "item_ids": [12, 15], "tags": ["Kick", "Drums"]}
  ]
  ```
  1. Preview: `python -m gaia.cli batch plan.json --dry-run`
  2. Apply: `python -m gaia.cli batch plan.json --actor agent`
  Supported batch ops: `mkdir` (supports `$ref` & `parents: true`), `move`, `copy`, `reference`, `unreference`, `rename`, `dissolve`, `tag_add`, `tag_remove`, `tag_set`, `patch`, `collect`, `playlist_add`, `playlist_remove`, `trash`.

## 3. Safety, Virtual Trash & Undo
- **Never mutate `gaia.db` directly**; always go through the `gaia` CLI / `:8001` API so both GAIA (`:8001`) and SIN (`:8000`) update live via SSE.
- **External references (`storage_mode=external_reference`) are strictly read-only on disk.** Never rename, move, or delete external files; use `collect <items...>` only when explicitly bringing files into the vault.
- **`rm` is non-destructive**: `python -m gaia.cli rm <items...>` moves managed items to `<vault_store>/.gaia/trash/` (and snapshots metadata/tags/playlists). Restore anytime:
  - `python -m gaia.cli trash list`
  - `python -m gaia.cli trash restore <trash_id>`
- **History & Undo**:
  - `python -m gaia.cli history --limit 20`
  - `python -m gaia.cli undo` (reverses the latest reversible op or `undo <op_id>`)
- **Vault structure export**: `python -m gaia.cli vault structure <vault> --json`

## 4. SIN Metadata Proposals
- From SIN, propose BPM/key edits via `POST http://127.0.0.1:8001/sin-proposals/` and review/accept in GAIA (`python -m gaia.cli proposals list|accept|reject`).
