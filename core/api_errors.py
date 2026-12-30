"""Shared pure-stdlib structured error contract for SIN (:8000), GAIA (:8001), and CLIs.

Kept strictly free of heavy top-level imports (FastAPI/Starlette are imported lazily inside
`install_fastapi_error_handlers`) so lightweight CLIs like `gaia` keep sub-100ms cold starts.

Canonical JSON error shape across HTTP APIs and CLIs:
    {
        "ok": false,
        "error": "<stable_machine_code>",
        "message": "<human-readable explanation>",
        "hint": "<actionable recovery command or next step>",
        "detail": "<preserved backward-compatible FastAPI detail>"
    }
"""

from __future__ import annotations

import json
import logging
from typing import Any


logger = logging.getLogger("sin.errors")


def extract_message_and_code(detail: Any, fallback: str = "Request failed") -> tuple[str, str | None]:
    """Extract a readable message and optional explicit error code from a FastAPI `detail` value."""
    if isinstance(detail, str):
        text = detail.strip()
        return (text or fallback), None
    if isinstance(detail, dict):
        explicit_code = detail.get("error") or detail.get("code")
        msg = detail.get("message") or detail.get("detail") or detail.get("msg")
        if isinstance(msg, str) and msg.strip():
            return msg.strip(), (str(explicit_code) if explicit_code else None)
        return json.dumps(detail, ensure_ascii=False, default=str), (str(explicit_code) if explicit_code else None)
    if isinstance(detail, list) and detail:
        parts: list[str] = []
        for entry in detail[:4]:
            if isinstance(entry, dict):
                loc = ".".join(str(x) for x in (entry.get("loc") or []) if x not in ("body", "query", "path"))
                msg = str(entry.get("msg") or entry.get("message") or "invalid value")
                parts.append(f"{loc}: {msg}" if loc else msg)
            else:
                parts.append(str(entry))
        suffix = f" (+{len(detail) - 4} more)" if len(detail) > 4 else ""
        return "; ".join(parts) + suffix, "validation_error"
    if detail is None:
        return fallback, None
    return str(detail), None


def infer_error_code_and_hint(
    status_code: int,
    message: str,
    *,
    service: str = "gaia",
    explicit_code: str | None = None,
    explicit_hint: str | None = None,
) -> tuple[str, str]:
    """Return `(error_code, hint)` tailored to HTTP status, message, and service."""
    low = (message or "").lower()
    is_sin = service.lower() == "sin"
    cli_name = "sin" if is_sin else "gaia"

    code = explicit_code
    if not code:
        if status_code == 400:
            if "already exists" in low:
                code = "already_exists"
            elif "invalid" in low or "missing" in low or "must" in low or "cannot" in low:
                code = "validation_error"
            else:
                code = "bad_request"
        elif status_code == 403:
            if "outside allowed" in low or "escape" in low or "root" in low or "path" in low:
                code = "path_outside_root"
            else:
                code = "forbidden"
        elif status_code == 404:
            code = "not_found"
        elif status_code == 405:
            code = "method_not_allowed"
        elif status_code == 409:
            if "offline" in low:
                code = "vault_offline"
            elif "mirror" in low or "reference" in low:
                code = "mirror_write_forbidden"
            elif "already exists" in low or "duplicate" in low or "unique" in low:
                code = "already_exists"
            else:
                code = "conflict"
        elif status_code == 422:
            code = "validation_error"
        elif status_code in (502, 503, 504):
            code = "service_unavailable"
        else:
            code = "internal_error" if status_code >= 500 else "request_error"

    if explicit_hint:
        return code, explicit_hint

    # Actionable self-correcting hints for agents and humans
    if code == "vault_offline":
        hint = "Reconnect the portable drive or run 'gaia vault relocate <vault> <new_path>' (check 'gaia vault list --json')."
    elif code == "mirror_write_forbidden":
        hint = "External 1-1 Reference mirrors are read-only; run 'gaia collect <item>' first to copy the asset into its owning vault."
    elif code == "model_missing":
        hint = "Download the required processor model via SIN DSP model manager or re-run with '--allow-bypass-missing'."
    elif code == "path_outside_root":
        hint = (
            "Use a path inside allowed roots (exports/, assets/, registered GAIA vaults) "
            "or configure SIN_EXPORT_DIR / SIN_ALLOWED_AUDIO_ROOTS."
        )
    elif code == "service_unavailable":
        hint = (
            "Ensure GAIA (:8001) and SIN (:8000) are running (e.g. './start_mac.sh' or 'sin serve'), "
            "or check GAIA_URL / SIN_URL."
        )
    elif code == "already_exists":
        if "tag" in low:
            hint = "Pass '--if-not-exists' (or '?if_not_exists=true') for idempotent retries, or run 'gaia tag list'."
        elif "playlist" in low:
            hint = "Pass '--if-not-exists' (or '?if_not_exists=true') for idempotent retries, or run 'gaia playlist list'."
        elif "folder" in low:
            hint = "Use 'gaia mkdir -p <path>' for idempotent folder creation, or inspect existing folders with 'gaia tree'."
        else:
            hint = f"Inspect existing resources first (run '{cli_name} status --json')."
    elif code == "not_found":
        if "vault" in low:
            hint = "Run 'gaia vault list --json' or 'gaia status --json' to see valid vault IDs, storage keys, and names."
        elif "playlist" in low:
            hint = "Run 'gaia playlist list --json' to list valid playlists."
        elif "tag" in low:
            hint = "Run 'gaia tag list --json' to list valid tags."
        elif "proposal" in low:
            hint = "Run 'gaia proposals list --json' to inspect pending proposals."
        elif "trash" in low:
            hint = "Run 'gaia trash list --json' to list restorable trash entries."
        elif "history" in low or "undo" in low:
            hint = "Run 'gaia history --json' to list reversible history operation IDs."
        elif "workspace" in low or "stage" in low:
            hint = "List saved workspaces via 'GET /api/workspaces' or check 'saves/'."
        elif "item" in low or "folder" in low or "project" in low:
            hint = "Run 'gaia search <query> --json' or 'gaia tree --json' to find valid item/folder IDs and paths."
        elif is_sin:
            hint = "Verify the file or route exists; run 'sin status --json' or 'sin schema --json' to inspect commands."
        else:
            hint = "Run 'gaia status --json' or 'gaia search <query> --json' to inspect available resources."
    elif code == "conflict":
        hint = "Inspect the current item/vault state via 'gaia inspect <item> --json' or 'gaia status --json' before retrying."
    elif code in ("validation_error", "bad_request"):
        hint = f"Check required arguments and types via '{cli_name} schema --json' or '/openapi.json'."
    elif code == "forbidden":
        hint = "Verify the target path or operation is permitted within active vault/workspace boundaries."
    else:
        hint = f"Check server logs and run '{cli_name} status --json' to verify service health."

    return code, hint


def error_payload(
    code: str,
    message: str,
    *,
    hint: str | None = None,
    detail: Any = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the unified JSON error body while preserving `detail` for existing web UI callers."""
    body: dict[str, Any] = {
        "ok": False,
        "error": code,
        "message": message,
        "hint": hint or "",
        "detail": detail if detail is not None else message,
    }
    if extra:
        for k, v in extra.items():
            if k not in body:
                body[k] = v
    return body


def format_cli_error_dict(
    error_code: str,
    message: str,
    *,
    hint: str | None = None,
    exit_code: int = 1,
    detail: Any = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "error": error_code,
        "message": message,
        "hint": hint or "",
        "exit_code": int(exit_code),
    }
    if detail is not None and detail != message:
        payload["detail"] = detail
    return payload


def format_cli_error_json(
    error_code: str,
    message: str,
    *,
    hint: str | None = None,
    exit_code: int = 1,
    detail: Any = None,
) -> str:
    return json.dumps(
        format_cli_error_dict(error_code, message, hint=hint, exit_code=exit_code, detail=detail),
        ensure_ascii=False,
    )


def format_cli_error_human(
    error_code: str,
    message: str,
    *,
    hint: str | None = None,
    exit_code: int = 1,
) -> str:
    lines = [f"Error [{error_code}] (exit {exit_code}): {message}"]
    if hint:
        lines.append(f"Hint: {hint}")
    return "\n".join(lines)


def install_fastapi_error_handlers(app: Any, *, service: str = "gaia") -> None:
    """Register unified structured JSON error handlers on a FastAPI application.

    Preserves FastAPI's `detail` field (string, dict, or validation list) so classical web UIs
    (`editor/`, `gaia/static/`) keep reading `resp.detail` unchanged while API/CLI callers get
    consistent `ok`, `error`, `message`, and `hint` fields on every non-2xx response.
    """
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(_request, exc: StarletteHTTPException):
        msg, explicit_code = extract_message_and_code(exc.detail, fallback=f"HTTP {exc.status_code}")
        explicit_hint = exc.detail.get("hint") if isinstance(exc.detail, dict) else None
        code, hint = infer_error_code_and_hint(
            exc.status_code,
            msg,
            service=service,
            explicit_code=explicit_code,
            explicit_hint=str(explicit_hint) if explicit_hint else None,
        )
        headers = getattr(exc, "headers", None) or None
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(code, msg, hint=hint, detail=exc.detail),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_exception(_request, exc: RequestValidationError):
        raw_errors = exc.errors()
        msg, _ = extract_message_and_code(raw_errors, fallback="Request validation failed")
        code, hint = infer_error_code_and_hint(
            422,
            msg,
            service=service,
            explicit_code="validation_error",
        )
        return JSONResponse(
            status_code=422,
            content=error_payload(code, msg, hint=hint, detail=raw_errors),
        )

    @app.exception_handler(Exception)
    async def _handle_unhandled_exception(_request, exc: Exception):
        logger.exception("[%s] Unhandled exception", service)
        msg = str(exc) or exc.__class__.__name__
        code, hint = infer_error_code_and_hint(500, msg, service=service, explicit_code="internal_error")
        return JSONResponse(
            status_code=500,
            content=error_payload(code, msg, hint=hint, detail=msg),
        )
