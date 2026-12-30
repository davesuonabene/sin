"""Path, storage_key, name, and ID resolution helpers for the GAIA CLI."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any, Literal, Mapping, Sequence

from .client import EXIT_NOT_FOUND, EXIT_VALIDATION, GaiaCliError, GaiaClient

DEFAULT_VAULT_HINT = (
    "Run 'gaia vault list --json' or 'sin status --json' to see valid vault IDs, storage keys, and names."
)


class VaultMatchError(ValueError):
    """Structured vault selector resolution failure shared by `gaia` and `sin` CLIs."""

    def __init__(
        self,
        message: str,
        *,
        kind: Literal["not_found", "validation_error"] = "not_found",
        hint: str = DEFAULT_VAULT_HINT,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.hint = hint


def match_vault(vault_rows: Sequence[Mapping[str, Any]], vault_ref: str | int) -> dict[str, Any]:
    """Match a vault by ASCII integer ID, case-insensitive storage_key, or unambiguous name."""
    ref_str = str(vault_ref if vault_ref is not None else "").strip()
    if not ref_str:
        raise VaultMatchError("Empty vault selector.", kind="validation_error", hint=DEFAULT_VAULT_HINT)

    if ref_str.isascii() and ref_str.isdigit():
        vid = int(ref_str)
        for v in vault_rows:
            try:
                if int(v["id"]) == vid:
                    return dict(v)
            except (KeyError, TypeError, ValueError):
                continue
        raise VaultMatchError(f"Vault ID {vid} not found.", kind="not_found", hint=DEFAULT_VAULT_HINT)

    low = ref_str.casefold()
    for v in vault_rows:
        if str(v.get("storage_key") or "").casefold() == low:
            return dict(v)

    matches = [dict(v) for v in vault_rows if str(v.get("name") or "").casefold() == low]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        choices = ", ".join(
            f"{m.get('id')}:{m.get('storage_key')}" for m in matches if m.get("id") is not None
        )
        hint = (
            f"Matching vaults: {choices}. Pass the numeric vault ID or storage_key (or run 'gaia vault list --json')."
            if choices
            else DEFAULT_VAULT_HINT
        )
        raise VaultMatchError(
            f"Ambiguous vault name '{ref_str}'; use vault ID or storage_key.",
            kind="validation_error",
            hint=hint,
        )
    raise VaultMatchError(f"Vault '{ref_str}' not found.", kind="not_found", hint=DEFAULT_VAULT_HINT)


def read_stdin_tokens() -> list[str]:
    if sys.stdin is None or sys.stdin.isatty():
        raise GaiaCliError("'-' requires item IDs piped via stdin", EXIT_VALIDATION)
    text = sys.stdin.read()
    return [tok.strip() for tok in text.split() if tok.strip()]


def expand_ref_args(raw_refs: list[str]) -> list[str]:
    out: list[str] = []
    for ref in raw_refs:
        if ref == "-":
            out.extend(read_stdin_tokens())
        else:
            out.append(ref)
    return out


def resolve_vault(client: GaiaClient, vault_ref: str | int) -> dict[str, Any]:
    try:
        return match_vault(client.vaults(), vault_ref)
    except VaultMatchError as exc:
        exit_code = EXIT_NOT_FOUND if exc.kind == "not_found" else EXIT_VALIDATION
        raise GaiaCliError(exc.message, exit_code, error_code=exc.kind, hint=exc.hint) from exc


def split_vault_prefix(ref: str) -> tuple[str | None, str]:
    """Split `vault_key:/rel/path` while never misinterpreting Windows `C:\\...` drive letters."""
    text = str(ref).strip()
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        return None, text
    if ":/" in text:
        v_part, rel_part = text.split(":/", 1)
        if v_part and "/" not in v_part and "\\" not in v_part:
            return v_part.strip(), rel_part.strip("/")
    if text.endswith(":") and len(text) > 2:
        v_part = text[:-1].strip()
        if v_part and "/" not in v_part and "\\" not in v_part:
            return v_part, ""
    return None, text


def _norm_rel(path_str: str | None) -> str:
    return str(path_str or "").replace("\\", "/").strip("/").casefold()


def _norm_abs(path_str: str | None) -> str:
    if not path_str:
        return ""
    try:
        return os.path.normcase(os.path.abspath(path_str))
    except Exception:
        return str(path_str).replace("\\", "/").casefold()


_CONTAINER_TYPES = {"folder", "collection", "multitrack", "zoom_h4", "project"}
UNFILTERED_FALLBACK_MAX_PAGES = 50


def _mark_resolve_unavailable(client: GaiaClient) -> None:
    try:
        setattr(client, "_resolve_endpoint_unavailable", True)
    except Exception:
        pass


def resolve_path_exact(
    client: GaiaClient,
    path_str: str,
    *,
    vault_id: int | None = None,
) -> dict[str, Any] | None:
    """Resolve an exact absolute path or vault:/relative path via GET /items/resolve."""
    if getattr(client, "_resolve_endpoint_unavailable", False):
        return None
    params: dict[str, Any] = {"path": path_str}
    if vault_id is not None:
        params["vault_id"] = int(vault_id)
    try:
        resp = client.request("GET", "/items/resolve", params=params)
    except GaiaCliError as exc:
        status = getattr(exc, "status_code", None)
        if status in (405, 422) or (
            status is None and (exc.exit_code == EXIT_VALIDATION or "405" in str(exc.message))
        ):
            _mark_resolve_unavailable(client)
            return None
        if status == 404 or exc.exit_code == EXIT_NOT_FOUND:
            return None
        raise
    if not isinstance(resp, dict) or resp.get("id") is None:
        _mark_resolve_unavailable(client)
        return None
    return resp


def _query_catalog_paged(
    client: GaiaClient,
    base_params: dict[str, Any],
    *,
    page_size: int = 1000,
    max_pages: int = 500,
    cap_error_context: str | None = None,
) -> list[dict[str, Any]]:
    """Page through /catalog/query beyond the 1000-item per-request cap."""
    out: list[dict[str, Any]] = []
    offset = 0
    for _ in range(max_pages):
        page_params = dict(base_params)
        page_params["limit"] = page_size
        page_params["offset"] = offset
        res = client.request("GET", "/catalog/query", params=page_params)
        items = list(res.get("items") or [])
        out.extend(items)
        total = res.get("total")
        if len(items) < page_size:
            return out
        if total is not None and offset + len(items) >= int(total):
            return out
        offset += len(items)
    if cap_error_context is not None:
        raise GaiaCliError(
            f"Could not resolve '{cap_error_context}' within {max_pages} pages "
            f"({max_pages * page_size} items) of unfiltered catalog search; pass the numeric item ID instead.",
            EXIT_VALIDATION,
        )
    return out


def resolve_item(
    client: GaiaClient,
    ref: str | int,
    *,
    vault_id: int | None = None,
    folders_only: bool = False,
) -> dict[str, Any]:
    ref_str = str(ref).strip()
    if not ref_str:
        raise GaiaCliError("Empty item selector", EXIT_VALIDATION)

    if ref_str.isdigit():
        item = client.request("GET", f"/items/{int(ref_str)}")
        if folders_only and item.get("type") not in _CONTAINER_TYPES:
            raise GaiaCliError(f"Item #{ref_str} is '{item.get('type')}', expected a folder", EXIT_VALIDATION)
        return item

    v_prefix, sub_ref = split_vault_prefix(ref_str)
    eff_vault_id = vault_id
    if v_prefix is not None:
        v = resolve_vault(client, v_prefix)
        eff_vault_id = int(v["id"])
        if not sub_ref:
            raise GaiaCliError(f"'{ref_str}' refers to a vault root, not an item/folder", EXIT_VALIDATION)

    norm_target_rel = _norm_rel(sub_ref)
    is_abs = os.path.isabs(sub_ref) or (len(sub_ref) >= 2 and sub_ref[1] == ":" and sub_ref[0].isalpha())
    if is_abs or v_prefix is not None or "/" in sub_ref or "\\" in sub_ref:
        exact_path_arg = sub_ref if (v_prefix and v_prefix.isdigit()) else ref_str
        exact_hit = resolve_path_exact(client, exact_path_arg, vault_id=eff_vault_id)
        if exact_hit is not None:
            if folders_only and exact_hit.get("type") not in _CONTAINER_TYPES:
                raise GaiaCliError(
                    f"Item '{ref_str}' is '{exact_hit.get('type')}', expected a folder",
                    EXIT_VALIDATION,
                )
            return exact_hit

    basename = Path(sub_ref.rstrip("/\\")).name

    params: dict[str, Any] = {
        "vault_id": eff_vault_id,
        "q": basename,
    }
    if folders_only:
        params["type"] = "folder,collection,multitrack,zoom_h4,project"

    candidates = _query_catalog_paged(client, params)
    if not candidates:
        # Retry without FTS filter (e.g., special characters in path)
        params.pop("q", None)
        candidates = _query_catalog_paged(
            client,
            params,
            max_pages=UNFILTERED_FALLBACK_MAX_PAGES,
            cap_error_context=ref_str,
        )

    if is_abs:
        target_abs = _norm_abs(sub_ref)
        exact = [it for it in candidates if _norm_abs(it.get("path")) == target_abs]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise GaiaCliError(f"Multiple items match path '{sub_ref}'; specify --vault or ID", EXIT_VALIDATION)
        raise GaiaCliError(f"Item not found at path '{sub_ref}'", EXIT_NOT_FOUND)

    exact_rel = [it for it in candidates if _norm_rel(it.get("relative_path")) == norm_target_rel]
    if len(exact_rel) == 1:
        return exact_rel[0]
    if len(exact_rel) > 1:
        raise GaiaCliError(
            f"Ambiguous relative path '{ref_str}' across vaults; prefix with <vault>:/ or use --vault",
            EXIT_VALIDATION,
        )

    # Fallback: match exact title when bare name has no slashes
    if "/" not in norm_target_rel and "\\" not in sub_ref:
        by_title = [it for it in candidates if str(it.get("title") or "").casefold() == norm_target_rel]
        if len(by_title) == 1:
            return by_title[0]
        if len(by_title) > 1:
            ids = ", ".join(str(it["id"]) for it in by_title[:6])
            raise GaiaCliError(
                f"Ambiguous name '{ref_str}' ({len(by_title)} matches: {ids}); use relative path or ID",
                EXIT_VALIDATION,
            )

    raise GaiaCliError(f"Item '{ref_str}' not found", EXIT_NOT_FOUND)


def resolve_item_ids(
    client: GaiaClient,
    raw_refs: list[str],
    *,
    vault_id: int | None = None,
) -> list[int]:
    expanded = expand_ref_args(raw_refs)
    if not expanded:
        raise GaiaCliError("No item IDs or paths provided", EXIT_VALIDATION)
    ids: list[int] = []
    for ref in expanded:
        if ref.isdigit():
            ids.append(int(ref))
        else:
            ids.append(int(resolve_item(client, ref, vault_id=vault_id)["id"]))
    return ids


def resolve_playlist(client: GaiaClient, ref: str) -> dict[str, Any]:
    playlists = client.request("GET", "/playlists/")
    ref_str = str(ref).strip()
    if ref_str.isdigit():
        pid = int(ref_str)
        for pl in playlists:
            if int(pl["id"]) == pid:
                return pl
        raise GaiaCliError(f"Playlist #{pid} not found", EXIT_NOT_FOUND)
    low = ref_str.casefold()
    for pl in playlists:
        if str(pl.get("name") or "").casefold() == low:
            return pl
    raise GaiaCliError(f"Playlist '{ref_str}' not found", EXIT_NOT_FOUND)
