# Organizing & Playlists

Import, analyze, group, link, and curate audio across vaults without breaking physical directory ownership.

---

## Managed Imports

- Use **Import assets** (or drag & drop files, folders, or ZIPs onto the list, or `gaia import`).
- Folder analysis auto-detects collections, sample packs, and multitracks; individual audio files register as base `audio`. Projects are always created explicitly.

## Folders vs. Dissolve Folder

- **Normal vault folders** (`FolderItem`) map 1-1 to physical directories on disk. Pressing `Delete` / `Backspace` moves the folder and its managed contents to restorable Virtual Trash (external references are only untracked; items referenced by an external `ProjectItem` are preserved).
- **Dissolve folder** (`Selection` / context menu, `POST /items/folders/{id}/dissolve`, or `gaia dissolve`) moves direct children and visible folder links into the parent folder and removes only the folder container.

## Unified Links & Virtual Memberships

- **DB-only edges:** Link items across folders without copying or moving files (`POST /links`, `gaia link`, `gaia mv --reference`). `link` and `version` edges never write inside `reference_1to1` mirrors and never block `Delete` / Trash; `gaia unlink`, `gaia unref`, and Trash restore preserve exact kind, visibility, role, and revision.
- **Visibility rules:** Visible links (`visible_in_folder=true`) surface items inside virtual folders (`ls`, `tree`, `search --under`, folder badge) and must stay within the context folder's vault (HTTP 409 cross-vault). Hidden `link` rows and `version` chains may cross vaults and appear in the item **Links** panel (`GET /items/{id}/links`, `gaia links`).
- **Ableton export matching (`gaia link-exports`):** Dry-run-first matcher pairing audio/video exports to `.als` project folders within the exports folder's vault by default (override with `--scope`). Excludes Ableton `Backup` folders/files, marks existing links `already_linked`, flags weak keys (`<3` alnum chars, purely numeric, or symbols+digits only) as `needs_review` (`reason="weak_key"`, skipped by `--apply`), lowers confidence when an `.als` stem differs from its folder title, reports a `reason` per proposal, and commits only `unique` matches as visible `role="export"` links in undoable batches with `--apply`.

## Filtering & Metadata Analysis

- Filter via type chips (`audio`, `track`, `sample`, `folder`, `project`, etc.), tag chips (`gaia tag`), and the search bar (`gaia search`).
- Run **Analyze metadata** (`gaia analyze`) to populate BPM, musical key, and duration; bulk-edit fields via `gaia meta set` or `python -m gaia.metadata_cli`.

## Cross-Vault Playlists

- Create ordered horizontal playlists via **`Playlists → New playlist…`** (sidebar `+`, or `gaia playlist`). Playlists span vaults without moving files or changing vault ownership.

---

**Prev:** [Vaults & Mirrors](./vaults-and-mirrors.md) · **Index:** [GAIA Guide](./README.md) · **Next:** [Projects & Editors](./projects-and-editors.md)
