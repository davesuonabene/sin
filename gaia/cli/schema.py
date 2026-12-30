"""Dynamic parser and OpenAPI introspection for self-describing CLIs (pure stdlib)."""

from __future__ import annotations

import argparse
from typing import Any


def _action_type_name(action: argparse.Action) -> str:
    if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
        return "boolean"
    if action.type is int:
        return "integer"
    if action.type is float:
        return "number"
    if action.type is not None and hasattr(action.type, "__name__"):
        return str(action.type.__name__)
    return "string"


def introspect_argparse(parser: argparse.ArgumentParser, *, command_filter: str | None = None) -> dict[str, Any]:
    """Build a live, zero-drift JSON schema directly from an argparse.ArgumentParser tree."""

    def _describe_parser(p: argparse.ArgumentParser, name: str, fallback_help: str = "") -> dict[str, Any]:
        positionals: list[dict[str, Any]] = []
        options: list[dict[str, Any]] = []
        subcommands: dict[str, dict[str, Any]] = {}

        for action in p._actions:
            if isinstance(action, argparse._HelpAction):
                continue
            if isinstance(action, argparse._SubParsersAction):
                help_by_choice = {
                    getattr(ca, "dest", ""): (getattr(ca, "help", "") or "")
                    for ca in getattr(action, "_choices_actions", []) or []
                }
                for sub_name, sub_parser in action.choices.items():
                    subcommands[sub_name] = _describe_parser(
                        sub_parser,
                        sub_name,
                        fallback_help=help_by_choice.get(sub_name, ""),
                    )
                continue

            entry: dict[str, Any] = {
                "name": action.dest,
                "type": _action_type_name(action),
                "required": bool(action.required) if action.option_strings else (action.nargs not in ("?", "*")),
            }
            if action.option_strings:
                entry["flags"] = list(action.option_strings)
            if action.nargs is not None:
                entry["nargs"] = action.nargs
            if action.choices is not None:
                entry["choices"] = list(action.choices)
            if action.default is not None and action.default is not argparse.SUPPRESS:
                entry["default"] = action.default
            if action.help and action.help is not argparse.SUPPRESS:
                entry["help"] = action.help

            if action.option_strings:
                options.append(entry)
            else:
                positionals.append(entry)

        out: dict[str, Any] = {
            "name": name,
            "description": (p.description or fallback_help or "").strip(),
            "positionals": positionals,
            "options": options,
        }
        if subcommands:
            out["subcommands"] = subcommands
        return out

    tree = _describe_parser(parser, parser.prog or "gaia")
    if command_filter:
        key = command_filter.strip()
        subs = tree.get("subcommands") or {}
        if key in subs:
            return {
                "cli": parser.prog or "gaia",
                "command": subs[key],
            }
        raise KeyError(key)
    return {
        "cli": parser.prog or "gaia",
        "description": tree.get("description") or "",
        "global_options": tree.get("options") or [],
        "commands": tree.get("subcommands") or {},
    }


def summarize_openapi(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a token-efficient summary of a FastAPI OpenAPI document."""
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    paths = doc.get("paths") if isinstance(doc.get("paths"), dict) else {}
    endpoints: list[dict[str, Any]] = []
    for path, methods in sorted(paths.items()):
        if not isinstance(methods, dict):
            continue
        for method, spec in sorted(methods.items()):
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            if not isinstance(spec, dict):
                continue
            endpoints.append({
                "method": method.upper(),
                "path": path,
                "summary": spec.get("summary") or "",
                "tags": list(spec.get("tags") or []),
            })
    return {
        "title": info.get("title") or "",
        "version": info.get("version") or "",
        "endpoint_count": len(endpoints),
        "endpoints": endpoints,
    }
