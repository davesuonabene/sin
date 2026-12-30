# Project Guidance & Agent Routing

## One-Call Bootstrap
Orient before reading source files:
- `.venv\Scripts\python.exe -m gaia.cli status --json` / `npm run sin -- status --json` (or `.venv/bin/python` on macOS/Linux) — live `:8001`/`:8000` health, Python & stretch backend, vaults, projects, discovery pointers.
- `.venv\Scripts\python.exe -m gaia.cli schema --json` / `npm run sin -- schema --json` — live command/flag tree (`--include-openapi` for API routes).

## Hard Invariants
1. **Single Backend, Three Thin Views:** All mutations, validation, `VaultHistory`, undo, catalog `rev` bumps, and `GAIA_ACTOR` attribution live behind **SIN (`:8000`)** and **GAIA (`:8001`)**. Classical web UI (`editor/`, `gaia/static/`), HTTP API, and CLIs (`sin`, `gaia`) are thin views over that one contract—never duplicate business logic in CLIs, never bypass `:8001` with direct SQLite writes, and never degrade the web UI.
2. **Safe CLI Autonomy:** Pass `--json`, `GAIA_ACTOR` (or `--actor`), and `--dry-run` before mutating vaults; use `--fields`, `--ids-only`, and `--limit` to control output size. Follow `hint` fields on structured stderr errors.
3. **Strict Test Isolation:** Always run tests with `GAIA_TESTING=1` + a temporary `GAIA_DATABASE_URL` (never touch real `gaia.db` or physical vaults). Run `npm test` (auto-selects `.venv` via `tools/run-python.mjs` and runs `tests/run.py && npm --prefix editor test`), plus `npm run build:editor` when changing `editor/`.

## Task → Route

| Goal | Route |
| :--- | :--- |
| Inspect, search, tag, link, organize, or export vault assets | `.venv\Scripts\python.exe -m gaia.cli <cmd> --json` (or `.venv/bin/python`) · [`.agents/skills/gaia-manager/SKILL.md`](./.agents/skills/gaia-manager/SKILL.md) |
| Build, validate, convert, or render SIN audio graphs | `npm run sin -- <cmd> --json` (or `.venv\Scripts\python.exe -B cli.py`) · [`.agents/skills/sin-editor/SKILL.md`](./.agents/skills/sin-editor/SKILL.md) |
| Full CLI flags, exit codes, error envelopes, and env vars | [`docs/cli.md`](./docs/cli.md) or `gaia/sin schema --json` |
| System architecture, ports, ERMES, DSP/ML, and links model | [`docs/architecture/ARCHITECTURE.md`](./docs/architecture/ARCHITECTURE.md) |
| Crop live multitrack sessions / calibrate live premixes | [`.agents/skills/live-session-cropper/SKILL.md`](./.agents/skills/live-session-cropper/SKILL.md) · [`.agents/skills/live-premix/SKILL.md`](./.agents/skills/live-premix/SKILL.md) |

## GAIA Library Ownership & Storage
- **Sole Owner:** GAIA owns all library management; SIN is a read-only consumer of GAIA assets.
- **1-1 Physical Vaults & External References:** Each item has one owning vault (`<vault_store>`) with a fixed, normalized `storage_key` (no numbered keys, virtual memberships, or path fallbacks). Uncollected `external_reference` items stay read-only at their original paths until **Collect into vault** (`POST /items/collect`). External mirrors (`vault_mirrors`) run in `reference_1to1` (strictly read-only on disk; `MirrorWriteError` blocks GAIA writes) or `distill_copy` (copies into `<vault_store>` with `.NN` versioning). Profiles live in `.gaia/profiles/`, outside the asset store.
- **Projects, Links & Types:** `ProjectItem` (`type="project"`, never nested inside another project/multitrack) owns `files/<stage>/` and `project.json`; adopting an external ref copies and verifies first without altering the source. Use unified `ItemReference` edges (`relation_kind` in `{link, version, use, component, source, supersedes}` with `visible_in_folder` and `attributes.role`)—no asset-specific relationship tables. No `live_recording` type: `audio` is the base (`track`/`sample` children, `sample.is_loop` metadata), and `zoom_h4` (`ZoomH4Item`) is a child of `multitrack`.
- **Folders & Playlists:** Vault `FolderItem` maps 1-1 to disk (project subfolders are logical bins). Normal deletion deletes managed files/dirs, untracks external refs without touching disk, and preserves descendants referenced by external projects; `POST /items/folders/{folder_id}/dissolve` lifts direct children into `parent_id`. Playlists are ordered cross-vault views.

## SIN Node Polymorphism & Preview Pipeline
- **Polymorphic Nodes:** Encapsulate rendering, badges, defaults, and inspector metadata (`defaultColor`, `defaultIcon`, `badgeLabel`, `nodeType`, `defaultTab`, `tabs`, `fields`, `static panelSchema: NodePanelSchema`) inside `BaseNode` subclasses in `editor/src/nodes/`. Never add external `if (node.type === ...)` switches in `editor/src/main.ts` or `PropertiesWindow.ts`. Render parameters via `FieldSchema[]` + `WidgetFactory.createRow()`; mutate state only via `node.updateProperty(key, value)` or `node.properties`.
- **Multi-Slot & Deterministic Seeds:** `SampleNode` and `SequenceNode` own `properties.slots: NodeSlot[]` addressed downstream with modulo wrapping (`idx % S`, via `sample_slot` and `section_slots`). Procedural variation uses `seed` + `seed_refresh` (default `true`) with shared `mulberry32` + FNV-1a PRNG (`ermes/ts/slotLanguage.ts`, `ermes/py/slot_language.py`). Refresh (`↻`) rolls armed seeds; Play (`Space` / `▶`) never advances seeds or mutates previews.
- **Lockstep Preview:** Stage bar chunks off-screen via `GaplessAudioScheduler.stageBarChunk(chunk, sessionId)`, publish on `commitSession(sessionId)`, await intermediate stems in `distributeWorkspaceManifest`, and await `AudioContext.resume()` in `playFromStart()` / `playAsync()` before starting transport and telemetry together.
