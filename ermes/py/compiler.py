"""ERMES Headless Compiler & Interop Bridge.

Translates between canonical 'sin-graph' documents, LiteGraph workspace presets,
and compiled AudioNodeModel trees for the Python audio engine.
Provides deterministic auto-layout so CLI/agent presets without coordinates
render cleanly and beautifully in the browser canvas.
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple, Set, Union
from ermes.py.schemas import AudioNodeModel, FxModuleModel, NodeSlotModel
from core.playlist_resolver import (
    extract_pool_source,
    resolve_graph_playlist_sources,
    validate_playlist_source_errors,
)
from ermes.py.slot_language import (
    evaluate_numeric_field_operator,
    has_region_selector,
    hash_seed,
    is_field_operator_expression,
    mulberry32,
    normalize_numeric_seed,
    resolve_cycle_seeds,
    resolve_modifier_slot_seeds,
    resolve_region_breakpoints,
    resolve_section_slot,
    resolve_step_slots,
    validate_field_operator_expression,
    wrap_slot_index,
)


def parse_musical_key(value: str) -> Optional[Tuple[int, Optional[str]]]:
    """Parse a key string like 'Dm', 'C#min', 'F', 'Eb' into (pitch_class, mode)."""
    if not value or not isinstance(value, str):
        return None
    val = value.strip().replace("♯", "#").replace("♭", "b")
    m = re.match(r"^([A-Ga-g])([#b]?)(?:[\s_-]*(maj(?:or)?|min(?:or)?|m))?$", val, re.IGNORECASE)
    if not m:
        return None
    natural = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
    letter = m.group(1).upper()
    acc = 1 if m.group(2) == "#" else (-1 if m.group(2) == "b" else 0)
    pitch_class = (natural.get(letter, 0) + acc + 12) % 12
    suffix = (m.group(3) or "").lower()
    mode = "minor" if (suffix == "m" or suffix.startswith("min")) else ("major" if suffix.startswith("maj") else None)
    return pitch_class, mode


def calculate_key_match_transpose(source_key: str, lead_key: str, algorithm: str = "nearest") -> float:
    """Calculate transposition semitones matching SampleNode.calculateKeyMatch in frontend."""
    src = parse_musical_key(source_key)
    lead = parse_musical_key(lead_key)
    if not src or not lead:
        return 0.0
    src_pitch, src_mode = src
    lead_pitch, lead_mode = lead
    target_pitch = lead_pitch
    if src_mode and lead_mode and src_mode != lead_mode:
        target_pitch = (lead_pitch + 3) % 12 if lead_mode == "minor" else (lead_pitch + 9) % 12
    upward = (target_pitch - src_pitch + 12) % 12
    algo = (algorithm or "nearest").lower().strip()
    if algo == "higher":
        transpose = upward
    elif algo == "lower":
        transpose = 0 if upward == 0 else upward - 12
    else:
        transpose = upward - 12 if upward > 6 else upward
    return float(transpose)


DEFAULT_NODE_NAMES = {
    "sample": "Sample",
    "sequence": "Sequence",
    "arrangement": "Arrangement",
    "track": "Track",
    "null": "Null",
    "preamp_denoise": "Preamp De-Noise",
    "voice_isolator": "Voice Isolator",
    "asset_filter": "Asset Pool",
    "modulator": "Modulator",
    "random": "Random",
    "disabled": "Disabled Node",
}

LITE_GRAPH_TYPE_MAP = {
    "sample": "Audio/Sample",
    "sequence": "Audio/Sequence",
    "arrangement": "Audio/Arrangement",
    "track": "Audio/Track",
    "null": "Audio/Null",
    "preamp_denoise": "Audio/PreampDenoise",
    "voice_isolator": "Audio/VoiceIsolator",
    "asset_filter": "Audio/AssetFilter",
    "modulator": "Audio/Modulator",
    "random": "Audio/Random",
    "disabled": "Audio/Disabled",
}

REVERSE_LITE_GRAPH_TYPE_MAP = {v: k for k, v in LITE_GRAPH_TYPE_MAP.items()}


def _valid_position_pair(pos: Any) -> Optional[Tuple[int, int]]:
    if not isinstance(pos, (list, tuple)) or len(pos) < 2:
        return None
    try:
        x = float(pos[0])
        y = float(pos[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    return int(round(x)), int(round(y))


def compute_auto_layout_positions(doc: Dict[str, Any]) -> Dict[str, Tuple[int, int]]:
    """Compute non-overlapping 2D layout coordinates for a canonical sin-graph."""
    nodes = doc.get("nodes", [])
    connections = doc.get("connections", [])
    attachments = doc.get("attachments", [])

    positions: Dict[str, Tuple[int, int]] = {}
    all_have_positions = True
    for node in nodes:
        nid = node.get("id")
        if not nid:
            continue
        explicit = _valid_position_pair(node.get("position"))
        if explicit is not None:
            positions[nid] = explicit
        else:
            all_have_positions = False
    if all_have_positions:
        return positions

    modifier_to_owner: Dict[str, str] = {}
    owner_to_modifiers: Dict[str, List[str]] = {}
    for att in attachments:
        owner = att.get("owner")
        modifier = att.get("modifier")
        if owner and modifier:
            modifier_to_owner[modifier] = owner
            owner_to_modifiers.setdefault(owner, []).append(modifier)

    incoming: Dict[str, List[str]] = {}
    outgoing: Dict[str, List[str]] = {}
    for conn in connections:
        c_from = conn.get("from")
        c_to = conn.get("to")
        if c_from and c_to:
            incoming.setdefault(c_to, []).append(c_from)
            outgoing.setdefault(c_from, []).append(c_to)

    audio_nodes = [n for n in nodes if n.get("id") not in modifier_to_owner]
    source_nodes = [n for n in audio_nodes if not incoming.get(n.get("id"))]

    row_spacing = 160
    start_y = 120
    col_spacing = 280
    source_x = 320

    node_y: Dict[str, int] = {}
    for row_idx, src in enumerate(source_nodes):
        node_y[src["id"]] = start_y + row_idx * row_spacing

    node_col: Dict[str, int] = {src["id"]: 1 for src in source_nodes}

    # Iterative column propagation based on signal flow
    changed = True
    iteration = 0
    while changed and iteration < 20:
        changed = False
        iteration += 1
        for conn in connections:
            c_from = conn.get("from")
            c_to = conn.get("to")
            from_col = node_col.get(c_from, 1)
            current_to_col = node_col.get(c_to, 1)
            if from_col + 1 > current_to_col:
                node_col[c_to] = from_col + 1
                changed = True

    output_id = doc.get("output")
    max_col = max(node_col.values()) if node_col else 1
    if output_id and output_id in node_col:
        node_col[output_id] = max(max_col, node_col[output_id])

    # Position unassigned audio nodes by averaging incoming Y
    remaining_nodes = [n for n in audio_nodes if n.get("id") not in node_y]
    remaining_nodes.sort(key=lambda n: node_col.get(n.get("id"), 0))
    for node in remaining_nodes:
        nid = node["id"]
        inc = incoming.get(nid, [])
        known_ys = [node_y[i] for i in inc if i in node_y]
        if known_ys:
            node_y[nid] = int(sum(known_ys) / len(known_ys))
        else:
            node_y[nid] = start_y + len(node_y) * row_spacing

    for node in audio_nodes:
        nid = node["id"]
        if nid in positions:
            continue
        col = node_col.get(nid, 1)
        x = source_x + (col - 1) * col_spacing
        y = node_y.get(nid, start_y)
        positions[nid] = (x, y)

    # Place modifiers to the left of their owners
    for modifier_id, owner_id in modifier_to_owner.items():
        if modifier_id in positions:
            continue
        owner_pos = positions.get(owner_id, (source_x, start_y))
        modifiers = owner_to_modifiers.get(owner_id, [modifier_id])
        mod_idx = modifiers.index(modifier_id) if modifier_id in modifiers else 0
        x = owner_pos[0] - 220
        y = owner_pos[1] + (mod_idx * 90)
        positions[modifier_id] = (x, y)

    # Any remaining orphan nodes
    for node in nodes:
        nid = node["id"]
        if nid not in positions:
            positions[nid] = (source_x, start_y + len(positions) * row_spacing)

    return positions


def validate_graph(doc: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validate canonical sin-graph document syntax and topology."""
    errors: List[str] = []
    if not isinstance(doc, dict):
        return False, ["Document must be a JSON object."]

    if doc.get("format") != "sin-graph":
        errors.append("Invalid format: document must specify 'format': 'sin-graph'.")

    settings = doc.get("settings")
    if not isinstance(settings, dict):
        errors.append("Missing or invalid 'settings' object.")
    else:
        bpm = settings.get("bpm")
        if bpm is None or not (20 <= float(bpm) <= 400):
            errors.append(f"Invalid BPM setting: {bpm}")

    nodes = doc.get("nodes", [])
    if not isinstance(nodes, list) or not nodes:
        errors.append("Document must contain at least one node in 'nodes'.")

    node_ids: Set[str] = set()
    node_by_id: Dict[str, Dict[str, Any]] = {}
    for node in nodes:
        nid = node.get("id")
        if not nid:
            errors.append("All nodes must have an 'id'.")
            continue
        if nid in node_ids:
            errors.append(f"Duplicate node id: '{nid}'.")
        node_ids.add(nid)
        node_by_id[nid] = node

    output_id = doc.get("output")
    if not output_id:
        errors.append("Document missing 'output' node specification.")
    elif output_id not in node_ids:
        errors.append(f"Output node '{output_id}' not found in 'nodes'.")

    connections = doc.get("connections", [])
    incoming_counts: Dict[str, int] = {}
    for conn in connections:
        c_from = conn.get("from")
        c_to = conn.get("to")
        if not c_from or c_from not in node_ids:
            errors.append(f"Connection from non-existent node: '{c_from}'.")
        if not c_to or c_to not in node_ids:
            errors.append(f"Connection to non-existent node: '{c_to}'.")
        if c_to and c_to in node_ids:
            incoming_counts[c_to] = incoming_counts.get(c_to, 0) + 1

    for nid, cnt in incoming_counts.items():
        if cnt > 1 and node_by_id.get(nid, {}).get("type") == "null":
            errors.append(f"Null node '{nid}' accepts at most 1 incoming audio connection.")

    # Cycle detection on audio connections
    adj: Dict[str, List[str]] = {nid: [] for nid in node_ids}
    for conn in connections:
        if conn.get("from") in adj and conn.get("to") in node_ids:
            adj[conn["from"]].append(conn["to"])

    visited: Set[str] = set()
    rec_stack: Set[str] = set()

    def has_cycle(curr: str) -> bool:
        visited.add(curr)
        rec_stack.add(curr)
        for neighbor in adj.get(curr, []):
            if neighbor not in visited:
                if has_cycle(neighbor):
                    return True
            elif neighbor in rec_stack:
                return True
        rec_stack.remove(curr)
        return False

    for nid in node_ids:
        if nid not in visited:
            if has_cycle(nid):
                errors.append(f"Audio connection cycle detected involving node '{nid}'.")
                break

    raw_bpm = settings.get("bpm") if isinstance(settings, dict) else None
    try:
        has_tempo = (
            isinstance(settings, dict)
            and settings.get("has_tempo") is not False
            and raw_bpm is not None
            and math.isfinite(float(raw_bpm))
            and float(raw_bpm) > 0.0
        )
    except (TypeError, ValueError):
        has_tempo = False

    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        ntype = str(node.get("type") or "track").lower()
        src = extract_pool_source(node)
        if src is not None:
            errors.extend(validate_playlist_source_errors(src, node_label=str(nid or "?")))
        if nid and ntype in AUDIO_NODE_TYPES:
            _validate_and_clean_node_props(
                ntype,
                node.get("properties") or {},
                str(nid),
                collect_errors=errors,
                has_tempo=has_tempo,
            )

    return len(errors) == 0, errors


def validate_workspace_graph(doc: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validate a LiteGraph workspace preset's structure and any playlist-backed pool sources."""
    errors: List[str] = []
    if not isinstance(doc, dict):
        return False, ["Document must be a JSON object."]
    graph = doc.get("graph") if isinstance(doc.get("graph"), dict) else None
    if graph is None:
        return False, ["Workspace preset missing 'graph' object."]
    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return False, ["Workspace preset must contain at least one node in 'graph.nodes'."]
    for node in nodes:
        if not isinstance(node, dict):
            errors.append("All nodes in 'graph.nodes' must be objects.")
            continue
        src = extract_pool_source(node)
        if src is not None:
            label = str(node.get("properties", {}).get("canonical_id") or node.get("id") or "?")
            errors.extend(validate_playlist_source_errors(src, node_label=label))
    return len(errors) == 0, errors


# Node types whose properties are compiled into AudioNodeModel fields.
AUDIO_NODE_TYPES = frozenset({"sample", "sequence", "arrangement", "track", "null", "preamp_denoise", "voice_isolator"})
PROCESSOR_NODE_TYPES = frozenset({"preamp_denoise", "voice_isolator"})

from importlib import resources as _importlib_resources

_FIELD_OP_SPEC_RAW: Dict[str, Any] = json.loads(
    _importlib_resources.files("ermes").joinpath("field_operator_spec.json").read_text(encoding="utf-8")
)
# Only entries describing a node type (with `numeric_operators`) feed the per-type tables;
# other top-level keys (e.g. `region_selector`) are shared metadata.
_FIELD_OP_SPEC: Dict[str, Dict[str, List[str]]] = {
    nt: spec for nt, spec in _FIELD_OP_SPEC_RAW.items()
    if isinstance(spec, dict) and "numeric_operators" in spec
}
SUPPORTED_FIELD_OPERATORS_BY_TYPE: Dict[str, frozenset[str]] = {
    nt: frozenset(spec["numeric_operators"] + spec["string_operators"])
    for nt, spec in _FIELD_OP_SPEC.items()
}
NUMERIC_OPERATOR_FIELDS = frozenset(
    k for spec in _FIELD_OP_SPEC.values() for k in spec["numeric_operators"]
)
_NODE_NUMERIC_PROPS_BY_TYPE: Dict[str, Tuple[str, ...]] = {
    nt: tuple(spec["numeric_operators"]) for nt, spec in _FIELD_OP_SPEC.items()
}
_SLOT_NUMERIC_PROPS_BY_TYPE: Dict[str, Tuple[str, ...]] = {
    nt: tuple(spec["slot_numeric_props"]) for nt, spec in _FIELD_OP_SPEC.items()
}


def _parse_float_prop(
    value: Any,
    prop_name: str,
    default: float,
    *,
    node_label: str,
    operator_capable: bool = False,
) -> float:
    if value is None:
        return default
    if not isinstance(value, bool):
        try:
            num = float(value)
            if math.isfinite(num):
                return num
        except (TypeError, ValueError):
            if operator_capable and isinstance(value, str) and is_field_operator_expression(value):
                raise ValueError(
                    f"Node '{node_label}': numeric property '{prop_name}' does not accept Field Operator string {value!r}. "
                    f"Hint: keep a numeric fallback in '{prop_name}' and put the expression in properties.field_operators['{prop_name}']."
                )
    raise ValueError(f"Node '{node_label}': property '{prop_name}' must be a finite number (got {value!r}).")


def _parse_chain_field_key(key: str) -> Optional[Tuple[str, str]]:
    if not key.startswith("chain."):
        return None
    parts = key.split(".", 2)
    return (parts[1], parts[2]) if len(parts) == 3 and parts[1] and parts[2] else None


def _classify_bus_gain_module(mod: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return 'pre_gain' | 'volume' | 'post_gain' if `mod` is a bus gain stage, else None."""
    if not isinstance(mod, dict):
        return None
    mod_id = str(mod.get("id") or "").strip().lower()
    mod_name = str(mod.get("name") or "").strip().lower()
    mod_type = str(mod.get("type") or "").strip().lower()
    if mod_id == "mute" or mod_type != "gain":
        return None
    if mod_id == "pre" or mod_id.startswith("pre_gain") or (bool(mod.get("fixed")) and mod_name == "pre gain"):
        return "pre_gain"
    if mod_id == "fader":
        return "volume"
    if mod_id == "post" or mod_id.startswith("post_gain") or (bool(mod.get("fixed")) and mod_name == "post gain") or bool(mod.get("fixed")):
        return "post_gain"
    return None


def _is_region_allowed_chain_target(mod: Optional[Dict[str, Any]], param_key: str) -> bool:
    """True iff `chain.<mod>.<param_key>` targets a bus gain param (`gain_db` or `gain`)."""
    return _classify_bus_gain_module(mod) is not None and param_key in ("gain_db", "gain")


def _probe_audio_duration_sec(filepath: Optional[str]) -> Optional[float]:
    if not filepath:
        return None
    p = Path(str(filepath))
    if not p.is_file():
        return None
    try:
        from core import virtual_cut
        if virtual_cut.is_virtual_cut_path(str(p)):
            meta = virtual_cut.cut_metadata(str(p))
            dur = float(meta.get("duration_seconds") or 0.0)
            return dur if dur > 0.0 else None
    except Exception:
        pass
    try:
        import soundfile as sf
        info = sf.info(str(p))
        if info.samplerate > 0 and info.frames > 0:
            return float(info.frames) / float(info.samplerate)
    except Exception:
        pass
    return None


def resolve_node_cut_window(
    node_props: Dict[str, Any],
    upstream_sample_props: Optional[List[Dict[str, Any]]] = None,
    bpm: Optional[float] = None,
    *,
    snapshot_meta: Optional[Dict[str, Any]] = None,
    total_bars: Optional[float] = None,
) -> Tuple[float, Optional[float], float, float]:
    """Return `(cut_start_sec, cut_end_sec, clip_crop_start_sec, eff_rate)` for a node's active cut window."""
    src_props = node_props
    if upstream_sample_props:
        if not src_props.get("filepath") and src_props.get("crop_start") is None and src_props.get("crop_end") is None:
            src_props = upstream_sample_props[0]
        elif upstream_sample_props[0].get("filepath") and not src_props.get("filepath"):
            src_props = upstream_sample_props[0]

    raw_cs = src_props.get("crop_start")
    raw_ce = src_props.get("crop_end")
    cs = max(0.0, min(1.0, float(raw_cs))) if raw_cs is not None else 0.0
    ce = max(cs, min(1.0, float(raw_ce))) if raw_ce is not None else 1.0

    dur_sec: Optional[float] = None
    raw_dur = src_props.get("duration_seconds")
    if raw_dur is not None:
        try:
            d = float(raw_dur)
            if math.isfinite(d) and d > 0.0:
                dur_sec = d
        except (TypeError, ValueError):
            pass
    if dur_sec is None:
        dur_sec = _probe_audio_duration_sec(src_props.get("filepath"))

    clip_crop_start_sec = cs * dur_sec if dur_sec is not None else 0.0
    clip_crop_end_sec: Optional[float] = ce * dur_sec if dur_sec is not None else None

    cut_start_sec = clip_crop_start_sec
    cut_end_sec = clip_crop_end_sec
    has_clip_crop = (dur_sec is not None) and (cs > 0.0 or ce < 1.0)

    if isinstance(snapshot_meta, dict) and not has_clip_crop:
        sm_cs = snapshot_meta.get("crop_start")
        sm_ce = snapshot_meta.get("crop_end")
        sm_start = snapshot_meta.get("start_sec")
        sm_end = snapshot_meta.get("end_sec")
        used_crop_start = False
        used_crop_end = False
        if dur_sec is not None and sm_cs is not None:
            try:
                cut_start_sec = max(0.0, min(1.0, float(sm_cs))) * dur_sec
                used_crop_start = True
            except (TypeError, ValueError):
                pass
        if dur_sec is not None and sm_ce is not None:
            try:
                cut_end_sec = max(0.0, min(1.0, float(sm_ce))) * dur_sec
                used_crop_end = True
            except (TypeError, ValueError):
                pass
        if not used_crop_start and sm_start is not None:
            try:
                v = float(sm_start)
                if math.isfinite(v) and v >= 0.0:
                    cut_start_sec = v
            except (TypeError, ValueError):
                pass
        if not used_crop_end and sm_end is not None:
            try:
                v = float(sm_end)
                if math.isfinite(v) and v >= cut_start_sec:
                    cut_end_sec = v
            except (TypeError, ValueError):
                pass

    if cut_end_sec is None and total_bars is not None and total_bars > 0.0 and bpm is not None and bpm > 0.0:
        cut_end_sec = cut_start_sec + float(total_bars) * 4.0 * (60.0 / float(bpm))

    return cut_start_sec, cut_end_sec, clip_crop_start_sec, 1.0


def _validate_operator_dict(
    raw_ops: Any,
    ntype: str,
    chain_by_id: Dict[str, Dict[str, Any]],
    node_label: str,
    emit: Any,
    *,
    has_tempo: bool = True,
) -> Optional[Dict[str, str]]:
    if raw_ops is None or (isinstance(raw_ops, dict) and not raw_ops):
        return None
    if not isinstance(raw_ops, dict):
        emit(f"Node '{node_label}': 'field_operators' must be an object mapping field names to expression strings.")
        return None
    allowed = SUPPORTED_FIELD_OPERATORS_BY_TYPE.get(ntype, frozenset())
    allowed_hint = ", ".join(sorted(allowed)) if allowed else "chain.<module_id>.<param>"
    cleaned: Dict[str, str] = {}
    for k, v in raw_ops.items():
        op_key = str(k).strip()
        if not isinstance(v, str) or not v.strip():
            emit(f"Node '{node_label}': field_operators['{op_key}'] must be a non-empty string.")
            continue
        chain_ref = _parse_chain_field_key(op_key)
        allow_regions = False
        if chain_ref is not None:
            mod = chain_by_id.get(chain_ref[0])
            if mod is None:
                emit(f"Node '{node_label}': field_operators['{op_key}'] references unknown chain module '{chain_ref[0]}'.")
                continue
            kind = "numeric"
            allow_regions = _is_region_allowed_chain_target(mod, chain_ref[1])
        elif op_key in allowed:
            kind = "pool" if op_key == "pool_query" else ("slot" if op_key == "sample_slot" else "numeric")
        else:
            emit(
                f"Node '{node_label}': unsupported field_operators key '{op_key}' for node type '{ntype}'. "
                f"Hint: supported keys are {allowed_hint}."
            )
            continue
        err = validate_field_operator_expression(v, kind, allow_regions=allow_regions, has_tempo=has_tempo)
        if err:
            emit(f"Node '{node_label}': field_operators['{op_key}']: {err}")
        else:
            cleaned[op_key] = v.strip()
    return cleaned or None


_STRING_CHAIN_PARAMS = frozenset({"ir_id", "ir_path", "ir_name"})


def validate_chain_param_value(
    mod_type: str,
    mod_id: str,
    param_key: str,
    value: Any,
    *,
    node_label: str,
) -> Optional[str]:
    """Validate a single `chain.<mod_id>.params.<param_key>` value; return error string or None."""
    if value is None:
        return None
    from core.render_plan import PROCESSOR_MANIFEST

    spec = PROCESSOR_MANIFEST.get(str(mod_type or "").strip().lower())
    param_def = None
    if isinstance(spec, dict):
        for pdef in spec.get("params") or []:
            if str(pdef.get("key") or "") == param_key:
                param_def = pdef
                break

    is_known_numeric = param_def is not None or param_key in ("gain", "gain_db")
    allow_bool = bool(param_def is not None and str(param_def.get("kind") or "").lower() == "bool")

    if is_known_numeric:
        if isinstance(value, bool):
            if allow_bool:
                return None
            return (
                f"Node '{node_label}': chain.{mod_id}.params.{param_key} must be a finite number "
                f"(got {value!r})."
            )
        if isinstance(value, (int, float)):
            if math.isfinite(float(value)):
                return None
            return (
                f"Node '{node_label}': chain.{mod_id}.params.{param_key} must be a finite number "
                f"(got {value!r})."
            )
        if isinstance(value, str):
            stripped = value.strip()
            try:
                num = float(stripped)
                if math.isfinite(num):
                    return None
            except (TypeError, ValueError):
                if has_region_selector(stripped) or is_field_operator_expression(stripped):
                    return (
                        f"Node '{node_label}': chain.{mod_id}.params.{param_key} does not accept expression "
                        f"string {value!r}. Hint: keep a numeric fallback in "
                        f"'chain.{mod_id}.params.{param_key}' and move the expression to "
                        f"'field_operators.chain.{mod_id}.{param_key}'."
                    )
            return (
                f"Node '{node_label}': chain.{mod_id}.params.{param_key} must be a finite number "
                f"(got {value!r})."
            )
        return (
            f"Node '{node_label}': chain.{mod_id}.params.{param_key} must be a finite number "
            f"(got {value!r})."
        )

    if (
        param_key not in _STRING_CHAIN_PARAMS
        and isinstance(value, str)
        and (has_region_selector(value) or is_field_operator_expression(value))
    ):
        return (
            f"Node '{node_label}': chain.{mod_id}.params.{param_key} does not accept expression "
            f"string {value!r}. Hint: keep a numeric fallback in "
            f"'chain.{mod_id}.params.{param_key}' and move the expression to "
            f"'field_operators.chain.{mod_id}.{param_key}'."
        )
    return None


def _validate_and_clean_node_props(
    ntype: str,
    props: Dict[str, Any],
    node_label: str,
    *,
    collect_errors: Optional[List[str]] = None,
    has_tempo: bool = True,
) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
    def emit(msg: str) -> None:
        if collect_errors is not None:
            collect_errors.append(msg)
        else:
            raise ValueError(msg)

    raw_chain = props.get("chain") or []
    for mod in raw_chain:
        if not isinstance(mod, dict):
            continue
        mod_id = str(mod.get("id") or "")
        mod_type = str(mod.get("type") or "")
        mod_params = mod.get("params")
        if isinstance(mod_params, dict):
            for p_key, p_val in mod_params.items():
                err = validate_chain_param_value(
                    mod_type, mod_id, str(p_key), p_val, node_label=node_label
                )
                if err:
                    emit(err)

    chain_by_id = {
        str(m.get("id")): m for m in raw_chain
        if isinstance(m, dict) and m.get("id") is not None
    }

    def _check_scope(mapping: Dict[str, Any], num_props: Tuple[str, ...], label: str) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
        for prop_name in num_props:
            if prop_name in mapping and mapping[prop_name] is not None:
                try:
                    _parse_float_prop(mapping[prop_name], prop_name, 0.0, node_label=label, operator_capable=prop_name in NUMERIC_OPERATOR_FIELDS)
                except ValueError as exc:
                    emit(str(exc))
        if ntype == "sequence" and mapping.get("sample_slot") is not None:
            ss = mapping["sample_slot"]
            if not isinstance(ss, str):
                emit(f"Node '{label}': 'sample_slot' must be a string (got {ss!r}).")
            elif ss.strip():
                err = validate_field_operator_expression(ss, "slot", allow_regions=False, has_tempo=has_tempo)
                if err:
                    emit(f"Node '{label}': sample_slot: {err}")
        clean_pq: Optional[str] = None
        raw_pq = mapping.get("pool_query")
        if raw_pq is not None:
            if not isinstance(raw_pq, str):
                emit(f"Node '{label}': 'pool_query' must be a string (got {raw_pq!r}).")
            elif raw_pq.strip():
                err = validate_field_operator_expression(raw_pq.strip(), "pool", allow_regions=False, has_tempo=has_tempo)
                if err:
                    emit(f"Node '{label}': pool_query: {err}")
                else:
                    clean_pq = raw_pq.strip()
        return clean_pq, _validate_operator_dict(
            mapping.get("field_operators"),
            ntype,
            chain_by_id,
            label,
            emit,
            has_tempo=has_tempo,
        )

    clean_pq, clean_ops = _check_scope(props, ("start_beat", "key_match_transpose") + _NODE_NUMERIC_PROPS_BY_TYPE.get(ntype, ()), node_label)

    raw_total_bars = props.get("total_bars")
    if raw_total_bars is not None and not _is_auto_bars(raw_total_bars) and str(raw_total_bars).lower() != "global":
        try:
            _parse_float_prop(raw_total_bars, "total_bars", 0.0, node_label=node_label)
        except ValueError as exc:
            emit(str(exc))

    slot_num_props = _SLOT_NUMERIC_PROPS_BY_TYPE.get(ntype, ())
    if isinstance(props.get("slots"), list):
        for idx, s in enumerate(props["slots"]):
            if isinstance(s, dict):
                _check_scope(s, slot_num_props, f"{node_label}.slots[{idx}]")

    return clean_pq, clean_ops

_PROCESSOR_PARAM_KEYS_BY_TYPE: Dict[str, frozenset[str]] = {
    "preamp_denoise": frozenset({
        "profile_id", "input_topology", "stft_mode", "reduction_db", "sensitivity",
        "profile_weight", "stereo_coherence", "hp_hz", "spur_notch",
        "psychoacoustic_preserve", "natural_floor", "output_mode",
        "noise_start", "noise_end", "cook_mode", "mix", "bypass",
    }),
    "voice_isolator": frozenset({
        "voice_db", "reverb_db", "ambience_db", "reverb_sensitivity",
        "mask_sharpness", "backend", "solo_stem", "mute_voice", "mute_reverb",
        "mute_ambience", "cook_mode", "mix", "bypass",
    }),
}


def _extract_processor_params(ntype: str, props: Dict[str, Any]) -> Dict[str, Any]:
    if ntype not in PROCESSOR_NODE_TYPES:
        return {}
    out: Dict[str, Any] = {}
    nested = props.get("processor_params")
    if isinstance(nested, dict):
        out.update(nested)
    allowed = _PROCESSOR_PARAM_KEYS_BY_TYPE.get(ntype, frozenset())
    for k in allowed:
        if k in props and props[k] is not None:
            out[k] = props[k]
    return out

# Properties the compiler reads that are not AudioNodeModel fields themselves.
COMPILER_CONSUMED_PROPERTIES = frozenset({
    "node_name",
    "canonical_id",
    "key_match_transpose",
    "gain",
    "seed_refresh",
    "active_slot",
    "library_item_id",
    "asset_modifier_id",
}) | _PROCESSOR_PARAM_KEYS_BY_TYPE["preamp_denoise"] | _PROCESSOR_PARAM_KEYS_BY_TYPE["voice_isolator"]

# UI/layout/export metadata stored on canonical nodes for cross-session editor fidelity.
COMPILER_UI_PROPERTIES = frozenset({
    "visualization_enabled",
    "visual_width",
    "visual_height",
    "color",
    "color_is_custom",
    "user_color",
    "shape",
    "icon",
    "render_enabled",
    "freeze_refresh",
    "scope_mode",
    "scope_window",
    "scope_gain",
    "visualization_type",
    "is_main_preview",
    "export_directory",
    "export_root",
    "export_subfolder",
    "export_pattern",
    "export_overwrite_mode",
})


def _normalize_gain_into_chain(props: Dict[str, Any], remove_top_gain: bool = False) -> List[Dict[str, Any]]:
    """Normalizes top-level properties.gain (in dB) into a Post Gain chain module when chain is empty."""
    raw_chain = [copy.deepcopy(m) for m in (props.get("chain") or []) if isinstance(m, dict)]
    top_gain = props.get("gain")
    if remove_top_gain and "gain" in props:
        props.pop("gain", None)
    if top_gain is not None and not raw_chain:
        try:
            g_db = float(top_gain)
            g_lin = 0.0 if g_db <= -35.9 else round(float(10.0 ** (g_db / 20.0)), 6)
            raw_chain = [{
                "id": "post_gain_0",
                "type": "gain",
                "name": "Post Gain",
                "enabled": True,
                "fixed": True,
                "params": {"gain": g_lin, "gain_db": g_db},
            }]
        except (TypeError, ValueError):
            pass
    if raw_chain:
        props["chain"] = raw_chain
    return raw_chain


def _normalize_random_destinations(mod_props: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Normalizes legacy 'targets' or canonical 'destinations' on a random modifier node."""
    dests = mod_props.get("destinations")
    if isinstance(dests, list) and dests:
        return copy.deepcopy(dests)
    targets = mod_props.get("targets")
    if not isinstance(targets, list):
        return []
    normalized: List[Dict[str, Any]] = []
    for idx, t in enumerate(targets):
        if not isinstance(t, dict):
            continue
        raw_field = str(t.get("paramKey") or t.get("field") or "").strip()
        if not raw_field:
            continue
        if raw_field.startswith("step_parameters.") and raw_field.count(".") == 1:
            param_key = raw_field.split(".", 1)[1]
        else:
            param_key = raw_field
        default_base = 1.0 if param_key == "velocity" else (100.0 if param_key == "probability" else 0.0)
        normalized.append({
            "id": str(t.get("id") or f"dest_{idx}"),
            "paramKey": param_key,
            "paramLabel": str(t.get("paramLabel") or param_key.capitalize()),
            "minPercent": float(t.get("minPercent", t.get("min", 0.0))),
            "maxPercent": float(t.get("maxPercent", t.get("max", 0.0))),
            "baseValue": float(t.get("baseValue", default_base)),
            "enabled": bool(t.get("enabled", True)),
        })
    return normalized


def _apply_seeded_random_to_single_dict(
    target_dict: Dict[str, Any],
    destinations: List[Dict[str, Any]],
    numeric_seed: int,
    fallback_seq: Optional[List[int]] = None,
) -> None:
    rng = mulberry32(numeric_seed)
    field_spans = {
        "velocity": (0.0, 1.0, 1.0),
        "offset": (-0.5, 0.5, 1.0),
        "probability": (0.0, 100.0, 100.0),
        "subdivisions": (1.0, 8.0, 7.0),
        "sample_start": (0.0, 1.0, 1.0),
        "gate_length": (0.01, 1.0, 0.99),
        "transpose": (-24.0, 24.0, 48.0),
        "cents": (-100.0, 100.0, 200.0),
        "release": (0.0, 1.0, 1.0),
        "fade_ms": (0.0, 5.0, 5.0),
    }

    def _eval_rel(base_val: float, min_pct: float, max_pct: float, key: str) -> float:
        lo_bound, hi_bound, span = field_spans.get(key, (None, None, abs(base_val) if abs(base_val) > 1e-4 else 1.0))
        min_off = (min_pct / 100.0) * span
        max_off = (max_pct / 100.0) * span
        lo, hi = min(min_off, max_off), max(min_off, max_off)
        val = base_val + (lo + rng() * (hi - lo))
        if lo_bound is not None:
            val = max(lo_bound, val)
        if hi_bound is not None:
            val = min(hi_bound, val)
        return round(val, 4)

    for dest in destinations:
        if not isinstance(dest, dict) or not dest.get("enabled", True):
            continue
        pkey = str(dest.get("paramKey") or "")
        min_pct = float(dest.get("minPercent", 0.0))
        max_pct = float(dest.get("maxPercent", 0.0))
        if pkey in ("velocity", "offset", "probability", "subdivisions", "sample_start", "gate_length"):
            seq = target_dict.get("sequence") or fallback_seq
            step_count = len(seq) if isinstance(seq, list) and len(seq) > 0 else 16
            step_params = target_dict.get("step_parameters")
            if not isinstance(step_params, list) or len(step_params) == 0:
                step_params = [
                    {"velocity": 1.0, "offset": 0.0, "probability": 100.0, "subdivisions": 1, "subdivision_enabled": False}
                    for _ in range(step_count)
                ]
                target_dict["step_parameters"] = step_params
            for sp in step_params:
                if not isinstance(sp, dict):
                    continue
                default_v = 1.0 if pkey in ("velocity", "gate_length", "subdivisions") else (100.0 if pkey == "probability" else 0.0)
                base_v = float(sp.get(pkey, dest.get("baseValue", default_v)))
                if pkey in ("velocity", "gate_length", "probability", "subdivisions") and base_v <= 0.0:
                    fallback_base = float(dest.get("baseValue", default_v) or default_v)
                    base_v = fallback_base if fallback_base > 0.0 else default_v
                new_v = _eval_rel(base_v, min_pct, max_pct, pkey)
                if pkey == "subdivisions":
                    new_int = max(1, int(round(new_v)))
                    sp["subdivisions"] = new_int
                    sp["subdivision_enabled"] = new_int > 1
                else:
                    sp[pkey] = new_v
        elif pkey in target_dict or dest.get("baseValue") is not None:
            try:
                base_v = float(target_dict.get(pkey, dest.get("baseValue", 0.0)))
                target_dict[pkey] = _eval_rel(base_v, min_pct, max_pct, pkey)
            except (TypeError, ValueError):
                pass


def _apply_seeded_random_to_props(props: Dict[str, Any], destinations: List[Dict[str, Any]], seed: Any) -> None:
    """Applies deterministic seeded random modulation to sequence step_parameters, slots, or scalar properties."""
    if not destinations:
        return
    raw_slots = props.get("slots")
    slot_count = len(raw_slots) if isinstance(raw_slots, list) and len(raw_slots) > 0 else 1
    slot_seeds = resolve_modifier_slot_seeds(seed if seed is not None else 42, slot_count)
    _apply_seeded_random_to_single_dict(props, destinations, slot_seeds[0])

    if isinstance(raw_slots, list) and len(raw_slots) > 0:
        fallback_seq = props.get("sequence")
        for s_idx, slot_dict in enumerate(raw_slots):
            if isinstance(slot_dict, dict):
                _apply_seeded_random_to_single_dict(
                    slot_dict,
                    destinations,
                    slot_seeds[s_idx % len(slot_seeds)],
                    fallback_seq=fallback_seq,
                )


def _resolve_node_slots_and_selectors(
    ntype: str,
    props: Dict[str, Any],
    total_bars: Optional[float],
    children: List[AudioNodeModel],
    node_id_salt: int = 1,
    *,
    node_pool_query: Optional[str] = None,
    node_field_ops: Optional[Dict[str, str]] = None,
    node_label: str = "AudioNode",
) -> Tuple[List[NodeSlotModel], str, List[int], List[int], List[int]]:
    """Normalizes node `slots` and resolves connected-path slot selectors (`sample_slot`, `step_slots`, `cycle_seeds`, `section_slots`)."""
    upstream_slot_count = max(1, len(children[0].slots) if children and children[0].slots else 1)
    upstream_active_slot = max(0, int(getattr(children[0], "active_slot", 0) or 0)) if children else 0
    active_slot_idx = max(0, int(props.get("active_slot", 0) or 0))
    raw_slots = props.get("slots") if isinstance(props.get("slots"), list) else []
    slots: List[NodeSlotModel] = []

    def _clean_slot_str(val: Any) -> Optional[str]:
        if isinstance(val, str) and val.strip():
            return val.strip()
        return None

    def _clean_slot_ops(val: Any) -> Optional[Dict[str, str]]:
        if isinstance(val, dict) and val:
            return {str(k): str(v).strip() for k, v in val.items() if isinstance(v, str) and v.strip()} or None
        return None

    if ntype == "sample":
        filepath = props.get("filepath")
        original_bpm = props.get("original_bpm")
        key = props.get("key")
        crop_start = _parse_float_prop(props.get("crop_start"), "crop_start", 0.0, node_label=node_label, operator_capable=True)
        crop_end = _parse_float_prop(props.get("crop_end"), "crop_end", 1.0, node_label=node_label, operator_capable=True)
        if raw_slots:
            for idx, s in enumerate(raw_slots):
                if not isinstance(s, dict):
                    continue
                is_active = idx == active_slot_idx
                s_label = f"{node_label}.slots[{idx}]"
                raw_cs = s.get("crop_start") if s.get("crop_start") is not None else s.get("sample_start")
                raw_ce = s.get("crop_end") if s.get("crop_end") is not None else s.get("sample_end")
                s_ops = _clean_slot_ops(s.get("field_operators"))
                s_pq = _clean_slot_str(s.get("pool_query")) if s.get("pool_query") is not None else (node_pool_query if is_active else None)
                slots.append(NodeSlotModel(
                    slot=idx,
                    label=s.get("label"),
                    pool_query=s_pq,
                    filepath=s.get("filepath") if s.get("filepath") is not None else (filepath if is_active else None),
                    library_item_id=s.get("library_item_id") if s.get("library_item_id") is not None else (props.get("library_item_id") if is_active else None),
                    original_bpm=s.get("original_bpm") if s.get("original_bpm") is not None else (original_bpm if is_active else None),
                    key=s.get("key") if s.get("key") is not None else (key if is_active else None),
                    duration_seconds=s.get("duration_seconds"),
                    crop_start=_parse_float_prop(raw_cs, "crop_start", crop_start, node_label=s_label, operator_capable=True),
                    crop_end=_parse_float_prop(raw_ce, "crop_end", crop_end, node_label=s_label, operator_capable=True),
                    pitch_shift=_parse_float_prop(s["pitch_shift"], "pitch_shift", 0.0, node_label=s_label) if s.get("pitch_shift") is not None else None,
                    time_stretch=_parse_float_prop(s["time_stretch"], "time_stretch", 1.0, node_label=s_label) if s.get("time_stretch") is not None else None,
                    repeat=bool(s["repeat"]) if s.get("repeat") is not None else None,
                    warp=bool(s["warp"]) if s.get("warp") is not None else None,
                    field_operators=s_ops,
                ))
        if not slots:
            slots.append(NodeSlotModel(
                slot=0,
                pool_query=node_pool_query,
                filepath=filepath,
                library_item_id=props.get("library_item_id"),
                original_bpm=original_bpm,
                key=key,
                crop_start=crop_start,
                crop_end=crop_end,
                field_operators=dict(node_field_ops) if node_field_ops else None,
            ))
    elif ntype == "sequence":
        sequence = props.get("sequence") or [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
        step_parameters = props.get("step_parameters")
        step_length = _parse_float_prop(props.get("step_length"), "step_length", 0.25, node_label=node_label, operator_capable=True)
        if step_length == 0.0:
            step_length = 0.25
        node_release = _parse_float_prop(props.get("release"), "release", 0.0, node_label=node_label, operator_capable=True) if props.get("release") is not None else None
        node_fade_ms = _parse_float_prop(props.get("fade_ms"), "fade_ms", 0.0, node_label=node_label, operator_capable=True) if props.get("fade_ms") is not None else None
        sample_slot_expr = str(props.get("sample_slot") if props.get("sample_slot") is not None else "*")
        seed_val = props.get("seed") if props.get("seed") is not None else 42
        seq_len = len(sequence) if isinstance(sequence, list) and len(sequence) > 0 else 16
        pattern_beats = max(0.25, seq_len * step_length)
        total_beats = float(total_bars or 4.0) * 4.0
        num_cycles = max(1, int(round((total_beats + pattern_beats - 1e-9) // pattern_beats)))

        def _seq_step_slots(expr: str, seq_list: List[int], seed0: int) -> List[int]:
            if re.search(r"[\[\]<>]", expr):
                return resolve_step_slots(
                    expr, len(seq_list) or 16, upstream_slot_count, seed0, upstream_active_slot,
                    global_idx=0, cycle_idx=0, num_cycles=num_cycles, active_sequence=seq_list,
                )
            return resolve_step_slots(expr, len(seq_list) or 16, upstream_slot_count, seed0, upstream_active_slot)

        if raw_slots:
            for idx, s in enumerate(raw_slots):
                if not isinstance(s, dict):
                    continue
                is_active = idx == active_slot_idx
                s_label = f"{node_label}.slots[{idx}]"
                slot_seq = list(s.get("sequence") if isinstance(s.get("sequence"), list) else sequence)
                slot_step_params = copy.deepcopy(s.get("step_parameters") if isinstance(s.get("step_parameters"), list) else step_parameters)
                slot_sample_slot = str(s.get("sample_slot") if s.get("sample_slot") is not None else sample_slot_expr)
                slot_seed = s.get("seed") if s.get("seed") is not None else seed_val
                slot_cycle_seeds = resolve_cycle_seeds(slot_seed, num_cycles, node_id_salt + idx)
                slot_step_slots = _seq_step_slots(slot_sample_slot, slot_seq, slot_cycle_seeds[0])
                s_pq = _clean_slot_str(s.get("pool_query")) if s.get("pool_query") is not None else (node_pool_query if is_active else None)
                s_ops = _clean_slot_ops(s.get("field_operators")) if s.get("field_operators") is not None else (dict(node_field_ops) if (is_active and node_field_ops) else None)
                s_step_len = _parse_float_prop(s["step_length"], "step_length", step_length, node_label=s_label, operator_capable=True) if s.get("step_length") is not None else (step_length if is_active else None)
                s_rel = _parse_float_prop(s["release"], "release", 0.0, node_label=s_label, operator_capable=True) if s.get("release") is not None else (node_release if is_active else None)
                s_fade = _parse_float_prop(s["fade_ms"], "fade_ms", 0.0, node_label=s_label, operator_capable=True) if s.get("fade_ms") is not None else (node_fade_ms if is_active else None)
                slots.append(NodeSlotModel(
                    slot=idx,
                    label=s.get("label"),
                    pool_query=s_pq,
                    filepath=s.get("filepath") if s.get("filepath") is not None else (props.get("filepath") if is_active else None),
                    library_item_id=s.get("library_item_id") if s.get("library_item_id") is not None else (props.get("library_item_id") if is_active else None),
                    sequence_name=s.get("sequence_name") if s.get("sequence_name") is not None else (props.get("sequence_name") if is_active else None),
                    sequence=slot_seq,
                    step_parameters=slot_step_params,
                    sample_slot=slot_sample_slot,
                    step_slots=slot_step_slots,
                    step_length=s_step_len,
                    release=s_rel,
                    fade_ms=s_fade,
                    seed=slot_seed,
                    cycle_seeds=slot_cycle_seeds,
                    field_operators=s_ops,
                ))
        if not slots:
            cycle_seeds_0 = resolve_cycle_seeds(seed_val, num_cycles, node_id_salt)
            seq_list_0 = list(sequence)
            step_slots_0 = _seq_step_slots(sample_slot_expr, seq_list_0, cycle_seeds_0[0])
            slots.append(NodeSlotModel(
                slot=0,
                pool_query=node_pool_query,
                filepath=props.get("filepath"),
                library_item_id=props.get("library_item_id"),
                sequence_name=props.get("sequence_name"),
                sequence=seq_list_0,
                step_parameters=copy.deepcopy(step_parameters) if isinstance(step_parameters, list) else None,
                sample_slot=sample_slot_expr,
                step_slots=step_slots_0,
                step_length=step_length if props.get("step_length") is not None else None,
                release=node_release,
                fade_ms=node_fade_ms,
                seed=seed_val,
                cycle_seeds=cycle_seeds_0,
                field_operators=dict(node_field_ops) if node_field_ops else None,
            ))

    clamped_active = min(active_slot_idx, len(slots) - 1) if slots else 0
    sample_slot_out = str(props.get("sample_slot") if props.get("sample_slot") is not None else "*")
    step_slots_out = list(slots[clamped_active].step_slots or []) if ntype == "sequence" and slots else []
    section_points = props.get("section_points") if isinstance(props.get("section_points"), list) else []
    num_sections = len(section_points) + 1

    if ntype == "sequence" and slots:
        cycle_seeds_out = list(slots[clamped_active].cycle_seeds or [])
    elif ntype == "arrangement":
        cycle_seeds_out = resolve_cycle_seeds(props.get("seed") if props.get("seed") is not None else 42, num_sections, node_id_salt)
    else:
        cycle_seeds_out = []

    raw_section_slots = props.get("section_slots") if isinstance(props.get("section_slots"), list) else []
    section_slots_out = (
        [
            resolve_section_slot(
                raw_section_slots[i] if i < len(raw_section_slots) else "*",
                upstream_slot_count,
                upstream_active_slot,
                cycle_seeds_out[i] if i < len(cycle_seeds_out) else (props.get("seed") if props.get("seed") is not None else 42),
                i,
            )
            for i in range(num_sections)
        ]
        if ntype == "arrangement"
        else []
    )
    return slots, sample_slot_out, step_slots_out, cycle_seeds_out, section_slots_out

from core.fx import PROCESSOR_REGISTRY

# Must stay in sync with core.fx.PROCESSOR_REGISTRY (single source of truth).
KNOWN_FX_TYPES = PROCESSOR_REGISTRY.types()


def collect_graph_warnings(doc: Dict[str, Any]) -> List[str]:
    """Report settings that are syntactically valid but never reach the audio engine.

    Unknown audio-node properties are silently dropped by the compiler, so a
    preset can validate yet render without its intended gain or effects.
    """
    warnings: List[str] = []
    if not isinstance(doc, dict) or doc.get("format") != "sin-graph":
        return warnings

    accepted = (set(AudioNodeModel.model_fields) - {"children"}) | COMPILER_CONSUMED_PROPERTIES | COMPILER_UI_PROPERTIES
    for node in doc.get("nodes", []):
        if not isinstance(node, dict) or node.get("type", "track") not in AUDIO_NODE_TYPES:
            continue
        nid = node.get("id", "?")
        props = node.get("properties", {}) or {}
        ignored = sorted(key for key in props if key not in accepted)
        if ignored:
            warnings.append(
                f"Node '{nid}': properties ignored by the audio engine: {', '.join(ignored)}."
            )
        for module in props.get("chain", []) or []:
            fx_type = str(module.get("type", "")).lower() if isinstance(module, dict) else ""
            if fx_type not in KNOWN_FX_TYPES:
                warnings.append(f"Node '{nid}': unknown FX type '{fx_type}' in chain will be skipped.")
    return warnings


def _resolve_workspace_filepath(raw_path: Any, project_root: Optional[Any]) -> Any:
    if not raw_path or not isinstance(raw_path, str):
        return raw_path
    import os
    from pathlib import Path
    from core.portable_paths import parse_portable_uri, resolve_portable_path

    root_p = Path(str(project_root)).resolve() if project_root else None
    kind, _, _ = parse_portable_uri(raw_path)
    if kind in {"volume", "vault", "legacy_mac_volume", "legacy_win_drive"}:
        resolved = resolve_portable_path(raw_path, project_root=root_p)
        if resolved is not None and resolved.exists():
            return str(resolved)
    if os.path.isabs(raw_path):
        return raw_path
    if root_p:
        cand = (root_p / raw_path).resolve()
        if cand.is_file():
            return str(cand)
        cand_in_files = (root_p / "files" / Path(raw_path).name).resolve()
        if cand_in_files.is_file():
            return str(cand_in_files)
    alt = Path("assets") / raw_path
    if alt.is_file():
        return str(alt.resolve())
    return raw_path


def _probe_audio_duration_fast(filepath: Any) -> Optional[float]:
    if not filepath or not isinstance(filepath, str):
        return None
    import os
    if not os.path.isfile(filepath):
        return None
    try:
        import soundfile as sf
        info = sf.info(filepath)
        dur = float(info.duration or 0.0)
        return dur if dur > 0.0 else None
    except Exception:
        return None


def graph_to_workspace(doc: Dict[str, Any], project_root: Optional[Any] = None) -> Dict[str, Any]:
    """Convert a canonical sin-graph into a LiteGraph workspace preset with auto-layout."""
    valid, errors = validate_graph(doc)
    if not valid:
        raise ValueError(f"Invalid sin-graph document: {'; '.join(errors)}")

    auto_positions = compute_auto_layout_positions(doc)
    nodes = doc.get("nodes", [])
    connections = doc.get("connections", [])
    attachments = doc.get("attachments", [])
    settings = doc.get("settings", {"bpm": 120, "total_bars": 4, "key": "C"})

    raw_global_bars = settings.get("total_bars", 4) if isinstance(settings, dict) else 4
    global_is_free = _is_auto_bars(raw_global_bars)
    global_parameters: Dict[str, Any] = dict(settings) if isinstance(settings, dict) else {}
    global_parameters["bpm"] = float(global_parameters.get("bpm") or 120.0)
    if global_is_free:
        global_parameters["total_bars"] = -1
    elif raw_global_bars is None:
        global_parameters["total_bars"] = 4
    global_parameters.setdefault("key", "C")

    numeric_ids: Dict[str, int] = {node["id"]: idx + 1 for idx, node in enumerate(nodes)}
    nodes_by_id: Dict[str, Dict[str, Any]] = {node["id"]: node for node in nodes}

    incoming_counts: Dict[str, int] = {}
    target_slots: Dict[int, int] = {}
    outgoing_links: Dict[int, List[int]] = {}

    for idx, conn in enumerate(connections):
        target_id = numeric_ids.get(conn["to"])
        source_id = numeric_ids.get(conn["from"])
        if target_id is None or source_id is None:
            continue
        slot = incoming_counts.get(conn["to"], 0)
        incoming_counts[conn["to"]] = slot + 1
        target_slots[idx] = slot
        outgoing_links.setdefault(source_id, []).append(idx + 1)

    lite_nodes: List[Dict[str, Any]] = []
    for idx, node in enumerate(nodes):
        nid = node["id"]
        num_id = numeric_ids[nid]
        pos = _valid_position_pair(node.get("position")) or auto_positions.get(nid, (idx * 260, 180))
        ntype = node.get("type", "track")
        lite_type = LITE_GRAPH_TYPE_MAP.get(ntype, "Audio/Track")

        incoming_count = incoming_counts.get(nid, 0)
        inputs: List[Dict[str, Any]] = []
        if ntype in ("track", "sequence", "arrangement", "null", "preamp_denoise", "voice_isolator"):
            slot_count = 1 if ntype in ("null", "preamp_denoise", "voice_isolator") else max(1, incoming_count + 1)
            for slot in range(slot_count):
                link_id = None
                for c_idx, conn in enumerate(connections):
                    if conn.get("to") == nid and target_slots.get(c_idx) == slot:
                        link_id = c_idx + 1
                        break
                inputs.append({"name": "Input", "type": "audio", "link": link_id})

        links = outgoing_links.get(num_id)
        outputs = [{"name": "Audio", "type": "audio", "links": links, "slot_index": 0}] if ntype in (
            "track", "sample", "sequence", "arrangement", "null", "preamp_denoise", "voice_isolator"
        ) else []

        props = copy.deepcopy(node.get("properties", {}))
        props["canonical_id"] = nid
        props.setdefault("node_name", node.get("name", DEFAULT_NODE_NAMES.get(ntype, "AudioNode")))
        props.setdefault("node_type", ntype)
        if node.get("role") and "role" not in props:
            props["role"] = node["role"]

        if ntype == "track":
            if _is_auto_bars(props.get("total_bars")):
                props["total_bars"] = "global" if global_is_free else -1
        elif ntype == "sample":
            if props.get("filepath"):
                props["filepath"] = _resolve_workspace_filepath(props["filepath"], project_root)
            if props.get("asset_ref") is not None and props.get("library_item_id") is None:
                props["library_item_id"] = props["asset_ref"]
                props.setdefault("is_external", False)
            if not props.get("duration_seconds") and props.get("filepath"):
                probed_dur = _probe_audio_duration_fast(props["filepath"])
                if probed_dur is not None:
                    props["duration_seconds"] = probed_dur
            if "repeat" not in props and props.get("sample_type") is not None:
                props["repeat"] = str(props.get("sample_type")).lower() == "loop"
            if "warp" not in props:
                st_mode = str(props.get("stretch_mode") or "").lower()
                if st_mode in ("off", "pitch_shift", "repitch", "varispeed"):
                    props["warp"] = False
                elif st_mode == "time_stretch":
                    props["warp"] = True
            if "chain" not in props and "gain" not in props:
                # Preserve exact unity gain parity with canonical GAIA graphs (do not inject -6 dB sample headroom)
                props["chain"] = [
                    {
                        "id": f"pre_gain_{num_id}",
                        "type": "gain",
                        "name": "Pre Gain",
                        "enabled": True,
                        "fixed": True,
                        "params": {"gain": 1.0, "gain_db": 0.0},
                    },
                    {
                        "id": f"post_gain_{num_id}",
                        "type": "gain",
                        "name": "Post Gain",
                        "enabled": True,
                        "fixed": True,
                        "params": {"gain": 1.0, "gain_db": 0.0},
                    },
                ]

        if ntype in AUDIO_NODE_TYPES:
            _normalize_gain_into_chain(props, remove_top_gain=True)
        elif ntype == "random":
            norm_dests = _normalize_random_destinations(props)
            if norm_dests and not props.get("destinations"):
                props["destinations"] = norm_dests
            props.pop("targets", None)

        if "chain" in props and isinstance(props["chain"], list):
            for mod in props["chain"]:
                if isinstance(mod, dict) and not mod.get("name"):
                    mod["name"] = mod.get("id", "Module").capitalize()

        # Attachments mapping
        for att in attachments:
            owner_nid = att.get("owner")
            mod_nid = att.get("modifier")
            att_type = att.get("type")
            mod_node = nodes_by_id.get(mod_nid, {})
            mod_type = mod_node.get("type")

            # Only asset_pool attachments (or asset_filter nodes) set asset_modifier_id on the owner
            if owner_nid == nid and mod_nid in numeric_ids:
                if att_type == "asset_pool" or mod_type == "asset_filter":
                    props["asset_modifier_id"] = numeric_ids[mod_nid]

            # All modifiers (asset_pool, random, modulator, etc.) record their parent owner via parentId
            if mod_nid == nid and owner_nid in numeric_ids:
                props["parentId"] = numeric_ids[owner_nid]

        size = [44, 44]
        if props.get("visualization_enabled") is not False:
            vw = props.get("visual_width")
            vh = props.get("visual_height")
            if (
                isinstance(vw, (int, float)) and isinstance(vh, (int, float))
                and math.isfinite(vw) and math.isfinite(vh)
                and vw > 0 and vh > 0
            ):
                size = [int(round(vw)), int(round(vh))]

        raw_flags = node.get("flags") if isinstance(node.get("flags"), dict) else {}
        flags = {"collapsed": False, "hidden": False, **raw_flags}

        lite_nodes.append({
            "id": num_id,
            "type": lite_type,
            "pos": list(pos),
            "size": size,
            "flags": flags,
            "order": idx,
            "mode": 0,
            "inputs": inputs,
            "outputs": outputs,
            "title": node.get("name", DEFAULT_NODE_NAMES.get(ntype, "AudioNode")),
            "properties": props,
        })

    links_list = []
    for idx, conn in enumerate(connections):
        source_id = numeric_ids[conn["from"]]
        target_id = numeric_ids[conn["to"]]
        links_list.append([
            idx + 1,
            source_id,
            0,
            target_id,
            target_slots.get(idx, 0),
            conn.get("type", "audio"),
        ])

    output_num_id = numeric_ids.get(doc.get("output", ""), 1)

    return {
        "version": 2,
        "savedAt": "2026-10-10T12:00:00.000Z",
        "graph": {
            "last_node_id": len(nodes),
            "last_link_id": len(connections),
            "nodes": lite_nodes,
            "links": links_list,
            "groups": [],
            "config": {"links_ontop": True},
            "extra": {
                "global_parameters": global_parameters,
                "main_preview": {"node_id": output_num_id, "mode": "auto"},
            },
            "version": 0.4,
        },
    }


def _is_auto_bars(value: Any) -> bool:
    """Return True when total_bars represents unconstrained natural length ('auto', 'free', or <= 0)."""
    if value is None:
        return False
    if isinstance(value, str):
        s = value.strip().lower()
        if s in {"auto", "free"}:
            return True
        try:
            return float(s) <= 0.0
        except ValueError:
            return False
    if isinstance(value, (int, float)):
        return float(value) <= 0.0
    return False


def _compile_node_tree(
    nodes_by_key: Dict[Any, Dict[str, Any]],
    incoming_audio: Dict[Any, List[Any]],
    target_root: Any,
    global_params: Dict[str, Any],
    seed_container: Dict[str, Any],
    resolve_meta: Any,
    resolve_modifiers: Any,
    *,
    lead_key_override: Optional[str] = None,
    snapshot_meta: Optional[Dict[str, Any]] = None,
) -> AudioNodeModel:
    """Shared prop-to-AudioNodeModel tree compiler for canonical sin-graphs and LiteGraph workspaces."""
    raw_global_bpm = global_params.get("bpm", 120.0)
    try:
        global_bpm = float(raw_global_bpm)
    except (TypeError, ValueError):
        global_bpm = 120.0
    has_tempo = (
        global_params.get("has_tempo") is not False
        and math.isfinite(global_bpm)
        and global_bpm > 0.0
    )
    if "total_bars" in global_params:
        raw_global_bars = global_params.get("total_bars")
        global_bars: Optional[float] = (
            None if (raw_global_bars is None or _is_auto_bars(raw_global_bars)) else float(raw_global_bars)
        )
    else:
        global_bars = 4.0

    raw_global_key = str(global_params.get("key") or "").strip()
    lead_key = str(lead_key_override).strip() if lead_key_override else None
    if not lead_key:
        for n in nodes_by_key.values():
            n_props = n.get("properties", {})
            if n_props.get("key_match_mode") == "lead" and n_props.get("key"):
                lead_key = str(n_props.get("key")).strip()
                break
    master_key_fallback = lead_key or raw_global_key
    effective_lead_key = master_key_fallback or "C"
    global_seed = seed_container.get("global_seed") if isinstance(seed_container, dict) else None
    field_seed = seed_container.get("field_seed") if isinstance(seed_container, dict) else None

    def build_node(
        key_id: Any,
        parent_total_bars: Optional[float] = None,
        parent_ntype: Optional[str] = None,
        parent_wrapper_bars: Optional[float] = None,
        is_root: bool = False,
    ) -> AudioNodeModel:
        raw_node = nodes_by_key[key_id]
        props = copy.deepcopy(raw_node.get("properties", {}))
        ntype, name, node_id_val, is_master_role = resolve_meta(raw_node)
        node_label = str(key_id)

        attached_pool_num_id = resolve_modifiers(key_id, props)
        pool_query_val, field_ops_val = _validate_and_clean_node_props(
            ntype, props, node_label, has_tempo=has_tempo,
        )

        raw_chain = _normalize_gain_into_chain(props, remove_top_gain=False)
        fx_chain: List[FxModuleModel] = []
        for fx in raw_chain:
            if isinstance(fx, dict):
                fx_chain.append(FxModuleModel(
                    id=fx.get("id", "fx"),
                    type=fx.get("type", "gain"),
                    name=fx.get("name", "FX"),
                    enabled=fx.get("enabled", True),
                    fixed=fx.get("fixed", False),
                    params=copy.deepcopy(fx.get("params", {})),
                ))

        node_gain_automations: List[Dict[str, Any]] = []
        if field_ops_val and fx_chain:
            eff_chain_seed = field_seed if field_seed is not None else (props.get("seed") if props.get("seed") is not None else 42)
            raw_upstream_props = [
                nodes_by_key[cid].get("properties", {})
                for cid in incoming_audio.get(key_id, [])
                if cid in nodes_by_key and str(nodes_by_key[cid].get("type") or "").lower() == "sample"
            ]
            for op_key, op_expr in field_ops_val.items():
                chain_ref = _parse_chain_field_key(op_key)
                if chain_ref is None:
                    continue
                mod_id, param_key = chain_ref
                for mod in fx_chain:
                    if str(mod.id) == mod_id:
                        raw_fb = mod.params.get(param_key, 0.0)
                        fb = float(raw_fb) if isinstance(raw_fb, (int, float)) and not isinstance(raw_fb, bool) else 0.0
                        if has_region_selector(op_expr):
                            mod_dict = {"id": mod.id, "type": mod.type, "name": mod.name, "fixed": mod.fixed}
                            target_role = _classify_bus_gain_module(mod_dict)
                            if target_role is None or param_key not in ("gain_db", "gain"):
                                raise ValueError(
                                    f"Node '{node_label}': field_operators['{op_key}']: "
                                    "Region selectors ('@(...)' / 'at(...)') are only supported on bus gain chain parameters "
                                    "(pre/post/fader 'gain_db' or 'gain')."
                                )
                            eff_cut_bpm = global_bpm if has_tempo else None
                            raw_tb = props.get("total_bars")
                            tb_val: Optional[float] = None
                            if raw_tb is not None and not _is_auto_bars(raw_tb) and str(raw_tb).lower() != "global":
                                try:
                                    tb_val = float(raw_tb)
                                except (TypeError, ValueError):
                                    tb_val = None
                            cut_start_sec, cut_end_sec, clip_origin_sec, _ = resolve_node_cut_window(
                                props,
                                raw_upstream_props,
                                eff_cut_bpm,
                                snapshot_meta=snapshot_meta,
                                total_bars=tb_val,
                            )
                            resolved = resolve_region_breakpoints(
                                op_expr,
                                fallback=fb,
                                bpm=eff_cut_bpm,
                                cut_start_sec=cut_start_sec,
                                cut_end_sec=cut_end_sec,
                            )
                            base_val = float(resolved["base_value"])
                            mod.params[param_key] = base_val
                            if param_key == "gain_db":
                                mod.params["gain"] = 0.0 if base_val <= -35.9 else round(float(10.0 ** (base_val / 20.0)), 6)
                            elif param_key == "gain":
                                mod.params["gain_db"] = -120.0 if base_val <= 1e-6 else round(float(20.0 * math.log10(base_val)), 4)

                            def _val_to_lin(v: float) -> float:
                                if param_key == "gain_db":
                                    return 0.0 if v <= -35.9 else float(10.0 ** (v / 20.0))
                                return max(0.0, float(v))

                            if resolved["breakpoints"]:
                                node_gain_automations.append({
                                    "target": target_role,
                                    "module_id": str(mod.id),
                                    "param_key": param_key,
                                    "field_key": op_key,
                                    "expression": op_expr,
                                    "base_value": base_val,
                                    "base_gain_lin": _val_to_lin(base_val),
                                    "cut_start_sec": resolved["cut_start_sec"],
                                    "cut_end_sec": resolved["cut_end_sec"],
                                    "clip_origin_sec": clip_origin_sec,
                                    "breakpoints": [
                                        {
                                            "cut_time_sec": bp["cut_time_sec"],
                                            "source_time_sec": bp["source_time_sec"],
                                            "value": bp["value"],
                                            "gain_lin": round(_val_to_lin(bp["value"]), 6),
                                        }
                                        for bp in resolved["breakpoints"]
                                    ],
                                })
                        else:
                            mod.params[param_key] = evaluate_numeric_field_operator(
                                op_expr,
                                trigger_count=0,
                                seed=eff_chain_seed,
                                salt=normalize_numeric_seed(op_key, 0xF1E1),
                                fallback=fb,
                            )
                        break

        target_bpm = props.get("target_bpm") or props.get("bpm") or global_bpm
        if str(target_bpm).lower() == "global":
            target_bpm = global_bpm
        target_bpm_f = _parse_float_prop(target_bpm, "target_bpm", global_bpm, node_label=node_label)

        raw_repeat = props.get("repeat")
        raw_sample_type = props.get("sample_type")
        if raw_repeat is not None:
            is_repeat = bool(raw_repeat)
        elif raw_sample_type is not None:
            is_repeat = str(raw_sample_type).lower() == "loop"
        else:
            is_repeat = True
        sample_type_val = "loop" if is_repeat else "one_shot"

        raw_warp = props.get("warp")
        raw_stretch_mode = props.get("stretch_mode")
        if raw_warp is not None:
            is_warp: Optional[bool] = bool(raw_warp)
            stretch_mode_val = "time_stretch" if is_warp else (
                "off" if str(raw_stretch_mode or "").lower() == "off" else "pitch_shift"
            )
        else:
            is_warp = None
            stretch_mode_val = str(raw_stretch_mode or "time_stretch")

        raw_total_bars = props.get("total_bars")
        if _is_auto_bars(raw_total_bars):
            total_bars = None
        elif raw_total_bars is None or str(raw_total_bars).lower() == "global" or props.get("length_inherited"):
            if ntype == "sample":
                total_bars = parent_total_bars if (is_repeat and parent_ntype in ("track", "null")) else None
            elif ntype == "track":
                total_bars = parent_total_bars if parent_total_bars is not None else global_bars
            elif ntype == "null":
                total_bars = parent_total_bars
            else:
                fallback_bars = global_bars if global_bars is not None else 4.0
                total_bars = (
                    parent_total_bars
                    if parent_total_bars is not None
                    else (fallback_bars if ntype in ("sequence", "arrangement") else None)
                )
        else:
            total_bars = _parse_float_prop(raw_total_bars, "total_bars", 4.0, node_label=node_label)

        base_wrapper_bars = parent_wrapper_bars if parent_wrapper_bars is not None else global_bars
        eff_wrapper_val = max(float(total_bars or 0.0), float(base_wrapper_bars or 0.0))
        wrapper_bars = eff_wrapper_val if eff_wrapper_val > 0.0 else None
        next_parent_wrapper_bars = total_bars if ntype in ("track", "arrangement") else parent_wrapper_bars

        child_ids = incoming_audio.get(key_id, [])
        if ntype == "null":
            child_ids = child_ids[:1]
        children: List[AudioNodeModel] = [
            build_node(cid, parent_total_bars=total_bars, parent_ntype=ntype, parent_wrapper_bars=next_parent_wrapper_bars)
            for cid in child_ids
            if cid in nodes_by_key
        ]

        base_transpose = _parse_float_prop(
            props.get("transpose"), "transpose", 0.0,
            node_label=node_label, operator_capable=(ntype == "sample"),
        )
        if props.get("key_match_mode") == "follow":
            if props.get("key_match_transpose") is not None:
                base_transpose += _parse_float_prop(props.get("key_match_transpose"), "key_match_transpose", 0.0, node_label=node_label)
            elif effective_lead_key:
                src_key = str(props.get("key") or "C").strip()
                algo = str(props.get("key_match_algorithm", "nearest")).strip()
                base_transpose += calculate_key_match_transpose(src_key, effective_lead_key, algo)

        slots, sample_slot_val, step_slots_val, cycle_seeds_val, section_slots_val = (
            _resolve_node_slots_and_selectors(
                ntype, props, total_bars, children, node_id_val or 1,
                node_pool_query=pool_query_val,
                node_field_ops=field_ops_val,
                node_label=node_label,
            )
        )

        resolved_key = str(props.get("key") or "").strip()
        if not resolved_key and ntype != "sample" and (is_root or is_master_role):
            resolved_key = master_key_fallback

        return AudioNodeModel(
            node_id=node_id_val,
            node_name=name,
            node_type=ntype,
            repeat=is_repeat if raw_repeat is not None else None,
            warp=is_warp,
            sample_type=sample_type_val,
            filepath=props.get("filepath"),
            original_bpm=props.get("original_bpm"),
            target_bpm=target_bpm_f,
            key=resolved_key,
            start_beat=_parse_float_prop(props.get("start_beat"), "start_beat", 0.0, node_label=node_label),
            mix_mode=props.get("mix_mode", "sum"),
            bpm=target_bpm_f,
            sequence=props.get("sequence"),
            step_parameters=props.get("step_parameters"),
            step_length=props.get("step_length"),
            play_mode=props.get("play_mode", "gate"),
            release=_parse_float_prop(props.get("release"), "release", 0.0, node_label=node_label, operator_capable=(ntype == "sequence")),
            fade_ms=_parse_float_prop(props.get("fade_ms"), "fade_ms", 0.0, node_label=node_label, operator_capable=(ntype == "sequence")),
            source=props.get("source"),
            selected_items=props.get("selected_items"),
            playbackMode=props.get("playbackMode"),
            seed=props.get("seed"),
            seed_mode=props.get("seed_mode", "moving"),
            refresh_mode=props.get("refresh_mode", "off"),
            slots=slots,
            active_slot=max(0, int(props.get("active_slot", 0) or 0)),
            pool_query=pool_query_val,
            field_operators=field_ops_val,
            sample_slot=sample_slot_val,
            step_slots=step_slots_val,
            cycle_seeds=cycle_seeds_val,
            section_slots=section_slots_val,
            total_bars=float(total_bars) if total_bars is not None else None,
            wrapper_bars=wrapper_bars,
            global_bars=wrapper_bars,
            global_seed=global_seed,
            field_seed=field_seed,
            pool_node_id=attached_pool_num_id if attached_pool_num_id is not None else node_id_val,
            probability=props.get("probability", 1.0),
            section_points=props.get("section_points", []),
            section_enabled=props.get("section_enabled", []),
            section_probability=props.get("section_probability", []),
            section_quant=props.get("section_quant", []),
            section_quant_anchor=props.get("section_quant_anchor", []),
            quant=props.get("quant", "auto"),
            quant_anchor=props.get("quant_anchor", "start"),
            crop_start=_parse_float_prop(props.get("crop_start"), "crop_start", 0.0, node_label=node_label, operator_capable=(ntype == "sample")),
            crop_end=_parse_float_prop(props.get("crop_end"), "crop_end", 1.0, node_label=node_label, operator_capable=(ntype == "sample")),
            transpose=base_transpose,
            cents=_parse_float_prop(props.get("cents"), "cents", 0.0, node_label=node_label, operator_capable=(ntype == "sample")),
            stretch_mode=stretch_mode_val,
            stretch_factor=_parse_float_prop(props.get("stretch_factor"), "stretch_factor", 1.0, node_label=node_label, operator_capable=(ntype == "sample")),
            stretch_algorithm=props.get("stretch_algorithm", "rubberband"),
            key_match_mode=props.get("key_match_mode", "off"),
            key_match_algorithm=props.get("key_match_algorithm", "nearest"),
            chain=fx_chain,
            gain_automations=node_gain_automations,
            processor_params=_extract_processor_params(ntype, props),
            children=children,
        )

    return build_node(target_root, is_root=True)


def _apply_pool_modifier(props: Dict[str, Any], mod_props: Dict[str, Any]) -> None:
    if mod_props.get("source") is not None:
        props.setdefault("source", mod_props.get("source"))
    props.setdefault("selected_items", mod_props.get("selected_items", []))
    props.setdefault("playbackMode", mod_props.get("playbackMode", "Random"))
    props.setdefault("refresh_mode", mod_props.get("refresh_mode", "global"))
    props.setdefault("seed", mod_props.get("seed"))
    if mod_props.get("output_value") and not props.get("filepath"):
        props["filepath"] = mod_props["output_value"]


def compile_canonical_graph_to_audio_node_model(
    doc: Dict[str, Any],
    root_id: Optional[str] = None,
    *,
    lead_key_override: Optional[str] = None,
    _playlists_resolved: bool = False,
    snapshot_meta: Optional[Dict[str, Any]] = None,
) -> AudioNodeModel:
    """Compile a canonical sin-graph document directly to an AudioNodeModel tree."""
    valid, errors = validate_graph(doc)
    if not valid:
        raise ValueError(f"Invalid sin-graph document: {'; '.join(errors)}")
    if not _playlists_resolved:
        doc, _ = resolve_graph_playlist_sources(doc)

    nodes_by_id: Dict[str, Dict[str, Any]] = {n["id"]: n for n in doc.get("nodes", [])}
    incoming_audio: Dict[str, List[str]] = {}
    for conn in doc.get("connections", []):
        if conn.get("type", "audio") == "audio":
            incoming_audio.setdefault(conn["to"], []).append(conn["from"])

    modifiers_by_owner: Dict[str, List[Dict[str, Any]]] = {}
    for att in doc.get("attachments", []):
        owner, modifier = att.get("owner"), att.get("modifier")
        if owner and modifier and modifier in nodes_by_id:
            modifiers_by_owner.setdefault(owner, []).append(nodes_by_id[modifier])

    target_root = root_id or doc.get("output")
    if not target_root or target_root not in nodes_by_id:
        raise ValueError(f"Root node '{target_root}' not found in graph.")

    settings = doc.get("settings", {"bpm": 120.0, "total_bars": 4.0, "key": "C"})

    def _resolve_meta(raw_node: Dict[str, Any]) -> Tuple[str, str, Optional[int], bool]:
        nid = raw_node["id"]
        props = raw_node.get("properties", {})
        ntype = raw_node.get("type", "track")
        name = raw_node.get("name") or props.get("node_name") or DEFAULT_NODE_NAMES.get(ntype, "AudioNode")
        node_id_val = int(nid) if str(nid).isdigit() else None
        is_master = raw_node.get("role") == "master" or props.get("role") == "master"
        return ntype, name, node_id_val, is_master

    def _resolve_modifiers(nid: str, props: Dict[str, Any]) -> Optional[int]:
        pool_num_id: Optional[int] = None
        for mod in modifiers_by_owner.get(nid, []):
            mod_props = mod.get("properties", {})
            mod_type = mod.get("type")
            if mod_type == "asset_filter":
                _apply_pool_modifier(props, mod_props)
                mod_id = str(mod.get("id", ""))
                if mod_id.isdigit():
                    pool_num_id = int(mod_id)
            elif mod_type == "random":
                _apply_seeded_random_to_props(props, _normalize_random_destinations(mod_props), mod_props.get("seed"))
                props.setdefault("seed", mod_props.get("seed"))
        return pool_num_id

    return _compile_node_tree(
        nodes_by_id, incoming_audio, target_root, settings, settings,
        _resolve_meta, _resolve_modifiers,
        lead_key_override=lead_key_override,
        snapshot_meta=snapshot_meta,
    )


def compile_workspace_to_audio_node_model(
    preset: Dict[str, Any],
    root_num_id: Optional[int] = None,
    *,
    lead_key_override: Optional[str] = None,
    _playlists_resolved: bool = False,
    snapshot_meta: Optional[Dict[str, Any]] = None,
) -> AudioNodeModel:
    """Compile a LiteGraph workspace preset dictionary directly to an AudioNodeModel tree."""
    if not _playlists_resolved:
        preset, _ = resolve_graph_playlist_sources(preset)
    graph = preset.get("graph") if "graph" in preset and "nodes" not in preset else preset
    nodes = graph.get("nodes", [])
    extra = graph.get("extra", {})
    globals_params = extra.get("global_parameters", {"bpm": 120.0, "total_bars": 4.0, "key": "C"})
    nodes_by_num_id: Dict[int, Dict[str, Any]] = {n["id"]: n for n in nodes if "id" in n}

    incoming_audio: Dict[int, List[int]] = {}
    for link in graph.get("links", []):
        if len(link) >= 6 and link[5] == "audio":
            incoming_audio.setdefault(link[3], []).append(link[1])

    target_root_id = root_num_id if root_num_id is not None else extra.get("main_preview", {}).get("node_id")
    if target_root_id is None:
        for n in nodes:
            if n.get("properties", {}).get("role") == "master" or n.get("properties", {}).get("is_main_preview"):
                target_root_id = n["id"]
                break
        if target_root_id is None and nodes:
            target_root_id = nodes[-1]["id"]

    if target_root_id not in nodes_by_num_id:
        raise ValueError(f"Root node {target_root_id} not found in workspace preset.")

    def _resolve_meta(raw_node: Dict[str, Any]) -> Tuple[str, str, Optional[int], bool]:
        props = raw_node.get("properties", {})
        ntype = REVERSE_LITE_GRAPH_TYPE_MAP.get(raw_node.get("type", "Audio/Track"), props.get("node_type", "track"))
        name = props.get("node_name") or raw_node.get("title") or DEFAULT_NODE_NAMES.get(ntype, "AudioNode")
        is_master = props.get("role") == "master" or bool(props.get("is_main_preview"))
        return ntype, name, int(raw_node["id"]), is_master

    def _resolve_modifiers(num_id: int, props: Dict[str, Any]) -> Optional[int]:
        pool_num_id: Optional[int] = None
        modifier_id = props.get("asset_modifier_id")
        if not modifier_id or (modifier_id in nodes_by_num_id and nodes_by_num_id[modifier_id].get("type") != "Audio/AssetFilter"):
            for cand in nodes:
                if cand.get("type") == "Audio/AssetFilter" and cand.get("properties", {}).get("parentId") == num_id:
                    modifier_id = cand.get("id")
                    break
        if modifier_id and modifier_id in nodes_by_num_id and nodes_by_num_id[modifier_id].get("type") == "Audio/AssetFilter":
            _apply_pool_modifier(props, nodes_by_num_id[modifier_id].get("properties", {}))
            pool_num_id = int(modifier_id)
        for cand in nodes:
            if cand.get("type") == "Audio/Random" and cand.get("properties", {}).get("parentId") == num_id:
                cand_props = cand.get("properties", {})
                _apply_seeded_random_to_props(props, _normalize_random_destinations(cand_props), cand_props.get("seed"))
                props.setdefault("seed", cand_props.get("seed"))
        return pool_num_id

    return _compile_node_tree(
        nodes_by_num_id, incoming_audio, target_root_id, globals_params, extra,
        _resolve_meta, _resolve_modifiers,
        lead_key_override=lead_key_override,
        snapshot_meta=snapshot_meta,
    )


VALID_REROLL_SCOPES = frozenset({"none", "global", "pools", "patterns"})


def _derive_override_seed(base_seed: int, node_key: Any, salt: int = 0x5EED) -> int:
    node_salt = normalize_numeric_seed(str(node_key), 1)
    return int((hash_seed(base_seed, node_salt, salt) % 999999) + 1)


def _advance_reroll_seed(current_seed: Any, node_key: Any, salt: int = 0x5245524F) -> int:
    curr_int = normalize_numeric_seed(current_seed, 42)
    node_salt = normalize_numeric_seed(str(node_key), 1)
    nxt = int((hash_seed(curr_int, node_salt, salt) % 999999) + 1)
    if nxt == (curr_int % 999999) + 1 or nxt == curr_int:
        nxt = (nxt % 999999) + 1
    return nxt


def _pick_pool_item_for_seed(items: List[Any], seed_val: int, playback_mode: str = "Random") -> Optional[Dict[str, Any]]:
    if not isinstance(items, list) or not items:
        return None
    n = len(items)
    if n == 1:
        return items[0] if isinstance(items[0], dict) else None
    if str(playback_mode or "Random").strip().casefold() == "sequential":
        idx = int(normalize_numeric_seed(seed_val, 0)) % n
    else:
        rng = mulberry32(hash_seed(normalize_numeric_seed(seed_val, 0), 0, 0x7001))
        idx = min(n - 1, int(rng() * n))
    chosen = items[idx]
    return chosen if isinstance(chosen, dict) else None


def _reselect_owner_from_pool(
    owner_props: Dict[str, Any],
    owner_type: str,
    pool_props: Dict[str, Any],
    new_seed: int,
    node_key: Any,
) -> None:
    """Deterministically re-populate an owner's filepath/slots from an attached asset pool."""
    selected_items = pool_props.get("selected_items")
    if not isinstance(selected_items, list) or not selected_items:
        return
    playback_mode = str(pool_props.get("playbackMode") or "Random")
    pool_props["seed"] = new_seed
    pool_props.pop("output_value", None)
    owner_props["seed"] = new_seed

    node_salt = normalize_numeric_seed(str(node_key), 1)
    raw_slots = owner_props.get("slots")
    if isinstance(raw_slots, list) and raw_slots:
        slot_seeds = resolve_modifier_slot_seeds(new_seed, len(raw_slots), node_salt)
        for s_idx, slot_dict in enumerate(raw_slots):
            if not isinstance(slot_dict, dict):
                continue
            chosen = _pick_pool_item_for_seed(selected_items, slot_seeds[s_idx % len(slot_seeds)], playback_mode)
            if chosen is None:
                continue
            if owner_type == "sample":
                fp = chosen.get("filepath") or chosen.get("absolute_path") or chosen.get("path")
                if fp:
                    slot_dict["filepath"] = fp
                    if chosen.get("id") is not None:
                        slot_dict["library_item_id"] = chosen["id"]
                    if chosen.get("bpm") is not None or chosen.get("original_bpm") is not None:
                        slot_dict["original_bpm"] = chosen.get("bpm") or chosen.get("original_bpm")
                    if chosen.get("key") is not None:
                        slot_dict["key"] = chosen.get("key")
                else:
                    slot_dict.pop("filepath", None)
            elif owner_type == "sequence" and isinstance(chosen.get("sequence"), list):
                slot_dict["sequence"] = list(chosen["sequence"])
        active_idx = max(0, min(len(raw_slots) - 1, int(owner_props.get("active_slot", 0) or 0)))
        active_slot = raw_slots[active_idx] if isinstance(raw_slots[active_idx], dict) else {}
        if owner_type == "sample":
            if active_slot.get("filepath"):
                owner_props["filepath"] = active_slot["filepath"]
                if active_slot.get("library_item_id") is not None:
                    owner_props["library_item_id"] = active_slot["library_item_id"]
            else:
                owner_props.pop("filepath", None)
        elif owner_type == "sequence" and isinstance(active_slot.get("sequence"), list):
            owner_props["sequence"] = list(active_slot["sequence"])
    else:
        chosen = _pick_pool_item_for_seed(selected_items, new_seed, playback_mode)
        if chosen is None:
            return
        if owner_type == "sample":
            fp = chosen.get("filepath") or chosen.get("absolute_path") or chosen.get("path")
            if fp:
                owner_props["filepath"] = fp
                if chosen.get("id") is not None:
                    owner_props["library_item_id"] = chosen["id"]
                if chosen.get("bpm") is not None or chosen.get("original_bpm") is not None:
                    owner_props["original_bpm"] = chosen.get("bpm") or chosen.get("original_bpm")
                if chosen.get("key") is not None:
                    owner_props["key"] = chosen.get("key")
            else:
                owner_props.pop("filepath", None)
        elif owner_type == "sequence" and isinstance(chosen.get("sequence"), list):
            owner_props["sequence"] = list(chosen["sequence"])


def _reseed_node_slots(props: Dict[str, Any], new_seed: int, node_key: Any) -> None:
    raw_slots = props.get("slots")
    if isinstance(raw_slots, list) and raw_slots:
        slot_seeds = resolve_modifier_slot_seeds(new_seed, len(raw_slots), normalize_numeric_seed(str(node_key), 1))
        for idx, slot in enumerate(raw_slots):
            if isinstance(slot, dict):
                slot["seed"] = slot_seeds[idx % len(slot_seeds)]


def _bars_matches(raw_val: Any, old_global: Any) -> bool:
    if raw_val is None or str(raw_val).strip().lower() == "global":
        return True
    if old_global is None:
        return False
    try:
        return abs(float(raw_val) - float(old_global)) < 1e-6
    except (TypeError, ValueError):
        return False


def _apply_model_dict_overrides(
    node_dict: Dict[str, Any],
    *,
    bpm: Optional[float],
    key: Optional[str],
    bars: Optional[float],
    old_global_bars: Any,
    seed: Optional[Union[str, float, int]],
    reroll: str,
    is_root: bool,
    path_key: str = "root",
) -> None:
    ntype = str(node_dict.get("node_type") or "track").lower()
    if bpm is not None:
        node_dict["bpm"] = float(bpm)
        node_dict["target_bpm"] = float(bpm)
    if key is not None:
        if is_root and ntype != "sample":
            node_dict["key"] = str(key).strip()
        if node_dict.get("key_match_mode") == "follow":
            src_key = str(node_dict.get("key") or "C").strip()
            algo = str(node_dict.get("key_match_algorithm") or "nearest").strip()
            node_dict["transpose"] = calculate_key_match_transpose(src_key, str(key).strip(), algo)
    if bars is not None:
        if is_root or (ntype in ("track", "sequence", "arrangement") and _bars_matches(node_dict.get("total_bars"), old_global_bars)):
            node_dict["total_bars"] = float(bars)

    affect_pools = seed is not None or reroll in ("global", "pools")
    affect_patterns = seed is not None or reroll in ("global", "patterns")
    if seed is not None:
        base_seed = normalize_numeric_seed(seed, 0)
        derived = base_seed if is_root else _derive_override_seed(base_seed, path_key)
        node_dict["seed"] = derived
        node_dict["global_seed"] = base_seed
        node_dict["field_seed"] = base_seed
        _reseed_node_slots(node_dict, derived, path_key)
    if reroll != "none":
        is_pool_node = bool(node_dict.get("selected_items")) or ntype == "sample"
        is_pattern_node = ntype in ("sequence", "arrangement")
        if (affect_pools and is_pool_node) or (affect_patterns and is_pattern_node) or (reroll == "global" and is_root):
            nxt = _advance_reroll_seed(node_dict.get("seed"), path_key)
            node_dict["seed"] = nxt
            _reseed_node_slots(node_dict, nxt, path_key)
        if affect_pools:
            node_dict["global_seed"] = _advance_reroll_seed(node_dict.get("global_seed"), f"{path_key}:global")
        if affect_patterns:
            node_dict["field_seed"] = _advance_reroll_seed(node_dict.get("field_seed"), f"{path_key}:field")

    if affect_pools and isinstance(node_dict.get("selected_items"), list) and node_dict["selected_items"]:
        eff_seed = normalize_numeric_seed(node_dict.get("seed"), 42)
        chosen = _pick_pool_item_for_seed(node_dict["selected_items"], eff_seed, str(node_dict.get("playbackMode") or "Random"))
        if chosen and ntype == "sample":
            fp = chosen.get("filepath") or chosen.get("absolute_path") or chosen.get("path")
            if fp:
                node_dict["filepath"] = fp
            else:
                node_dict.pop("filepath", None)

    for idx, child in enumerate(node_dict.get("children") or []):
        if isinstance(child, dict):
            _apply_model_dict_overrides(
                child,
                bpm=bpm,
                key=key,
                bars=bars,
                old_global_bars=old_global_bars,
                seed=seed,
                reroll=reroll,
                is_root=False,
                path_key=f"{path_key}.{child.get('node_id', idx)}",
            )


def apply_graph_overrides(
    data: Dict[str, Any],
    *,
    bpm: Optional[float] = None,
    key: Optional[str] = None,
    bars: Optional[float] = None,
    seed: Optional[Union[str, float, int]] = None,
    reroll: str = "none",
) -> Dict[str, Any]:
    """Return a copy of a graph/workspace/model payload with CLI/render overrides applied BEFORE compilation."""
    reroll_norm = str(reroll if reroll is not None else "none").strip().lower()
    if reroll_norm not in VALID_REROLL_SCOPES:
        raise ValueError(
            f"Invalid reroll scope '{reroll}'. Expected one of: {', '.join(sorted(VALID_REROLL_SCOPES))}."
        )
    if bpm is None and key is None and bars is None and seed is None and reroll_norm == "none":
        return data

    doc = copy.deepcopy(data)
    base_seed_int = normalize_numeric_seed(seed, 0) if seed is not None else None
    reroll_pools = reroll_norm in ("global", "pools")
    reroll_patterns = reroll_norm in ("global", "patterns")

    # 1. Canonical sin-graph
    if doc.get("format") == "sin-graph":
        settings = doc.setdefault("settings", {})
        old_bars = settings.get("total_bars")
        if bpm is not None:
            settings["bpm"] = float(bpm)
        if key is not None:
            settings["key"] = str(key).strip()
        if bars is not None:
            settings["total_bars"] = float(bars)
        if base_seed_int is not None:
            settings["seed"] = base_seed_int
            settings["global_seed"] = base_seed_int
            settings["field_seed"] = base_seed_int
        if reroll_pools:
            settings["global_seed"] = _advance_reroll_seed(settings.get("global_seed", settings.get("seed", 0)), "global_pool")
        if reroll_patterns:
            settings["field_seed"] = _advance_reroll_seed(settings.get("field_seed", settings.get("seed", 0)), "global_field")

        nodes = doc.get("nodes", [])
        nodes_by_id = {n["id"]: n for n in nodes if isinstance(n, dict) and "id" in n}
        output_id = doc.get("output")
        owner_by_modifier: Dict[str, str] = {}
        for att in doc.get("attachments", []) or []:
            if isinstance(att, dict) and att.get("modifier") and att.get("owner"):
                owner_by_modifier[att["modifier"]] = att["owner"]

        for node in nodes:
            if not isinstance(node, dict):
                continue
            nid = node.get("id")
            ntype = str(node.get("type") or "track").lower()
            props = node.setdefault("properties", {})

            if bpm is not None and ntype in AUDIO_NODE_TYPES:
                props["bpm"] = float(bpm)
                props["target_bpm"] = float(bpm)
            if key is not None:
                props.pop("key_match_transpose", None)
                if nid == output_id and ntype != "sample":
                    props["key"] = str(key).strip()
            if bars is not None:
                if nid == output_id:
                    props["total_bars"] = float(bars)
                elif ntype in ("track", "sequence", "arrangement") and _bars_matches(props.get("total_bars"), old_bars):
                    props["total_bars"] = float(bars)

            pool_seed_changed = False
            if ntype == "asset_filter":
                cur_seed = props.get("seed")
                if base_seed_int is not None:
                    cur_seed = _derive_override_seed(base_seed_int, nid, 0x7001)
                    props["seed"] = cur_seed
                    pool_seed_changed = True
                if reroll_pools:
                    cur_seed = _advance_reroll_seed(cur_seed, nid, 0x7002)
                    props["seed"] = cur_seed
                    pool_seed_changed = True
                if pool_seed_changed:
                    owner_id = owner_by_modifier.get(nid)
                    owner_node = nodes_by_id.get(owner_id) if owner_id else None
                    if owner_node is not None:
                        _reselect_owner_from_pool(
                            owner_node.setdefault("properties", {}),
                            str(owner_node.get("type") or "sample").lower(),
                            props,
                            int(cur_seed),
                            nid,
                        )
            elif ntype in ("random", "sequence", "arrangement"):
                cur_seed = props.get("seed")
                changed = False
                if base_seed_int is not None:
                    cur_seed = _derive_override_seed(base_seed_int, nid, 0x5EED)
                    props["seed"] = cur_seed
                    changed = True
                if reroll_patterns:
                    cur_seed = _advance_reroll_seed(cur_seed, nid, 0x5245524F)
                    props["seed"] = cur_seed
                    changed = True
                if changed:
                    _reseed_node_slots(props, int(cur_seed), nid)
            elif ntype == "sample":
                has_pool = isinstance(props.get("selected_items"), list) and bool(props.get("selected_items"))
                if has_pool:
                    cur_seed = props.get("seed")
                    changed = False
                    if base_seed_int is not None:
                        cur_seed = _derive_override_seed(base_seed_int, nid, 0x7001)
                        changed = True
                    if reroll_pools:
                        cur_seed = _advance_reroll_seed(cur_seed, nid, 0x7002)
                        changed = True
                    if changed:
                        _reselect_owner_from_pool(props, "sample", props, int(cur_seed), nid)
                elif base_seed_int is not None or reroll_patterns:
                    cur_seed = props.get("seed")
                    if base_seed_int is not None:
                        cur_seed = _derive_override_seed(base_seed_int, nid, 0x5EED)
                        props["seed"] = cur_seed
                    if reroll_patterns:
                        cur_seed = _advance_reroll_seed(cur_seed, nid, 0x5245524F)
                        props["seed"] = cur_seed
            elif nid == output_id and base_seed_int is not None:
                props["seed"] = base_seed_int

        return doc

    # 2. LiteGraph workspace preset
    if "graph" in doc and isinstance(doc.get("graph"), dict) and "nodes" in doc["graph"]:
        graph = doc["graph"]
        extra = graph.setdefault("extra", {})
        globals_params = extra.setdefault("global_parameters", {})
        old_bars = globals_params.get("total_bars")
        if bpm is not None:
            globals_params["bpm"] = float(bpm)
        if key is not None:
            globals_params["key"] = str(key).strip()
        if bars is not None:
            globals_params["total_bars"] = float(bars)
        if base_seed_int is not None:
            extra["global_seed"] = base_seed_int
            extra["field_seed"] = base_seed_int
        if reroll_pools:
            extra["global_seed"] = _advance_reroll_seed(extra.get("global_seed", 0), "ws_global_pool")
        if reroll_patterns:
            extra["field_seed"] = _advance_reroll_seed(extra.get("field_seed", 0), "ws_global_field")

        nodes = graph.get("nodes", [])
        nodes_by_id = {n["id"]: n for n in nodes if isinstance(n, dict) and "id" in n}
        root_num_id = extra.get("main_preview", {}).get("node_id")

        for node in nodes:
            if not isinstance(node, dict):
                continue
            nid = node.get("id")
            props = node.setdefault("properties", {})
            lite_type = node.get("type", "Audio/Track")
            ntype = REVERSE_LITE_GRAPH_TYPE_MAP.get(lite_type, str(props.get("node_type") or "track").lower())

            if bpm is not None and ntype in AUDIO_NODE_TYPES:
                props["bpm"] = float(bpm)
                props["target_bpm"] = float(bpm)
            if key is not None:
                props.pop("key_match_transpose", None)
                if nid == root_num_id and ntype != "sample":
                    props["key"] = str(key).strip()
            if bars is not None:
                if nid == root_num_id:
                    props["total_bars"] = float(bars)
                elif ntype in ("track", "sequence", "arrangement") and _bars_matches(props.get("total_bars"), old_bars):
                    props["total_bars"] = float(bars)

            if ntype == "asset_filter":
                cur_seed = props.get("seed")
                changed = False
                if base_seed_int is not None:
                    cur_seed = _derive_override_seed(base_seed_int, nid, 0x7001)
                    props["seed"] = cur_seed
                    changed = True
                if reroll_pools:
                    cur_seed = _advance_reroll_seed(cur_seed, nid, 0x7002)
                    props["seed"] = cur_seed
                    changed = True
                if changed:
                    parent_id = props.get("parentId")
                    owner_node = nodes_by_id.get(parent_id)
                    if owner_node is None:
                        for cand in nodes:
                            if isinstance(cand, dict) and cand.get("properties", {}).get("asset_modifier_id") == nid:
                                owner_node = cand
                                break
                    if owner_node is not None:
                        o_props = owner_node.setdefault("properties", {})
                        o_type = REVERSE_LITE_GRAPH_TYPE_MAP.get(owner_node.get("type", ""), str(o_props.get("node_type") or "sample").lower())
                        _reselect_owner_from_pool(o_props, o_type, props, int(cur_seed), nid)
            elif ntype in ("random", "sequence", "arrangement"):
                cur_seed = props.get("seed")
                changed = False
                if base_seed_int is not None:
                    cur_seed = _derive_override_seed(base_seed_int, nid, 0x5EED)
                    props["seed"] = cur_seed
                    changed = True
                if reroll_patterns:
                    cur_seed = _advance_reroll_seed(cur_seed, nid, 0x5245524F)
                    props["seed"] = cur_seed
                    changed = True
                if changed:
                    _reseed_node_slots(props, int(cur_seed), nid)
            elif ntype == "sample":
                has_pool = isinstance(props.get("selected_items"), list) and bool(props.get("selected_items"))
                if has_pool:
                    cur_seed = props.get("seed")
                    changed = False
                    if base_seed_int is not None:
                        cur_seed = _derive_override_seed(base_seed_int, nid, 0x7001)
                        changed = True
                    if reroll_pools:
                        cur_seed = _advance_reroll_seed(cur_seed, nid, 0x7002)
                        changed = True
                    if changed:
                        _reselect_owner_from_pool(props, "sample", props, int(cur_seed), nid)
                elif base_seed_int is not None or reroll_patterns:
                    cur_seed = props.get("seed")
                    if base_seed_int is not None:
                        cur_seed = _derive_override_seed(base_seed_int, nid, 0x5EED)
                        props["seed"] = cur_seed
                    if reroll_patterns:
                        cur_seed = _advance_reroll_seed(cur_seed, nid, 0x5245524F)
                        props["seed"] = cur_seed
            elif nid == root_num_id and base_seed_int is not None:
                props["seed"] = base_seed_int

        return doc

    # 3. Direct AudioNodeModel dict
    if "node_name" in doc and ("children" in doc or "node_type" in doc):
        _apply_model_dict_overrides(
            doc,
            bpm=bpm,
            key=key,
            bars=bars,
            old_global_bars=doc.get("total_bars"),
            seed=seed,
            reroll=reroll_norm,
            is_root=True,
        )
        return doc

    return doc


def compile_any_to_audio_node_model(
    data: Dict[str, Any],
    isolate_target: Optional[str] = None,
    *,
    bpm: Optional[float] = None,
    key: Optional[str] = None,
    bars: Optional[float] = None,
    seed: Optional[Union[str, float, int]] = None,
    reroll: str = "none",
    resolved_playlists_out: Optional[List[Dict[str, Any]]] = None,
    snapshot_meta: Optional[Dict[str, Any]] = None,
) -> AudioNodeModel:
    """Universal compiler: inspects format, resolves live playlists, applies pre-compile overrides, and produces canonical AudioNodeModel."""
    resolved_source, resolved_playlists = resolve_graph_playlist_sources(data)
    if resolved_playlists_out is not None:
        resolved_playlists_out.extend(resolved_playlists)
    effective_data = apply_graph_overrides(
        resolved_source,
        bpm=bpm,
        key=key,
        bars=bars,
        seed=seed,
        reroll=reroll,
    )
    key_override = str(key).strip() if key is not None else None
    if effective_data.get("format") == "sin-graph":
        model = compile_canonical_graph_to_audio_node_model(
            effective_data,
            root_id=isolate_target,
            lead_key_override=key_override,
            _playlists_resolved=True,
            snapshot_meta=snapshot_meta,
        )
    elif "graph" in effective_data and "nodes" in effective_data.get("graph", {}):
        num_target = int(isolate_target) if isolate_target and isolate_target.isdigit() else None
        model = compile_workspace_to_audio_node_model(
            effective_data,
            root_num_id=num_target,
            lead_key_override=key_override,
            _playlists_resolved=True,
            snapshot_meta=snapshot_meta,
        )
    elif "node_name" in effective_data and ("children" in effective_data or "node_type" in effective_data):
        model = AudioNodeModel(**effective_data)
    else:
        raise ValueError("Unrecognized graph payload: must be 'sin-graph', workspace preset, or AudioNodeModel.")

    if key_override is not None and model.node_type != "sample":
        model.key = key_override
    if bars is not None:
        model.total_bars = float(bars)
    if bpm is not None:
        model.bpm = float(bpm)
        model.target_bpm = float(bpm)
    return model
