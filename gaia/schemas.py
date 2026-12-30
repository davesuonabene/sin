from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import Any, List, Optional, Literal
from datetime import datetime

from . import link_kinds

# Tags
class TagBase(BaseModel):
    name: str

class TagCreate(TagBase):
    pass

class Tag(TagBase):
    id: int
    model_config = ConfigDict(from_attributes=True)

# Items
class ItemBase(BaseModel):
    absolute_path: str
    file_hash: Optional[str] = None
    size_bytes: Optional[int] = None
    mime_type: Optional[str] = None
    vault_id: Optional[int] = None
    parent_id: Optional[int] = None
    storage_mode: Literal["managed", "external_reference"] = "managed"
    availability: Literal["pending", "transferring", "ready", "available", "missing", "failed"] = "ready"
    rating: Optional[float] = None
    color: Optional[str] = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("availability", mode="before")
    @classmethod
    def _normalize_availability(cls, value: Any) -> str:
        if value in {"available", None, ""}:
            return "ready"
        return str(value)

class ItemCreate(ItemBase):
    type: str = "item"

class ItemUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Optional[str] = None
    title: Optional[str] = None
    author: Optional[str] = None
    album: Optional[str] = None
    album_artist: Optional[str] = None
    release_year: Optional[int] = None
    genre: Optional[str] = None
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    comment: Optional[str] = None
    bpm: Optional[int] = None
    key: Optional[str] = None
    is_loop: Optional[bool] = None
    lufs_integrated: Optional[float] = None
    lufs_short_term_max: Optional[float] = None
    lufs_momentary_max: Optional[float] = None
    lufs_median: Optional[float] = None
    true_peak_dbtp: Optional[float] = None
    loudness_file_hash: Optional[str] = None
    rating: Optional[float] = None
    color: Optional[str] = None
    attributes: Optional[dict[str, Any]] = None
    tags: Optional[List[str]] = None


class SequenceSaveRequest(BaseModel):
    name: str
    format: str = "sin-sequence"
    version: int = 1
    channels: List[dict]


class CollectionContentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = None
    author: Optional[str] = None
    album: Optional[str] = None
    album_artist: Optional[str] = None
    release_year: Optional[int] = None
    genre: Optional[str] = None
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    comment: Optional[str] = None
    type: Optional[str] = None
    bpm: Optional[int] = None
    key: Optional[str] = None
    is_loop: Optional[bool] = None
    rating: Optional[float] = None
    color: Optional[str] = None
    tags: Optional[List[str]] = None


ProposalField = Literal["key", "bpm"]


class SinMetadataProposalCreate(BaseModel):
    """A library metadata change requested by SIN, pending GAIA review."""

    asset_ref: Optional[str] = None
    absolute_path: str
    field: ProposalField
    proposed_value: Any
    previous_value: Any = None
    source_node_id: Optional[int] = None


class SinMetadataProposal(BaseModel):
    id: int
    asset_ref: str
    absolute_path: str
    field: ProposalField
    proposed_value: Any
    previous_value: Any = None
    source_node_id: Optional[int] = None
    status: Literal["pending", "accepted", "rejected"]
    created_at: datetime
    updated_at: datetime
    resolved_at: Optional[datetime] = None

class StemInfo(BaseModel):
    filename: str
    relative_path: str
    absolute_path: str
    duration_seconds: float = 0.0
    sample_rate: int = 44100
    channels: int = 2
    frames: int = 0
    stem_type: str = "Other"


class CollectionContent(BaseModel):
    index: int
    filename: str
    title: Optional[str] = None
    author: Optional[str] = None
    album: Optional[str] = None
    album_artist: Optional[str] = None
    release_year: Optional[int] = None
    genre: Optional[str] = None
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    comment: Optional[str] = None
    audio_metadata: dict[str, Any] = Field(default_factory=dict)
    relative_path: str
    source_path: Optional[str] = None
    type: str = "file"
    mime_type: Optional[str] = None
    size_bytes: Optional[int] = None
    duration_seconds: Optional[float] = None
    bpm: Optional[int] = None
    key: Optional[str] = None
    is_loop: Optional[bool] = None
    lufs_integrated: Optional[float] = None
    lufs_short_term_max: Optional[float] = None
    lufs_momentary_max: Optional[float] = None
    lufs_median: Optional[float] = None
    true_peak_dbtp: Optional[float] = None
    rating: Optional[float] = None
    color: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    streamable: bool = False
    child_id: Optional[int] = None
    storage_mode: Literal["managed", "external_reference"] = "managed"
    availability: Literal["pending", "transferring", "ready", "available", "missing", "failed"] = "ready"

    @field_validator("availability", mode="before")
    @classmethod
    def _normalize_availability(cls, value: Any) -> str:
        if value in {"available", None, ""}:
            return "ready"
        return str(value)


class CollectionContentPage(BaseModel):
    contents: List[CollectionContent] = Field(default_factory=list)
    offset: int = 0
    limit: int = 0
    total: int = 0
    has_more: bool = False


class ItemSummary(BaseModel):
    absolute_path: str
    size_bytes: Optional[int] = None
    mime_type: Optional[str] = None
    vault_id: int
    parent_id: Optional[int] = None
    storage_mode: Literal["managed", "external_reference"] = "managed"
    availability: Literal["pending", "transferring", "ready", "available", "missing", "failed"] = "ready"
    rating: Optional[float] = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("availability", mode="before")
    @classmethod
    def _normalize_availability(cls, value: Any) -> str:
        if value in {"available", None, ""}:
            return "ready"
        return str(value)
    id: int
    created_at: datetime
    updated_at: datetime
    type: str
    title: Optional[str] = None
    author: Optional[str] = None
    album: Optional[str] = None
    album_artist: Optional[str] = None
    release_year: Optional[int] = None
    genre: Optional[str] = None
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    comment: Optional[str] = None
    duration_seconds: Optional[float] = None
    key: Optional[str] = None
    bpm: Optional[int] = None
    is_loop: Optional[bool] = None
    lufs_integrated: Optional[float] = None
    lufs_short_term_max: Optional[float] = None
    lufs_momentary_max: Optional[float] = None
    lufs_median: Optional[float] = None
    true_peak_dbtp: Optional[float] = None
    rating: Optional[float] = None
    color: Optional[str] = None
    source_kind: Optional[str] = None
    source_path: Optional[str] = None
    project_kind: Optional[str] = None
    editor_engine: Optional[str] = None
    content_count: Optional[int] = None
    content_types: List[str] = Field(default_factory=list)
    content_tags: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    matches_query: bool = False


class Item(ItemBase):
    id: int
    created_at: datetime
    updated_at: datetime
    type: str
    parent_id: Optional[int] = None
    title: Optional[str] = None
    author: Optional[str] = None
    album: Optional[str] = None
    album_artist: Optional[str] = None
    release_year: Optional[int] = None
    genre: Optional[str] = None
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    comment: Optional[str] = None
    audio_metadata: dict[str, Any] = Field(default_factory=dict)
    key: Optional[str] = None
    bpm: Optional[int] = None
    is_loop: Optional[bool] = None
    lufs_integrated: Optional[float] = None
    lufs_short_term_max: Optional[float] = None
    lufs_momentary_max: Optional[float] = None
    lufs_median: Optional[float] = None
    true_peak_dbtp: Optional[float] = None
    stems: Optional[List[StemInfo]] = None
    is_valid_length: Optional[bool] = None
    length_variance: Optional[float] = None
    source_kind: Optional[str] = None
    source_path: Optional[str] = None
    project_kind: Optional[str] = None
    editor_engine: Optional[str] = None
    content_count: Optional[int] = None
    contents: Optional[List[CollectionContent]] = None
    warnings: List[str] = Field(default_factory=list)
    tags: List[Tag] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)

class ItemLocation(BaseModel):
    item_id: int
    vault_id: int
    vault_name: str
    ancestor_ids: List[int] = Field(default_factory=list)
    folder_path: Optional[str] = None
    title: Optional[str] = None
    filename: Optional[str] = None
    type: str
    alias_folders: List[dict[str, Any]] = Field(default_factory=list)

class MoveItemsRequest(BaseModel):
    item_ids: List[int]
    vault_id: int
    mode: Literal["move", "copy"] = "move"
    move_confirmed: bool = False

class AudioItemCreate(ItemCreate):
    type: str = "audio"

class AudioItem(Item):
    pass

class TrackItemCreate(AudioItemCreate):
    type: str = "track"
    title: Optional[str] = None
    author: Optional[str] = None
    album: Optional[str] = None
    album_artist: Optional[str] = None
    release_year: Optional[int] = None
    genre: Optional[str] = None
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    comment: Optional[str] = None

class TrackItem(AudioItem):
    lufs_integrated: Optional[float] = None
    lufs_short_term_max: Optional[float] = None
    lufs_momentary_max: Optional[float] = None
    lufs_median: Optional[float] = None
    true_peak_dbtp: Optional[float] = None

class SampleItemCreate(AudioItemCreate):
    type: str = "sample"
    key: Optional[str] = None
    bpm: Optional[int] = None
    is_loop: bool = False

class SampleItem(AudioItem):
    key: Optional[str] = None
    bpm: Optional[int] = None
    is_loop: bool = False

class VideoItemCreate(ItemCreate):
    type: str = "video"

class VideoItem(Item):
    pass

class MidiItemCreate(ItemCreate):
    type: str = "midi"
    key: Optional[str] = None
    bpm: Optional[int] = None

class MidiItem(Item):
    key: Optional[str] = None
    bpm: Optional[int] = None

class CollectionItemCreate(ItemCreate):
    type: str = "collection"
    title: Optional[str] = None
    source_kind: str = "folder"
    source_path: Optional[str] = None
    contents: List[CollectionContent] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class FolderItemCreate(CollectionItemCreate):
    type: str = "folder"


class CollectionItem(Item):
    title: Optional[str] = None
    source_kind: Optional[str] = None
    source_path: Optional[str] = None
    content_count: int = 0
    contents: List[CollectionContent] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class FolderItem(CollectionItem):
    pass


class MultitrackItemCreate(CollectionItemCreate):
    type: str = "multitrack"
    stems: List[StemInfo] = Field(default_factory=list)
    key: Optional[str] = None
    bpm: Optional[int] = None
    is_valid_length: bool = True
    length_variance: float = 0.0


class ZoomH4ItemCreate(MultitrackItemCreate):
    type: str = "zoom_h4"


class MultitrackItem(Item):
    stems: List[StemInfo] = Field(default_factory=list)
    key: Optional[str] = None
    bpm: Optional[int] = None
    is_valid_length: bool = True
    length_variance: float = 0.0


class ZoomH4Item(MultitrackItem):
    pass


class ProjectItemCreate(CollectionItemCreate):
    type: str = "project"
    source_kind: str = "managed"
    project_kind: str = "audio"
    editor_engine: str = "sin"


class ProjectItem(CollectionItem):
    project_kind: Optional[str] = None
    editor_engine: Optional[str] = None

# Requests
class ImportPreviewRequest(BaseModel):
    source_path: str
    vault_id: Optional[int] = None
    progressive: bool = False


class ImportPreviewSkipFolderRequest(BaseModel):
    folder_path: str
    skip: bool = True


class ImportJobCreateRequest(BaseModel):
    preview_id: str
    transfer_mode: Literal["move", "copy", "keep"] = "copy"
    move_confirmed: bool = False
    skip_track_analysis: bool = False
    folder_assignments: dict[str, str] = Field(default_factory=dict)
    item_types: dict[int, str] = Field(default_factory=dict)
    excluded_indexes: List[int] = Field(default_factory=list)
    excluded_types: List[str] = Field(default_factory=list)
    excluded_extensions: List[str] = Field(default_factory=list)
    conflict_action: Optional[Literal["skip", "new_snapshot"]] = None


class CollectItemsRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)


class FolderDissolveResponse(BaseModel):
    dissolved_folder_id: int
    parent_id: Optional[int] = None
    moved_count: int = 0


class ProjectCreateRequest(BaseModel):
    name: str
    project_type: str = "project"
    vault_id: Optional[int] = None
    parent_id: Optional[int] = None
    project_kind: Optional[str] = None
    editor_engine: Optional[str] = None


class ProjectAddItemsRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)


class ProjectAddPathsRequest(BaseModel):
    source_paths: List[str] = Field(default_factory=list)


class FolderPlacementRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)
    mode: Literal["move", "reference", "copy"] = "reference"
    folder: Optional[str] = None
    source_context_ids: Optional[List[int]] = None


class FolderUnreferenceRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)
    kinds: Optional[List["ReferenceKind"]] = None



class FolderCreateRequest(BaseModel):
    name: str
    vault_id: Optional[int] = None
    parent_id: Optional[int] = None
    item_ids: Optional[List[int]] = None
    reference_ids: Optional[List[int]] = None



class OpenLocationRequest(BaseModel):
    item_id: Optional[int] = None
    path: Optional[str] = None


class ItemDeleteLocator(BaseModel):
    kind: Literal["item"] = "item"
    item_id: int


class CollectionContentDeleteLocator(BaseModel):
    kind: Literal["content"] = "content"
    collection_id: int
    content_index: int


class ProjectReferenceDeleteLocator(BaseModel):
    kind: Literal["reference"] = "reference"
    project_id: int
    reference_id: int


class LibraryEntriesDeleteRequest(BaseModel):
    entries: List[
        ItemDeleteLocator
        | CollectionContentDeleteLocator
        | ProjectReferenceDeleteLocator
    ] = Field(default_factory=list)


class ProjectFromItemsRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)
    mode: Literal["single", "one_per_item"] = "single"
    name: Optional[str] = None
    project_type: str = "project"
    vault_id: Optional[int] = None
    parent_id: Optional[int] = None
    move_files: bool = False
    move_item_ids: List[int] = Field(default_factory=list)
    project_kind: Optional[str] = None
    editor_engine: Optional[str] = None
    initial_session: Optional[dict[str, Any]] = None


ReferenceKind = Literal[
    "link",
    "version",
    "use",
    "component",
    "source",
    "supersedes",
    "alias",
    "derived",
]


class ItemReferenceCreate(BaseModel):
    context_id: int
    from_item_id: int
    to_item_id: int
    relation_kind: ReferenceKind = "use"
    visible_in_folder: Optional[bool] = None
    stage_name: Optional[str] = None
    revision_label: Optional[str] = None
    is_master: bool = False
    tags: List[str] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_kind(self):
        canonical, visible, attrs = link_kinds.normalize_kind_and_defaults(
            self.relation_kind,
            visible_in_folder=self.visible_in_folder,
            attributes=self.attributes,
            default_kind=link_kinds.KIND_USE,
        )
        self.relation_kind = canonical  # type: ignore[assignment]
        self.visible_in_folder = visible
        self.attributes = attrs
        return self


class ProjectReferenceCreate(BaseModel):
    from_item_id: int
    to_item_id: int
    relation_kind: ReferenceKind = "use"
    visible_in_folder: Optional[bool] = None
    stage_name: Optional[str] = None
    revision_label: Optional[str] = None
    is_master: bool = False
    tags: List[str] = Field(default_factory=list)
    attributes: Optional[dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_kind(self):
        canonical, visible, attrs = link_kinds.normalize_kind_and_defaults(
            self.relation_kind,
            visible_in_folder=self.visible_in_folder,
            attributes=self.attributes,
            default_kind=link_kinds.KIND_USE,
        )
        self.relation_kind = canonical  # type: ignore[assignment]
        self.visible_in_folder = visible
        self.attributes = attrs
        return self


class ProjectReferenceUpdate(BaseModel):
    revision_label: Optional[str] = None
    tags: Optional[List[str]] = None


class ItemReference(ItemReferenceCreate):
    id: int
    visible_in_folder: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class LinkCreateItem(BaseModel):
    from_item_id: int
    to_item_id: int
    kind: ReferenceKind = "link"
    visible_in_folder: Optional[bool] = None
    role: Optional[str] = None
    revision_label: Optional[str] = None
    context_id: Optional[int] = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class LinkBatchCreateRequest(BaseModel):
    links: List[LinkCreateItem] = Field(default_factory=list)


class LinkBatchDeleteRequest(BaseModel):
    reference_ids: List[int] = Field(default_factory=list)


class ProposeExportsRequest(BaseModel):
    exports_folder_id: int
    scope_folder_id: Optional[int] = None
    vault_id: Optional[int] = None


class ProjectVersion(BaseModel):
    item: Item
    reference: ItemReference
    label: str
    is_external: bool = False


class ProjectTableRow(BaseModel):
    item: Item
    reference: ItemReference
    version_group: str
    is_external: bool = False
    versions: List[ProjectVersion] = Field(default_factory=list)


class ProjectDerivedPathRequest(BaseModel):
    source_path: str
    from_item_id: int
    relation_kind: Literal["link", "derived", "supersedes"] = "link"
    stage_name: Optional[str] = None
    revision_label: Optional[str] = None
    is_master: bool = False
    target_type: Literal["audio", "track", "sample", "video", "multitrack"] = "audio"


class ProjectProfileApplyRequest(BaseModel):
    source_item_id: int
    profile_id: str
    mark_suggested_master: bool = True


class ProjectDerivedPathResult(BaseModel):
    item: Item
    reference: ItemReference


class MediaEditSegment(BaseModel):
    id: str
    start_frame: int
    end_frame: int
    label: Optional[str] = None


class MediaEditLayer(BaseModel):
    item_id: int
    pre_gain_db: float = 0.0
    # Post-fader linear multiplier.  Keep ``gain_db`` as a legacy input so
    # saved editor documents from before the linear fader migration continue
    # to load and can be converted by the media editor service.
    volume: Optional[float] = None
    gain_db: Optional[float] = 0.0
    muted: bool = False
    solo: bool = False


class MediaEditDestination(BaseModel):
    mode: Literal["project", "override"] = "project"
    project_id: Optional[int] = None
    override_item_id: Optional[int] = None
    revision_label: Optional[str] = None
    existing_output: Literal["cancel", "override", "new_version"] = "cancel"
    set_master: bool = True
    bitrate_kbps: int = 192


class MediaEditRequest(BaseModel):
    source_item_id: int
    target_id: Optional[str] = None
    active_layer_ids: List[int] = Field(default_factory=list)
    main_start_frame: Optional[int] = None
    main_end_frame: Optional[int] = None
    segments: List[MediaEditSegment] = Field(default_factory=list)
    layers: List[MediaEditLayer] = Field(default_factory=list)
    gain_db: float = 0.0
    normalize: bool = False
    target_peak_db: float = -1.0
    output_format: Literal["wav", "mp3"] = "wav"
    destination: MediaEditDestination = Field(default_factory=MediaEditDestination)


class MediaEditorViewState(BaseModel):
    selected_layer_id: Optional[int] = None
    selected_segment_id: Optional[str] = None
    waveform_zoom: float = 1.0
    view_start_frame: int = 0


class MediaEditorState(BaseModel):
    """The mutable, project-scoped working document for the media editor."""

    schema_version: Literal[1] = 1
    source_item_id: int
    target_id: str
    active_layer_ids: List[int] = Field(default_factory=list)
    main_start_frame: Optional[int] = None
    main_end_frame: Optional[int] = None
    segments: List[MediaEditSegment] = Field(default_factory=list)
    layers: List[MediaEditLayer] = Field(default_factory=list)
    gain_db: float = 0.0
    normalize: bool = False
    target_peak_db: float = -1.0
    output_format: Literal["wav", "mp3"] = "wav"
    view: MediaEditorViewState = Field(default_factory=MediaEditorViewState)

class ItemTagRequest(BaseModel):
    tag_id: int


class VaultMirrorBase(BaseModel):
    source_path: str
    target_folder_path: str = ""
    mode: Literal["reference_1to1", "distill_copy"] = "reference_1to1"
    enabled: bool = True


class VaultMirrorCreate(VaultMirrorBase):
    pass


class VaultMirrorUpdate(BaseModel):
    target_folder_path: Optional[str] = None
    mode: Optional[Literal["reference_1to1", "distill_copy"]] = None
    enabled: Optional[bool] = None


class VaultMirrorSummary(VaultMirrorBase):
    id: int
    vault_id: int
    root_item_id: Optional[int] = None
    last_synced_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class VaultBase(BaseModel):
    name: str
    description: Optional[str] = None
    preview: Literal["quick", "lazy", "hidden"] = "quick"

class VaultCreate(VaultBase):
    path: Optional[str] = None
    is_portable: bool = False
    mirrors: List[VaultMirrorCreate] = Field(default_factory=list)

class VaultUpdate(BaseModel):
    name: str
    description: Optional[str] = None
    preview: Literal["quick", "lazy", "hidden"] = "quick"
    is_portable: Optional[bool] = None
    is_permanent: Optional[bool] = None


class VaultMigrate(BaseModel):
    path: str


class VaultAttach(BaseModel):
    path: str
    name: Optional[str] = None
    preview: Literal["quick", "lazy", "hidden"] = "quick"
    is_permanent: bool = True


class VaultRelocate(BaseModel):
    path: str


class VaultPortableCacheRequest(BaseModel):
    permanent: bool = True


class Vault(VaultBase):
    id: int
    storage_key: str
    path: str
    root_path: str
    is_portable: bool = False
    is_permanent: bool = True
    vault_uid: Optional[str] = None
    volume_label: Optional[str] = None
    online: bool = True
    portable_rev: int = 0
    last_portable_sync_at: Optional[datetime] = None
    created_at: datetime
    mirrors: List[VaultMirrorSummary] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class VaultImportLog(BaseModel):
    id: int
    vault_id: int
    source_path: str
    item_id: Optional[int] = None
    status: str
    action: str
    detail: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BatchAnalysisTarget(BaseModel):
    kind: str = "item"  # "item" or "content"
    item_id: int
    content_index: Optional[int] = None

class BatchAnalysisRequest(BaseModel):
    targets: List[BatchAnalysisTarget] = Field(default_factory=list)
    item_ids: Optional[List[int]] = None


class DiscoveredFile(BaseModel):
    path: str
    filename: str
    relative_path: str
    size_bytes: int
    type: str
    extension: str
    vault_id: Optional[int] = None
    vault_name: Optional[str] = None


class MissingFile(BaseModel):
    id: int
    path: str
    filename: str
    relative_path: Optional[str] = None
    type: str
    size_bytes: Optional[int] = None
    title: Optional[str] = None
    vault_id: Optional[int] = None
    vault_name: Optional[str] = None


class MovedFileCandidate(BaseModel):
    item_id: int
    old_path: str
    new_path: str
    filename: str
    size_bytes: int
    vault_id: Optional[int] = None
    vault_name: Optional[str] = None


class MirrorFileDiscrepancy(BaseModel):
    source_path: str
    relative_path: str
    filename: str
    size_bytes: int = 0
    status: Literal["new", "modified", "missing", "exact_duplicate"]
    item_id: Optional[int] = None


class VaultMirrorSyncStatus(BaseModel):
    mirror_id: int
    vault_id: int
    vault_name: Optional[str] = None
    source_path: str
    target_folder_path: str
    mode: Literal["reference_1to1", "distill_copy"]
    enabled: bool = True
    offline: bool = False
    in_sync: bool = True
    new_files: List[MirrorFileDiscrepancy] = Field(default_factory=list)
    modified_files: List[MirrorFileDiscrepancy] = Field(default_factory=list)
    missing_files: List[MirrorFileDiscrepancy] = Field(default_factory=list)
    exact_duplicates: List[MirrorFileDiscrepancy] = Field(default_factory=list)
    total_discrepancies: int = 0


class VaultSyncStatus(BaseModel):
    vault_id: int
    vault_name: str
    in_sync: bool
    is_portable: bool = False
    is_permanent: bool = True
    offline: bool = False
    volume_label: Optional[str] = None
    portable_synced: bool = False
    untracked: List[DiscoveredFile] = Field(default_factory=list)
    missing: List[MissingFile] = Field(default_factory=list)
    moved: List[MovedFileCandidate] = Field(default_factory=list)
    mirrors: List[VaultMirrorSyncStatus] = Field(default_factory=list)
    total_discrepancies: int = 0


class RelinkMovedPair(BaseModel):
    item_id: int
    new_path: str


class VaultReconcileRequest(BaseModel):
    add_untracked: Optional[List[str]] = None
    add_all_untracked: bool = False
    mark_missing: Optional[List[int]] = None
    mark_all_missing: bool = False
    purge_missing: Optional[List[int]] = None
    relink_moved: Optional[List[RelinkMovedPair]] = None
    sync_mirror_ids: Optional[List[int]] = None
    sync_all_mirrors: bool = False


class VaultReconcileResponse(BaseModel):
    vault_id: int
    added_count: int = 0
    marked_missing_count: int = 0
    purged_count: int = 0
    relinked_count: int = 0
    mirrored_count: int = 0
    in_sync: bool = True


# Playlists
class PlaylistBase(BaseModel):
    name: str


class PlaylistCreate(PlaylistBase):
    pass


class PlaylistUpdate(BaseModel):
    name: str


class PlaylistItemAddRequest(BaseModel):
    item_ids: List[int]


class PlaylistItemReorderRequest(BaseModel):
    item_ids: List[int]


class PlaylistSummary(BaseModel):
    id: int
    name: str
    item_count: int = 0
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class PlaylistItemSummary(ItemSummary):
    position: int = 0


class PlaylistDetail(BaseModel):
    id: int
    name: str
    item_count: int = 0
    created_at: datetime
    updated_at: datetime
    items: List[PlaylistItemSummary] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)


class ProjectSessionSaveRequest(BaseModel):
    engine: str
    data: dict[str, Any] = Field(default_factory=dict)
    history: Optional[dict[str, Any]] = None


class ProjectCheckpointCreateRequest(BaseModel):
    label: Optional[str] = None


class MediaExportDestination(BaseModel):
    mode: Literal["vault", "external_folder", "project"] = "vault"
    vault_id: Optional[int] = None
    folder_id: Optional[int] = None
    directory_path: Optional[str] = None
    project_id: Optional[int] = None
    filename: Optional[str] = None
    existing_output: Literal["cancel", "new_version"] = "cancel"
    set_master: bool = True
    link_sources: bool = True
    bitrate_kbps: int = 192


class MediaExportRequest(BaseModel):
    source_item_id: int
    target_id: Optional[str] = None
    main_start_frame: Optional[int] = None
    main_end_frame: Optional[int] = None
    main_start_sec: Optional[float] = None
    main_end_sec: Optional[float] = None
    segments: List[MediaEditSegment] = Field(default_factory=list)
    layers: List[MediaEditLayer] = Field(default_factory=list)
    pre_gain_db: float = 0.0
    volume: float = 1.0
    normalize: bool = False
    target_peak_db: float = -1.0
    output_format: Literal["wav", "mp3", "mp4", "mkv", "webm", "mov"] = "wav"
    export_mode: Literal["mix", "multitrack"] = "mix"
    virtual: bool = False
    destination: MediaExportDestination = Field(default_factory=MediaExportDestination)


class MaterializeRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)
    recursive: bool = False
    output_format: Literal["wav", "mp3"] = "wav"
    dry_run: bool = False


class RecutRequest(BaseModel):
    start_frame: int
    end_frame: int
    layers: Optional[List[MediaEditLayer]] = None
    pre_gain_db: Optional[float] = None
    volume: Optional[float] = None
    normalize: Optional[bool] = None
    target_peak_db: Optional[float] = None
    mode: Literal["replace", "new_version"] = "replace"


class TagUpdate(BaseModel):
    name: str


class FolderRenameRequest(BaseModel):
    name: str
    title_only: bool = False


class BulkTagRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)
    add: List[str] = Field(default_factory=list)
    remove: List[str] = Field(default_factory=list)
    set: Optional[List[str]] = None
    recursive: bool = False


class BulkPatchRequest(BaseModel):
    item_ids: List[int] = Field(default_factory=list)
    fields: ItemUpdate
    recursive: bool = False
    type_filter: Optional[List[str]] = None



