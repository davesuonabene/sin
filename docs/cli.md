# CLI & Environment Reference

`sin` (`cli.py`) and `gaia` (`gaia/cli/`) are thin, agent-first CLIs over the SIN (`:8000`) and GAIA (`:8001`) backends. Default terminal output is human-readable; pass `--json` for deterministic machine output.

---

## 1. Unified Error & Exit Code Contract

### HTTP Error Envelope (`core/api_errors.py`, SIN `:8000` & GAIA `:8001`)

```json
{
  "ok": false,
  "error": "not_found | validation_error | already_exists | conflict | vault_offline | mirror_write_forbidden | path_outside_root | model_missing | forbidden | bad_request | service_unavailable | internal_error",
  "message": "Human-readable summary",
  "hint": "Actionable next-step CLI/API recovery command",
  "detail": "<original FastAPI detail preserved for UI compatibility>"
}
```

- GAIA domain errors (`VaultOfflineError` HTTP 409, `MirrorWriteError` HTTP 403) also retain `"code"` alongside `"error"`.
- API idempotency & projection query params: `POST /tags/?if_not_exists=true`, `POST /playlists/?if_not_exists=true`, `GET /catalog/query?fields=<f1,f2,...|compact|full>`.

### CLI Error Envelope (`stderr` when `--json` is passed; `stdout` stays empty)

```json
{
  "ok": false,
  "error": "usage_error | not_found | validation_error | already_exists | conflict | service_unavailable | compilation_error | dsp_render_error | model_missing | invalid_json | internal_error",
  "message": "...",
  "hint": "...",
  "exit_code": 1
}
```

- **`gaia` exit codes:** `0` OK, `1` generic error, `2` validation/usage, `3` not found, `4` conflict/forbidden, `5` server offline.
- **`sin` exit codes:** `0` OK, `1` operational/QA/validation/verify failure, `2` CLI usage/parameter error.

---

## 2. `sin` CLI (`cli.py`)

Typer CLI for SIN health/schema discovery, server startup, graph composition, GAIA asset lookup, headless rendering, preamp calibration, and ML models. Run via `npm run sin -- <command>` (auto-selects project `.venv`) or `.venv\Scripts\python.exe -B cli.py <command>` (`.venv/bin/python` on macOS/Linux).

| Command | Purpose | Key Options |
| :--- | :--- | :--- |
| `status` | One-call read-only bootstrap: SIN/GAIA health, active `runtime` (`python`, `in_venv`, `stretch_backend`), vaults/projects summary, recent saves, discovery pointers. | `--sin-url`, `--gaia-url`, `--fields`, `--json` |
| `schema [COMMAND]` | Dynamically introspect live Click/Typer command/flag tree (+ optional compact `/openapi.json`). | `--include-openapi`, `--sin-url`, `--json` |
| `serve` | Start SIN FastAPI server (`:8000`). | `--host`, `--port`, `--reload`, `--debug`, `--dry-run`, `--json` |
| `render [source]` | Headless render of a save or `sin-graph` JSON. | `--out`, `--mode`, `--seed`, `--reroll`, `--bpm`, `--key`, `--bars`, `--isolate`, `--stems`, `--qa`, `--dry-run`, `--snapshot`, `--allow-bypass-missing`, `--json` |
| `compose validate <file>` | Validate `sin-graph` topology and schema. | `--strict`, `--json` |
| `compose info <file>` | Inspect graph summary, nodes, and settings. | `--fields`, `--json` |
| `compose compile <file>` | Compile `sin-graph` to canonical render payload. | `--out`, `--isolate`, `--json` |
| `compose convert <file>` | Convert between `sin-graph` and auto-laid-out workspace JSON. | `--to`, `--out`, `--json` |
| `library search [query]` | Read-only GAIA asset search. | `--vault`, `--item-type`, `--tag`, `--bpm-min`, `--bpm-max`, `--key`, `--limit`, `--offset`, `--fields`, `--ids` / `--ids-only`, `--actor`, `--json` |
| `library verify <file>` | Verify graph asset IDs/paths (HTTP-first `:8001` with read-only SQLite fallback; JSON includes `"source": "http" \| "sqlite" \| "none"`). | `--actor`, `--json` |
| `models` | Show ML/ONNX DSP model availability and cache locations. | `--fields`, `--json` |
| `calibrate-preamp <wav>` | Build a hardware noise profile from a 3–5s quiet capture WAV. | `--profile-id`, `--label`, `--device-family`, `--topology`, `--gain`, `--json` |

---

## 3. `gaia` CLI (`gaia/cli/`)

Pure-stdlib HTTP client targeting a running GAIA server (`GAIA_URL`, default `http://127.0.0.1:8001`). Run via `.venv\Scripts\python.exe -m gaia.cli <command>` (`.venv/bin/python` on macOS/Linux, or `gaia <command>` when installed).

### Global Controls & Safe Autonomy
- **Output & context budget:** `--json`, `--ids` / `--ids-only` (JSON list of IDs in `--json` mode), `--fields <f1,f2,...|compact|full>` on `status`, `ls`, `search`, `inspect`, `trash list`, `history`, `tag list`, `vault list/info`, `playlist list/show`, `proposals list`, and `links`.
- **Attribution:** `--actor <name>` (or `GAIA_ACTOR`) sends `X-Gaia-Actor` so every write is logged in `VaultHistory`, updates the live UI, and supports `undo`.
- **Dry-run:** `--dry-run` is supported across mutating commands: `mkdir`, `mv`, `unref`, `rename`, `dissolve`, `rm`, `undo`, `trash restore/purge/empty`, `tag create/rename/delete/add/rm/set`, `meta set`, `collect`, `vault create`, `playlist create/rename/delete/add/rm`, `link`, `unlink`, `project create`, `recut`, plus `import`, `sync reconcile`, `batch`, `export`, `render`, and `link-exports`.
- **Idempotency:** `tag create <name> --if-not-exists`, `playlist create <name> --if-not-exists`, `mkdir -p`.

### Discovery, Inspection & Navigation

| Command | Purpose |
| :--- | :--- |
| `status` | One-call bootstrap: `services` (GAIA + non-blocking SIN health), vaults, `projects` / `projects_count`, playlists, trash, proposals, and `discovery` pointers. |
| `schema [COMMAND]` | Dynamically introspect live `argparse` command/flag tree (`--include-openapi` adds compact `/openapi.json` summary). |
| `tree` / `ls` | Print folder tree with counts / list direct children of a folder or vault root. |
| `search` / `inspect` | FTS5 + facet search across vaults / inspect full item metadata & ancestry. |

### Folders, Moves, Trash & Undo

| Command | Purpose |
| :--- | :--- |
| `mkdir` / `rename` | Create folder (`-p` for nested paths) / rename managed folder or item title. |
| `mv` / `unref` | Move, copy, or create virtual-folder alias (`--reference`) / remove alias references. |
| `dissolve` | Move direct children & visible links into parent folder and remove container. |
| `rm` / `trash <list\|restore\|purge\|empty>` | Move items to restorable Virtual Trash / manage Trash Bin. |
| `history` / `undo` | Show append-only vault operation log / undo latest or specific reversible op. |

### Vaults, Mirrors, Sync, Projects & Export

| Command | Purpose |
| :--- | :--- |
| `vault <list\|info\|create\|attach\|relocate\|portable-sync\|structure>` | Create, attach, relocate, sync, or inspect vaults. |
| `import` / `collect` | Preview or run file/folder import / collect external references into owning vault. |
| `sync <status\|reconcile>` | Check disk sync discrepancies and reconcile vault state. |
| `mirror <list\|add\|sync\|rm>` | Manage `reference_1to1` and `distill_copy` external mirrors. |
| `project create` / `export` / `render` / `origin` / `recut` | Create managed projects, export mix/multitrack/virtual `.gcut` cuts, materialize cuts, and inspect/re-slice origins. |

### Metadata, Tags, Links, Playlists & Automation

| Command | Purpose |
| :--- | :--- |
| `tag <list\|create\|rename\|delete\|add\|rm\|set>` | Manage tags (`--if-not-exists` on `create`) and bulk-tag items or folders. |
| `meta set` / `analyze` | Bulk-update `field=value` metadata / run BPM, key, and duration analysis. |
| `link` / `unlink` / `links` | Create, remove, or inspect DB-only `ItemReference` links. |
| `link-exports` | Dry-run-first matcher pairing audio/video exports to Ableton `.als` project folders (`--apply` commits unique matches). |
| `playlist <list\|show\|create\|rename\|delete\|add\|rm>` | Manage ordered cross-vault playlists (`--if-not-exists` on `create`). |
| `proposals <list\|accept\|reject>` | Review SIN metadata proposals. |
| `batch` | Execute or dry-run a multi-step routine JSON file (or `-` stdin). |

---

## 4. `python -m gaia.metadata_cli` *(Deprecated)*

Legacy track-metadata CLI retained for backwards compatibility — prefer `gaia meta set` / `gaia inspect`. Routes through GAIA `:8001` HTTP when online, preserves offline `VaultHistory`/undo/`library_rev` parity, propagates `GAIA_ACTOR`, and emits `--json` structured errors on `stderr`. Commands: `list`, `show <id|path>`, `set <id|path> key=value ...`, `apply <batch.json>`.

---

## 5. Environment Variables

OS environment variables always override `.env` (see `.env.example` for defaults).

### Core & Service Variables

| Variable | Default / Example | Purpose |
| :--- | :--- | :--- |
| `SIN_URL` | `http://127.0.0.1:8000` | Base URL used by `sin status`, `sin schema --include-openapi`, and `gaia status`. |
| `GAIA_URL` | `http://127.0.0.1:8001` | Base URL used by `gaia` CLI, `sin status`, `sin library`, and `gaia.metadata_cli`. |
| `GAIA_ACTOR` | local user | Actor sent as `X-Gaia-Actor` across `gaia`, `gaia.metadata_cli`, and `sin library` HTTP calls. |
| `GAIA_DATABASE_URL` | `sqlite:///gaia.db` | SQLAlchemy DB URL; tests require `GAIA_TESTING=1` + temp DB URL. |
| `SIN_RUBBERBAND_EXECUTABLE` | auto-detected | Full path to a system-managed Rubber Band executable. |
| `SIN_PYTHON` | project `.venv` | Override Python interpreter used by `npm` scripts via `tools/run-python.mjs`. |
| `SIN_MAX_RENDER_WORKERS` | `min(8, cpu_count)` | Max parallel worker/Rubber Band subprocess count during offline/preview renders. |
| `SIN_OFFLINE_MODE` | `0` | Disable remote model downloads when set to `1`. |
| `SIN_PREAMP_PROFILES_DIR` | `.gaia/profiles` | Directory for preamp calibration profiles. |

### DSP, ML Models & Cache (`.env.example`)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SIN_MODELS_DIR` | `.gaia/models` | Local download/storage root for ML/ONNX models. |
| `SIN_EXTRA_MODEL_DIRS` | *(empty)* | Extra read-only model search paths (`:` on macOS/Linux, `;` on Windows). |
| `SIN_PREFER_GLOBAL_MODELS` | `1` | Probe `~/.cache/huggingface` and `~/.cache/torch` before downloading. |
| `SIN_EXTERNAL_PYTHON` | *(auto)* | External Python path for ML subprocess bridge (e.g. Demucs). |
| `SIN_DSP_DEVICE` | `auto` | Compute device: `auto`, `cpu`, `mps`, or `cuda`. |
| `SIN_DSP_CACHE_DIR` / `SIN_DSP_CACHE_MAX_GB` | `.runtime/dsp_cache` / `4.0` | Ephemeral float16 stem & STFT cache location and cap. |
| `SIN_COOK_WORKERS` / `SIN_COOK_DEBOUNCE_MS` | `1` / `500` | Background cook worker count and debounce interval. |
| `SIN_PREVIEW_WINDOW_SEC` / `SIN_WAIT_FOR_FX` | `12.0` / `0` | Windowed preview length and synchronous FX wait flag. |
| `SIN_TILE_RAM_MB` / `SIN_TILE_SEC` / `SIN_PRECOOK_WINDOW_SEC` | `256` / `8.0` / `24.0` | Long-track tiled streaming cache budget, tile length, and precook window. |
| `HF_HOME` / `TORCH_HOME` | *(inherited)* | Optional standard Hugging Face / PyTorch cache overrides. |

---

**Back to Home:** [Documentation Index](./README.md) · [Project Setup](../README.md)
