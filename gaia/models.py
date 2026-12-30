from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Table, Boolean, Float, Text, Index, text, UniqueConstraint
from sqlalchemy.orm import relationship
import json
import datetime
from .database import Base

# Association Tables
item_tags = Table(
    "item_tags",
    Base.metadata,
    Column("item_id", Integer, ForeignKey("items.id", ondelete="CASCADE")),
    Column("tag_id", Integer, ForeignKey("tags.id", ondelete="CASCADE"))
)

Index("ix_item_tags_item_id", item_tags.c.item_id)
Index("ix_item_tags_tag_id", item_tags.c.tag_id)

class Item(Base):
    __tablename__ = "items"

    id = Column(Integer, primary_key=True, index=True)
    absolute_path = Column(String, unique=True, index=True, nullable=False)
    vault_id = Column(Integer, ForeignKey("vaults.id", ondelete="RESTRICT"), index=True, nullable=False)
    file_hash = Column(String, index=True, nullable=True) # SHA-256 for integrity
    size_bytes = Column(Integer, nullable=True)
    mime_type = Column(String, nullable=True)
    parent_id = Column(Integer, ForeignKey("items.id", ondelete="CASCADE"), index=True, nullable=True)
    storage_mode = Column(String, nullable=False, default="managed", index=True)
    availability = Column(String, nullable=False, default="ready", index=True)
    rating = Column(Float, nullable=True)
    color = Column(String, nullable=True)
    metadata_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)
    type = Column(String)

    __mapper_args__ = {
        "polymorphic_identity": "item",
        "polymorphic_on": type,
    }

    # Relationships
    tags = relationship("Tag", secondary=item_tags, back_populates="items")
    vault = relationship("Vault", back_populates="items")
    parent = relationship("Item", remote_side=[id], back_populates="children", foreign_keys=[parent_id])
    children = relationship("Item", back_populates="parent", foreign_keys=[parent_id], passive_deletes=True)

    @property
    def attributes(self) -> dict:
        try:
            return json.loads(self.metadata_json or "{}")
        except (TypeError, ValueError):
            return {}

    @attributes.setter
    def attributes(self, value: dict | None) -> None:
        self.metadata_json = json.dumps(value or {})

class MidiItem(Item):
    __tablename__ = "midi_items"
    id = Column(Integer, ForeignKey("items.id"), primary_key=True)
    key = Column(String, nullable=True)
    bpm = Column(Integer, nullable=True)

    __mapper_args__ = {
        "polymorphic_identity": "midi",
    }


class SequenceItem(Item):
    __tablename__ = "sequence_items"
    id = Column(Integer, ForeignKey("items.id"), primary_key=True)

    __mapper_args__ = {
        "polymorphic_identity": "sequence",
    }


class AudioItem(Item):
    __tablename__ = "audio_items"
    id = Column(Integer, ForeignKey("items.id"), primary_key=True)
    
    __mapper_args__ = {
        "polymorphic_identity": "audio",
    }

class TrackItem(AudioItem):
    __tablename__ = "track_items"
    id = Column(Integer, ForeignKey("audio_items.id"), primary_key=True)
    lufs_integrated = Column(Float, nullable=True)
    lufs_short_term_max = Column(Float, nullable=True)
    lufs_momentary_max = Column(Float, nullable=True)
    lufs_median = Column(Float, nullable=True)
    true_peak_dbtp = Column(Float, nullable=True)
    loudness_file_hash = Column(String, nullable=True)
    
    __mapper_args__ = {
        "polymorphic_identity": "track",
    }

class SampleItem(AudioItem):
    __tablename__ = "sample_items"
    id = Column(Integer, ForeignKey("audio_items.id"), primary_key=True)
    key = Column(String, nullable=True)
    bpm = Column(Integer, nullable=True)
    is_loop = Column(Boolean, nullable=False, default=False)
    
    __mapper_args__ = {
        "polymorphic_identity": "sample",
    }


class VideoItem(Item):
    __tablename__ = "video_items"
    id = Column(Integer, ForeignKey("items.id"), primary_key=True)

    __mapper_args__ = {
        "polymorphic_identity": "video",
    }

class FolderItem(Item):
    """Base persistence model for typed folders managed by GAIA."""
    __tablename__ = "collection_items"
    id = Column(Integer, ForeignKey("items.id"), primary_key=True)
    title = Column(String, nullable=True)
    source_kind = Column(String, nullable=False)  # folder | zip | managed
    source_path = Column(String, nullable=True)
    manifest_json = Column(String, nullable=True)
    content_count = Column(Integer, default=0)
    warnings_json = Column(Text, nullable=False, default="[]")

    __mapper_args__ = {
        "polymorphic_identity": "folder",
    }


class CollectionItem(FolderItem):
    """Concrete subtype for an unclassified, generic folder."""

    __mapper_args__ = {
        "polymorphic_identity": "collection",
    }


class MultitrackItem(FolderItem):
    """A folder interpreted as a collection of aligned audio stems."""
    __tablename__ = "multitrack_items"
    id = Column(Integer, ForeignKey("collection_items.id"), primary_key=True)
    stems_json = Column(String, nullable=True)
    key = Column(String, nullable=True)
    bpm = Column(Integer, nullable=True)
    is_valid_length = Column(Boolean, default=True)
    length_variance = Column(Float, default=0.0)

    __mapper_args__ = {
        "polymorphic_identity": "multitrack",
    }


class ZoomH4Item(MultitrackItem):
    """A Zoom H4 multitrack recording folder."""

    __mapper_args__ = {
        "polymorphic_identity": "zoom_h4",
    }


class ProjectItem(FolderItem):
    """Base class for user-created project workflows."""
    __tablename__ = "project_items"
    id = Column(Integer, ForeignKey("collection_items.id"), primary_key=True)
    project_kind = Column(String, nullable=False, default="audio", index=True)
    editor_engine = Column(String, nullable=False, default="sin", index=True)

    __mapper_args__ = {
        "polymorphic_identity": "project",
    }


class ItemReference(Base):
    """A project-scoped, directed edge in GAIA's logical asset graph."""

    __tablename__ = "item_references"
    __table_args__ = (
        Index(
            "uq_item_references_active_master",
            "context_id",
            unique=True,
            sqlite_where=text("is_master = 1"),
        ),
        Index(
            "ix_item_references_membership_lookup",
            "context_id",
            "from_item_id",
            "relation_kind",
            "visible_in_folder",
            "to_item_id",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    context_id = Column(Integer, ForeignKey("items.id", ondelete="CASCADE"), nullable=False, index=True)
    from_item_id = Column(Integer, ForeignKey("items.id", ondelete="RESTRICT"), nullable=False, index=True)
    to_item_id = Column(Integer, ForeignKey("items.id", ondelete="RESTRICT"), nullable=False, index=True)
    relation_kind = Column(String, nullable=False, default="use")
    visible_in_folder = Column(Boolean, nullable=False, default=False, server_default=text("0"))
    stage_name = Column(String, nullable=True)
    revision_label = Column(String, nullable=True)
    is_master = Column(Boolean, nullable=False, default=False)
    metadata_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)

    context = relationship("Item", foreign_keys=[context_id])
    from_item = relationship("Item", foreign_keys=[from_item_id])
    to_item = relationship("Item", foreign_keys=[to_item_id])

    @property
    def attributes(self) -> dict:
        try:
            return json.loads(self.metadata_json or "{}")
        except (TypeError, ValueError):
            return {}

    @attributes.setter
    def attributes(self, value: dict | None) -> None:
        self.metadata_json = json.dumps(value or {})

    @property
    def tags(self) -> list[str]:
        values = self.attributes.get("tags", [])
        return [str(value) for value in values if str(value).strip()]

class Tag(Base):
    __tablename__ = "tags"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True, nullable=False)

    items = relationship("Item", secondary=item_tags, back_populates="tags")

class Vault(Base):
    """A user-defined asset space with its own import policy and history."""
    __tablename__ = "vaults"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True, nullable=False)
    description = Column(String, nullable=True)
    preset = Column(String, nullable=False, default="general")
    rules_json = Column(Text, nullable=False, default="{}")
    storage_key = Column(String, unique=True, index=True, nullable=False)
    custom_path = Column(String, nullable=True)
    custom_layout = Column(String, nullable=False, default="root")
    preview = Column(String, nullable=False, default="quick")
    is_portable = Column(Boolean, nullable=False, default=False)
    is_permanent = Column(Boolean, nullable=False, default=True)
    vault_uid = Column(String, nullable=True, index=True)
    volume_label = Column(String, nullable=True)
    volume_rel_path = Column(String, nullable=True)
    portable_rev = Column(Integer, nullable=False, default=0)
    last_portable_sync_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    items = relationship("Item", back_populates="vault")
    import_logs = relationship("VaultImportLog", back_populates="vault", cascade="all, delete-orphan")
    mirrors = relationship("VaultMirror", back_populates="vault", cascade="all, delete-orphan")


class VaultMirror(Base):
    """A watched external folder mirrored into a vault as 1-1 references or distilled copies."""
    __tablename__ = "vault_mirrors"
    __table_args__ = (
        UniqueConstraint("vault_id", "source_path", name="uq_vault_mirror_source"),
    )

    id = Column(Integer, primary_key=True, index=True)
    vault_id = Column(Integer, ForeignKey("vaults.id", ondelete="CASCADE"), nullable=False, index=True)
    source_path = Column(String, nullable=False, index=True)
    target_folder_path = Column(String, nullable=False, default="")
    root_item_id = Column(Integer, ForeignKey("items.id", ondelete="SET NULL"), nullable=True, index=True)
    mode = Column(String, nullable=False, default="reference_1to1")  # "reference_1to1" | "distill_copy"
    enabled = Column(Boolean, nullable=False, default=True)
    last_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)

    vault = relationship("Vault", back_populates="mirrors")
    root_item = relationship("Item", foreign_keys=[root_item_id])


class VaultImportLog(Base):
    __tablename__ = "vault_import_logs"

    id = Column(Integer, primary_key=True, index=True)
    vault_id = Column(Integer, ForeignKey("vaults.id", ondelete="CASCADE"), nullable=False, index=True)
    source_path = Column(String, nullable=False)
    item_id = Column(Integer, ForeignKey("items.id", ondelete="SET NULL"), nullable=True)
    status = Column(String, nullable=False)  # imported | duplicate | rejected | failed
    action = Column(String, nullable=False, default="imported")
    detail = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    vault = relationship("Vault", back_populates="import_logs")


class SinMetadataProposal(Base):
    """A metadata edit staged by SIN for GAIA to review and apply.

    The target is intentionally stored as GAIA's stable item locator rather
    than as a foreign key: a proposal remains reviewable when an asset has
    since been moved or deleted.
    """

    __tablename__ = "sin_metadata_proposals"

    id = Column(Integer, primary_key=True, index=True)
    asset_ref = Column(String, nullable=False, index=True)
    absolute_path = Column(String, nullable=False, index=True)
    field = Column(String, nullable=False, index=True)
    proposed_value_json = Column(Text, nullable=False)
    previous_value_json = Column(Text, nullable=True)
    source_node_id = Column(Integer, nullable=True)
    status = Column(String, nullable=False, default="pending", index=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)
    resolved_at = Column(DateTime, nullable=True)


Index(
    "ix_sin_metadata_proposals_pending_target",
    SinMetadataProposal.asset_ref,
    SinMetadataProposal.field,
    SinMetadataProposal.status,
)


class Playlist(Base):
    """A horizontal, vault-agnostic collection of arbitrary items."""

    __tablename__ = "playlists"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow, nullable=False)

    entries = relationship("PlaylistItem", back_populates="playlist", cascade="all, delete-orphan", order_by="PlaylistItem.position, PlaylistItem.id")


class PlaylistItem(Base):
    """An ordered pointer from a playlist to an arbitrary GAIA item."""

    __tablename__ = "playlist_items"
    __table_args__ = (
        UniqueConstraint("playlist_id", "item_id", name="uq_playlist_item"),
    )

    id = Column(Integer, primary_key=True, index=True)
    playlist_id = Column(Integer, ForeignKey("playlists.id", ondelete="CASCADE"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("items.id", ondelete="CASCADE"), nullable=False, index=True)
    position = Column(Integer, default=0, nullable=False)
    added_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)

    playlist = relationship("Playlist", back_populates="entries")
    item = relationship("Item")


class TrashEntry(Base):
    """Restorable soft-deleted item/subtree snapshot held inside `<vault_store>/.gaia/trash/`."""

    __tablename__ = "trash_entries"

    id = Column(Integer, primary_key=True, index=True)
    trash_uid = Column(String, unique=True, nullable=False, index=True)
    vault_id = Column(Integer, ForeignKey("vaults.id", ondelete="CASCADE"), nullable=False, index=True)
    original_item_id = Column(Integer, nullable=True, index=True)
    original_parent_id = Column(Integer, nullable=True)
    original_path = Column(String, nullable=False)
    relative_path = Column(String, nullable=True)
    item_type = Column(String, nullable=False, default="item")
    title = Column(String, nullable=False)
    storage_mode = Column(String, nullable=False, default="managed")
    trashed_path = Column(String, nullable=True)
    size_bytes = Column(Integer, nullable=True)
    snapshot_json = Column(Text, nullable=False, default="{}")
    actor = Column(String, nullable=False, default="ui")
    history_op_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class VaultHistory(Base):
    """Append-only audit trail of library mutations supporting undo and vault reconstruction."""

    __tablename__ = "vault_history"

    id = Column(Integer, primary_key=True, index=True)
    ts = Column(DateTime, default=datetime.datetime.utcnow, nullable=False, index=True)
    vault_id = Column(Integer, ForeignKey("vaults.id", ondelete="SET NULL"), nullable=True, index=True)
    rev = Column(Integer, nullable=True)
    actor = Column(String, nullable=False, default="ui", index=True)
    op = Column(String, nullable=False, index=True)
    batch_id = Column(String, nullable=True, index=True)
    summary = Column(String, nullable=False)
    before_json = Column(Text, nullable=False, default="{}")
    after_json = Column(Text, nullable=False, default="{}")
    undone_at = Column(DateTime, nullable=True)


