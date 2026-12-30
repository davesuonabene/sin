# Projects & Editors

Create non-destructive Projects inside a vault, edit audio in GAIA's embedded editors, and review metadata proposals sent from SIN.

---

## Managed Projects

- Create via **`File → New project`** or the `+` button. A project is a typed folder (`type = "project"`) inside its owning vault (never nested inside another project or multitrack).
- Project-generated files belong in `files/<stage>/`; imported sources remain untouched.
- Editor state and a compact snapshot of project references live in root `project.json` (SQLite remains canonical). Adopting an external reference copies and verifies it inside the project first, leaving the external source untouched.

## Unified Link Model & Mirror Write Guard

- Canonical `ItemReference.relation_kind` values: `link`, `version`, `use`, `component`, `source`, `supersedes` (with `visible_in_folder` and optional `attributes.role`).
- `POST /projects/{id}/derived` copies rendered files into `files/<stage>/` and records `relation_kind="link"`, `visible_in_folder=false`, `attributes.role="derived"`.
- `POST /links`, `POST /links/delete`, and `GET /items/{id}/links` are strictly DB-only and never copy files or write manifests for plain folders.
- **Mirror Write Guard (`MirrorWriteError`):** Blocks any GAIA disk write (`project.json`, checkpoints, history sidecars, derived copies) into a `reference_1to1` mirror or `external_reference` path.

## Embedded Editors (`Editor` Drawer)

- **Simple Media Editor:** Waveform trimming, cuts, gain, cue playback, and saving scratch edits as a project (`+ Project`).
- **SIN Node Editor (`SinEngine`):** Embedded `timeline` / `graph` / `split` views powered by the realtime DSP engine.

## Checkpoints & Non-Destructive Export

- Save and restore project snapshots with **`+ CP`**.
- Export cuts or renders to a GAIA vault, external folder, or `files/cuts/` with optional sequential versioning and project master selection.

## SIN Metadata Proposals

- Inspect and accept or reject BPM/key proposals staged by SIN via the **Review SIN proposals** toolbar button (or `gaia proposals list|accept|reject`).

---

**Prev:** [Organizing & Playlists](./organizing-and-playlists.md) · **Index:** [GAIA Guide](./README.md)
