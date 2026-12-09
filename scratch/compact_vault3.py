#!/usr/bin/env python3
"""Merge/remove the 7 duplicate Vault 3 pairs and move every surviving zoom_h4
multitrack folder inside its owning project folder, updating gaia.db and project.json."""

from __future__ import annotations

import argparse
import copy
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from gaia import crud, database, deletion_service, models, portable_vaults, project_manifest, project_service, reference_service, schemas, vaults  # noqa: E402
from gaia.editor import checkpoints, session_service  # noqa: E402

VAULT_ID = 3

# (keep_mt_id, keep_proj_id, drop_mt_id, drop_proj_id, note)
DUPLICATE_PLANS: list[tuple[int, int, int, int, str]] = [
    (4327, 4720, 4479, 16792, "keep '260816_152819 footsteps' (4 derived, tagged); drop 'walking leafs'"),
    (4330, 6076, 4469, 6081, "keep '260816_152853 rain-forest' (merge TrMic-rain.wav from rain 1 edits)"),
    (4472, 6080, 4342, 16768, "keep 'raining under tree edits' (2 derived); drop '260816_153310'"),
    (4348, 6077, 4458, 16788, "keep '260816_161340 rock perc' (4 derived, 4 tags); drop 'clicks'"),
    (4461, 16789, 4362, 16772, "keep friendly 'hits and leafs'; drop '260816_171020'"),
    (4465, 16790, 4366, 16773, "keep friendly 'hits sampled'; drop '260816_171112'"),
    (4455, 16787, 4370, 16774, "keep friendly 'ROCKS_0'; drop '260816_171833'"),
]


def check_external_links(db, drop_proj_id: int, drop_mt_id: int) -> dict[str, list[Any]]:
    mt_children = [r[0] for r in db.query(models.Item.id).filter(models.Item.parent_id == drop_mt_id).all()]
    proj_children = [r[0] for r in db.query(models.Item.id).filter(models.Item.parent_id == drop_proj_id).all()]
    all_drop_ids = [drop_proj_id, drop_mt_id, *mt_children, *proj_children]

    ext_refs = (
        db.query(models.ItemReference)
        .filter(
            (models.ItemReference.to_item_id.in_(all_drop_ids)) | (models.ItemReference.from_item_id.in_(all_drop_ids)),
            models.ItemReference.context_id != drop_proj_id,
        )
        .all()
    )
    pl_items = (
        db.query(models.PlaylistItem)
        .filter(models.PlaylistItem.item_id.in_(all_drop_ids))
        .all()
    ) if hasattr(models, "PlaylistItem") else []
    return {
        "ext_refs": [(r.id, r.context_id, r.from_item_id, r.to_item_id, r.relation_kind) for r in ext_refs],
        "playlists": [(p.playlist_id, p.item_id) for p in pl_items],
        "proj_children": proj_children,
    }


def rewrite_project_json_paths(db, project: models.ProjectItem, extra_ops: list[dict[str, str]] | None = None) -> int:
    """Update sin-graph sample filepaths from live DB item absolute_path rows and persist."""
    env = project_manifest.read_project_session(project)
    if not isinstance(env, dict) or env.get("engine") != "sin":
        return 0
    sdata = copy.deepcopy(env.get("data") or {})
    graph = sdata.get("graph")
    if not isinstance(graph, dict):
        return 0
    changed = 0
    for node in graph.get("nodes", []):
        if node.get("type") != "sample":
            continue
        props = node.get("properties") or {}
        aref = props.get("asset_ref")
        if aref is None:
            continue
        item_row = crud.get_item(db, int(aref))
        if not item_row:
            continue
        new_fp = Path(item_row.absolute_path).resolve().as_posix()
        if props.get("filepath") != new_fp:
            props["filepath"] = new_fp
            changed += 1
    if extra_ops:
        all_ops = []
        for op in extra_ops:
            all_ops.append(op)
            all_ops.append({"source": Path(op["source"]).as_posix(), "target": Path(op["target"]).as_posix()})
        rewritten = vaults._replace_path_values(sdata, all_ops, preserve_source_paths=True)
        if rewritten != sdata:
            sdata = rewritten
            changed += 1
    if changed:
        session_service.save_project_session(db, project.id, "sin", sdata)
    return changed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.dry_run and not args.apply:
        args.dry_run = True

    db = database.SessionLocal()
    try:
        portable_vaults.ensure_vault_online(db, VAULT_ID)
        vault = vaults.get_vault(db, VAULT_ID)
        assert vault is not None
        vault_store = vaults.vault_store(vault).resolve()

        print("=== Duplicate Merge / Removal Plan ===")
        drop_mt_ids: set[int] = set()
        drop_proj_ids: set[int] = set()
        for keep_mt, keep_p, drop_mt, drop_p, note in DUPLICATE_PLANS:
            keep_mt_row = crud.get_item(db, keep_mt)
            keep_p_row = crud.get_item(db, keep_p)
            drop_mt_row = crud.get_item(db, drop_mt)
            drop_p_row = crud.get_item(db, drop_p)
            if not (drop_mt_row and drop_p_row):
                print(f"  [SKIP already absent] drop=({drop_mt},{drop_p}) | {note}")
                continue
            links = check_external_links(db, drop_p, drop_mt)
            print(f"  {note}")
            print(f"    keep=({keep_mt},{keep_p}) drop=({drop_mt},{drop_p}) ext_refs={links['ext_refs']} pl={links['playlists']} drop_proj_children={links['proj_children']}")
            drop_mt_ids.add(drop_mt)
            drop_proj_ids.add(drop_p)

        # Inspect derived files on P[6081] to merge into P[6076]
        if 6081 in drop_proj_ids:
            derived_6081 = db.query(models.Item).filter(models.Item.parent_id == 6081).all()
            print(f"  P[6081] derived items to migrate to P[6076]: {[(d.id, Path(d.absolute_path).name) for d in derived_6081]}")

        # Plan moving all surviving zoom_h4 folders into their project folder
        projs = (
            db.query(models.ProjectItem)
            .filter(models.ProjectItem.vault_id == VAULT_ID, models.ProjectItem.type == "project")
            .order_by(models.ProjectItem.id)
            .all()
        )
        move_plan: list[tuple[models.ProjectItem, models.FolderItem]] = []
        for p in projs:
            if p.id in drop_proj_ids:
                continue
            use_refs = (
                db.query(models.ItemReference)
                .filter(
                    models.ItemReference.context_id == p.id,
                    models.ItemReference.from_item_id == p.id,
                    models.ItemReference.relation_kind == "use",
                )
                .all()
            )
            for ref in use_refs:
                target = crud.get_item(db, ref.to_item_id)
                if target and target.type == "zoom_h4" and target.parent_id != p.id:
                    move_plan.append((p, target))

        print(f"\n=== Compaction Move Plan ({len(move_plan)} surviving multitracks) ===")
        for p, mt in move_plan[:10]:
            print(f"  MT[{mt.id}] '{Path(mt.absolute_path).name}' -> inside PROJ[{p.id}] '{Path(p.absolute_path).name}'")
        if len(move_plan) > 10:
            print(f"  ... ({len(move_plan) - 10} more)")

        if not args.apply:
            print("\nDry run complete. Re-run with --apply to execute.")
            return

        # 1. Move P[6081] derived file ([6129] TrMic-rain.wav) in-place into P[6076] (keeping id=6129 for FIELD LOOPS [6085])
        if 6081 in drop_proj_ids:
            derived_6081 = db.query(models.Item).filter(models.Item.parent_id == 6081).all()
            keep_p6076 = db.query(models.ProjectItem).filter(models.ProjectItem.id == 6076).first()
            assert keep_p6076 is not None
            checkpoints.create_checkpoint(db, 6076, label="Pre-duplicate merge checkpoint")
            dest_dir = project_service.project_stage_directory(keep_p6076, "derived")
            dest_dir.mkdir(parents=True, exist_ok=True)
            move_ops: list[dict[str, str]] = []
            affected_ext_ctxs: set[int] = set()
            for d_item in derived_6081:
                src_p = Path(d_item.absolute_path).resolve()
                dest_p = project_service._unique_destination(dest_dir, src_p.name)
                if src_p.is_file():
                    src_p.replace(dest_p)
                    move_ops.append({"source": str(src_p), "target": str(dest_p)})
                d_item.parent_id = 6076
                d_item.absolute_path = str(dest_p.resolve())
                # Reassign P[6081]'s internal derived edge to P[6076] / MT[4330]
                internal_refs = db.query(models.ItemReference).filter(
                    models.ItemReference.context_id == 6081,
                    models.ItemReference.to_item_id == d_item.id,
                ).all()
                if internal_refs:
                    for ref in internal_refs:
                        ref.context_id = 6076
                        ref.from_item_id = 4330
                        ref.is_master = False
                else:
                    reference_service.create_reference(
                        db,
                        schemas.ProjectReferenceCreate(
                            from_item_id=4330,
                            to_item_id=d_item.id,
                            relation_kind="derived",
                            stage_name="derived",
                            is_master=False,
                        ),
                        context_id=6076,
                        commit=False,
                    )
                ext_ctxs = db.query(models.ItemReference.context_id).filter(
                    models.ItemReference.to_item_id == d_item.id,
                    models.ItemReference.context_id != 6076,
                ).all()
                affected_ext_ctxs.update(int(row[0]) for row in ext_ctxs if row[0] is not None)
                print(f"  Moved derived [{d_item.id}] '{src_p.name}' -> P[6076] ({dest_p.name})")

            db.flush()
            if move_ops:
                vaults.rewrite_managed_paths(db.connection(), move_ops, preserve_source_paths=True)
            db.commit()
            project_service.sync_project_manifest(db, 6076)
            for ext_cid in affected_ext_ctxs:
                ext_proj = db.query(models.ProjectItem).filter(models.ProjectItem.id == ext_cid).first()
                if ext_proj:
                    checkpoints.create_checkpoint(db, ext_cid, label="Pre-upstream derived merge")
                    rewrite_project_json_paths(db, ext_proj, extra_ops=move_ops)
                    project_service.sync_project_manifest(db, ext_cid)
                    portable_vaults.sync_after_mutation(db, ext_proj.vault_id)
                    print(f"  Updated external consumer project [{ext_cid}] after derived move")

        # 2. Delete redundant duplicate projects FIRST, then redundant duplicate multitracks
        for keep_mt, keep_p, drop_mt, drop_p, note in DUPLICATE_PLANS:
            if drop_p not in drop_proj_ids:
                continue
            # Also copy any tags from dropped items onto kept project/mt just in case
            kept_mt_row = crud.get_item(db, keep_mt)
            drop_mt_row = crud.get_item(db, drop_mt)
            if kept_mt_row and drop_mt_row and getattr(drop_mt_row, "tags", None):
                merged_tags = list({t.name for t in (kept_mt_row.tags or [])} | {t.name for t in (drop_mt_row.tags or [])})
                crud.set_item_tags(db, keep_mt, merged_tags)

            res_p = deletion_service.delete_entries(db, [schemas.ItemDeleteLocator(kind="item", item_id=drop_p)])
            res_m = deletion_service.delete_entries(db, [schemas.ItemDeleteLocator(kind="item", item_id=drop_mt)])
            print(f"  Deleted duplicate proj={drop_p}, mt={drop_mt}: {note}")

        # 3. Physically move each surviving zoom_h4 multitrack folder into its project folder
        moved_count = 0
        updated_jsons = 0
        for p, mt in move_plan:
            p_live = db.query(models.ProjectItem).filter(models.ProjectItem.id == p.id).first()
            mt_live = db.query(models.FolderItem).filter(models.FolderItem.id == mt.id).first()
            if not (p_live and mt_live):
                continue
            orig_path = Path(mt_live.absolute_path).resolve()
            proj_dir = Path(p_live.absolute_path).resolve()
            if not orig_path.is_dir() or not proj_dir.is_dir():
                raise RuntimeError(f"Missing folder for MT[{mt_live.id}]={orig_path} or PROJ[{p_live.id}]={proj_dir}")
            if orig_path.parent == proj_dir:
                continue

            checkpoints.create_checkpoint(db, p_live.id, label="Pre-compaction checkpoint")
            mt_dest = project_service._unique_destination(proj_dir, orig_path.name)
            orig_path.replace(mt_dest)
            op = [{"source": str(orig_path), "target": str(mt_dest)}]

            stack: list[tuple[models.Item, Path]] = [(mt_live, mt_dest)]
            while stack:
                current, current_dest = stack.pop()
                current.vault_id = p_live.vault_id
                current.absolute_path = str(current_dest.resolve())
                if current.metadata_json and current.metadata_json != "{}":
                    try:
                        current.metadata_json = json.dumps(
                            vaults._replace_path_values(
                                json.loads(current.metadata_json),
                                op,
                                preserve_source_paths=True,
                            )
                        )
                    except (TypeError, ValueError):
                        pass
                if isinstance(current, models.FolderItem) and current.manifest_json:
                    try:
                        current.manifest_json = json.dumps(
                            vaults._replace_path_values(
                                json.loads(current.manifest_json),
                                op,
                                preserve_source_paths=True,
                            )
                        )
                    except (TypeError, ValueError):
                        pass
                if isinstance(current, models.MultitrackItem) and current.stems_json:
                    try:
                        current.stems_json = json.dumps(
                            vaults._replace_path_values(
                                json.loads(current.stems_json),
                                op,
                            )
                        )
                    except (TypeError, ValueError):
                        pass
                for child in list(getattr(current, "children", []) or []):
                    try:
                        child_rel = Path(child.absolute_path).resolve().relative_to(orig_path)
                        stack.append((child, mt_dest / child_rel))
                    except ValueError:
                        stack.append((child, mt_dest / Path(child.absolute_path).name))

            mt_live.parent_id = p_live.id
            if mt_live.source_path and os.path.normcase(str(Path(mt_live.source_path).resolve())) == os.path.normcase(str(orig_path)):
                mt_live.source_path = str(mt_dest.resolve())
            p_live.content_count = project_service._count_folder_contents(db, p_live.id, p_live.id, None)
            db.flush()
            vaults.rewrite_managed_paths(db.connection(), op, preserve_source_paths=True)
            db.commit()
            project_service.sync_project_manifest(db, p_live.id)
            moved_count += 1
            updated_jsons += rewrite_project_json_paths(db, p_live)

        portable_vaults.sync_after_mutation(db, VAULT_ID)
        print(f"\nCompaction complete! Moved {moved_count} multitracks into project folders, updated {updated_jsons} sin-graph sample paths.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
