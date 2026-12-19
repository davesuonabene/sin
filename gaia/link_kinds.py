"""Canonical relation kinds, predicates, and direction conventions for GAIA links.

Unified Link Model
------------------
All item-to-item and folder-to-item relationships live in ``item_references``
using one canonical ``relation_kind`` set:

* ``link`` — General directional link (folder membership when ``visible_in_folder=True``
  and ``from_item_id == context_id``, export links with ``role="export"``, or derived
  artifacts with ``role="derived"``).
* ``version`` — Version chain edge: ``from_item_id`` = base/older item,
  ``to_item_id`` = newer version (optional ``revision_label``).
* ``use`` — Project source/asset usage edge (blocking delete/trash).
* ``component`` — Structural component inside a container/project (blocking).
* ``source`` — Explicit upstream source relation (blocking).
* ``supersedes`` — Explicit superseding relation (blocking).

Direction Convention
--------------------
* ``link``: ``from_item_id`` is the origin/container (e.g. Ableton project folder,
  source audio, or curating folder); ``to_item_id`` is the linked item (e.g. exported
  mp3, derived artifact, or aliased member).
* ``version``: ``from_item_id`` is the base/older item; ``to_item_id`` is the newer
  version.

Context Rule
------------
If ``from_item`` is a ``FolderItem`` (folder/project/collection/multitrack/zoom_h4),
``context_id = from_item.id``. Otherwise ``context_id = from_item.parent_id``.
A non-folder item without ``parent_id`` requires an explicit ``context_id``
pointing to a ``FolderItem``.

Non-Blocking Semantics
----------------------
``link`` and ``version`` rows never block deleting or trashing either endpoint;
other kinds (``use``, ``component``, ``source``, ``supersedes``) preserve
deletion/trash blocking when referenced from an external context.
"""

from __future__ import annotations

from typing import Any, Mapping

KIND_LINK = "link"
KIND_VERSION = "version"
KIND_USE = "use"
KIND_COMPONENT = "component"
KIND_SOURCE = "source"
KIND_SUPERSEDES = "supersedes"

LINK_KINDS: frozenset[str] = frozenset(
    {
        KIND_LINK,
        KIND_VERSION,
        KIND_USE,
        KIND_COMPONENT,
        KIND_SOURCE,
        KIND_SUPERSEDES,
    }
)

LEGACY_KIND_MAP: dict[str, str] = {
    "alias": KIND_LINK,
    "derived": KIND_LINK,
}

ALL_ACCEPTED_KINDS: frozenset[str] = LINK_KINDS | frozenset(LEGACY_KIND_MAP.keys())

NON_BLOCKING_KINDS: frozenset[str] = frozenset({KIND_LINK, KIND_VERSION})

ROLE_DERIVED = "derived"
ROLE_EXPORT = "export"
ROLE_MEMBER = "member"
DERIVED_ROLES: frozenset[str] = frozenset({ROLE_DERIVED, ROLE_EXPORT})


def normalize_relation_kind(value: str | None, *, default: str | None = None) -> str:
    """Normalize a relation kind (including legacy 'alias'/'derived') to canonical."""
    raw = (value or "").strip().lower()
    if not raw:
        if default is not None:
            raw = default.strip().lower()
        else:
            raise ValueError("relation_kind cannot be empty")
    canonical = LEGACY_KIND_MAP.get(raw, raw)
    if canonical not in LINK_KINDS:
        supported = ", ".join(sorted(LINK_KINDS))
        raise ValueError(f"Unsupported relation_kind '{value}'. Must be one of: {supported}")
    return canonical


def normalize_kind_and_defaults(
    raw_kind: str | None,
    *,
    visible_in_folder: bool | None = None,
    attributes: Mapping[str, Any] | None = None,
    default_kind: str = KIND_LINK,
) -> tuple[str, bool, dict[str, Any]]:
    """Normalize kind and resolve default visibility & role attributes.

    Defaults:
    - Legacy ``derived`` -> ``("link", False (unless set), {..., "role": "derived"})``.
    - Canonical ``link`` (or legacy ``alias``) -> ``visible_in_folder=True`` unless
      explicitly passed ``False``.
    - Every other canonical kind -> ``visible_in_folder=False``.
    """
    raw_clean = (raw_kind or default_kind).strip().lower()
    canonical = normalize_relation_kind(raw_clean)
    attrs = dict(attributes or {})

    if raw_clean == "derived":
        attrs.setdefault("role", ROLE_DERIVED)
        visible = False if visible_in_folder is None else bool(visible_in_folder)
    elif canonical == KIND_LINK:
        visible = True if visible_in_folder is None else bool(visible_in_folder)
    else:
        visible = False

    return canonical, visible, attrs


def is_visible_membership(ref: Any) -> bool:
    """Return True if an ItemReference represents visible folder membership."""
    if ref is None:
        return False
    raw_kind = getattr(ref, "relation_kind", None)
    try:
        canonical = normalize_relation_kind(raw_kind)
    except ValueError:
        return False
    if (raw_kind or "").strip().lower() == "alias":
        visible = True
    else:
        visible = bool(getattr(ref, "visible_in_folder", False))
    return (
        canonical == KIND_LINK
        and visible
        and getattr(ref, "from_item_id", None) == getattr(ref, "context_id", None)
    )


def is_blocking_kind(kind: str | None) -> bool:
    """Return True if deleting/trashing an endpoint is blocked by this kind."""
    try:
        canonical = normalize_relation_kind(kind)
    except ValueError:
        return True
    return canonical not in NON_BLOCKING_KINDS


def is_derived_link(ref: Any) -> bool:
    """Return True when a reference represents a derived/exported artifact."""
    if ref is None:
        return False
    if isinstance(ref, Mapping):
        raw_kind = ref.get("relation_kind")
        attrs = ref.get("attributes") or {}
    else:
        raw_kind = getattr(ref, "relation_kind", None)
        attrs = getattr(ref, "attributes", None) or {}
    raw_clean = (raw_kind or "").strip().lower()
    if raw_clean == "derived":
        return True
    try:
        canonical = normalize_relation_kind(raw_clean, default=KIND_USE)
    except ValueError:
        return False
    return canonical == KIND_LINK and str(attrs.get("role") or "").strip().lower() in DERIVED_ROLES


def is_non_source_project_ref(ref: Any) -> bool:
    """Return True when a project reference is an output/derived/version/supersedes link."""
    if is_derived_link(ref):
        return True
    raw_kind = ref.get("relation_kind") if isinstance(ref, Mapping) else getattr(ref, "relation_kind", None)
    try:
        canonical = normalize_relation_kind(raw_kind, default=KIND_USE)
    except ValueError:
        return False
    return canonical in {KIND_SUPERSEDES, KIND_VERSION}


def visible_membership_orm_clauses(model_cls: Any) -> tuple[Any, ...]:
    """Return SQLAlchemy filter clauses matching visible folder membership links."""
    return (
        model_cls.relation_kind == KIND_LINK,
        model_cls.visible_in_folder.is_(True),
        model_cls.from_item_id == model_cls.context_id,
    )


def blocking_kind_orm_clause(model_cls: Any) -> Any:
    """Return SQLAlchemy filter clause matching deletion-blocking relation kinds."""
    return ~model_cls.relation_kind.in_(tuple(NON_BLOCKING_KINDS))


def non_blocking_kind_orm_clause(model_cls: Any) -> Any:
    """Return SQLAlchemy filter clause matching non-blocking relation kinds."""
    return model_cls.relation_kind.in_(tuple(NON_BLOCKING_KINDS))


def visible_membership_sql(alias: str = "r") -> str:
    """Return raw SQL predicate for visible folder membership links."""
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}relation_kind = '{KIND_LINK}' "
        f"AND {prefix}visible_in_folder = 1 "
        f"AND {prefix}from_item_id = {prefix}context_id"
    )
