# Vaults & Mirrors

How GAIA maps vaults 1-1 to local directories and safely tracks external folders via Vault Mirrors.

---

## 1-1 Physical Vault Ownership

- Each item belongs to one owning vault stored at `assets/vaults/<storage_key>/` (or a custom storage root). `storage_key` is the unique normalized vault name set at creation.
- The folder tree in GAIA mirrors the physical directory on disk, except uncollected `external_reference` items (shown in italic), which remain at their original external paths.
- Deleting a managed item removes its file inside `<vault_store>`; deleting an external reference removes only GAIA's DB record and never touches the external file.

## Creating & Switching Vaults

- UI: **`Vault → Create vault`** (choose storage root and preview loading mode: `quick`, `lazy`, or `hidden`), then switch via the active vault dropdown.
- CLI: `gaia vault list`, `gaia vault create`, `gaia vault attach`, `gaia vault relocate`, `gaia vault portable-sync`.

## Vault Mirrors

External folders can be tracked in two modes (`gaia mirror add` / `sync` / `rm`):

| Mode | DB Value | Behavior |
| :--- | :--- | :--- |
| **1-1 Reference** | `reference_1to1` | Tracks external files read-only in place (italic). Never copies or writes into the mirror (`MirrorWriteError`). Use **Collect into vault** (`POST /items/collect` or `gaia collect`) to materialize a managed copy. |
| **Distill & Copy** | `distill_copy` | Flattens and copies new/updated files into `<vault_store>` with non-destructive `.NN` versioning and subfolder conflict disambiguation. |

## Reconciling Disk Changes

Run **Check folder sync** in the UI (or `gaia sync status` / `gaia sync reconcile`) to detect and resolve:
- Mirrored file updates or renamed/relocated files.
- Untracked files added directly on disk inside `<vault_store>`.
- Missing files deleted or moved outside GAIA.

---

**Index:** [GAIA Guide](./README.md) · **Next:** [Organizing & Playlists](./organizing-and-playlists.md)
