"""GAIA-owned Impulse Response (IR) endpoints (`.gaia/irs/defaults/` and `.gaia/irs/user/`)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from core.ir_library import compute_ir_preview, ensure_default_irs, list_ir_library

router = APIRouter(prefix="/irs", tags=["Impulse Responses"])


@router.get("")
def get_ir_library():
    """Return the inventory of GAIA default and user Impulse Responses."""
    return list_ir_library()


@router.post("/refresh")
def refresh_ir_library():
    """Ensure default IR directories exist and return the refreshed IR inventory."""
    ensure_default_irs(force=False)
    return list_ir_library()


@router.get("/preview")
def get_ir_preview(
    ir_id: str = Query(..., min_length=1),
    columns: int = Query(128, ge=16, le=512),
    spec_bins: int = Query(64, ge=16, le=128),
):
    """Return waveform envelope peaks and log-spectrum preview data for an IR."""
    preview = compute_ir_preview(ir_id, columns=columns, spec_bins=spec_bins)
    if preview is None:
        raise HTTPException(status_code=404, detail=f"Impulse response not found: {ir_id}")
    return preview
