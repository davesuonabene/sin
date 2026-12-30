---
name: gaia-manager
description: Minimal CLI and HTTP workflow for inspecting GAIA vaults, searching assets, running safe folder/tag organization routines, and managing Virtual Trash, history/undo, and SIN metadata proposals.
---

# GAIA Manager CLI Skill

Use `gaia` (`python -m gaia.cli`) against the running GAIA server (`http://127.0.0.1:8001` or `GAIA_URL`). Pass `--actor <name>` (or `GAIA_ACTOR`) so changes appear with attribution in GAIA's live History & activity toast. Add `--json` for structured output (structured errors with `hint` go to `stderr`), `--ids` / `--ids-only` for ID lists, `--fields <f1,f2,...|compact|full>` to trim payloads, and `--dry-run` before mutating commands. See [`docs/cli.md`](../../../docs/cli.md) or run `python -m gaia.cli schema --json` for the live command/flag tree.

## 1. Orient & Search
- One-call bootstrap (GAIA + SIN health, vaults, projects, trash, playlists, discovery pointers):
  `python -m gaia.cli status --json` (or `python -m gaia.cli schema --json` for live flags)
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
  - `mv --reference <items...> default-vault:/Demos` (curates items into another virtual folder as visible, undoable `link` memberships shown in `tree`, `ls`, `search --under`, `inspect`, and `links`; never touches disk, never rewrites existing `version`/`use` links, and never blocks `rm` of the original; target a folder, not `vault:/`)
  - `unref <items...> default-vault:/Demos` (removes visible `link` memberships from a plain folder without touching `version`/`use` links or original items; undoable via `undo`)
  - `link <from> <to> [--kind link|version|use|component|source|supersedes] [--hidden] [--label ROLE] [--revision LABEL] [--context ID|path]` (creates a DB-only directional link; `link` defaults to visible unless `--hidden` is passed; `version` & others default hidden; visible links must stay within the same vault and return HTTP 409 across vaults—use `--hidden` or `--kind version` across vaults)
  - `unlink <reference_id...> | unlink <from> <to> [--kind K]` (removes links with full undo support)
  - `links <item>` (lists outgoing and incoming links for an item)
  - `link-exports <exports_folder> [--scope <folder or vault:/>] [--dry-run | --apply] [--batch-size 100] [--csv FILE]` (proposes/applies visible `role=export` links from Ableton `.als` project folders to matching exports; dry-run by default; defaults to the exports folder's own vault unless `--scope` is given; excludes Ableton `Backup` folders and timestamped backup `.als` files; exports already linked to any candidate folder in either direction or visibly linked from any `.als` folder report `already_linked` and are never re-proposed; weak matched keys with `<3` alphanumeric chars, purely numeric, or symbols+digits only are flagged `needs_review` with `reason="weak_key"` and never applied by `--apply`; `.als`-stem matches whose folder title differs get lowered confidence; every proposal includes a `reason` string)
  - `rename <folder_or_item> <new_name>` (renames managed folders 1-1 on disk)
  - `dissolve <folder>` (moves children and aliases up one level and removes the folder)
- Bulk tags & metadata (`tag create <name> --if-not-exists` and `playlist create <name> --if-not-exists` are safe to retry):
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

## 4. Projects, Portable Vaults & Cut/Export
- Create a portable vault:
  `python -m gaia.cli vault create "YANAMA" --portable --path "/Volumes/Crucial X10"`
- Create a managed project inside a vault:
  `python -m gaia.cli project create "yanama (vol.1)" --vault yanama --kind audio --engine simple_media`
- Export single cuts (flattened mix or phase-aligned layered multitrack; add `--virtual` to store a zero-WAV `.gcut` recipe, `--no-source-links` to keep only `derived` lineage, and `--project <proj> --folder <subbin>` to export directly into a project subfolder):
  `python -m gaia.cli export <source> --mode mix|multitrack [--virtual] [--layers ID1,ID2,...] --segment label:start:end --project <proj> [--folder <subbin>] --name PREFIX --normalize --target-peak-db -1.0 [--no-source-links]`
- Materialize virtual `.gcut` cut(s) into real WAV / multitrack WAV files in place (preserving ID, tags, BPM, and `cut_origin`):
  `python -m gaia.cli render <items|folders|projects...> [--recursive] [--format wav|mp3] [--dry-run]`
- Inspect or re-slice a cut from its original source stem(s) (works cross-vault via portable `cut_origin`):
  `python -m gaia.cli origin <cut_item> [--context-sec 10]`
  `python -m gaia.cli recut <cut_item> [--start-frame N --end-frame N | --nudge-start-ms -5 --nudge-end-ms 10] [--new-version]`
- Batch export from a JSON manifest (array or `{"exports": [...]}`):
  `python -m gaia.cli export --manifest exports.json --dry-run`
  `python -m gaia.cli export --manifest exports.json --actor agent --json`

## 5. SIN Metadata Proposals
- From SIN, propose BPM/key edits via `POST http://127.0.0.1:8001/sin-proposals/` and review/accept in GAIA (`python -m gaia.cli proposals list|accept|reject`).
