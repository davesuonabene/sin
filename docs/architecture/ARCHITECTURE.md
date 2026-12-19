# SIN Architecture & Technical Documentation

This document maintains high-level structural notes on how data, classes, execution pipelines, and components operate within the SIN platform. It outlines the architecture of **SIN** (the node editor workspace), **ERMES** (serialization engine), and **GAIA** (asset manager & backend). Note: IRIDE will be a future project.

---

## 1. High-Level Architecture Overview

The SIN platform is divided into three distinct, specialized subsystem layers:

```
┌────────────────────────────────────────────────────────────────────────┐
│                         SIN (Node Editor Frontend)                     │
│   Canvas UI, BaseNode Polymorphism, Inspector Panels & UI Widgets      │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Visual Graph State
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                     ERMES (Serialization Engine)                       │
│   Subtree Traversal, Seed Evaluation, Dynamic Asset Resolver, Schemas  │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Canonical JSON Payload (AudioNodeModel)
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                      GAIA (Backend & DSP Engine)                       │
│   ┌──────────────────────────────┐  ┌──────────────────────────────┐   │
│   │   GAIA Asset Library Vaults  │  │     GAIA Audio DSP Engine    │   │
│   │   (Indexing, DB, Vaults)     │  │   (DSP, FX, AudioObjects)    │   │
│   └──────────────────────────────┘  └──────────────────────────────┘   │
└────────────────────────────────────────────────────────────────────────┘
```

### Subsystem Boundaries & Responsibilities

| Subsystem | Folder / Location | Responsibilities | Key Modules |
| :--- | :--- | :--- | :--- |
| **SIN Editor** | `editor/` | Visual graph editing, drag-and-drop links, LiteGraph canvas rendering, polymorphic `BaseNode` classes, parameter field schemas, inspector UI controls. | `nodes/*`, `fields/*`, `ui/*`, `main.ts` |
| **ERMES** | `ermes/` | Interop & serialization engine. Pre-serialization node subtree traversal (`visit`), random seed generation, dynamic asset pool resolution, Pydantic schemas, payload compilation. | `ermes/ts/*` (TS engine), `ermes/py/*` (Python models) |
| **GAIA** | `gaia/` & `core/` | Python backend platform housing **GAIA Asset Library Vaults** (asset indexing, SQLite database, metadata extraction) and **GAIA Audio DSP Engine** (synthesis renderers, FX chains, pitch shifting, `AudioObject` trees, WAV rendering). | `gaia/*` (Vaults/DB), `core/*` (DSP Engine), `api.py` |

---

## 2. Component Layout & Directory Structure

```
sin/
├── gaia/                     # [GAIA Backend, Library Manager & DSP Engine]
│   ├── dsp/ (or core/)       # Audio DSP operations, FX modules, AudioObjects, renderers
│   │   ├── dsp.py            # Resampling, pitch shifting, gain, stretching
│   │   ├── fx.py             # Equalizer, Compressor, Reverb, Saturation
│   │   ├── engines.py        # Sample, Sequence, Track & Arrangement renderers
│   │   └── audio_object.py   # Audio tree structure & graph execution
│   ├── vaults/               # Asset management & DB controllers
│   ├── main.py               # GAIA service entry point (Port 8001)
│   └── routers/              # GAIA & DSP API endpoints
│
├── ermes/                    # [ERMES Serialization Engine]
│   ├── ts/                   # TypeScript serialization, slot micro-language & resolvers
│   │   ├── slotLanguage.ts   # Shared Mulberry32 PRNG, step_slots, cycle_seeds & modulo wrapping
│   │   ├── assetResolver.ts  # Dynamic asset pool multi-slot population & GAIA hydration
│   │   ├── randomResolver.ts # Random modifier multi-slot modulation & armed seed rolling
│   │   └── serializer.ts     # Subtree compiler into canonical AudioNodeModel payload
│   └── py/                   # Python serialization models, slot micro-language & validation
│       ├── slot_language.py  # Bit-identical Python PRNG, slot pattern & seed evaluation
│       ├── schemas.py        # Ermes AudioNodeModel, NodeSlotModel & FxModuleModel schemas
│       └── compiler.py       # Headless graph compiler & auto-layout engine
│
└── editor/                   # [SIN Node Editor Frontend]
    ├── src/
    │   ├── nodes/            # BaseNode hierarchy & polymorphic custom nodes
    │   ├── fields/           # FieldSchema & NodePanelSchema declarations
    │   ├── ui/               # Inspector components (WidgetFactory, PropertiesWindow)
    │   └── main.ts           # LiteGraph canvas setup & main UI event loop
    ├── package.json
    └── vite.config.ts
```

---

## 3. Node Editor & Subtree Traversal (SIN ➔ ERMES)

Before graph data is transmitted to the backend for preview or DSP rendering, **SIN** delegates state processing to **ERMES**.

### 3.1 Core Classes & Roles

#### **Frontend Canvas & Nodes (`editor/src/nodes/`)**
* **[`BaseNode`](file:///c:/web-projects/sin/editor/src/nodes/BaseNode.ts)**: Abstract base class extending `LiteGraph.LGraphNode`.
  * Declares static metadata defaults (`defaultColor`, `defaultIcon`, `badgeLabel`, `nodeType`, `defaultTab`, `tabs`) and dynamic fallback getters (`nodeColor`, `nodeIcon`, `badgeLabel`, `nodeType`, `propertiesTabs`, `defaultPropertiesTab`).
  * Encapsulates square canvas node rendering (`drawCanvas()`) with sub-methods (`drawSelectionRing()`, `drawBody()`, `drawIcon()`, `drawSlots()`, `drawBadges()`, `drawNameBadge()`).
  * Integrates canvas action buttons ([`CanvasButton`](file:///c:/web-projects/sin/editor/src/ui/CanvasButton.ts)).
* **Concrete Node Implementations**:
  * **[`SampleNode`](file:///c:/web-projects/sin/editor/src/nodes/SampleNode.ts)** (`Audio/Sample`): Multi-slot audio sample playback unit (`slots[0..S-1]`). Supports attached Asset Pools that deterministically populate all sample slots per seed.
  * **[`SequenceNode`](file:///c:/web-projects/sin/editor/src/nodes/SequenceNode.ts)** (`Audio/Sequence`): Multi-slot step sequencer pattern generator (`slots[0..S-1]`). Evaluates a global `sample_slot` pattern field (e.g., `"0"`, `"0 1"`, `"rand"`) across steps with modulo wrapping (`idx % S`) against the connected upstream `SampleNode`, plus armed `seed` / `seed_refresh` control.
  * **[`TrackNode`](file:///c:/web-projects/sin/editor/src/nodes/TrackNode.ts)** (`Audio/Track`): Track mixing & output routing node.
  * **[`ArrangementNode`](file:///c:/web-projects/sin/editor/src/nodes/ArrangementNode.ts)** (`Audio/Arrangement`): Timeline arrangement & section quantizer with independent per-section `section_slots` addressing upstream `SequenceNode` or `SampleNode` slots (`idx % S`).
  * **[`AssetFilterNode`](file:///c:/web-projects/sin/editor/src/nodes/AssetFilterNode.ts)** (`Audio/AssetFilter`): Asset Pool modifier with armed `seed` / `seed_refresh` control.
  * **[`RandomNode`](file:///c:/web-projects/sin/editor/src/nodes/RandomNode.ts)** (`Audio/Random`): Relative parameter & step modulator with armed `seed` / `seed_refresh` control.
  * **[`DisabledNode`](file:///c:/web-projects/sin/editor/src/nodes/DisabledNode.ts)** (`Audio/Disabled`): Bypass state indicator node.

#### **UI Controls, Panel Schemas & Component Renderers (`editor/src/fields/` & `editor/src/ui/`)**
* **[`FieldSchema`](file:///c:/web-projects/sin/editor/src/fields/FieldSchema.ts)**: Declarative parameter schema interface (`key`, `label`, `type`, `default`, `min`, `max`, `step`, `unit`, `options`).
* **[`NodePanelSchema`](file:///c:/web-projects/sin/editor/src/fields/NodePanelSchema.ts)**: Declarative inspector layout blueprint interface.
* **[`SectionRendererFactory`](file:///c:/web-projects/sin/editor/src/ui/SectionRendererFactory.ts)**: Reusable UI component builder.
* **[`WidgetFactory`](file:///c:/web-projects/sin/editor/src/ui/WidgetFactory.ts)**: Centralized field widget builder service (`.td-param-row`).
* **[`PropertiesWindow`](file:///c:/web-projects/sin/editor/src/ui/PropertiesWindow.ts)**: Inspector host resolving `node.getPanelSchema()`.

---

### 3.2 ERMES Serialization Pipeline

When a render/preview is requested, ERMES executes the following pipeline:

```
[ User Action / Property Edit ]
              │
              ▼
[ Properties Sync & Connection Validation ]
  - LiteGraph Node properties synced (node.properties)
  - Pin links normalized (normalizeInputs)
              │
              ▼
[ ERMES Subtree Traversal (visit(rootNodeId)) ]
  - Recursive traversal of connected upstream input pins
  - Exclude disabled/Audio/Disabled nodes
              │
              ▼
[ ERMES Asset & Seed Resolution ]
  - Query GAIA database for assigned asset pool filters (AssetFilterNode)
  - Advance dynamic random seeds (moving vs self_render)
  - Inject resolved audio file paths & original_bpm into payload
              │
              ▼
[ ERMES Canonical JSON Serialization ]
  - Output AudioNodeModel payload dictionary to GAIA API (/api/render, /api/preview)
```

---

## 4. Backend Processing & DSP Engine (ERMES ➔ GAIA)

Upon receiving an `AudioNodeModel` payload from ERMES, GAIA converts graph dictionaries into execution objects for DSP rendering:

### 4.1 GAIA Object Hierarchy (`core/`)

* **[`BaseObject`](file:///c:/web-projects/sin/core/base_object.py)**: Root class for all backend graph execution objects.
* **[`AudioObject`](file:///c:/web-projects/sin/core/audio_object.py)**: Base class for audio rendering units. Subclasses include:
  * `SampleObject`
  * `TrackObject`
  * `SequenceObject`
  * `ArrangementObject`
  * `ItemPoolObject`

### 4.2 GAIA DSP Modules

* **[`core/engines.py`](file:///c:/web-projects/sin/core/engines.py)**: Node synthesis renderers (`SampleRenderer`, `SequenceRenderer`, `TrackRenderer`, `ArrangementRenderer`).
* **[`core/dsp.py`](file:///c:/web-projects/sin/core/dsp.py)**: DSP operations (resampling, pitch shifting, time stretching, gain scaling).
* **[`core/fx.py`](file:///c:/web-projects/sin/core/fx.py)**: Audio FX chain modules (equalizer, compressor, gain, reverb).

---

## 5. GAIA Asset Hierarchy and Managed Imports

GAIA stores each library entry in one polymorphic Asset hierarchy. `audio` is the concrete raw-audio type; `track` and `sample` inherit from it. `sample.is_loop` is metadata, so loop and one-shot are not library types. MIDI, sequences, and generic files stay separate. Folder items keep their imported child rows and manifest projection; `ProjectItem` is the folder subtype used for project-owned files and the project state manifest.

Folder types are generic collections, sample packs, multitracks, and managed Projects. `multitrack` is a folder interpretation: its children remain generic audio files. A device profile, such as Zoom H4, is a shareable JSON bundle in `.gaia/profiles/`; it supplies labels and a default preview without creating a database subtype.

`POST /items/import` accepts a file, folder, or ZIP. Folder analysis selects collections, sample packs, or multitracks; a directly selected audio file is registered as raw `audio`. Projects are explicit creation workflows and are never auto-detected. Explicit multitrack imports retain validation warnings when lengths or filename roles look inconsistent.

All folder-to-item and item-to-item relationships use GAIA's unified link model in `item_references`: any `FolderItem` (standard folder, collection, multitrack, or managed `ProjectItem`) can own a `context_id` (a non-folder item's context is its parent folder, or an explicit `FolderItem` `context_id`). Canonical `relation_kind` values are `link` (with `visible_in_folder` boolean and optional `attributes.role` such as `"export"`, `"derived"`, or `"member"`), `version` (base/older -> newer version with optional `revision_label`), `use`, `component`, `source`, and `supersedes`. `link` and `version` are DB-only, never copy or move files, and never block deleting or trashing either endpoint; `use`, `component`, `source`, and `supersedes` preserve deletion blocking semantics. Visible folder links (`visible_in_folder=true`) are scoped to the context folder's vault (cross-vault visible links return HTTP 409; hidden `link` and `version` edges may cross vaults). Unique tuples `(context_id, from_item_id, to_item_id, relation_kind)` are enforced by `uq_item_references_ctx_from_to_kind`, and `reference_service.create_reference` / `link_service.create_links` behave idempotently on duplicates. A disk write guard (`gaia/disk_guard.py`) blocks GAIA-generated files (`project.json`, checkpoints, history sidecars, derived copies) from being written inside `reference_1to1` mirrors or `external_reference` paths (`MirrorWriteError`). Creating a project from a file, folder, multitrack, sample pack, or another project leaves the source untouched and creates a `use` reference; `POST /projects/{id}/derived` (`register_derived_path`) keeps its legacy copy-into-`files/<stage>/` behavior for backward compatibility while storing canonical `relation_kind="link"` with `visible_in_folder=false` and `attributes.role="derived"`.

Each managed `ProjectItem` keeps one `project.json` document at the project root (migrated from legacy `files/edit/current.json`). It carries the editor session state and a compact snapshot of project reference rows and paths. The SQLite graph remains canonical; `project.json` is an atomic, human-readable filesystem view, not a second relationship authority. GAIA creates no Markdown reference placeholders or stage/version documents, and never writes manifests for plain `FolderItem` contexts or external mirrors.

---

## 6. Architectural Compliance Rules

As outlined in `AGENTS.md`:
1. **GAIA Library Ownership**: GAIA is the sole library-management application. The SIN editor is a read-only consumer of GAIA assets (browsing, previewing, and using assets in nodes).
2. **Polymorphic Node Architecture**: All node rendering, styling, badges, default properties, and panel schemas are encapsulated within `BaseNode` subclasses in `editor/src/nodes/`. External `if (node.type === ...)` conditionals are strictly prohibited.
3. **Declarative Fields & Widget Factory**: Node parameters must be declared via `FieldSchema[]` arrays and rendered via `WidgetFactory.createRow()`.
