# SIN Architecture & Technical Documentation

High-level architecture of **SIN** (node editor + DSP/ML rendering backend on `:8000`), **ERMES** (dual-language serialization & slot engine), **GAIA** (standalone physical vault library manager on `:8001`), and shared workspace packages including **IRIDE** (`packages/iride/`, live canvas visuals and probes).

---

## 1. High-Level Architecture Overview

```text
┌────────────────────────────────────────────────────────────────────────┐
│                       SIN Editor Frontend (editor/)                    │
│   LiteGraph Canvas, BaseNode Polymorphism, Inspector UI, packages/*    │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Visual Graph State
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                     ERMES Serialization Engine (ermes/)                │
│   Subtree Traversal, Mulberry32/FNV-1a Slot Language, Asset Resolver   │
└──────────────┬───────────────────────────────────────────┬─────────────┘
               │ Canonical sin-graph JSON                  │ Read-only catalog
               ▼                                           ▼
┌──────────────────────────────────────┐  ┌──────────────────────────────┐
│   SIN Backend & DSP Engine (:8000)   │  │   GAIA Library Mgr (:8001)   │
│ api.py · core/ · engine/ · dsp_mod/  │  │ gaia/ · gaia.db · vaults     │
│ Offline Render + C++ Realtime WS     │  │ 1-1 Vaults, Mirrors, Projects│
└──────────────────────────────────────┘  └──────────────────────────────┘
```

### Subsystem Boundaries

| Subsystem | Location | Port / Runtime | Responsibilities |
| :--- | :--- | :--- | :--- |
| **SIN Frontend** | `editor/` -> `static/` | Served by SIN `:8000` | LiteGraph canvas, polymorphic `BaseNode` subclasses, declarative `FieldSchema` panels, Inspector UI. |
| **Workspace Packages** | `packages/` | Imported by `editor/` & `gaia/static/` | `iride` (canvas visuals/probes), `ui`, `media-client` (realtime WS client), `graph-view`, `gaia-catalog-client`. |
| **ERMES** | `ermes/ts/`, `ermes/py/` | Browser + Python | Bit-identical Mulberry32/FNV-1a slot micro-language, asset/random resolvers, Pydantic schemas, canonical `sin-graph` compiler. |
| **SIN Backend & DSP** | `api.py`, `core/`, `engine/`, `dsp_modules/` | FastAPI `:8000` + native C++ | `/api/render`, `/api/preview`, offline Python/ML DSP renderers, tiled long-track cache, WebSocket realtime host, native C++ audio engine. |
| **GAIA Library Manager** | `gaia/`, `gaia.db` | FastAPI `:8001` | Sole owner of vaults, mirrors, imports, SQLite asset graph, projects, playlists, metadata analysis, and `gaia` CLI. |

### Single-Backend, Multi-View Contract

- **One Backend, Three Thin Views:** Classical web UIs (`editor/`, `gaia/static/`), HTTP APIs (`:8000` / `:8001`), and CLIs (`sin`, `gaia`) all sit over the same FastAPI/domain contract—no duplicated business logic and no direct-SQLite CLI bypasses (`gaia/cli/*` is AST-guarded against DB/ORM imports).
- **Shared Error Envelope:** Pure-stdlib [`core/api_errors.py`](../../core/api_errors.py) formats `{ ok: false, error, message, hint, detail }` across both FastAPI services while preserving `detail` for existing web UI callers.
- **Live UI Sync & Undo:** Every GAIA CLI mutation routes through `:8001` with `X-Gaia-Actor`, bumping catalog `rev` and recording `VaultHistory` so agent actions appear live in the web UI and undo normally.
- **Zero-Drift Discovery:** `gaia schema --json` (`gaia/cli/schema.py`) and `sin schema --json` introspect live parsers and `/openapi.json` dynamically.

---

## 2. Repository & Component Layout

```text
sin/
├── api.py, run.py, cli.py    # SIN FastAPI app (:8000), server runner, Typer CLI
├── core/                     # SIN Python DSP/ML engine & realtime host
│   ├── base_object.py        # BaseObject root for backend graph execution
│   ├── audio_object.py       # AudioObject hierarchy (Sample, Sequence, Track, Arrangement, Pool)
│   ├── engines.py            # Offline synthesis renderers
│   ├── dsp.py, fx.py         # Resampling, Rubber Band stretch, pitch, FX chains
│   ├── realtime_host.py      # WebSocket bridge to native C++ realtime engine
│   ├── plan_packer.py        # Compiles graph plans for realtime execution
│   ├── env_config.py         # Cross-OS .env & typed DSP/model config loader
│   ├── api_errors.py         # Shared pure-stdlib HTTP/CLI error envelope
│   └── processors/           # ML/ONNX processors (DeepFilterNet3, Demucs/voice isolator, preamp denoise, tile_cache)
├── engine/                   # Native C++ realtime audio engine (CMake -> libsin_dsp.dylib / sin_dsp.dll)
├── dsp_modules/              # Header-only C++ DSP modules & manifest.json
├── gaia/                     # GAIA standalone library manager (:8001)
│   ├── main.py               # GAIA FastAPI entry point
│   ├── models.py, database.py# SQLAlchemy models & SQLite DB + test isolation guard
│   ├── vaults.py             # 1-1 physical vault operations
│   ├── disk_guard.py         # MirrorWriteError protection for reference_1to1 mirrors
│   ├── routers/              # 15 FastAPI routers (items, vaults, links, projects, mirrors, etc.)
│   ├── cli/                  # `gaia` HTTP CLI (commands.py, client.py, formatters.py, schema.py)
│   ├── metadata_cli.py       # Deprecated track metadata CLI (HTTP-first, offline parity)
│   └── static/               # GAIA vanilla JS frontend & embedded editors
├── ermes/                    # Dual-language serialization & slot engine
│   ├── ts/                   # slotLanguage.ts, assetResolver.ts, randomResolver.ts, serializer.ts
│   └── py/                   # slot_language.py, schemas.py, compiler.py
├── editor/                   # SIN TypeScript/Vite/LiteGraph frontend (builds into static/)
│   └── src/                  # nodes/, fields/, ui/, timeline/, irideProbeRegistry.ts, main.ts
├── packages/                 # Shared JS/TS packages (iride, ui, media-client, graph-view, gaia-catalog-client)
├── presets/                  # Built-in presets (drums/, field_loops/)
├── tools/                    # build-engine.sh, build-engine.ps1, install-rubberband.ps1, generate_default_irs.py
├── tests/                    # Python test runner (tests/run.py) & suites
└── scratch/                  # Local scratch space
```

---

## 3. Node Editor & Serialization Pipeline (SIN ➔ ERMES ➔ SIN API)

### 3.1 Frontend Classes (`editor/src/`)

- **Nodes (`editor/src/nodes/`):**
  - [`BaseNode`](../../editor/src/nodes/BaseNode.ts) — abstract `LiteGraph.LGraphNode` base encapsulating square canvas rendering, badges, slots, and [`CanvasButton`](../../editor/src/ui/CanvasButton.ts).
  - Concrete nodes: [`SampleNode`](../../editor/src/nodes/SampleNode.ts), [`SequenceNode`](../../editor/src/nodes/SequenceNode.ts), [`TrackNode`](../../editor/src/nodes/TrackNode.ts), [`ArrangementNode`](../../editor/src/nodes/ArrangementNode.ts), [`AssetFilterNode`](../../editor/src/nodes/AssetFilterNode.ts), [`RandomNode`](../../editor/src/nodes/RandomNode.ts), [`DisabledNode`](../../editor/src/nodes/DisabledNode.ts).
- **Declarative Inspector (`editor/src/fields/` & `editor/src/ui/`):**
  - [`FieldSchema`](../../editor/src/fields/FieldSchema.ts), [`NodePanelSchema`](../../editor/src/fields/NodePanelSchema.ts), [`SectionRendererFactory`](../../editor/src/ui/SectionRendererFactory.ts), [`WidgetFactory`](../../editor/src/ui/WidgetFactory.ts), [`PropertiesWindow`](../../editor/src/ui/PropertiesWindow.ts).

### 3.2 ERMES Pipeline

1. **Sync & Normalize:** Sync `node.properties` and normalize pin connections.
2. **Subtree Traversal:** `visit(rootNodeId)` walks connected upstream inputs, skipping `Audio/Disabled` nodes.
3. **Asset & Seed Resolution:** Queries GAIA (`:8001`) read-only for `AssetFilterNode` pools, advances armed seeds via Mulberry32/FNV-1a, and injects resolved audio paths & `original_bpm`.
4. **Canonical Payload:** Emits an `AudioNodeModel` JSON payload (see [GRAPH_SCHEMA.md](./GRAPH_SCHEMA.md)) to **SIN API (`:8000`: `/api/render`, `/api/preview`)**.

---

## 4. SIN Backend, Native Engine & ML Stack (`api.py`, `core/`, `engine/`)

### 4.1 Offline DSP Graph (`core/`)

- [`BaseObject`](../../core/base_object.py) and [`AudioObject`](../../core/audio_object.py) (`SampleObject`, `SequenceObject`, `TrackObject`, `ArrangementObject`, `ItemPoolObject`).
- [`core/engines.py`](../../core/engines.py) — offline renderers (`SampleRenderer`, `SequenceRenderer`, `TrackRenderer`, `ArrangementRenderer`).
- [`core/dsp.py`](../../core/dsp.py) & [`core/fx.py`](../../core/fx.py) — resampling, Rubber Band time-stretching, pitch shifting, EQ, compressor, reverb, gain, and convolution.

### 4.2 Native C++ Realtime Engine & WebSocket Host

- `engine/` compiles a native shared library (`engine/bin/libsin_dsp.dylib` on macOS/Linux via `tools/build-engine.sh`, `engine/bin/sin_dsp.dll` on Windows via `tools/build-engine.ps1`) using header-only modules from `dsp_modules/`.
- `core/plan_packer.py` packs graph state into realtime execution plans; `core/realtime_host.py` streams control/audio state over WebSocket to `packages/media-client/`.

### 4.3 ML Processors & Tiled Long-Track Cache (`core/processors/`)

- **ONNX / Torch ML processors:** `deepfilternet3_onnx.py` (speech/noise suppression), `voice_isolator.py` (Demucs/stem isolation), `preamp_denoise.py` + `preamp_profiles.py` (hardware noise calibration), `chunked_inference.py`, and `model_manager.py` (`models_manifest.json`, configured via `core/env_config.py`).
- **Background cooking & tiled streaming:** `cook_scheduler.py`, `tile_cache.py`, and `tile_scheduler.py` stream and cache 1h+ audio tracks in bounded float16 RAM/disk tiles (`SIN_TILE_RAM_MB`, `SIN_TILE_SEC`).

---

## 5. GAIA Asset Hierarchy, Links & Managed Projects (`gaia/`)

- **Polymorphic Assets:** `audio` is the concrete base audio type; `track` and `sample` inherit from it (`sample.is_loop` is metadata). Folder interpretations cover generic folders, collections, sample packs, multitracks, and managed `ProjectItem` folders. Zoom H4 combines a portable device profile in `.gaia/profiles/zoom-recorders.json` with the `ZoomH4Item(MultitrackItem)` SQLAlchemy subtype (`polymorphic_identity="zoom_h4"` in `gaia/models.py`).
- **Managed Imports:** `POST /items/import` accepts files, folders, or ZIPs; folder analysis detects collections, sample packs, or multitracks (never projects).
- **Unified Link Model (`item_references`):** Any `FolderItem` can own a `context_id`. Canonical `relation_kind` values are `link` (with `visible_in_folder` and optional `attributes.role`), `version`, `use`, `component`, `source`, and `supersedes`.
  - `link` and `version` are DB-only, never copy/move files, and never block delete/trash; `use`, `component`, `source`, and `supersedes` block deletion of referenced targets.
  - Visible folder links (`visible_in_folder=true`) stay within the context folder's vault (HTTP 409 cross-vault); hidden `link` and `version` edges may cross vaults.
  - `uq_item_references_ctx_from_to_kind` enforces uniqueness; link creation is idempotent.
- **Disk Write Guard:** `gaia/disk_guard.py` raises `MirrorWriteError` if any GAIA-generated file (`project.json`, checkpoints, sidecars, derived copies) targets a `reference_1to1` mirror or `external_reference` path.
- **Managed Projects:** Each `ProjectItem` keeps one `project.json` at the project root (migrated from legacy `files/edit/current.json`) with editor state and a compact reference snapshot. SQLite remains canonical; GAIA writes no Markdown placeholders or manifests for plain folders/mirrors. `POST /projects/{id}/derived` copies renders into `files/<stage>/` and records `relation_kind="link"`, `visible_in_folder=false`, `attributes.role="derived"`.

---

## 6. Architectural Compliance Rules

Per [`AGENTS.md`](../../AGENTS.md):
1. **GAIA Library Ownership:** GAIA is the sole library-management app; SIN is a read-only asset consumer.
2. **Polymorphic Node Architecture:** Node rendering, badges, defaults, and panel schemas live inside `BaseNode` subclasses in `editor/src/nodes/` (no external `if (node.type === ...)` switches).
3. **Declarative Fields & Widget Factory:** Parameters are declared via `FieldSchema[]` and rendered via `WidgetFactory.createRow()`.
