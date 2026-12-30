from contextlib import asynccontextmanager
import os
import threading
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session

from core.env_config import load_sin_env
from . import catalog, disk_guard, import_jobs, models, database, portable_vaults, profiles, vaults, project_manifest
from .routers import catalog as catalog_router, history, items, links, media_edits, tags, trash, projects, sin_proposals, vaults as vault_router, playlists, editor, preamp_profiles, irs
from core.ir_library import ensure_default_irs

_STARTUP_LOCK = threading.RLock()
_INITIALIZED_URLS: set[str] = set()

static_path = os.path.join(os.path.dirname(__file__), "static")
packages_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "packages")


def initialize_gaia(*, force: bool = False) -> bool:
    """Run GAIA's ordered DB migrations, vault sync, and staging cleanup once per database."""
    load_sin_env()
    engine_key = str(getattr(database.engine, "url", database.SQLALCHEMY_DATABASE_URL))
    with _STARTUP_LOCK:
        if not force and engine_key in _INITIALIZED_URLS:
            return False

        os.makedirs(static_path, exist_ok=True)
        os.makedirs(packages_path, exist_ok=True)

        # Migrate the removed SamplePack subtype before ORM mappings query legacy rows.
        database.migrate_sample_pack_profiles()
        database.migrate_project_links()
        models.Base.metadata.create_all(bind=database.engine)
        database.migrate_vault_locations()
        database.migrate_portable_vaults()
        database.migrate_item_residency()
        database.migrate_project_engines()
        database.migrate_track_loudness()
        database.migrate_item_rating()
        database.migrate_item_color()
        database.migrate_folder_aliases()
        database.migrate_unified_links()
        database.migrate_items_absolute_path_unique()
        database.migrate_performance_indexes()
        database.migrate_catalog_acceleration()
        with database.SessionLocal() as db:
            vaults.migrate_custom_vault_layouts(db)
            vaults.ensure_default_vault(db)
            profiles.ensure_builtin_profile_bundles()
            ensure_default_irs()
            project_manifest.migrate_v1_project_layouts(db)
            vaults.migrate_to_1to1_physical_vaults(db)
            portable_vaults.startup_sync_portable_vaults(db)
        import_jobs.cleanup_stale_staging()
        import_jobs.cleanup_abandoned_import_rows()

        _INITIALIZED_URLS.add(engine_key)
        return True


@asynccontextmanager
async def lifespan(_app: FastAPI):
    initialize_gaia()
    yield
    try:
        editor.gaia_realtime_host.shutdown()
    except Exception:
        pass


from core.api_errors import error_payload, infer_error_code_and_hint, install_fastapi_error_handlers

app = FastAPI(
    title="Gaia Archive Manager",
    description="Isolated backend for managing file archives, integrity, and organization without duplicating assets.",
    version="1.0.0",
    lifespan=lifespan,
)
install_fastapi_error_handlers(app, service="gaia")


@app.exception_handler(portable_vaults.VaultOfflineError)
async def _handle_vault_offline(_request: Request, exc: portable_vaults.VaultOfflineError):
    msg = str(exc)
    code, hint = infer_error_code_and_hint(409, msg, service="gaia", explicit_code="vault_offline")
    return JSONResponse(
        status_code=409,
        content=error_payload(code, msg, hint=hint, detail=msg, extra={"code": code}),
    )


@app.exception_handler(disk_guard.MirrorWriteError)
async def _handle_mirror_write_error(_request: Request, exc: disk_guard.MirrorWriteError):
    msg = str(exc)
    code, hint = infer_error_code_and_hint(409, msg, service="gaia", explicit_code="mirror_write_forbidden")
    return JSONResponse(
        status_code=409,
        content=error_payload(code, msg, hint=hint, detail=msg, extra={"code": code}),
    )

# Fast response compression (skipping already-compressed payloads & SSE streams)
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=1)

# CORS setup
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(catalog_router.router)
app.include_router(links.router)
app.include_router(items.router)
app.include_router(media_edits.router)
app.include_router(tags.router)
app.include_router(projects.router)
app.include_router(sin_proposals.router)
app.include_router(vault_router.router)
app.include_router(playlists.router)
app.include_router(editor.router)
app.include_router(preamp_profiles.router)
app.include_router(irs.router)
app.include_router(trash.router)
app.include_router(history.router)


@app.get("/health")
def health_check(db: Session = Depends(database.get_db)):
    raw_conn = catalog.unwrap_raw_connection(db)
    rev = catalog.get_library_rev(raw_conn)
    vaults_count = db.query(models.Vault.id).count()
    return {
        "ok": True,
        "service": "gaia",
        "version": app.version,
        "rev": rev,
        "vaults_count": vaults_count,
    }

# Mount static files lazily without creating directories at module import time.
app.mount("/static", StaticFiles(directory=static_path, check_dir=False), name="static")
app.mount("/packages", StaticFiles(directory=packages_path, check_dir=False), name="packages")

@app.get("/")
def read_root():
    return FileResponse(
        os.path.join(static_path, "index.html"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

if __name__ == "__main__":
    import uvicorn
    # Run the server on port 8001 to keep it isolated from the main app
    uvicorn.run("gaia.main:app", host="127.0.0.1", port=8001, reload=True)
