# SIN + GAIA

**SIN** (`:8000`) is the visual audio-node workspace and DSP/ML rendering engine. **GAIA** (`:8001`) is the standalone physical vault library manager: it owns importing, indexing, organizing, previewing, and relating assets. The SIN editor is a read-only consumer of GAIA assets. Live canvas visuals/probes live in `packages/iride/`.

## Setup

### macOS / Linux

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
brew install rubberband   # or set SIN_RUBBERBAND_EXECUTABLE to an existing binary
```

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\tools\install-rubberband.ps1
```

Rubber Band is the default sample time-stretch engine. Set `SIN_RUBBERBAND_EXECUTABLE` to override the auto-detected binary.

## Run

**Full stack (SIN `:8000` + GAIA `:8001`):**

- **macOS / Linux:** `./start_mac.sh` (flags: `--reload`, `--no-reload`, `--rebuild-engine`, `--stop`). Compiles `engine/bin/libsin_dsp.dylib` via Apple Clang + CoreAudio (or falls back gracefully), builds `editor/`, and starts both services.
- **Windows:** `.\start_win.ps1` (pass `-Reload` for hot reload). Builds `engine/bin/sin_dsp.dll`, builds `editor/`, starts both services, and writes logs to `.runtime/`.

**Manual / isolated runs:**

```bash
npm run build:editor                   # build SIN frontend into static/
npm start                              # start SIN (:8000) using project .venv
./tools/build-engine.sh                # build native C++ engine manually (macOS/Linux)
npm --prefix editor run dev:standalone # standalone Vite dev server (debug only)
```

## Testing

```bash
npm test                 # default Python suites + editor frontend tests
npm run test:full        # full Python suite + frontend tests
npm run test:changed     # run suites covering git-changed files
```

Targeted suites: `test:core`, `test:gaia`, `test:projects`, `test:cli`, `test:frontend`.

> **DB isolation:** `gaia/database.py` enforces `GAIA_TESTING=1` with a temporary `GAIA_DATABASE_URL` during tests so the live `gaia.db` is never touched.

## CLIs & Environment

Three CLIs ship with the repo: `sin` (`cli.py`), `gaia` (`gaia/cli/`), and `python -m gaia.metadata_cli` (use `.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on macOS/Linux, or `npm run sin -- <cmd>`). See [CLI & Environment Reference](docs/cli.md) for commands and all `SIN_*` / `GAIA_*` environment variables (copy `.env.example` to `.env` to override defaults).

## GAIA Library Layout

```text
assets/
  vaults/
    default-vault/
    packs/
    field-recordings/
.gaia/
  profiles/
    zoom-recorders.json
gaia.db
```

- Each vault maps 1-1 to `assets/vaults/<storage_key>/` (or a custom storage root). `storage_key` is the unique normalized name set at creation.
- Portable device profiles live in `.gaia/profiles/`, outside asset folders.
- Managed Projects are typed folders (`type = "project"`) inside their owning vault. Project-generated files belong in `files/<stage>/`; imported sources remain untouched.
- Each managed project stores its editor state and reference snapshot in root `project.json` (migrated from legacy `files/edit/current.json`). SQLite remains canonical; GAIA writes no Markdown placeholders or manifests for plain folders/mirrors.
- Relationships use unified `ItemReference` edges (`link`, `version`, `use`, `component`, `source`, `supersedes`).
- `audio` is the base audio type (`track` and `sample` inherit from it; `sample.is_loop` is metadata). `zoom_h4` (`ZoomH4Item`) is a subtype of `multitrack` (`MultitrackItem`).
- `assets/`, `.gaia/`, and `gaia.db` are local library data and intentionally gitignored.

## Documentation

- [Documentation Home](docs/README.md) — User guides and reference index.
- [Beginner First Start Guide](docs/start/README.md) — 6-step hands-on onboarding workshop.
- [GAIA Library Guide](docs/gaia/README.md) — Vaults, mirrors, links, playlists, and projects.
- [SIN Node Editor Reference](docs/sin/README.md) — Nodes, field operators, and shortcuts.
- [CLI & Environment Reference](docs/cli.md) — `sin`, `gaia`, `gaia.metadata_cli`, and env vars.
- [Architecture & Schema](docs/architecture/ARCHITECTURE.md) — Technical architecture and [Canonical Graph Schema](docs/architecture/GRAPH_SCHEMA.md).
- [Agent Knowledge Index](.agents/README.md) — Rules, working memory, skills, and archives.

## Repository Structure

- `api.py`, `run.py`, `cli.py` — SIN FastAPI backend (`:8000`), launcher, and Typer CLI.
- `core/` — Python DSP/FX engine, renderers, realtime WebSocket host, tiled cache, and ML/ONNX processors (`core/processors/`).
- `engine/`, `dsp_modules/` — Native C++ realtime audio engine (`libsin_dsp.dylib` / `sin_dsp.dll`) and header-only DSP modules.
- `gaia/` — GAIA FastAPI backend (`:8001`), SQLite models, vault/mirror/project services, routers, vanilla JS UI (`gaia/static/`), and CLIs (`gaia/cli/`, `gaia/metadata_cli.py`).
- `ermes/` — Dual-language (`ts/` & `py/`) slot micro-language, deterministic PRNG resolvers, and canonical `sin-graph` compiler.
- `editor/`, `static/` — SIN TypeScript/Vite/LiteGraph frontend source and built assets.
- `packages/` — Shared workspace packages: `iride`, `ui`, `media-client`, `graph-view`, `gaia-catalog-client`.
- `presets/`, `saves/`, `tools/`, `tests/`, `scratch/` — Built-in presets (`drums/`, `field_loops/`), workspace saves, build/install scripts, test suites, and local scratch files.
