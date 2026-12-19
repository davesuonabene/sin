"""Pure-function matcher proposing links from export files to Ableton source folders."""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

from . import link_kinds

ROLE_SUFFIX_TOKENS: tuple[str, ...] = (
    "b",
    "vox",
    "voc",
    "beat",
    "inst",
    "instrumental",
    "acapella",
    "premix",
    "master",
    "mix",
    "demo",
    "rough",
    "stems",
    "stem",
    "rmx",
    "remix",
    "edit",
    "extended",
    "radio",
)

_COLLAPSE_RE = re.compile(r"[_\-\.\s]+")
_PROJECT_SUFFIX_RE = re.compile(r"\s+project$", re.IGNORECASE)
_VERSION_PAREN_RE = re.compile(r"\s*\(\s*(\d{1,3})\s*\)$")
_VERSION_V_RE = re.compile(r"[\s_\-\.]+v(\d{1,3})$", re.IGNORECASE)
_VERSION_NUM_RE = re.compile(r"[\s_\-\.]+(\d{1,3})$")
_ABLETON_BACKUP_ALS_RE = re.compile(
    r"\[\s*\d{4}[-_]\d{2}[-_]\d{2}[\s_T]+\d{2}[:\-_]?\d{2}(?:[:\-_]?\d{2})?\s*\]",
    re.IGNORECASE,
)
_ROLE_SUFFIX_RE = re.compile(
    r"[\s_\-\.]+(" + "|".join(re.escape(tok) for tok in ROLE_SUFFIX_TOKENS) + r")$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExportItem:
    id: int
    path: str
    title: str = ""


@dataclass(frozen=True)
class SourceCandidate:
    folder_id: int
    folder_path: str
    folder_title: str
    als_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExistingLink:
    from_item_id: int
    to_item_id: int
    kind: str = link_kinds.KIND_LINK
    visible_in_folder: bool = False
    folder_id: int | None = None
    folder_path: str | None = None
    folder_title: str | None = None
    folder_has_als: bool = False


@dataclass(frozen=True)
class ExportLinkProposal:
    status: str  # "unique" | "needs_review" | "ambiguous" | "unmatched" | "already_linked"
    export_id: int
    export_path: str
    export_title: str
    source_folder_id: int | None = None
    source_folder_path: str | None = None
    source_folder_title: str | None = None
    rule: str | None = None
    role: str | None = None
    revision_label: str | None = None
    confidence: float = 0.0
    reason: str = ""
    candidates: tuple[dict[str, object], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "export_id": self.export_id,
            "export_path": self.export_path,
            "export_title": self.export_title,
            "source_folder_id": self.source_folder_id,
            "source_folder_path": self.source_folder_path,
            "source_folder_title": self.source_folder_title,
            "rule": self.rule,
            "role": self.role,
            "revision_label": self.revision_label,
            "confidence": self.confidence,
            "reason": self.reason,
            "candidates": list(self.candidates),
        }


def _strip_diacritics(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def normalize_key(text: str, *, strip_ext: bool = False) -> str:
    """Normalize a filename or folder title for export-to-project matching."""
    val = str(text or "").strip()
    if strip_ext and val:
        val = Path(val).stem
    val = _strip_diacritics(val).casefold()
    val = _COLLAPSE_RE.sub(" ", val).strip()
    return val


def strip_project_suffix(folder_title: str) -> str:
    """Remove a trailing ' Project' suffix (case-insensitive) once."""
    return _PROJECT_SUFFIX_RE.sub("", str(folder_title or "").strip()).strip()


def strip_version_suffix(stem: str) -> tuple[str, str | None]:
    """Strip a trailing version indicator and return (base, revision_label)."""
    text = str(stem or "").strip()
    for regex in (_VERSION_PAREN_RE, _VERSION_V_RE, _VERSION_NUM_RE):
        match = regex.search(text)
        if match:
            base = text[: match.start()].strip()
            if base:
                return base, str(int(match.group(1)))
    return text, None


def strip_role_suffix(stem: str) -> tuple[str, str | None]:
    """Strip a trailing stem/export role token and return (base, role)."""
    text = str(stem or "").strip()
    match = _ROLE_SUFFIX_RE.search(text)
    if match:
        base = text[: match.start()].strip()
        if base:
            return base, match.group(1).lower()
    return text, None


def is_ableton_backup_folder(folder_title: str, folder_path: str = "") -> bool:
    """Return True if the candidate folder is an Ableton 'Backup' subfolder."""
    if str(folder_title or "").strip().casefold() == "backup":
        return True
    parts = [p for p in str(folder_path or "").replace("\\", "/").split("/") if p]
    return bool(parts and parts[-1].strip().casefold() == "backup")


def is_ableton_backup_als(als_name: str) -> bool:
    """Return True if an .als filename matches Ableton's timestamped backup pattern."""
    stem = Path(str(als_name or "")).stem
    return bool(_ABLETON_BACKUP_ALS_RE.search(stem))


def _is_inside_folder(candidate_path: str, exports_folder_path: str | None) -> bool:
    if not candidate_path or not exports_folder_path:
        return False
    c_norm = os.path.normcase(os.path.abspath(str(Path(candidate_path).resolve(strict=False))))
    e_norm = os.path.normcase(os.path.abspath(str(Path(exports_folder_path).resolve(strict=False))))
    try:
        return os.path.commonpath([c_norm, e_norm]) == e_norm
    except ValueError:
        return False


def is_weak_key(normalized_key: str) -> bool:
    """Return True if a normalized matched key has <3 alnum chars, is purely numeric, or symbols+digits only."""
    alnum = "".join(ch for ch in str(normalized_key or "") if ch.isalnum())
    if len(alnum) < 3:
        return True
    if alnum.isdigit() or not any(ch.isalpha() for ch in alnum):
        return True
    return False


def _lookup(
    key_raw: str,
    folder_index: dict[str, set[int]],
    als_index: dict[str, set[int]],
) -> tuple[set[int], bool, str]:
    """Lookup normalized key in folder index first, then .als index."""
    norm = normalize_key(key_raw)
    if not norm:
        return set(), False, ""
    folder_hits = folder_index.get(norm)
    if folder_hits:
        return set(folder_hits), False, norm
    als_hits = als_index.get(norm)
    if als_hits:
        return set(als_hits), True, norm
    return set(), False, norm


def _resolve_match_confidence_and_reason(
    rule: str | None,
    from_als: bool,
    als_differs: bool,
) -> tuple[float, str]:
    if rule == "exact":
        return 1.0, "exact folder title"
    if rule == "als-name":
        if als_differs:
            return 0.75, "als name differs from folder title"
        return 0.95, "exact als name"
    if rule == "version":
        if als_differs:
            return 0.70, "als name differs from folder title (version stripped)"
        if from_als:
            return 0.88, "als name after stripping version"
        return 0.90, "folder title after stripping version"
    if rule == "suffix":
        if als_differs:
            return 0.68, "als name differs from folder title (role suffix stripped)"
        if from_als:
            return 0.83, "als name after stripping role suffix"
        return 0.85, "folder title after stripping role suffix"
    if rule == "suffix+version":
        if als_differs:
            return 0.65, "als name differs from folder title (role suffix and version stripped)"
        if from_als:
            return 0.78, "als name after stripping role suffix and version"
        return 0.80, "folder title after stripping role suffix and version"
    return 0.0, ""


def propose_export_links(
    exports: Sequence[ExportItem],
    candidates: Sequence[SourceCandidate],
    existing_links: Iterable[ExistingLink] = (),
    *,
    exports_folder_id: int | None = None,
    exports_folder_path: str | None = None,
) -> list[ExportLinkProposal]:
    """Match export files to candidate Ableton source folders using deterministic rules."""
    filtered_candidates: dict[int, SourceCandidate] = {}
    for cand in candidates:
        if exports_folder_id is not None and cand.folder_id == exports_folder_id:
            continue
        if _is_inside_folder(cand.folder_path, exports_folder_path):
            continue
        if is_ableton_backup_folder(cand.folder_title, cand.folder_path):
            continue
        non_backup_als = tuple(a for a in cand.als_names if not is_ableton_backup_als(a))
        if cand.als_names and not non_backup_als:
            continue
        filtered_candidates[cand.folder_id] = SourceCandidate(
            folder_id=cand.folder_id,
            folder_path=cand.folder_path,
            folder_title=cand.folder_title,
            als_names=non_backup_als,
        )

    folder_index: dict[str, set[int]] = {}
    als_index: dict[str, set[int]] = {}
    for cand in filtered_candidates.values():
        fkey = normalize_key(strip_project_suffix(cand.folder_title))
        if fkey:
            folder_index.setdefault(fkey, set()).add(cand.folder_id)
        for als in cand.als_names:
            akey = normalize_key(als, strip_ext=True)
            if akey:
                als_index.setdefault(akey, set()).add(cand.folder_id)

    export_id_set = {int(exp.id) for exp in exports}
    already_linked_by_export: dict[int, tuple[int, str | None, str | None]] = {}
    visible_als_linked_by_export: dict[int, tuple[int, str | None, str | None]] = {}
    for link in existing_links:
        try:
            canon = link_kinds.normalize_relation_kind(link.kind)
        except ValueError:
            continue
        if canon not in link_kinds.NON_BLOCKING_KINDS:
            continue
        from_id = int(link.from_item_id)
        to_id = int(link.to_item_id)
        if from_id in filtered_candidates and to_id in export_id_set:
            cand = filtered_candidates[from_id]
            already_linked_by_export.setdefault(
                to_id, (cand.folder_id, cand.folder_path, cand.folder_title)
            )
        elif to_id in filtered_candidates and from_id in export_id_set:
            cand = filtered_candidates[to_id]
            already_linked_by_export.setdefault(
                from_id, (cand.folder_id, cand.folder_path, cand.folder_title)
            )
        elif (
            canon == link_kinds.KIND_LINK
            and link.visible_in_folder
            and link.folder_has_als
            and to_id in export_id_set
        ):
            fid = int(link.folder_id) if link.folder_id is not None else from_id
            if exports_folder_id is None or fid != int(exports_folder_id):
                visible_als_linked_by_export.setdefault(
                    to_id, (fid, link.folder_path, link.folder_title)
                )

    for exp_id, info in visible_als_linked_by_export.items():
        already_linked_by_export.setdefault(exp_id, info)

    proposals: list[ExportLinkProposal] = []
    for export in exports:
        raw_stem = Path(export.path).stem if export.path else ""
        if not raw_stem:
            raw_stem = export.title or ""
        export_title = export.title or Path(export.path).name

        existing_hit = already_linked_by_export.get(int(export.id))
        if existing_hit is not None:
            ex_fid, ex_fpath, ex_ftitle = existing_hit
            proposals.append(
                ExportLinkProposal(
                    status="already_linked",
                    export_id=export.id,
                    export_path=export.path,
                    export_title=export_title,
                    source_folder_id=ex_fid,
                    source_folder_path=ex_fpath,
                    source_folder_title=ex_ftitle,
                    rule="existing",
                    confidence=1.0,
                    reason="already linked to project folder",
                )
            )
            continue

        matched_ids: set[int] = set()
        rule: str | None = None
        role: str | None = None
        revision: str | None = None
        confidence = 0.0
        matched_key = ""
        from_als = False

        # 1. Exact folder title match
        raw_norm = normalize_key(raw_stem)
        if raw_norm and folder_index.get(raw_norm):
            matched_ids = set(folder_index[raw_norm])
            rule = "exact"
            matched_key = raw_norm
            from_als = False
            confidence = 1.0
        # 2. Exact .als filename match
        elif raw_norm and als_index.get(raw_norm):
            matched_ids = set(als_index[raw_norm])
            rule = "als-name"
            matched_key = raw_norm
            from_als = True
            confidence = 0.95
        else:
            # 3. Trailing version number stripped
            ver_base, ver_rev = strip_version_suffix(raw_stem)
            if ver_rev is not None:
                hits, hit_als, norm_key = _lookup(ver_base, folder_index, als_index)
                if hits:
                    matched_ids = hits
                    rule = "version"
                    revision = ver_rev
                    matched_key = norm_key
                    from_als = hit_als
                    confidence = 0.88 if hit_als else 0.90

            # 4. Trailing stem/role suffix stripped
            if not matched_ids:
                role_base, role_tok = strip_role_suffix(raw_stem)
                if role_tok is not None:
                    hits, hit_als, norm_key = _lookup(role_base, folder_index, als_index)
                    if hits:
                        matched_ids = hits
                        rule = "suffix"
                        role = role_tok
                        matched_key = norm_key
                        from_als = hit_als
                        confidence = 0.83 if hit_als else 0.85

            # 5. Combined suffix + version (both orders: name_vox_2 and name_2_vox)
            if not matched_ids:
                attempts: list[tuple[str, str | None, str | None]] = []
                if ver_rev is not None:
                    b1, r1 = strip_role_suffix(ver_base)
                    if r1 is not None:
                        attempts.append((b1, r1, ver_rev))
                role_base2, role_tok2 = strip_role_suffix(raw_stem)
                if role_tok2 is not None:
                    b2, v2 = strip_version_suffix(role_base2)
                    if v2 is not None:
                        attempts.append((b2, role_tok2, v2))
                for base_cand, r_tok, v_tok in attempts:
                    hits, hit_als, norm_key = _lookup(base_cand, folder_index, als_index)
                    if hits:
                        matched_ids = hits
                        rule = "suffix+version"
                        role = r_tok
                        revision = v_tok
                        matched_key = norm_key
                        from_als = hit_als
                        confidence = 0.78 if hit_als else 0.80
                        break

        if not matched_ids:
            proposals.append(
                ExportLinkProposal(
                    status="unmatched",
                    export_id=export.id,
                    export_path=export.path,
                    export_title=export_title,
                    reason="no matching project folder",
                )
            )
            continue

        weak = is_weak_key(matched_key)

        def _als_differs(cand: SourceCandidate) -> bool:
            return normalize_key(strip_project_suffix(cand.folder_title)) != matched_key

        ordered_cands = sorted(
            (filtered_candidates[fid] for fid in matched_ids),
            key=lambda c: (c.folder_title.casefold(), c.folder_id),
        )
        if len(ordered_cands) > 1:
            all_als_differ = from_als and all(_als_differs(c) for c in ordered_cands)
            ambig_conf, _ = _resolve_match_confidence_and_reason(rule, from_als, all_als_differ)
            if weak:
                ambig_conf = min(ambig_conf, 0.4)
                ambig_reason = "multiple matching folders (weak_key)"
            else:
                ambig_reason = "multiple matching folders"
            proposals.append(
                ExportLinkProposal(
                    status="ambiguous",
                    export_id=export.id,
                    export_path=export.path,
                    export_title=export_title,
                    rule=rule,
                    role=role,
                    revision_label=revision,
                    confidence=ambig_conf,
                    reason=ambig_reason,
                    candidates=tuple(
                        {
                            "folder_id": c.folder_id,
                            "folder_path": c.folder_path,
                            "folder_title": c.folder_title,
                        }
                        for c in ordered_cands
                    ),
                )
            )
            continue

        chosen = ordered_cands[0]
        als_differs = from_als and _als_differs(chosen)
        confidence, reason = _resolve_match_confidence_and_reason(rule, from_als, als_differs)
        if weak:
            proposals.append(
                ExportLinkProposal(
                    status="needs_review",
                    export_id=export.id,
                    export_path=export.path,
                    export_title=export_title,
                    source_folder_id=chosen.folder_id,
                    source_folder_path=chosen.folder_path,
                    source_folder_title=chosen.folder_title,
                    rule=rule,
                    role=role,
                    revision_label=revision,
                    confidence=min(confidence, 0.4),
                    reason="weak_key",
                )
            )
            continue

        proposals.append(
            ExportLinkProposal(
                status="unique",
                export_id=export.id,
                export_path=export.path,
                export_title=export_title,
                source_folder_id=chosen.folder_id,
                source_folder_path=chosen.folder_path,
                source_folder_title=chosen.folder_title,
                rule=rule,
                role=role,
                revision_label=revision,
                confidence=confidence,
                reason=reason,
            )
        )

    return proposals
