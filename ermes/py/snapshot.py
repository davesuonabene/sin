"""ERMES Generic sin-snapshot Engine (Python).

Handles partial parameter delta snapshots over canonical sin-graph documents.
Used for cuts, audition variations, and non-destructive presets.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Tuple


SNAPSHOT_FORMAT = "sin-snapshot"
SNAPSHOT_VERSION = 1


def _set_nested_prop(properties: Dict[str, Any], path: str, value: Any) -> None:
    """Sets a property value by key or dotted path, supporting chain.<module_id>.<subpath>."""
    if not path:
        return

    # Direct top-level property
    if "." not in path:
        properties[path] = value
        return

    parts = path.split(".")
    if parts[0] == "field_operators" and len(parts) >= 2:
        op_key = ".".join(parts[1:])
        ops = properties.get("field_operators")
        if value is None or (isinstance(value, str) and not value.strip()):
            if isinstance(ops, dict):
                ops.pop(op_key, None)
            return
        if not isinstance(ops, dict):
            ops = {}
            properties["field_operators"] = ops
        ops[op_key] = value
        return

    # FX Chain handling: chain.<module_id>.params.<param_name> or chain.<module_id>.enabled
    if parts[0] == "chain" and len(parts) >= 3:
        module_id = parts[1]
        chain = properties.get("chain", [])
        if not isinstance(chain, list):
            chain = []
            properties["chain"] = chain

        target_module = None
        for mod in chain:
            if isinstance(mod, dict) and mod.get("id") == module_id:
                target_module = mod
                break

        if target_module is None:
            # Create a placeholder module if missing
            target_module = {"id": module_id, "type": "gain", "enabled": True, "params": {}}
            chain.append(target_module)

        sub_key = parts[2]
        if sub_key == "enabled":
            target_module["enabled"] = bool(value)
        elif sub_key == "params" and len(parts) >= 4:
            param_key = parts[3]
            params = target_module.setdefault("params", {})
            params[param_key] = value
        else:
            target_module[sub_key] = value
        return

    # General dotted path dictionary traversal
    curr = properties
    for part in parts[:-1]:
        curr = curr.setdefault(part, {})
    curr[parts[-1]] = value


from ermes.py.schemas import NodeSlotModel

_WORKSPACE_SLOT_SYNC_KEYS = (
    frozenset(NodeSlotModel.model_fields.keys()) - {"slot", "step_slots", "cycle_seeds", "field_operators"}
) | frozenset({"sample_type", "stretch_mode", "transpose", "cents", "stretch_factor"})


def _build_node_map(doc: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    """Return `(node_map, is_workspace)` for a canonical `sin-graph` or LiteGraph workspace dict."""
    nodes = doc.get("nodes")
    if isinstance(nodes, list):
        return (
            {str(node["id"]): node for node in nodes if isinstance(node, dict) and node.get("id") is not None},
            False,
        )
    graph = doc.get("graph")
    if isinstance(graph, dict) and isinstance(graph.get("nodes"), list):
        node_map: Dict[str, Dict[str, Any]] = {}
        for node in graph["nodes"]:
            if not isinstance(node, dict):
                continue
            props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
            cid = props.get("canonical_id")
            if isinstance(cid, str) and cid.strip():
                node_map[cid.strip()] = node
            nid = node.get("id")
            if nid is not None:
                node_map.setdefault(str(nid), node)
                node_map.setdefault(f"n-{nid}", node)
        return node_map, True
    return {}, False


def apply_snapshot(
    graph: Dict[str, Any],
    snapshot: Optional[Dict[str, Any]] = None,
    transient_overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Returns a deep-copied sin-graph (or workspace dict) with snapshot and transient overrides applied.

    1. Base graph structure, topology, and properties are preserved.
    2. Snapshot overrides are layered on matching node IDs (or `properties.canonical_id` for workspace saves).
    3. Missing node IDs are skipped safely without raising an error.
    4. Transient overrides (e.g. temporary solo, audition fader) are applied last.
    """
    resolved = copy.deepcopy(graph)
    node_map, is_workspace = _build_node_map(resolved)

    def _apply_override_map(ov_map: Optional[Dict[str, Any]]) -> None:
        if not ov_map or not isinstance(ov_map, dict):
            return
        for node_id, prop_overrides in ov_map.items():
            node = node_map.get(str(node_id))
            if node is None or not isinstance(prop_overrides, dict):
                continue
            props = node.setdefault("properties", {})
            for prop_path, value in prop_overrides.items():
                _set_nested_prop(props, prop_path, value)
            if (
                is_workspace
                and "slots" not in prop_overrides
                and isinstance(props.get("slots"), list)
                and props["slots"]
            ):
                active_raw = props.get("active_slot")
                try:
                    active_idx = max(0, min(len(props["slots"]) - 1, int(active_raw or 0)))
                except (TypeError, ValueError):
                    active_idx = 0
                slot = props["slots"][active_idx]
                if isinstance(slot, dict):
                    for prop_path, value in prop_overrides.items():
                        if prop_path in _WORKSPACE_SLOT_SYNC_KEYS:
                            slot[prop_path] = copy.deepcopy(value)

    # 1. Apply Snapshot Overrides
    if snapshot and isinstance(snapshot, dict):
        _apply_override_map(snapshot.get("overrides"))

    # 2. Apply Transient Overrides (Audition / Solo)
    _apply_override_map(transient_overrides)

    return resolved


def collect_playlist_snapshot_meta(graph: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Record playlist provenance (id, name, resolved item_ids) for snapshot drift checks."""
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(graph, dict):
        return out
    nodes = graph.get("nodes") if graph.get("format") == "sin-graph" else (
        graph.get("graph", {}).get("nodes") if isinstance(graph.get("graph"), dict) else []
    )
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        src = props.get("source")
        if not isinstance(src, dict) or src.get("type") != "playlist" or src.get("id") is None:
            continue
        node_key = str(props.get("canonical_id") or node.get("id") or "")
        if not node_key:
            continue
        items = props.get("selected_items") if isinstance(props.get("selected_items"), list) else []
        out[node_key] = {
            "playlist_id": int(src["id"]),
            "playlist_name": src.get("name"),
            "item_ids": [it["id"] for it in items if isinstance(it, dict) and it.get("id") is not None],
        }
    return out


def diff_snapshot(
    base_graph: Dict[str, Any],
    modified_graph: Dict[str, Any],
    snapshot_id: str,
    label: str = "",
    root: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Computes a minimal sin-snapshot containing only property deltas between base and modified."""
    base_nodes = {n["id"]: n for n in base_graph.get("nodes", []) if isinstance(n, dict) and "id" in n}
    mod_nodes = {n["id"]: n for n in modified_graph.get("nodes", []) if isinstance(n, dict) and "id" in n}

    overrides: Dict[str, Dict[str, Any]] = {}

    for node_id, mod_node in mod_nodes.items():
        base_node = base_nodes.get(node_id)
        if not base_node:
            continue

        base_props = base_node.get("properties", {}) or {}
        mod_props = mod_node.get("properties", {}) or {}

        node_overrides: Dict[str, Any] = {}

        # Check top-level properties
        all_keys = set(base_props.keys()) | set(mod_props.keys())
        for key in all_keys:
            if key == "field_operators":
                b_ops = base_props.get("field_operators") if isinstance(base_props.get("field_operators"), dict) else {}
                m_ops = mod_props.get("field_operators") if isinstance(mod_props.get("field_operators"), dict) else {}
                for op_key in set(b_ops.keys()) | set(m_ops.keys()):
                    if m_ops.get(op_key) != b_ops.get(op_key):
                        node_overrides[f"field_operators.{op_key}"] = m_ops.get(op_key)
            elif key == "chain":
                # Compare FX modules
                base_chain = {m["id"]: m for m in base_props.get("chain", []) if isinstance(m, dict) and "id" in m}
                mod_chain = {m["id"]: m for m in mod_props.get("chain", []) if isinstance(m, dict) and "id" in m}
                for mod_id, m_mod in mod_chain.items():
                    b_mod = base_chain.get(mod_id, {})
                    if m_mod.get("enabled") != b_mod.get("enabled"):
                        node_overrides[f"chain.{mod_id}.enabled"] = m_mod.get("enabled")
                    m_params = m_mod.get("params", {}) or {}
                    b_params = b_mod.get("params", {}) or {}
                    for p_key, p_val in m_params.items():
                        if p_val != b_params.get(p_key):
                            node_overrides[f"chain.{mod_id}.params.{p_key}"] = p_val
            else:
                b_val = base_props.get(key)
                m_val = mod_props.get(key)
                if b_val != m_val and m_val is not None:
                    node_overrides[key] = m_val

        if node_overrides:
            overrides[node_id] = node_overrides

    final_meta = dict(meta) if meta else {}
    if "playlists" not in final_meta:
        pl_meta = collect_playlist_snapshot_meta(modified_graph)
        if pl_meta:
            final_meta["playlists"] = pl_meta

    return {
        "format": SNAPSHOT_FORMAT,
        "version": SNAPSHOT_VERSION,
        "id": snapshot_id,
        "label": label or snapshot_id,
        "root": root or modified_graph.get("output", "master"),
        "overrides": overrides,
        "meta": final_meta,
    }


def validate_snapshot(graph: Dict[str, Any], snapshot: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validates that a snapshot conforms to schema and refers to valid nodes."""
    errors: List[str] = []

    if not isinstance(snapshot, dict):
        return False, ["Snapshot must be a JSON dictionary"]

    if snapshot.get("format") != SNAPSHOT_FORMAT:
        errors.append(f"Invalid format: expected '{SNAPSHOT_FORMAT}', got '{snapshot.get('format')}'")

    if not snapshot.get("id"):
        errors.append("Snapshot must have a non-empty 'id'")

    overrides = snapshot.get("overrides")
    if not isinstance(overrides, dict):
        errors.append("Snapshot 'overrides' must be a dictionary")
    else:
        from ermes.py.compiler import validate_chain_param_value

        node_map, _ = _build_node_map(graph if isinstance(graph, dict) else {})
        for node_id, prop_dict in overrides.items():
            if not isinstance(prop_dict, dict):
                errors.append(f"Overrides for node '{node_id}' must be a dictionary of property paths")
                continue
            node = node_map.get(str(node_id))
            props = node.get("properties") if isinstance(node, dict) and isinstance(node.get("properties"), dict) else {}
            chain_by_id = {
                str(m.get("id")): m
                for m in (props.get("chain") or [])
                if isinstance(m, dict) and m.get("id") is not None
            }
            for prop_path, value in prop_dict.items():
                if not isinstance(prop_path, str):
                    continue
                parts = prop_path.split(".")
                if len(parts) == 4 and parts[0] == "chain" and parts[2] == "params":
                    mod_id, param_key = parts[1], parts[3]
                    mod = chain_by_id.get(mod_id)
                    mod_type = str(mod.get("type") or "") if isinstance(mod, dict) else ""
                    err = validate_chain_param_value(
                        mod_type, mod_id, param_key, value, node_label=str(node_id)
                    )
                    if err:
                        errors.append(err)

    return len(errors) == 0, errors
