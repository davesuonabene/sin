from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session
from typing import Any

from .. import crud, models, schemas, database

router = APIRouter(
    prefix="/tags",
    tags=["tags"],
)

@router.post("/", response_model=schemas.Tag)
def create_tag(
    tag: schemas.TagCreate,
    db: Session = Depends(database.get_db),
    if_not_exists: bool = False,
):
    clean = (tag.name or "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="Tag name cannot be empty")
    db_tag = crud.get_tag_by_name(db, name=clean)
    if db_tag:
        if if_not_exists:
            return db_tag
        raise HTTPException(status_code=400, detail="Tag already exists")
    return crud.create_tag(db=db, tag=schemas.TagCreate(name=clean))

@router.get("/")
def read_tags(
    skip: int = 0,
    limit: int = 1000,
    include_counts: bool = False,
    db: Session = Depends(database.get_db),
) -> Any:
    if not include_counts:
        tags = crud.get_tags(db, skip=skip, limit=limit)
        return [schemas.Tag.model_validate(t) for t in tags]
    rows = (
        db.query(
            models.Tag.id,
            models.Tag.name,
            func.count(models.item_tags.c.item_id).label("item_count"),
        )
        .outerjoin(models.item_tags, models.item_tags.c.tag_id == models.Tag.id)
        .group_by(models.Tag.id)
        .order_by(func.lower(models.Tag.name))
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [{"id": int(r[0]), "name": r[1], "item_count": int(r[2] or 0)} for r in rows]

@router.get("/{tag_id}", response_model=schemas.Tag)
def read_tag(tag_id: int, db: Session = Depends(database.get_db)):
    db_tag = crud.get_tag(db, tag_id=tag_id)
    if db_tag is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    return db_tag


@router.patch("/{tag_id}", response_model=schemas.Tag)
def update_tag(tag_id: int, req: schemas.TagUpdate, db: Session = Depends(database.get_db)):
    db_tag = crud.get_tag(db, tag_id=tag_id)
    if db_tag is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    clean = (req.name or "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="Tag name cannot be empty")
    existing = (
        db.query(models.Tag)
        .filter(func.lower(models.Tag.name) == clean.casefold(), models.Tag.id != tag_id)
        .first()
    )
    if existing:
        # Merge source tag into target tag cleanly without duplicate item_tags rows
        existing_item_ids = {
            r[0]
            for r in db.execute(
                models.item_tags.select().with_only_columns(models.item_tags.c.item_id)
                .where(models.item_tags.c.tag_id == existing.id)
            ).fetchall()
        }
        source_item_ids = [
            r[0]
            for r in db.execute(
                models.item_tags.select().with_only_columns(models.item_tags.c.item_id)
                .where(models.item_tags.c.tag_id == tag_id)
            ).fetchall()
        ]
        for iid in source_item_ids:
            if iid not in existing_item_ids:
                db.execute(models.item_tags.insert().values(item_id=iid, tag_id=existing.id))
        db.execute(models.item_tags.delete().where(models.item_tags.c.tag_id == tag_id))
        db.delete(db_tag)
        db.commit()
        db.refresh(existing)
        return existing
    db_tag.name = clean
    db.commit()
    db.refresh(db_tag)
    return db_tag


@router.delete("/{tag_id}")
def delete_tag(tag_id: int, db: Session = Depends(database.get_db)):
    db_tag = crud.get_tag(db, tag_id=tag_id)
    if db_tag is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    name = db_tag.name
    db.execute(models.item_tags.delete().where(models.item_tags.c.tag_id == tag_id))
    db.delete(db_tag)
    db.commit()
    return {"ok": True, "deleted_id": tag_id, "name": name}
