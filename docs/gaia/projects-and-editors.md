# Projects & Editors

<!-- Outline scaffold — Phase 2+ fills full prose -->

Create non-destructive Projects inside a vault, edit audio in GAIA's embedded editors, and review metadata proposals sent from SIN.

---

## Outline

- **Managed Projects**: Created via `File → New project` / `+` button; stores project-owned derivatives under `files/<stage>/` and state in `project.json` while leaving imported sources untouched.
- **Unified Link Model in Projects**:
  - Canonical `ItemReference.relation_kind` values are `link`, `version`, `use`, `component`, `source`, and `supersedes` (with `visible_in_folder` and optional `attributes.role`).
  - `POST /projects/{id}/derived` (`register_derived_path`) keeps copying rendered files into `files/<stage>/` for backward compatibility and records `relation_kind="link"`, `visible_in_folder=false`, `attributes.role="derived"`.
  - The unified links API (`POST /links`, `POST /links/delete`, `GET /items/{id}/links`) is strictly DB-only and never copies files or writes manifests for plain folder contexts.
  - **Mirror Write Guard (`MirrorWriteError`)**: Refuses any GAIA disk write (`project.json`, checkpoints, history sidecars, derived copies) into a `reference_1to1` mirror or `external_reference` path.
- **Embedded Editors (`Editor` drawer)**:
  - **Simple Media Editor**: Waveform trimming, cuts, gain, cue playback, and saving scratch edits as a project (`+ Project`).
  - **SIN Node Editor (`SinEngine`)**: Embedded `timeline` / `graph` / `split` views powered by the realtime DSP engine.
- **Checkpoints & Non-Destructive Export**: Saving/restoring snapshots (`+ CP`) and exporting cuts/renders to a GAIA vault, external folder, or `files/cuts/` (with optional sequential versioning and project master selection).
- **Reviewing SIN Metadata Proposals**: Inspecting and accepting/rejecting BPM or key proposals staged by SIN (`Review SIN proposals` toolbar button).

---

**Prev:** [Organizing & Playlists](./organizing-and-playlists.md) · **Index:** [GAIA Guide](./README.md)
