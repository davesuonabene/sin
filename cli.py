"""SIN Terminal CLI — Headless Audio Composition, Rendering & Asset Management.

Provides full functional parity with the browser application while remaining decoupled
from DOM, canvas, and LiteGraph window state. Powered by ERMES serialization and the
Python DSP audio engine.
"""

from __future__ import annotations

import copy
import json
import math
import os
import platform
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any, Union

import numpy as np
import soundfile as sf
import typer

if sys.stdin and hasattr(sys.stdin, "reconfigure"):
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from ermes import (
    AudioNodeModel,
    compile_any_to_audio_node_model,
    validate_graph,
    collect_graph_warnings,
    graph_to_workspace,
)
from ermes.py.compiler import validate_workspace_graph
from core.gaia_connection import (
    get_gaia_connection_config,
    resolve_gaia_db_path,
    resolve_sqlite_fallback_path,
)
from core.playlist_resolver import (
    PlaylistResolutionError,
    extract_pool_source,
    resolve_graph_playlist_sources,
    resolve_playlist_source,
)
from core.stretching import get_stretch_backend_info
from core.api_errors import (
    format_cli_error_human,
    format_cli_error_json,
)
from core.env_config import load_sin_env
from core.engines import get_renderer_for_node
from core.runtime_trace import collect_runtime_trace
from gaia.cli.selectors import VaultMatchError, match_vault

load_sin_env()
from core.system import System
from core.qa import analyze_audio_buffer, analyze_audio_file, AudioQAResult
from typer.core import TyperGroup


PROJECT_ROOT = Path(__file__).resolve().parent
SAVES_DIR = PROJECT_ROOT / "saves"


def _click_exception_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = []
    for mod_name in ("typer._click.exceptions", "click.exceptions"):
        try:
            mod = __import__(mod_name, fromlist=["ClickException"])
            cls = getattr(mod, "ClickException", None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                types.append(cls)
        except Exception:
            continue
    return tuple(types)


def _click_exit_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [typer.Exit]
    for mod_name in ("typer._click.exceptions", "click.exceptions"):
        try:
            mod = __import__(mod_name, fromlist=["Exit"])
            cls = getattr(mod, "Exit", None)
            if isinstance(cls, type) and issubclass(cls, BaseException) and cls not in types:
                types.append(cls)
        except Exception:
            continue
    return tuple(types)


def _click_abort_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [typer.Abort]
    for mod_name in ("typer._click.exceptions", "click.exceptions"):
        try:
            mod = __import__(mod_name, fromlist=["Abort"])
            cls = getattr(mod, "Abort", None)
            if isinstance(cls, type) and issubclass(cls, BaseException) and cls not in types:
                types.append(cls)
        except Exception:
            continue
    return tuple(types)


_CLICK_EXCEPTIONS = _click_exception_types()
_CLICK_EXITS = _click_exit_types()
_CLICK_ABORTS = _click_abort_types()


def _emit_cli_error(
    error_code: str,
    message: str,
    *,
    hint: Optional[str] = None,
    json_output: bool = False,
    exit_code: int = 1,
) -> None:
    """Write a unified structured error (JSON or human) to stderr and exit non-zero."""
    if json_output:
        sys.stderr.write(
            format_cli_error_json(
                error_code=error_code,
                message=message,
                hint=hint,
                exit_code=exit_code,
            )
            + "\n"
        )
    else:
        sys.stderr.write(
            format_cli_error_human(
                error_code=error_code,
                message=message,
                hint=hint,
                exit_code=exit_code,
            )
            + "\n"
        )
    sys.stderr.flush()
    raise typer.Exit(code=exit_code)


def _parse_fields_spec(fields: Optional[str]) -> Optional[List[str]]:
    if not fields:
        return None
    raw = str(fields).strip()
    if not raw or raw.lower() in {"compact", "full", "*"}:
        return None
    cols = [c.strip() for c in raw.split(",") if c.strip()]
    return cols or None


def _project_fields(data: Any, fields: Optional[str]) -> Any:
    cols = _parse_fields_spec(fields)
    if not cols:
        return data
    if isinstance(data, list):
        return [{k: row.get(k) for k in cols if k in row} if isinstance(row, dict) else row for row in data]
    if isinstance(data, dict):
        return {k: data.get(k) for k in cols if k in data}
    return data


def _http_get_json(url: str, *, timeout: float = 2.0, actor: Optional[str] = None) -> Any:
    import urllib.request

    target: Any = url
    eff_actor = (actor or os.environ.get("GAIA_ACTOR") or "").strip()
    if eff_actor:
        target = urllib.request.Request(url, headers={"Accept": "application/json", "X-Gaia-Actor": eff_actor})
    with urllib.request.urlopen(target, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class _SinTyperGroup(TyperGroup):
    """Typer/Click group that guarantees structured JSON errors on stderr and zero raw tracebacks."""

    def main(
        self,
        args=None,
        prog_name=None,
        complete_var=None,
        standalone_mode: bool = True,
        windows_expand_args: bool = True,
        **extra,
    ):
        raw_args = list(sys.argv[1:] if args is None else args)
        want_json = "--json" in raw_args
        try:
            rv = super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=False,
                windows_expand_args=windows_expand_args,
                **extra,
            )
            if standalone_mode:
                sys.exit(rv if isinstance(rv, int) else 0)
            return rv
        except _CLICK_EXITS as exc:
            code = getattr(exc, "exit_code", 0)
            if standalone_mode:
                sys.exit(code)
            return code
        except _CLICK_ABORTS:
            if want_json:
                sys.stderr.write(
                    format_cli_error_json(
                        error_code="aborted",
                        message="Aborted.",
                        hint=None,
                        exit_code=1,
                    )
                    + "\n"
                )
            else:
                sys.stderr.write("Aborted.\n")
            if standalone_mode:
                sys.exit(1)
            return 1
        except _CLICK_EXCEPTIONS as exc:
            msg = exc.format_message() if hasattr(exc, "format_message") else str(exc)
            code = int(getattr(exc, "exit_code", 2) or 2)
            hint = "Run 'sin schema --json' or 'sin <command> --help' to inspect valid commands and flags."
            if want_json:
                sys.stderr.write(
                    format_cli_error_json(
                        error_code="usage_error",
                        message=msg,
                        hint=hint,
                        exit_code=code,
                    )
                    + "\n"
                )
            else:
                if hasattr(exc, "show"):
                    exc.show()
                else:
                    sys.stderr.write(
                        format_cli_error_human(
                            error_code="usage_error",
                            message=msg,
                            hint=hint,
                            exit_code=code,
                        )
                        + "\n"
                    )
            if standalone_mode:
                sys.exit(code)
            raise SystemExit(code)
        except BrokenPipeError:
            try:
                sys.stdout.close()
            except Exception:
                pass
            if standalone_mode:
                sys.exit(0)
            return 0
        except Exception as exc:
            hint = "Run 'sin status --json' or 'sin schema --json' for diagnostics."
            if want_json:
                sys.stderr.write(
                    format_cli_error_json(
                        error_code="internal_error",
                        message=str(exc),
                        hint=hint,
                        exit_code=1,
                    )
                    + "\n"
                )
            else:
                sys.stderr.write(
                    format_cli_error_human(
                        error_code="internal_error",
                        message=str(exc),
                        hint=hint,
                        exit_code=1,
                    )
                    + "\n"
                )
            if standalone_mode:
                sys.exit(1)
            raise SystemExit(1)


app = typer.Typer(
    cls=_SinTyperGroup,
    help="SIN Terminal CLI — Headless Audio Composition, Rendering & Asset Management",
    no_args_is_help=True,
)
compose_app = typer.Typer(help="Headless patch composition, validation, and conversion", no_args_is_help=True)
library_app = typer.Typer(help="Headless GAIA library asset discovery and verification", no_args_is_help=True)

app.add_typer(compose_app, name="compose")
app.add_typer(library_app, name="library")


def resolve_graph_path(source: Optional[Union[str, Path]], *, json_output: bool = False) -> Path:
    """Resolve a graph file path from direct path, bare name, or saves/ directory."""
    if source is None or str(source).strip() == "":
        default_stage = SAVES_DIR / ".current-stage.json"
        if default_stage.is_file():
            return default_stage
        _emit_cli_error(
            "not_found",
            "No source file specified and saves/.current-stage.json does not exist.",
            hint="Pass a graph JSON path, a bare save name in saves/, or '-' for stdin.",
            json_output=json_output,
            exit_code=1,
        )

    p = Path(source)
    if p.is_file():
        return p

    name = str(source).strip()

    # Try directly under saves/
    candidate = SAVES_DIR / name
    if candidate.is_file():
        return candidate

    # Try with .json under saves/
    if not name.endswith(".json"):
        candidate_json = SAVES_DIR / f"{name}.json"
        if candidate_json.is_file():
            return candidate_json

    # Try relative to PROJECT_ROOT
    candidate_root = PROJECT_ROOT / name
    if candidate_root.is_file():
        return candidate_root

    return p


_get_gaia_db = resolve_gaia_db_path


def _resolve_vault_match(vault_rows: List[Dict[str, Any]], vault_ref: str) -> Dict[str, Any]:
    """Match a vault using the shared `gaia.cli.selectors.match_vault` contract."""
    return match_vault(vault_rows, vault_ref)


# ─────────────────────────────────────────────────────────────────────────────
# 1. SERVE COMMAND
# ─────────────────────────────────────────────────────────────────────────────

@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", "-h", help="Host address to bind"),
    port: int = typer.Option(8000, "--port", "-p", help="Port to listen on"),
    reload: bool = typer.Option(True, "--reload/--no-reload", help="Enable auto-reload"),
    debug: bool = typer.Option(True, "--debug/--no-debug", help="Enable debug logging"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print resolved server configuration without starting uvicorn"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON configuration/errors"),
):
    """Launch SIN local web server and API daemon."""
    log_level = "debug" if debug else "info"
    if dry_run:
        cfg = {
            "dry_run": True,
            "url": f"http://{host}:{port}",
            "host": host,
            "port": port,
            "reload": reload,
            "log_level": log_level,
        }
        if json_output:
            print(json.dumps(cfg, indent=2))
        else:
            typer.echo(f"[DRY RUN] Would start SIN server on http://{host}:{port} (reload={reload}, log_level={log_level})")
        return

    import uvicorn
    import logging

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        force=True,
    )
    logging.getLogger("numba").setLevel(logging.WARNING)
    if json_output:
        print(json.dumps({"status": "starting", "url": f"http://{host}:{port}", "log_level": log_level}))
    else:
        typer.echo(f"Starting SIN server on http://{host}:{port} (log level: {log_level})...")
    uvicorn.run("api:app", host=host, port=port, reload=reload, log_level=log_level)


def _introspect_click_node(cmd: Any) -> Dict[str, Any]:
    """Dynamically introspect a Click/Typer Command or Group into a JSON-serializable schema."""
    positionals: List[Dict[str, Any]] = []
    options: List[Dict[str, Any]] = []
    for param in getattr(cmd, "params", []) or []:
        if getattr(param, "name", None) == "help":
            continue
        p_type = getattr(param, "type", None)
        type_name = getattr(p_type, "name", str(p_type or "string")).lower()
        entry: Dict[str, Any] = {
            "name": param.name,
            "type": type_name,
            "required": bool(getattr(param, "required", False)),
        }
        is_arg = getattr(param, "param_type_name", "option") == "argument"
        opts = list(getattr(param, "opts", []) or [])
        sec_opts = list(getattr(param, "secondary_opts", []) or [])
        if not is_arg and (opts or sec_opts):
            entry["flags"] = opts + sec_opts
        help_text = getattr(param, "help", None)
        if help_text:
            entry["help"] = str(help_text).strip()
        choices = getattr(p_type, "choices", None)
        if choices:
            entry["choices"] = list(choices)
        default = getattr(param, "default", None)
        if default is not None and not callable(default):
            if isinstance(default, Path):
                entry["default"] = str(default)
            elif isinstance(default, (str, int, float, bool)):
                entry["default"] = default
        if is_arg:
            positionals.append(entry)
        else:
            options.append(entry)

    out: Dict[str, Any] = {
        "name": getattr(cmd, "name", "sin"),
        "description": str(getattr(cmd, "help", "") or getattr(cmd, "short_help", "") or "").strip(),
        "positionals": positionals,
        "options": options,
    }
    subcommands_map = getattr(cmd, "commands", None)
    if isinstance(subcommands_map, dict) and subcommands_map:
        out["subcommands"] = {
            sub_name: _introspect_click_node(sub_cmd)
            for sub_name, sub_cmd in sorted(subcommands_map.items())
        }
    return out


@app.command("status")
def status_cmd(
    sin_url: Optional[str] = typer.Option(None, "--sin-url", help="SIN API URL (default: SIN_URL or http://127.0.0.1:8000)"),
    gaia_url: Optional[str] = typer.Option(None, "--gaia-url", help="GAIA API URL (default: GAIA_URL or http://127.0.0.1:8001)"),
    fields: Optional[str] = typer.Option(None, "--fields", help="Comma-separated top-level fields to return"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
):
    """One-call read-only bootstrap: service health, vaults/projects summary, and local saves."""
    eff_sin_url = (sin_url or os.environ.get("SIN_URL") or "http://127.0.0.1:8000").rstrip("/")
    eff_gaia_url = (gaia_url or os.environ.get("GAIA_URL") or "http://127.0.0.1:8001").rstrip("/")
    in_testing = os.environ.get("GAIA_TESTING") == "1"

    sin_info: Dict[str, Any] = {"url": eff_sin_url, "online": False}
    if not (in_testing and not sin_url and not os.environ.get("SIN_URL")):
        try:
            sin_health = _http_get_json(f"{eff_sin_url}/api/health", timeout=0.6)
            sin_info = {"url": eff_sin_url, "online": True, "health": sin_health}
        except Exception:
            sin_info = {"url": eff_sin_url, "online": False}
    else:
        sin_info["skipped_in_test"] = True

    gaia_info: Dict[str, Any] = {"url": eff_gaia_url, "online": False}
    vaults_summary: List[Dict[str, Any]] = []
    projects_summary: List[Dict[str, Any]] = []
    if not (in_testing and not gaia_url and not os.environ.get("GAIA_URL")):
        try:
            g_health = _http_get_json(f"{eff_gaia_url}/health", timeout=0.6)
            g_vaults = _http_get_json(f"{eff_gaia_url}/vaults/", timeout=0.8)
            vaults_summary = [
                {
                    "id": v.get("id"),
                    "storage_key": v.get("storage_key"),
                    "name": v.get("name"),
                    "online": v.get("online", True),
                }
                for v in (g_vaults if isinstance(g_vaults, list) else [])
            ]
            try:
                g_projs = _http_get_json(
                    f"{eff_gaia_url}/catalog/query?type=project&limit=100&fields=id,title,vault,vault_id,relative_path,editor_engine",
                    timeout=0.8,
                )
                projects_summary = list(g_projs.get("items") or []) if isinstance(g_projs, dict) else []
            except Exception:
                projects_summary = []
            gaia_info = {
                "url": eff_gaia_url,
                "online": True,
                "version": g_health.get("version"),
                "rev": g_health.get("rev"),
                "vaults_count": len(vaults_summary),
                "projects_count": len(projects_summary),
            }
        except Exception:
            gaia_info = {"url": eff_gaia_url, "online": False}
    else:
        gaia_info["skipped_in_test"] = True

    save_files: List[Path] = []
    if SAVES_DIR.is_dir():
        save_files = sorted(
            [p for p in SAVES_DIR.glob("*.json") if not p.name.startswith(".")],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

    stretch_info = get_stretch_backend_info()
    runtime_info: Dict[str, Any] = {
        "python": sys.executable,
        "python_version": platform.python_version(),
        "in_venv": sys.prefix != sys.base_prefix,
        "stretch_backend": stretch_info,
    }
    payload: Dict[str, Any] = {
        "runtime": runtime_info,
        "services": {
            "sin": sin_info,
            "gaia": gaia_info,
        },
        "vaults": vaults_summary,
        "projects": projects_summary,
        "saves": {
            "dir": str(SAVES_DIR),
            "count": len(save_files),
            "recent": [p.stem for p in save_files[:10]],
        },
        "discovery": {
            "sin_schema": "sin schema --json",
            "gaia_schema": "gaia schema --json",
            "sin_openapi_url": f"{eff_sin_url}/openapi.json",
            "gaia_openapi_url": f"{eff_gaia_url}/openapi.json",
        },
    }
    if json_output:
        print(json.dumps(_project_fields(payload, fields), indent=2))
        return

    sin_state = "online" if sin_info.get("online") else "offline"
    gaia_state = (
        f"online (v{gaia_info.get('version', '?')}, rev={gaia_info.get('rev')})"
        if gaia_info.get("online")
        else "offline"
    )
    typer.secho("SIN / GAIA Bootstrap Status", fg=typer.colors.CYAN, bold=True)
    venv_tag = "venv" if runtime_info["in_venv"] else "system"
    stretch_color = typer.colors.GREEN if stretch_info["rubberband_available"] else typer.colors.YELLOW
    typer.secho(
        f"  Runtime: Python {runtime_info['python_version']} ({venv_tag}) | Stretch: {stretch_info['active']}",
        fg=stretch_color,
    )
    typer.echo(f"  SIN  ({eff_sin_url}): {sin_state}")
    typer.echo(f"  GAIA ({eff_gaia_url}): {gaia_state}")
    typer.echo(f"  Vaults: {len(vaults_summary)} | Projects: {len(projects_summary)} | Saves: {len(save_files)}")
    if vaults_summary:
        for v in vaults_summary:
            st = "online" if v.get("online", True) else "OFFLINE"
            typer.echo(f"    - [{v['id']}] {v['storage_key']} ({v['name']}) [{st}]")


@app.command("schema")
def schema_cmd(
    command_name: Optional[str] = typer.Argument(None, help="Optional top-level command name to inspect (e.g. 'render', 'compose', 'library')"),
    include_openapi: bool = typer.Option(False, "--include-openapi", help="Include compact summary of live SIN /openapi.json"),
    sin_url: Optional[str] = typer.Option(None, "--sin-url", help="SIN API URL when using --include-openapi"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
):
    """Emit dynamic SIN CLI command/flag tree (and optional live OpenAPI summary)."""
    import typer.main as _typer_main

    root_cmd = _typer_main.get_command(app)
    root_tree = _introspect_click_node(root_cmd)
    commands_map = root_tree.get("subcommands") or {}

    if command_name:
        if command_name not in commands_map:
            _emit_cli_error(
                "not_found",
                f"Unknown command '{command_name}'.",
                hint="Run 'sin schema --json' with no command filter to list all available commands.",
                json_output=json_output,
                exit_code=1,
            )
        doc: Dict[str, Any] = {
            "cli": "sin",
            "command": commands_map[command_name],
        }
    else:
        doc = {
            "cli": "sin",
            "description": root_tree.get("description") or "",
            "commands": commands_map,
        }

    if include_openapi:
        from gaia.cli.schema import summarize_openapi

        eff_sin_url = (sin_url or os.environ.get("SIN_URL") or "http://127.0.0.1:8000").rstrip("/")
        try:
            openapi_raw = _http_get_json(f"{eff_sin_url}/openapi.json", timeout=2.0)
            doc["openapi"] = summarize_openapi(openapi_raw)
        except Exception as exc:
            _emit_cli_error(
                "service_unavailable",
                f"Cannot reach SIN API at {eff_sin_url}/openapi.json: {exc}",
                hint="Start SIN with 'sin serve' or pass --sin-url http://127.0.0.1:8000.",
                json_output=json_output,
                exit_code=1,
            )

    if json_output:
        print(json.dumps(doc, indent=2))
        return

    if "command" in doc:
        spec = doc["command"]
        typer.secho(f"sin {spec['name']}: {spec.get('description') or '-'}", fg=typer.colors.CYAN, bold=True)
        if spec.get("positionals"):
            typer.echo("  Positionals: " + ", ".join(p["name"] for p in spec["positionals"]))
        if spec.get("options"):
            typer.echo("  Options:     " + ", ".join("/".join(o.get("flags") or [o["name"]]) for o in spec["options"]))
        if spec.get("subcommands"):
            typer.echo("  Subcommands: " + ", ".join(sorted(spec["subcommands"].keys())))
        return

    typer.secho("SIN CLI Commands:", fg=typer.colors.CYAN, bold=True)
    for name, spec in sorted(commands_map.items()):
        subs = ",".join(sorted((spec.get("subcommands") or {}).keys()))
        sub_label = f" [{subs}]" if subs else ""
        typer.echo(f"  {name:<18}{sub_label} - {spec.get('description') or ''}")


# ─────────────────────────────────────────────────────────────────────────────
# 2. RENDER COMMAND
# ─────────────────────────────────────────────────────────────────────────────

@app.command()
def render(
    source: Optional[str] = typer.Argument(
        None,
        help="Path or name of workspace save (e.g. 'ILOVEIT'), sin-graph JSON, or '-' for stdin (defaults to saves/.current-stage.json)",
    ),
    out: Path = typer.Option(Path("output.wav"), "--out", "-o", help="Output WAV destination path"),
    mode: str = typer.Option("offline", "--mode", "-m", help="Render mode: 'offline' or 'preview'"),
    seed: Optional[float] = typer.Option(None, "--seed", "-s", help="Deterministic random seed override"),
    reroll: str = typer.Option("none", "--reroll", help="Reroll scope: 'none' (default), 'global', 'pools', 'patterns'"),
    bpm: Optional[float] = typer.Option(None, "--bpm", help="Target tempo override"),
    key: Optional[str] = typer.Option(None, "--key", help="Musical root key override"),
    bars: Optional[float] = typer.Option(None, "--bars", help="Total bars override"),
    isolate: Optional[str] = typer.Option(None, "--isolate", "-i", help="Isolate subtree starting at node ID or name"),
    stems: bool = typer.Option(False, "--stems", help="Export individual stem WAV files for each child bus"),
    qa: bool = typer.Option(False, "--qa", help="Run automated audio QA verification and fail on silence/clipping"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON metrics to stdout"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Compile and validate graph without running DSP render"),
    snapshot: Optional[str] = typer.Option(None, "--snapshot", "-S", help="Path or name of sin-snapshot JSON override"),
    allow_bypass_missing: bool = typer.Option(
        False,
        "--allow-bypass-missing",
        help="Allow exporting dry audio for processor nodes whose selected model is not installed or in manual stale mode",
    ),
):
    """Headless audio DSP rendering of composition graphs or workspace saves."""
    start_time = time.perf_counter()

    # Resolve input source
    if source == "-":
        raw_text = sys.stdin.read()
        try:
            data = json.loads(raw_text)
        except Exception as e:
            _emit_cli_error(
                "invalid_json",
                f"Error parsing JSON from stdin: {e}",
                hint="Pipe a valid canonical sin-graph or workspace save JSON document to stdin.",
                json_output=json_output,
                exit_code=1,
            )
    else:
        src_path = resolve_graph_path(source, json_output=json_output)
        if not src_path.is_file():
            _emit_cli_error(
                "not_found",
                f"Source file not found: {source or src_path}",
                hint="Check the path or run 'sin status --json' to list available saves.",
                json_output=json_output,
                exit_code=1,
            )
        try:
            with open(src_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            _emit_cli_error(
                "invalid_json",
                f"Error reading JSON from {src_path}: {e}",
                hint="Verify the graph file contains valid JSON, or validate it with 'sin compose validate <file> --json'.",
                json_output=json_output,
                exit_code=1,
            )

    # Apply snapshot overrides if provided
    snap_data: Optional[Dict[str, Any]] = None
    if snapshot:
        snap_path = resolve_graph_path(snapshot, json_output=json_output)
        if snap_path.is_file():
            try:
                with open(snap_path, "r", encoding="utf-8") as snap_file:
                    snap_data = json.load(snap_file)
            except Exception as e:
                _emit_cli_error(
                    "invalid_json",
                    f"Error reading snapshot JSON from {snap_path}: {e}",
                    hint="Verify the snapshot file contains valid JSON.",
                    json_output=json_output,
                    exit_code=1,
                )
        else:
            embedded_snaps = (
                data.get("snapshots_state", {}).get("snapshots")
                if isinstance(data, dict) and isinstance(data.get("snapshots_state"), dict)
                else None
            )
            if isinstance(embedded_snaps, list):
                query = str(snapshot).strip()
                query_cf = query.casefold()
                snap_data = next(
                    (s for s in embedded_snaps if isinstance(s, dict) and str(s.get("id") or "") == query),
                    None,
                ) or next(
                    (
                        s for s in embedded_snaps
                        if isinstance(s, dict)
                        and (
                            str(s.get("id") or "").casefold() == query_cf
                            or str(s.get("label") or "").casefold() == query_cf
                        )
                    ),
                    None,
                )
            if snap_data is None:
                avail = (
                    [str(s.get("id")) for s in embedded_snaps if isinstance(s, dict) and s.get("id")]
                    if isinstance(embedded_snaps, list)
                    else []
                )
                hint = (
                    f"Pass a valid snapshot path or embedded snapshot id/label (available: {', '.join(avail)})."
                    if avail
                    else "Pass a valid path or save name for --snapshot."
                )
                _emit_cli_error(
                    "not_found",
                    f"Snapshot file not found: {snapshot}",
                    hint=hint,
                    json_output=json_output,
                    exit_code=1,
                )
        try:
            from ermes.py.snapshot import apply_snapshot

            base_graph = (
                data["snapshots_state"]["base_graph"]
                if (
                    isinstance(data, dict)
                    and isinstance(data.get("snapshots_state"), dict)
                    and isinstance(data["snapshots_state"].get("base_graph"), dict)
                    and data["snapshots_state"]["base_graph"].get("format") == "sin-graph"
                )
                else data
            )
            data = apply_snapshot(base_graph, snap_data)
        except Exception as e:
            _emit_cli_error(
                "snapshot_error",
                f"Error applying snapshot: {e}",
                hint="Verify the snapshot JSON matches the target graph node IDs.",
                json_output=json_output,
                exit_code=1,
            )

    reroll_scope = str(reroll if reroll is not None else "none").strip().lower()
    if reroll_scope not in {"none", "global", "pools", "patterns"}:
        _emit_cli_error(
            "validation_error",
            f"Invalid --reroll value '{reroll}'. Expected one of: none, global, pools, patterns.",
            hint="Use --reroll none|global|pools|patterns.",
            json_output=json_output,
            exit_code=2,
        )

    # Compile graph to AudioNodeModel via ERMES (resolving live playlists & applying overrides BEFORE compilation)
    resolved_playlists: List[Dict[str, Any]] = []
    try:
        model = compile_any_to_audio_node_model(
            data,
            isolate_target=isolate,
            bpm=bpm,
            key=key,
            bars=bars,
            seed=seed,
            reroll=reroll_scope,
            resolved_playlists_out=resolved_playlists,
            snapshot_meta=(snap_data.get("meta") if isinstance(snap_data, dict) and isinstance(snap_data.get("meta"), dict) else None),
        )
    except PlaylistResolutionError as e:
        _emit_cli_error(
            e.code,
            e.message,
            hint=e.hint,
            json_output=json_output,
            exit_code=1,
        )
    except Exception as e:
        _emit_cli_error(
            "compilation_error",
            f"ERMES Compilation Error: {e}",
            hint="Run 'sin compose validate <file> --json' to inspect graph topology errors.",
            json_output=json_output,
            exit_code=1,
        )

    if dry_run:
        def _count_ops_and_queries(node: AudioNodeModel) -> tuple[int, int]:
            ops = len(node.field_operators) if node.field_operators else 0
            pqs = 1 if node.pool_query else 0
            for s in node.slots:
                if s.field_operators:
                    ops += len(s.field_operators)
                if s.pool_query:
                    pqs += 1
            for child in node.children:
                c_ops, c_pqs = _count_ops_and_queries(child)
                ops += c_ops
                pqs += c_pqs
            return ops, pqs

        def _collect_gain_automations(node: AudioNodeModel) -> Dict[str, List[Dict[str, Any]]]:
            out_map: Dict[str, List[Dict[str, Any]]] = {}
            if getattr(node, "gain_automations", None):
                key = str(node.node_id) if node.node_id is not None else str(node.node_name)
                out_map.setdefault(key, []).extend(node.gain_automations)
            for child in node.children:
                for ck, cv in _collect_gain_automations(child).items():
                    out_map.setdefault(ck, []).extend(cv)
            return out_map

        field_ops_count, pool_queries_count = _count_ops_and_queries(model)
        resolved_gain_automations = _collect_gain_automations(model)
        result_payload: Dict[str, Any] = {
            "status": "success",
            "dry_run": True,
            "source": str(source),
            "root_node": model.node_name,
            "node_type": model.node_type,
            "bpm": model.bpm,
            "key": model.key,
            "total_bars": model.total_bars,
            "seed": model.seed,
            "reroll": reroll_scope,
            "children_count": len(model.children),
            "field_operators_count": field_ops_count,
            "pool_queries_count": pool_queries_count,
            "gain_automations": resolved_gain_automations,
            "resolved_playlists": resolved_playlists,
        }
        snap_playlists = (
            (snap_data or {}).get("meta", {}).get("playlists")
            if isinstance(snap_data, dict) and isinstance(snap_data.get("meta"), dict)
            else None
        )
        if isinstance(snap_playlists, dict) and snap_playlists:
            drifted = False
            for pl in resolved_playlists:
                snap_entry = snap_playlists.get(pl.get("node_id")) or snap_playlists.get(str(pl.get("playlist_id")))
                if isinstance(snap_entry, dict):
                    if snap_entry.get("item_ids") is not None and snap_entry.get("item_ids") != pl.get("item_ids"):
                        drifted = True
                        break
                    if snap_entry.get("updated_at") is not None and pl.get("updated_at") is not None and snap_entry.get("updated_at") != pl.get("updated_at"):
                        drifted = True
                        break
            result_payload["snapshot_playlists"] = snap_playlists
            result_payload["playlist_drifted"] = drifted
        if json_output:
            print(json.dumps(result_payload, indent=2))
        else:
            typer.secho(f"[DRY RUN] Graph '{model.node_name}' compiled successfully.", fg=typer.colors.GREEN)
            typer.echo(f"  BPM: {model.bpm} | Key: {model.key or '-'} | Bars: {model.total_bars} | Submix children: {len(model.children)} | Field ops: {field_ops_count} | Pool queries: {pool_queries_count}")
            if resolved_gain_automations:
                bp_total = sum(len(a.get("breakpoints") or []) for lst in resolved_gain_automations.values() for a in lst)
                typer.echo(f"  Gain automations: {len(resolved_gain_automations)} bus(es), {bp_total} breakpoint(s)")
            for pl in resolved_playlists:
                typer.echo(
                    f"  Playlist #{pl['playlist_id']} '{pl['playlist_name']}' "
                    f"({pl['item_count']} items, updated {pl.get('updated_at') or '-'}, via {pl['backend']}) -> {pl['node_id']}"
                )
        return

    # Hybrid preflight check for cooked processor nodes
    if mode == "offline":
        from core.processor_nodes import inspect_export_preflight

        preflight = inspect_export_preflight(model)
        if preflight.get("has_warnings"):
            for issue in preflight.get("issues", []):
                typer.secho(f"[WARN] {issue['detail']}", fg=typer.colors.YELLOW, err=True)
            missing_issues = [i for i in preflight.get("issues", []) if i.get("state") == "model_missing"]
            if missing_issues and not allow_bypass_missing:
                _emit_cli_error(
                    "model_missing",
                    "Aborting offline render: missing required processor model(s).",
                    hint="Download the model via 'sin models --json' / SIN Models Manager, or re-run with --allow-bypass-missing.",
                    json_output=json_output,
                    exit_code=1,
                )

    # Execute DSP rendering
    sys_env = System(
        bpm=model.bpm,
        render_mode=mode,
        allow_bypassed_export=bool(allow_bypass_missing),
    )
    renderer = get_renderer_for_node(model.node_type)

    with collect_runtime_trace():
        try:
            audio_out = renderer.render(model, sys_env)
        except Exception as e:
            _emit_cli_error(
                "dsp_render_error",
                f"DSP Render Error: {e}",
                hint="Inspect node settings and asset paths with 'sin library verify <file> --json'.",
                json_output=json_output,
                exit_code=1,
            )

        # Export main audio
        out.parent.mkdir(parents=True, exist_ok=True)
        export_data = np.moveaxis(audio_out, -1, 0) if audio_out.ndim > 1 else audio_out
        sf.write(str(out), export_data, sys_env.sample_rate)

        # Render stems if requested
        stem_files: List[str] = []
        if stems and model.children:
            stems_dir = out.parent / f"{out.stem}_stems"
            stems_dir.mkdir(parents=True, exist_ok=True)
            for idx, child in enumerate(model.children):
                c_renderer = get_renderer_for_node(child.node_type)
                try:
                    c_audio = c_renderer.render(child, sys_env)
                    clean_name = "".join(c for c in child.node_name if c.isalnum() or c in ("-", "_")).strip() or f"stem_{idx+1}"
                    stem_path = stems_dir / f"{idx+1:02d}_{clean_name}.wav"
                    c_export = np.moveaxis(c_audio, -1, 0) if c_audio.ndim > 1 else c_audio
                    sf.write(str(stem_path), c_export, sys_env.sample_rate)
                    stem_files.append(str(stem_path))
                except Exception as se:
                    typer.secho(f"Warning: Failed rendering stem '{child.node_name}': {se}", fg=typer.colors.YELLOW, err=True)

    elapsed = time.perf_counter() - start_time
    qa_metrics = analyze_audio_buffer(audio_out, sys_env.sample_rate)

    qa_failures: List[str] = []
    if qa:
        if audio_out is None or audio_out.size == 0 or not bool(np.all(np.isfinite(audio_out))):
            qa_failures.append("Audio output contains empty or non-finite (NaN/Inf) samples.")
        if qa_metrics.is_silent:
            qa_failures.append(f"Audio output is silent (peak {qa_metrics.peak_db:.1f} dB, duration {qa_metrics.duration_seconds:.2f}s).")
        if qa_metrics.has_clipping:
            qa_failures.append(f"Audio output clipped ({qa_metrics.clipping_samples} samples >= 0 dBFS).")
    qa_passed = len(qa_failures) == 0

    if json_output:
        summary: Dict[str, Any] = {
            "status": "success" if qa_passed else "qa_failed",
            "source": str(source),
            "output_file": str(out),
            "bpm": model.bpm,
            "key": model.key,
            "total_bars": model.total_bars,
            "render_time_seconds": round(elapsed, 3),
            "metrics": qa_metrics.to_dict(),
            "stems": stem_files,
        }
        if resolved_playlists:
            summary["resolved_playlists"] = resolved_playlists
        if qa:
            summary["qa"] = {
                "passed": qa_passed,
                "failures": qa_failures,
                "warnings": list(qa_metrics.warnings),
            }
        print(json.dumps(summary, indent=2))
    else:
        typer.secho(f"[OK] Render complete: {out}", fg=typer.colors.GREEN, bold=True)
        typer.echo(f"  Duration: {qa_metrics.duration_seconds:.2f}s | Peak: {qa_metrics.peak_db:.1f} dB | RMS: {qa_metrics.rms_db:.1f} dB")
        if stem_files:
            typer.echo(f"  Exported {len(stem_files)} stems to: {out.parent / f'{out.stem}_stems'}")
        if qa:
            if qa_passed:
                typer.secho("  [QA PASS] No silence or clipping detected.", fg=typer.colors.GREEN)
            else:
                typer.secho("  [QA FAIL] Audio quality verification failed:", fg=typer.colors.RED, err=True)
                for failure in qa_failures:
                    typer.secho(f"    - {failure}", fg=typer.colors.RED, err=True)
        else:
            if qa_metrics.has_clipping:
                typer.secho(f"  [WARN] Warning: {qa_metrics.clipping_samples} clipped samples detected!", fg=typer.colors.YELLOW)
            if qa_metrics.is_silent:
                typer.secho("  [WARN] Warning: Audio output is silent!", fg=typer.colors.YELLOW)
        typer.echo(f"  Elapsed: {elapsed:.2f}s")

    if qa and not qa_passed:
        raise typer.Exit(code=1)


# ─────────────────────────────────────────────────────────────────────────────
# 3. COMPOSE SUBCOMMANDS
# ─────────────────────────────────────────────────────────────────────────────

@compose_app.command("validate")
def compose_validate(
    path: str = typer.Argument(..., help="Path or name of sin-graph or workspace save JSON document"),
    strict: bool = typer.Option(False, "--strict", help="Fail on warnings and verify referenced audio files exist on disk"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
):
    """Validate canonical sin-graph document topology and parameter constraints."""
    target_path = resolve_graph_path(path, json_output=json_output)
    if not target_path.is_file():
        _emit_cli_error(
            "not_found",
            f"File not found: {path}",
            hint="Check the graph path or run 'sin status --json' to see available saves.",
            json_output=json_output,
            exit_code=1,
        )

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        _emit_cli_error(
            "invalid_json",
            f"Error reading JSON: {e}",
            hint="Ensure the file contains valid JSON.",
            json_output=json_output,
            exit_code=1,
        )

    is_canonical = isinstance(data, dict) and data.get("format") == "sin-graph"
    is_workspace = (
        isinstance(data, dict)
        and isinstance(data.get("graph"), dict)
        and "nodes" in data["graph"]
    )
    if is_workspace and not is_canonical:
        valid, errors = validate_workspace_graph(data)
        warnings = []
    else:
        valid, errors = validate_graph(data)
        warnings = collect_graph_warnings(data) if valid else []

    resolved_playlists: List[Dict[str, Any]] = []
    resolved_data = data
    if valid:
        try:
            resolved_data, resolved_playlists = resolve_graph_playlist_sources(data)
        except PlaylistResolutionError as exc:
            valid = False
            errors.append(f"{exc.message} (Hint: {exc.hint})" if exc.hint else exc.message)
            resolved_playlists.append({
                "playlist_id": exc.playlist_id,
                "status": exc.code,
                "error": exc.message,
                "hint": exc.hint,
            })

    missing_files: List[str] = []
    if valid and strict:
        check_nodes = (
            resolved_data.get("nodes", [])
            if is_canonical
            else (resolved_data.get("graph", {}).get("nodes", []) if isinstance(resolved_data, dict) else [])
        )
        for node in check_nodes:
            props = node.get("properties", {}) if isinstance(node, dict) else {}
            fpath = props.get("filepath")
            if fpath and not Path(fpath).is_file() and not (PROJECT_ROOT / fpath).is_file():
                missing_files.append(fpath)
            if extract_pool_source(node) is not None:
                for it in props.get("selected_items") or []:
                    ip = it.get("filepath") or it.get("absolute_path") if isinstance(it, dict) else None
                    if ip and not Path(ip).is_file() and not (PROJECT_ROOT / ip).is_file():
                        missing_files.append(ip)
        if missing_files:
            valid = False
            errors.append(f"Strict mode: {len(missing_files)} referenced audio file(s) do not exist on disk.")
        if warnings:
            valid = False
            errors.append(f"Strict mode: {len(warnings)} warning(s) treated as errors.")

    result = {
        "valid": valid,
        "path": str(target_path),
        "errors": errors,
        "warnings": warnings,
        "missing_files": missing_files,
        "resolved_playlists": resolved_playlists,
    }

    if json_output:
        print(json.dumps(result, indent=2))
    else:
        if valid:
            typer.secho(f"[OK] Valid {'sin-graph' if is_canonical else 'workspace'}: {target_path}", fg=typer.colors.GREEN, bold=True)
        else:
            typer.secho(f"[FAIL] Validation failed: {target_path}", fg=typer.colors.RED, bold=True)
            for err in errors:
                typer.echo(f"  - {err}")
        for pl in resolved_playlists:
            if pl.get("status") or pl.get("error"):
                typer.secho(f"  [PLAYLIST ERR] #{pl.get('playlist_id')}: {pl.get('error')}", fg=typer.colors.RED)
            else:
                typer.echo(
                    f"  [PLAYLIST] #{pl['playlist_id']} '{pl['playlist_name']}' "
                    f"({pl['item_count']} items, updated {pl.get('updated_at') or '-'}, via {pl['backend']})"
                )
        for warning in warnings:
            typer.secho(f"  [WARN] {warning}", fg=typer.colors.YELLOW)
    if not valid:
        raise typer.Exit(code=1)


@compose_app.command("info")
def compose_info(
    path: str = typer.Argument(..., help="Path or name of sin-graph or workspace save JSON"),
    fields: Optional[str] = typer.Option(None, "--fields", help="Comma-separated fields to return in --json mode"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
):
    """Inspect and summarize nodes, connections, buses, pools, and timings."""
    target_path = resolve_graph_path(path, json_output=json_output)
    if not target_path.is_file():
        _emit_cli_error(
            "not_found",
            f"File not found: {path}",
            hint="Check the graph path or run 'sin status --json' to see available saves.",
            json_output=json_output,
            exit_code=1,
        )

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        _emit_cli_error(
            "invalid_json",
            f"Error reading JSON: {e}",
            hint="Ensure the file contains valid JSON.",
            json_output=json_output,
            exit_code=1,
        )

    is_canonical = data.get("format") == "sin-graph"
    if is_canonical:
        nodes = data.get("nodes", [])
        conns = data.get("connections", [])
        atts = data.get("attachments", [])
        settings = data.get("settings", {})
        bpm = settings.get("bpm", 120.0)
        bars = settings.get("total_bars", 4.0)
        key = settings.get("key", "C")
        output = data.get("output", "")
    else:
        graph = data.get("graph", {})
        nodes = graph.get("nodes", [])
        conns = graph.get("links", [])
        atts = []
        globals_p = graph.get("extra", {}).get("global_parameters", {})
        bpm = globals_p.get("bpm", 120.0)
        bars = globals_p.get("total_bars", 4.0)
        key = globals_p.get("key", "C")
        output = str(graph.get("extra", {}).get("main_preview", {}).get("node_id", ""))

    node_types: Dict[str, int] = {}
    for n in nodes:
        ntype = n.get("type", "unknown")
        node_types[ntype] = node_types.get(ntype, 0) + 1

    duration_seconds = (bars * 4.0 * 60.0) / bpm if bpm > 0 else 0.0

    info_dict = {
        "format": "sin-graph" if is_canonical else "workspace-save",
        "path": str(target_path),
        "bpm": bpm,
        "total_bars": bars,
        "key": key,
        "estimated_duration_seconds": round(duration_seconds, 2),
        "total_nodes": len(nodes),
        "connections_count": len(conns),
        "attachments_count": len(atts),
        "node_breakdown": node_types,
        "output_node": output,
    }

    if json_output:
        print(json.dumps(_project_fields(info_dict, fields), indent=2))
    else:
        typer.secho(f"Graph Summary: {target_path.name}", fg=typer.colors.CYAN, bold=True)
        typer.echo(f"  Format: {'Canonical sin-graph' if is_canonical else 'LiteGraph Workspace Save'}")
        typer.echo(f"  BPM: {bpm} | Bars: {bars} | Key: {key} | Est. Duration: {duration_seconds:.1f}s")
        typer.echo(f"  Nodes: {len(nodes)} | Connections: {len(conns)} | Output: '{output}'")
        typer.echo("  Node Types:")
        for nt, count in sorted(node_types.items()):
            typer.echo(f"    - {nt}: {count}")


@compose_app.command("compile")
def compose_compile(
    path: str = typer.Argument(..., help="Path or name of sin-graph or workspace save JSON"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Save compiled AudioNodeModel JSON to file"),
    isolate: Optional[str] = typer.Option(None, "--isolate", "-i", help="Isolate subtree starting at node ID"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output/errors"),
):
    """Compile graph directly to canonical ERMES AudioNodeModel JSON."""
    target_path = resolve_graph_path(path, json_output=json_output)
    if not target_path.is_file():
        _emit_cli_error(
            "not_found",
            f"File not found: {path}",
            hint="Check the graph path or run 'sin status --json' to see available saves.",
            json_output=json_output,
            exit_code=1,
        )

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        _emit_cli_error(
            "invalid_json",
            f"Error reading JSON: {e}",
            hint="Ensure the file contains valid JSON.",
            json_output=json_output,
            exit_code=1,
        )

    try:
        model = compile_any_to_audio_node_model(data, isolate_target=isolate)
        model_dict = model.model_dump() if hasattr(model, "model_dump") else model.dict()
        out_json = json.dumps(model_dict, indent=2)
        if out:
            out.write_text(out_json, encoding="utf-8")
            if json_output:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "output_file": str(out),
                            "node_name": model.node_name,
                            "bpm": model.bpm,
                            "total_bars": model.total_bars,
                            "children_count": len(model.children),
                        },
                        indent=2,
                    )
                )
            else:
                typer.secho(f"[OK] Compiled AudioNodeModel written to: {out}", fg=typer.colors.GREEN)
        else:
            print(out_json)
    except PlaylistResolutionError as e:
        _emit_cli_error(
            e.code,
            e.message,
            hint=e.hint,
            json_output=json_output,
            exit_code=1,
        )
    except Exception as e:
        _emit_cli_error(
            "compilation_error",
            f"Compilation error: {e}",
            hint="Run 'sin compose validate <file> --json' to inspect graph errors.",
            json_output=json_output,
            exit_code=1,
        )


@compose_app.command("convert")
def compose_convert(
    path: str = typer.Argument(..., help="Path or name of source graph JSON"),
    to: str = typer.Option("workspace", "--to", "-t", help="Target format: 'workspace' or 'canonical'"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Destination file path"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output/errors"),
):
    """Convert between canonical sin-graph and LiteGraph workspace saves with auto-layout."""
    target_path = resolve_graph_path(path, json_output=json_output)
    if not target_path.is_file():
        _emit_cli_error(
            "not_found",
            f"File not found: {path}",
            hint="Check the graph path or run 'sin status --json' to see available saves.",
            json_output=json_output,
            exit_code=1,
        )

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        _emit_cli_error(
            "invalid_json",
            f"Error reading JSON: {e}",
            hint="Ensure the file contains valid JSON.",
            json_output=json_output,
            exit_code=1,
        )

    if to.lower() in ("workspace", "preset", "litegraph"):
        if data.get("format") != "sin-graph":
            _emit_cli_error(
                "validation_error",
                "Source is not a canonical sin-graph.",
                hint="Provide a canonical sin-graph JSON (format == 'sin-graph').",
                json_output=json_output,
                exit_code=1,
            )
        converted = graph_to_workspace(data)
    else:
        _emit_cli_error(
            "unsupported_operation",
            "Conversion to canonical from workspace is not supported yet.",
            hint="Pass --to workspace to convert a canonical sin-graph to LiteGraph workspace format.",
            json_output=json_output,
            exit_code=1,
        )

    formatted = json.dumps(converted, indent=2)
    if out:
        out.write_text(formatted, encoding="utf-8")
        if json_output:
            print(json.dumps({"ok": True, "output_file": str(out), "target_format": "workspace"}, indent=2))
        else:
            typer.secho(f"[OK] Converted graph written to: {out} (Auto-layout applied)", fg=typer.colors.GREEN)
    else:
        print(formatted)


# ─────────────────────────────────────────────────────────────────────────────
# 4. LIBRARY SUBCOMMANDS
# ─────────────────────────────────────────────────────────────────────────────

@library_app.command("search")
def library_search(
    vault: Optional[str] = typer.Option(None, "--vault", help="Filter by vault ID, storage key, or name"),
    item_type: Optional[str] = typer.Option(None, "--type", "-t", help="Filter by type (sample, audio, track)"),
    tag: Optional[str] = typer.Option(None, "--tag", help="Filter by tag name (e.g. Kick, Snare, 808)"),
    bpm_min: Optional[float] = typer.Option(None, "--bpm-min", help="Minimum BPM"),
    bpm_max: Optional[float] = typer.Option(None, "--bpm-max", help="Maximum BPM"),
    key: Optional[str] = typer.Option(None, "--key", help="Filter by root key"),
    limit: int = typer.Option(20, "--limit", "-l", help="Maximum results to return"),
    offset: int = typer.Option(0, "--offset", help="Pagination offset"),
    fields: Optional[str] = typer.Option(None, "--fields", help="Comma-separated fields to project (e.g. id,name,bpm,path)"),
    ids_only: bool = typer.Option(False, "--ids", "--ids-only", help="Emit matching item IDs only"),
    actor: Optional[str] = typer.Option(None, "--actor", help="Actor label for X-Gaia-Actor header when querying GAIA :8001"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
):
    """Query GAIA library assets (prefers running GAIA :8001 API, falls back to read-only SQLite)."""
    import urllib.error
    import urllib.parse

    results: List[Dict[str, Any]] | None = None
    cfg = get_gaia_connection_config()
    gaia_url = cfg.gaia_url
    http_status: Optional[int] = None
    transport_error = False

    if not cfg.skip_default_http:
        try:
            vault_id: Optional[int] = None
            if vault is not None:
                vault_rows = _http_get_json(f"{gaia_url}/vaults/", timeout=1.0, actor=actor)
                try:
                    match = match_vault(vault_rows, vault)
                except VaultMatchError as exc:
                    _emit_cli_error(
                        exc.kind,
                        str(exc),
                        hint=exc.hint,
                        json_output=json_output,
                        exit_code=1 if exc.kind == "not_found" else 2,
                    )
                vault_id = int(match["id"])

            params = {k: v for k, v in {
                "vault_id": vault_id,
                "type": item_type,
                "tag": tag,
                "bpm_min": bpm_min,
                "bpm_max": bpm_max,
                "key": key,
                "limit": limit,
                "offset": offset if offset > 0 else None,
            }.items() if v is not None}
            qs = urllib.parse.urlencode(params)
            payload = _http_get_json(f"{gaia_url}/catalog/query?{qs}", timeout=2.0, actor=actor)
            results = [
                {
                    "id": it["id"],
                    "name": it.get("title") or Path(it.get("path") or "").name or f"Item {it['id']}",
                    "type": it.get("type"),
                    "vault": it.get("vault"),
                    "bpm": it.get("bpm"),
                    "key": it.get("key"),
                    "path": it.get("path"),
                }
                for it in (payload.get("items") or [])
            ]
        except _CLICK_EXITS:
            raise
        except urllib.error.HTTPError as exc:
            http_status = exc.code
            results = None
        except (urllib.error.URLError, OSError, TimeoutError):
            transport_error = True
            results = None
        except json.JSONDecodeError:
            results = None

    if results is None:
        db_path = (
            resolve_gaia_db_path()
            if cfg.skip_default_http
            else resolve_sqlite_fallback_path(
                cfg,
                http_status=http_status,
                transport_error=transport_error,
            )
        )
        if not db_path:
            err_msg = (
                f"GAIA API ({gaia_url}) returned HTTP {http_status} and SQLite fallback is disabled."
                if http_status is not None
                else "GAIA API is unreachable and local gaia.db was not found."
            )
            _emit_cli_error(
                "service_unavailable",
                err_msg,
                hint="Start GAIA (:8001) or set GAIA_URL / GAIA_DATABASE_URL, then retry.",
                json_output=json_output,
                exit_code=1,
            )

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            resolved_vault_id: Optional[int] = None
            if vault is not None:
                v_cols = {r[1] for r in conn.execute("PRAGMA table_info(vaults)").fetchall()}
                select_v = ["id", "storage_key"]
                if "name" in v_cols:
                    select_v.append("name")
                vault_rows = [dict(r) for r in conn.execute(f"SELECT {', '.join(select_v)} FROM vaults").fetchall()]
                try:
                    match = match_vault(vault_rows, vault)
                except VaultMatchError as exc:
                    _emit_cli_error(
                        exc.kind,
                        str(exc),
                        hint=exc.hint,
                        json_output=json_output,
                        exit_code=1 if exc.kind == "not_found" else 2,
                    )
                resolved_vault_id = int(match["id"])

            query = """
                SELECT i.id, i.absolute_path, i.type, v.storage_key as vault, s.bpm, s.key
                FROM items i
                LEFT JOIN vaults v ON i.vault_id = v.id
                LEFT JOIN sample_items s ON i.id = s.id
                WHERE 1=1
            """
            sql_params: List[Any] = []

            if resolved_vault_id is not None:
                query += " AND i.vault_id = ?"
                sql_params.append(resolved_vault_id)
            if item_type:
                query += " AND i.type = ?"
                sql_params.append(item_type)
            if bpm_min is not None:
                query += " AND s.bpm >= ?"
                sql_params.append(bpm_min)
            if bpm_max is not None:
                query += " AND s.bpm <= ?"
                sql_params.append(bpm_max)
            if key:
                query += " AND s.key = ?"
                sql_params.append(key)
            if tag:
                query += """
                    AND i.id IN (
                        SELECT it.item_id FROM item_tags it
                        JOIN tags t ON it.tag_id = t.id
                        WHERE LOWER(t.name) = LOWER(?)
                    )
                """
                sql_params.append(tag)

            query += " ORDER BY i.id LIMIT ? OFFSET ?"
            sql_params.extend([limit, max(0, int(offset))])

            cursor.execute(query, sql_params)
            rows = cursor.fetchall()
        finally:
            conn.close()

        results = [
            {
                "id": r["id"],
                "name": Path(r["absolute_path"]).name if r["absolute_path"] else f"Item {r['id']}",
                "type": r["type"],
                "vault": r["vault"],
                "bpm": r["bpm"],
                "key": r["key"],
                "path": r["absolute_path"],
            }
            for r in rows
        ]

    if ids_only:
        ids = [item["id"] for item in results]
        if json_output:
            print(json.dumps(ids, indent=2))
        else:
            for iid in ids:
                print(iid)
        return

    if json_output:
        print(json.dumps(_project_fields(results, fields), indent=2))
    else:
        cols = _parse_fields_spec(fields)
        if cols:
            typer.echo("\t".join(c.upper() for c in cols))
            for item in results:
                typer.echo("\t".join(str(item.get(c) if item.get(c) is not None else "-") for c in cols))
            return
        typer.secho(f"Found {len(results)} item(s) in GAIA library:", fg=typer.colors.CYAN, bold=True)
        for item in results:
            bpm_str = f"{item['bpm']} BPM" if item['bpm'] else "--"
            key_str = f"Key: {item['key']}" if item['key'] else ""
            typer.echo(f"  [{item['id']:4d}] {item['name']:<30} | {item['type']:<8} | {bpm_str:<8} | {key_str}")


@library_app.command("verify")
def library_verify(
    path: str = typer.Argument(..., help="Path or name of sin-graph or workspace save JSON"),
    actor: Optional[str] = typer.Option(None, "--actor", help="Actor label for X-Gaia-Actor header when querying GAIA :8001"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
):
    """Verify that all asset IDs and locators inside a graph exist on disk."""
    import urllib.error
    from ermes.py.slot_language import is_external_pool_item, is_inline_pool_item

    target_path = resolve_graph_path(path, json_output=json_output)
    if not target_path.is_file():
        _emit_cli_error(
            "not_found",
            f"File not found: {path}",
            hint="Check the graph path or run 'sin status --json' to list available saves.",
            json_output=json_output,
            exit_code=1,
        )

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        _emit_cli_error(
            "invalid_json",
            f"Error reading JSON: {e}",
            hint="Ensure the file contains valid JSON.",
            json_output=json_output,
            exit_code=1,
        )

    nodes = data.get("nodes", []) if data.get("format") == "sin-graph" else data.get("graph", {}).get("nodes", [])

    # Collect referenced integer GAIA item IDs upfront (skipping playlist-backed nodes, which resolve live below)
    referenced_ids: set[int] = set()
    for n in nodes:
        if extract_pool_source(n) is not None:
            continue
        props = n.get("properties", {})
        for item in props.get("selected_items", []):
            if isinstance(item, dict) and (is_inline_pool_item(item) or is_external_pool_item(item)):
                continue
            item_id = item.get("id") if isinstance(item, dict) else item
            if isinstance(item_id, int) and not isinstance(item_id, bool):
                referenced_ids.add(item_id)

    db_items: Dict[int, Dict[str, Any]] = {}
    lookup_source = "none"
    cfg = get_gaia_connection_config()
    gaia_url = cfg.gaia_url
    http_status: Optional[int] = None
    transport_error = False

    if referenced_ids and not cfg.skip_default_http:
        try:
            # Quick reachability check + fetch each referenced item via GAIA :8001 HTTP API
            _http_get_json(f"{gaia_url}/health", timeout=0.6, actor=actor)
            lookup_source = "http"
            for rid in sorted(referenced_ids):
                try:
                    it = _http_get_json(f"{gaia_url}/items/{rid}", timeout=1.5, actor=actor)
                    raw_path = it.get("absolute_path")
                    name = it.get("title") or (Path(raw_path).name if raw_path else f"Item {rid}")
                    db_items[rid] = {
                        "name": name,
                        "path": raw_path,
                        "type": it.get("type"),
                        "storage_mode": it.get("storage_mode"),
                        "availability": it.get("availability"),
                    }
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        continue
                    raise
        except urllib.error.HTTPError as exc:
            http_status = exc.code
            lookup_source = "none"
            db_items.clear()
        except (urllib.error.URLError, OSError, TimeoutError):
            transport_error = True
            lookup_source = "none"
            db_items.clear()
        except json.JSONDecodeError:
            lookup_source = "none"
            db_items.clear()

    if lookup_source == "none":
        db_path = (
            resolve_gaia_db_path()
            if cfg.skip_default_http
            else resolve_sqlite_fallback_path(
                cfg,
                http_status=http_status,
                transport_error=transport_error,
            )
        )
        if db_path:
            lookup_source = "sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
                select_cols = ["id", "absolute_path"]
                for opt in ("type", "storage_mode", "availability"):
                    if opt in cols:
                        select_cols.append(opt)
                for row in conn.execute(f"SELECT {', '.join(select_cols)} FROM items"):
                    raw_path = row["absolute_path"]
                    name = Path(raw_path).name if raw_path else f"Item {row['id']}"
                    db_items[row["id"]] = {
                        "name": name,
                        "path": raw_path,
                        "type": row["type"] if "type" in cols else None,
                        "storage_mode": row["storage_mode"] if "storage_mode" in cols else None,
                        "availability": row["availability"] if "availability" in cols else None,
                    }
            finally:
                conn.close()

    checked_locators: List[Dict[str, Any]] = []
    missing_locators: List[Dict[str, Any]] = []
    skipped_locators: List[Dict[str, Any]] = []
    verified_count = 0

    container_types = {"multitrack", "zoom_h4", "folder", "project", "collection"}
    virtual_types = {"virtual", "link", "inline"}

    def _path_exists_on_disk(raw: str, item_type: Optional[str] = None) -> bool:
        p = Path(raw)
        proj_p = PROJECT_ROOT / raw
        if p.is_file() or proj_p.is_file():
            return True
        if item_type in container_types and (p.is_dir() or proj_p.is_dir()):
            return True
        return False

    # Inspect nodes
    verified_playlists: List[Dict[str, Any]] = []
    playlist_cache: Dict[int, tuple[List[Dict[str, Any]], Dict[str, Any]]] = {}
    for n in nodes:
        props = n.get("properties", {})
        node_label = n.get("name") or n.get("title") or n.get("id")
        # Check direct filepath
        fpath = props.get("filepath")
        if fpath:
            exists = _path_exists_on_disk(str(fpath))
            loc_record = {
                "node": node_label,
                "path": fpath,
                "exists": exists,
                "status": "verified" if exists else "missing",
            }
            checked_locators.append(loc_record)
            if exists:
                verified_count += 1
            else:
                missing_locators.append(loc_record)

        # Playlist-backed asset pool: verify playlist exists, is non-empty, and all live members exist on disk
        pl_source = extract_pool_source(n)
        if pl_source is not None:
            raw_pid = pl_source.get("id") if isinstance(pl_source, dict) else None
            try:
                if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid in playlist_cache:
                    pl_items, pl_meta = playlist_cache[raw_pid]
                else:
                    pl_items, pl_meta = resolve_playlist_source(pl_source, actor=actor)
                    playlist_cache[int(pl_meta["playlist_id"])] = (pl_items, pl_meta)
                if lookup_source == "none":
                    lookup_source = pl_meta["backend"]
                verified_playlists.append({**pl_meta, "node": node_label, "status": "ok"})
                for p_it in pl_items:
                    p_id = p_it.get("id")
                    p_path = p_it.get("absolute_path") or p_it.get("filepath")
                    p_type = p_it.get("type")
                    p_avail = p_it.get("availability")
                    if not p_path or not str(p_path).strip():
                        is_virtual = (
                            str(p_type or "").lower() in virtual_types
                            or str(p_it.get("storage_mode") or "").lower() == "virtual"
                            or str(p_avail or "").lower() == "virtual"
                        )
                        rec = {
                            "node": node_label,
                            "playlist_id": pl_meta["playlist_id"],
                            "id": p_id,
                            "name": p_it.get("name"),
                            "path": None,
                            "exists": False,
                            "status": "virtual" if is_virtual else "missing_path",
                            "reason": "virtual item has no physical file" if is_virtual else "playlist item has no disk path",
                        }
                        checked_locators.append(rec)
                        (skipped_locators if is_virtual else missing_locators).append(rec)
                        continue
                    exists = _path_exists_on_disk(str(p_path), item_type=p_type)
                    status = "verified" if exists else ("offline" if p_avail == "offline" else "missing")
                    rec = {
                        "node": node_label,
                        "playlist_id": pl_meta["playlist_id"],
                        "id": p_id,
                        "name": p_it.get("name"),
                        "path": p_path,
                        "exists": exists,
                        "status": status,
                    }
                    checked_locators.append(rec)
                    if exists:
                        verified_count += 1
                    else:
                        missing_locators.append(rec)
            except PlaylistResolutionError as exc:
                rec = {
                    "node": node_label,
                    "playlist_id": exc.playlist_id,
                    "playlist_name": pl_source.get("name") if isinstance(pl_source, dict) else None,
                    "path": None,
                    "exists": False,
                    "status": exc.code,
                    "reason": exc.message,
                    "hint": exc.hint,
                }
                checked_locators.append(rec)
                missing_locators.append(rec)
                verified_playlists.append({
                    "node": node_label,
                    "playlist_id": exc.playlist_id,
                    "playlist_name": pl_source.get("name") if isinstance(pl_source, dict) else None,
                    "status": exc.code,
                    "error": exc.message,
                    "hint": exc.hint,
                })
            continue

        # Check asset pool items
        items_list = props.get("selected_items", [])
        for item in items_list:
            if isinstance(item, dict) and is_inline_pool_item(item):
                rec = {
                    "node": node_label,
                    "id": item.get("id"),
                    "name": item.get("name") or str(item.get("id") or "inline"),
                    "path": None,
                    "exists": False,
                    "status": "virtual",
                    "reason": "inline item has no physical file",
                }
                checked_locators.append(rec)
                skipped_locators.append(rec)
                continue

            if isinstance(item, dict) and is_external_pool_item(item):
                ext_path = item.get("filepath") or item.get("absolute_path") or item.get("path")
                if not ext_path or not str(ext_path).strip():
                    rec = {
                        "node": node_label,
                        "id": item.get("id"),
                        "name": item.get("name") or str(item.get("id") or "external"),
                        "path": None,
                        "exists": False,
                        "status": "missing_path",
                        "reason": "external item has no disk path",
                    }
                    checked_locators.append(rec)
                    missing_locators.append(rec)
                else:
                    exists = _path_exists_on_disk(str(ext_path))
                    rec = {
                        "node": node_label,
                        "id": item.get("id"),
                        "name": item.get("name") or Path(str(ext_path)).name,
                        "path": ext_path,
                        "exists": exists,
                        "status": "verified" if exists else "missing",
                    }
                    checked_locators.append(rec)
                    if exists:
                        verified_count += 1
                    else:
                        missing_locators.append(rec)
                continue

            item_id = item.get("id") if isinstance(item, dict) else item
            if item_id in db_items:
                entry = db_items[item_id]
                disk_path = entry["path"]
                item_type = entry.get("type")
                storage_mode = entry.get("storage_mode")
                availability = entry.get("availability")
                if not disk_path or not str(disk_path).strip():
                    is_virtual = (
                        str(item_type or "").lower() in virtual_types
                        or str(storage_mode or "").lower() == "virtual"
                        or str(availability or "").lower() == "virtual"
                    )
                    if is_virtual:
                        rec = {
                            "node": node_label,
                            "id": item_id,
                            "name": entry["name"],
                            "path": None,
                            "exists": False,
                            "status": "virtual",
                            "reason": "virtual item has no physical file",
                        }
                        checked_locators.append(rec)
                        skipped_locators.append(rec)
                    else:
                        rec = {
                            "node": node_label,
                            "id": item_id,
                            "name": entry["name"],
                            "path": None,
                            "exists": False,
                            "status": "missing_path",
                            "reason": "database item has no disk path",
                        }
                        checked_locators.append(rec)
                        missing_locators.append(rec)
                    continue

                exists = _path_exists_on_disk(str(disk_path), item_type=item_type)
                status = "verified" if exists else ("offline" if availability == "offline" else "missing")
                rec = {
                    "node": node_label,
                    "id": item_id,
                    "name": entry["name"],
                    "path": disk_path,
                    "exists": exists,
                    "status": status,
                }
                checked_locators.append(rec)
                if exists:
                    verified_count += 1
                else:
                    missing_locators.append(rec)
            else:
                rec = {
                    "node": node_label,
                    "id": item_id,
                    "path": None,
                    "exists": False,
                    "missing_in_db": True,
                    "status": "missing_in_db",
                }
                checked_locators.append(rec)
                missing_locators.append(rec)

    is_verified = len(missing_locators) == 0
    report: Dict[str, Any] = {
        "verified": is_verified,
        "path": str(target_path),
        "source": lookup_source,
        "total_references": len(checked_locators),
        "verified_count": verified_count,
        "skipped_references": skipped_locators,
        "missing_references": missing_locators,
    }
    if verified_playlists:
        report["playlists"] = verified_playlists

    if json_output:
        print(json.dumps(report, indent=2))
    else:
        if is_verified:
            msg = f"[OK] Verified {verified_count}/{len(checked_locators)} referenced asset locators on disk: {target_path.name}"
            if skipped_locators:
                msg += f" ({len(skipped_locators)} virtual/skipped)"
            typer.secho(msg, fg=typer.colors.GREEN, bold=True)
        else:
            typer.secho(
                f"[FAIL] Found {len(missing_locators)} missing asset locator(s) ({verified_count} verified, {len(skipped_locators)} virtual/skipped): {target_path.name}",
                fg=typer.colors.RED,
                bold=True,
            )
            for m in missing_locators[:10]:
                reason = f" ({m['reason']})" if m.get("reason") else f" ({m.get('status')})"
                typer.echo(f"  - [{m.get('id', 'N/A')}] {m.get('path') or '<no path>'}{reason}")
    if not is_verified:
        raise typer.Exit(code=1)


@app.command("calibrate-preamp")
def calibrate_preamp(
    wav: Path = typer.Argument(..., help="Path to 3-5 second quiet/dark hardware noise WAV capture"),
    profile_id: str = typer.Option(..., "--id", help="Profile identifier (e.g. 'my_zoom_h4_xy')"),
    label: Optional[str] = typer.Option(None, "--label", help="Human-readable label for SIN/GAIA UI"),
    device_family: str = typer.Option("custom", "--family", help="Device family tag (e.g. 'zoom_h4', 'interface')"),
    topology: str = typer.Option(
        "mono_or_dual_mono",
        "--topology",
        help="Default input topology: mono_or_dual_mono | coincident_xy_stereo | spaced_stereo",
    ),
    gain: Optional[float] = typer.Option(None, "--gain", help="Recorder/interface analog gain setting used during capture"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON result"),
):
    """Calibrate a hardware preamp/ADC noise profile into `.gaia/profiles/preamp_profiles/`."""
    from core.processors.preamp_profiles import calibrate_preamp_from_wav

    try:
        res = calibrate_preamp_from_wav(
            wav,
            profile_id=profile_id,
            label=label,
            device_family=device_family,
            default_topology=topology,
            calibrated_gain_setting=gain,
        )
    except Exception as exc:
        _emit_cli_error(
            "calibration_error",
            f"Calibration failed: {exc}",
            hint="Pass a valid 3-5 second quiet WAV capture and a unique --id.",
            json_output=json_output,
            exit_code=1,
        )

    if json_output:
        print(json.dumps(res, indent=2))
    else:
        typer.secho(f"[OK] Saved preamp profile '{res['id']}' -> {res['path']}", fg=typer.colors.GREEN, bold=True)
        typer.echo(
            f"     Topology: {res['default_topology']} | 1/f corner: {res['flicker_corner_hz']} Hz "
            f"(slope {res['flicker_slope']}) | Spurs detected: {res['spurs_detected']}"
        )


@app.command("models")
def list_models_cli(
    fields: Optional[str] = typer.Option(None, "--fields", help="Comma-separated top-level fields to return in --json mode"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON status"),
):
    """Show cross-OS runtime discovery, `.env` paths, and installed/global model status."""
    from core.env_config import get_env_config
    from core.processors.model_manager import GLOBAL_MODEL_MANAGER
    from core.processors.runtime_env import detect_runtime_capabilities

    cfg = get_env_config()
    caps = detect_runtime_capabilities(cfg=cfg)
    models = GLOBAL_MODEL_MANAGER.list_models_status()
    payload = {"env": cfg.to_public_dict(), "runtime": caps.to_dict(), "models": models}
    if json_output:
        print(json.dumps(_project_fields(payload, fields), indent=2))
        return
    typer.secho(f"Models Dir: {cfg.models_dir}", bold=True)
    typer.echo(f"In-venv ONNX: {caps.onnxruntime_version or 'not installed'} | Torch: {caps.torch_version or 'not installed'}")
    typer.echo(f"External Python: {caps.external_python or 'none'} | Global CLIs: {caps.global_clis or {}}")
    for m in models:
        status_tag = f"INSTALLED ({m['source']})" if m["installed"] else "NOT INSTALLED"
        typer.echo(f"  - {m['id']} [{m['size_mb']} MB] -> {status_tag} ({m['location']})")


if __name__ == "__main__":
    app()
