# Organizing & Playlists

<!-- Outline scaffold — Phase 2+ fills full prose -->

Browse, analyze, group, and curate sounds across vaults without breaking physical directory ownership.

---

## Outline

- **Managed Import Inspector**: Importing individual files, folders, or ZIPs (`Import assets` or drag & drop); auto-detection of collections, sample packs, and multitracks.
- **Folders vs. Dissolve Folder**:
  - Normal vault folders map 1-1 to directories on disk; `Delete` removes the folder and its contents (safely preserving external references and project-referenced items).
  - **Dissolve folder** (`Selection` / context menu) moves direct children and visible folder links into the parent folder and removes only the folder container.
- **Unified Links & Virtual Memberships**:
  - Link items across folders (and across vaults for hidden `link` or `version` edges) without copying or moving files (`POST /links`, `gaia link`, `gaia mv --reference`); visible folder links (`visible_in_folder=true`) stay within the context folder's vault (cross-vault visible links return HTTP 409).
  - Visible `link` rows (`visible_in_folder=true`) surface items inside virtual folders (`ls`, `tree`, `search --under`, folder badge with role/origin tooltip) while hidden `link` rows and `version` chains remain inspectable in the item **Links** panel (`GET /items/{id}/links`, `gaia links`) without cluttering folder listings.
  - **Export Matching (`gaia link-exports`)**: Dry-run-first matcher pairing audio/video exports back to Ableton `.als` project folders within the exports folder's vault by default (unless `--scope` is passed), excluding Ableton `Backup` folders/files, reporting existing `.als`-folder or candidate-folder links as `already_linked`, flagging weak matched keys (`<3` alphanumeric chars, purely numeric, or symbols+digits only) as `needs_review` (`reason="weak_key"`, excluded from `--apply`), lowering confidence when an `.als` stem differs from its folder title, exposing a `reason` on every proposal, and applying only `unique` matches as visible `role="export"` links in undoable batches with `--apply`.
  - Links (`link`, `version`) are DB-only, never write inside `reference_1to1` mirrors, and never block `Delete` / Trash; `gaia unlink` / `gaia unref` / Trash restore preserve exact link kind, visibility, role, and revision.
- **Filtering & Metadata Analysis**: Type chips (`audio`, `track`, `sample`, `folder`, `project`, etc.), tag chips, search bar, and **Analyze metadata** (BPM, key, duration).
- **Cross-Vault Playlists**: Creating ordered horizontal playlists (`Playlists → New playlist…` or sidebar `+`) that span vaults without moving files or changing vault ownership.

---

**Prev:** [Vaults & Mirrors](./vaults-and-mirrors.md) · **Index:** [GAIA Guide](./README.md) · **Next:** [Projects & Editors](./projects-and-editors.md)
