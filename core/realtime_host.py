"""Reusable in-process real-time audio session host for FastAPI (`:8000` SIN and `:8001` GAIA).

Owns one lazy-initialized native `SinAudioEngine(offline_mode=False)` per server process,
handles low-latency WebSocket control messages (`load_canonical`, `load_node_model`,
`set_param`, `set_transport`, `set_audition`, `stop_and_release`), and pushes 30-45 Hz
playhead/meter/scope telemetry back to connected browser clients.

Concurrency design (zero GUI / event-loop freezes):
- Heavy packing & Tier-2 Rubber Band cooking ALWAYS run in a background worker thread
  WITHOUT holding `self._lock`. `self._lock` is only held for the <1ms `eng.load_plan()`
  pointer handoff and device start/stop.
- WebSocket plan loads are non-blocking and superseded cleanly by newer requests
  (`_load_generation`), so `set_param`, `set_transport`, and telemetry never stall.
- Master waveform peaks are computed asynchronously in a background task AFTER
  `plan_loaded` is sent so audio starts/hot-swaps immediately.
"""

from __future__ import annotations

from collections import OrderedDict
import asyncio
import copy
import json
import logging
import threading
from pathlib import Path
from time import perf_counter
from typing import Any, Awaitable, Callable, Dict, Optional, Set, Tuple
import numpy as np

from fastapi import WebSocket, WebSocketDisconnect

from core.audio_engine import SinAudioEngine, is_native_engine_available, render_plan_offline
from core.env_config import get_env_config
from core.peak_evaluator import PlanPeakEvaluator
from core.plan_packer import pack_audio_node_model, pack_canonical_graph
from core.spectrum import compute_log_spectrum_4096
from core.processors.cook_scheduler import ProcessorCookScheduler
from core.processors.tile_cache import (
    GLOBAL_PEAK_PYRAMID_CACHE,
    GLOBAL_TILE_CACHE,
    PeakPyramid,
    TIER_RAW,
)
from core.processors.tile_scheduler import TiledCookScheduler
from core.render_plan import (
    BusSpec,
    ChainStageSpec,
    ClipSpec,
    PARAM_NAME_TO_ID,
    SIN_CLIP_CROP_IN_PLACE,
    SIN_CLIP_LIVE_CROP_BOUND,
    SIN_DEFAULT_SAMPLE_RATE,
    SIN_PARAM_CROP_END,
    SIN_PARAM_CROP_START,
    SIN_PARAM_MUTE,
    SIN_PARAM_PAN,
    SIN_PARAM_PLAYBACK_RATE,
    SIN_PARAM_POST_GAIN_DB,
    SIN_PARAM_PRE_GAIN_DB,
    SIN_PARAM_SOLO,
    SIN_PARAM_VOLUME,
    SinRenderPlan,
    SourceSpec,
)
from core.system import System

logger = logging.getLogger("sin.realtime_host")

ProjectRootResolver = Callable[[Optional[int]], Optional[Path]]
VaultStoreResolver = Callable[[Optional[int]], Optional[Path]]
ItemPathResolver = Callable[[int], Optional[str]]
ItemPreviewResolver = Callable[[int], Optional[Dict[str, Any]]]


def _fast_waveform_peaks(audio_data: np.ndarray, columns: int = 512) -> list[float]:
    """Vectorized [min0, max0, min1, max1, ...] peak extractor (~0.3 ms for 512 cols)."""
    if audio_data is None or audio_data.size == 0 or columns <= 0:
        return []
    mono = audio_data.mean(axis=0, dtype=np.float32) if audio_data.ndim > 1 else np.asarray(audio_data, dtype=np.float32)
    total = int(mono.shape[-1])
    if total == 0:
        return []
    cols = min(int(columns), total)
    usable = (total // cols) * cols
    if usable <= 0:
        return []
    reshaped = mono[:usable].reshape(cols, usable // cols)
    mins = np.round(reshaped.min(axis=1), 4)
    maxs = np.round(reshaped.max(axis=1), 4)
    interleaved = np.empty(cols * 2, dtype=np.float32)
    interleaved[0::2] = mins
    interleaved[1::2] = maxs
    return interleaved.tolist()


class RealtimeAudioHost:
    """Thread-safe controller wrapping one real-time native `SinAudioEngine`."""

    def __init__(
        self,
        name: str = "sin",
        sample_rate: int = SIN_DEFAULT_SAMPLE_RATE,
        project_root_resolver: Optional[ProjectRootResolver] = None,
        vault_store_resolver: Optional[VaultStoreResolver] = None,
        item_path_resolver: Optional[ItemPathResolver] = None,
        item_preview_resolver: Optional[ItemPreviewResolver] = None,
        include_scope: bool = False,
    ) -> None:
        self.name = name
        self._requested_sr = int(sample_rate or SIN_DEFAULT_SAMPLE_RATE)
        self._project_root_resolver = project_root_resolver
        self._vault_store_resolver = vault_store_resolver
        self._item_path_resolver = item_path_resolver
        self._item_preview_resolver = item_preview_resolver
        self._include_scope = bool(include_scope)
        self._lock = threading.RLock()
        self._engine: Optional[SinAudioEngine] = None
        self._clients: Set[WebSocket] = set()
        self._client_senders: Dict[WebSocket, Callable[[Dict[str, Any]], Awaitable[None]]] = {}
        self._owner_ws: Optional[WebSocket] = None
        self._active_plan: Optional[SinRenderPlan] = None
        self._load_generation: int = 0
        self._last_peak_columns: int = 512
        self._last_node_model_payload: Optional[Dict[str, Any]] = None
        self._ws_loop: Optional[asyncio.AbstractEventLoop] = None
        self._cook_scheduler = ProcessorCookScheduler(
            on_status=self._on_processor_cook_status,
            on_hot_swap=self._on_processor_cook_hot_swap,
        )
        self._tile_scheduler = TiledCookScheduler(
            on_tile_publish=self._on_layered_tile_publish,
            on_tile_visual=self._on_layered_tile_visual,
            on_status=self._on_processor_cook_status,
        )
        self._wait_for_fx: bool = bool(get_env_config().wait_for_fx_default)
        self._active_peak_filepath: Optional[str] = None
        self._active_base_pyramid: Optional[PeakPyramid] = None
        self._active_peak_window: Tuple[float, float, float] = (0.0, 1.0, 0.0)  # (src_s0, rate, tl_dur)
        self._last_project_id: Optional[int] = None
        # 16-slot LRU of preview source IDs (90001..90016) so re-auditioning recent samples is 0ms RAM hit
        self._preview_lru: OrderedDict[str, int] = OrderedDict()
        self._preview_slot_pool: list[int] = list(range(90001, 90017))
        # Evaluation-native post-FX peak evaluator & demand-driven live probes
        self._peak_evaluator = PlanPeakEvaluator()
        self._active_probe_specs: list[Tuple[str, int]] = []
        self._active_probes: list[Tuple[str, int, int]] = []
        self._active_viewport: Optional[Tuple[float, float, int]] = None
        self._monitor_volume: float = 1.0
        self._monitor_muted: bool = False

    def _ensure_monitor_bus(self, plan: SinRenderPlan) -> int:
        existing = plan.bus_id_map.get("__monitor__")
        if existing is not None:
            return int(existing)
        mon_bid = max((int(b.bus_id) for b in plan.buses), default=0) + 1
        for b in plan.buses:
            if b.parent_bus_id == 0 or b.parent_bus_id == b.bus_id:
                b.parent_bus_id = mon_bid
        plan.buses.insert(
            0,
            BusSpec(
                bus_id=mon_bid,
                parent_bus_id=0,
                node_key="__monitor__",
                node_type="monitor",
                node_name="Monitor",
                volume=1.0,
                muted=False,
            ),
        )
        plan.bus_id_map["__monitor__"] = mon_bid
        plan.bus_key_map[mon_bid] = "__monitor__"
        return mon_bid

    def _apply_monitor_state_locked(self, eng: SinAudioEngine, ramp_ms: float = 0.0) -> None:
        mon_bid = None
        if self._active_plan is not None:
            mon_bid = self._active_plan.bus_id_map.get("__monitor__")
        if mon_bid is None:
            mon_bid = eng.bus_id_map.get("__monitor__")
        if mon_bid is None:
            return
        eff_vol = 0.0 if self._monitor_muted else self._monitor_volume
        eng.set_param(int(mon_bid), SIN_PARAM_VOLUME, float(eff_vol), float(ramp_ms))
        eng.set_param(int(mon_bid), SIN_PARAM_MUTE, 1.0 if self._monitor_muted else 0.0, float(ramp_ms))

    def _apply_active_probes_locked(self) -> None:
        eng = self._engine
        if eng is None:
            self._active_probes = []
            return
        bus_map = self._active_plan.bus_id_map if self._active_plan is not None else eng.bus_id_map
        resolved: list[Tuple[str, int, int]] = []
        seen: set[Tuple[int, int]] = set()
        engine_probes: list[Tuple[int, int]] = []
        for nid, sidx in self._active_probe_specs:
            bid = bus_map.get(nid)
            if bid is None:
                continue
            pkey = f"{nid}:{sidx}" if sidx >= 0 else nid
            resolved.append((pkey, int(bid), int(sidx)))
            pair = (int(bid), int(sidx))
            if pair not in seen:
                seen.add(pair)
                engine_probes.append(pair)
        self._active_probes = resolved
        eng.set_probes(engine_probes)

    def set_probes(self, probes: list[Dict[str, Any]]) -> None:
        specs: list[Tuple[str, int]] = []
        seen: set[Tuple[str, int]] = set()
        for p in probes or []:
            if not isinstance(p, dict):
                continue
            nid = str(p.get("node_id") or "").strip()
            if not nid:
                continue
            try:
                sidx = int(p.get("stage_index", -1))
            except (TypeError, ValueError):
                sidx = -1
            key = (nid, sidx)
            if key in seen:
                continue
            seen.add(key)
            specs.append(key)
            if len(specs) >= 16:
                break
        with self._lock:
            self._active_probe_specs = specs
            self._apply_active_probes_locked()

    def _on_layered_tile_publish(self, source_id: int, tile_idx: int, pcm: Optional[np.ndarray], gen: int) -> None:
        eng = self._engine
        if eng is not None and eng.supports_layered_tiles():
            eng.set_layered_tile(source_id, tile_idx, pcm, generation=gen)

    def _on_layered_tile_visual(self, payload: Dict[str, Any]) -> None:
        self._broadcast_async_event(payload)

    def get_engine_settings(self) -> Dict[str, Any]:
        cfg = get_env_config()
        return {
            "wait_for_fx": bool(self._wait_for_fx),
            "tile_sec": float(cfg.tile_sec),
            "default_precook_sec": float(cfg.default_precook_sec),
            "cache_stats": GLOBAL_TILE_CACHE.stats(),
        }

    def update_engine_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        if "wait_for_fx" in settings:
            self._wait_for_fx = bool(settings["wait_for_fx"])
        if settings.get("tile_ram_mb") is not None:
            try:
                GLOBAL_TILE_CACHE.set_ram_budget_mb(int(settings["tile_ram_mb"]))
            except (TypeError, ValueError):
                pass
        if settings.get("dsp_cache_max_gb") is not None:
            try:
                GLOBAL_TILE_CACHE.set_disk_budget_gb(float(settings["dsp_cache_max_gb"]))
            except (TypeError, ValueError):
                pass
        if bool(settings.get("clear_tile_cache", False)):
            GLOBAL_TILE_CACHE.clear()
        return self.get_engine_settings()

    def query_viewport_peaks(self, start_sec: float, end_sec: float, columns: int = 512) -> Dict[str, Any]:
        cols = max(16, min(2048, int(columns or 512)))
        overlay = self._tile_scheduler.overlay
        if overlay is not None:
            peaks, tiers = overlay.query_viewport(start_sec, end_sec, cols)
            sess = self._tile_scheduler.active_session
            return {
                "ok": True,
                "start_sec": float(start_sec),
                "end_sec": float(end_sec),
                "duration_sec": overlay.duration_sec,
                "peaks": peaks,
                "tiers": tiers,
                "coverage": overlay.coverage_summary(),
                "tiled_bus_node_ids": list(sess.bus_node_ids) if sess is not None else [],
            }
        with self._lock:
            plan_snap = self._snapshot_active_plan_locked()
            dur_sec = float(self._engine.read_telemetry(include_scope=False).get("duration_sec") or 0.0) if self._engine is not None else 0.0
            if plan_snap is not None and dur_sec > 0.0:
                span = max(0.0, float(end_sec) - float(start_sec))
                self._active_viewport = (float(start_sec), float(end_sec), cols) if (span > 0.0 and span < dur_sec * 0.96) else None
            else:
                self._active_viewport = None
        if plan_snap is not None and dur_sec > 0.0:
            m_peaks, b_peaks = self._peak_evaluator.evaluate(plan_snap, dur_sec, start_sec, end_sec, cols)
            if m_peaks or b_peaks:
                return {
                    "ok": True,
                    "start_sec": float(start_sec),
                    "end_sec": float(end_sec),
                    "duration_sec": dur_sec,
                    "peaks": m_peaks,
                    "bus_peaks": b_peaks,
                    "post_fx": True,
                }
        pyr = self._active_base_pyramid
        if pyr is not None:
            win_s0, win_rate, win_dur = self._active_peak_window
            eff_dur = win_dur if win_dur > 0.0 else pyr.duration_sec
            eff_rate = max(0.05, float(win_rate or 1.0))
            src_s0 = win_s0 + max(0.0, float(start_sec)) * eff_rate
            src_s1 = win_s0 + max(float(start_sec) + 1e-4, float(end_sec)) * eff_rate
            peaks = pyr.query(src_s0, src_s1, cols)
            return {
                "ok": True,
                "start_sec": float(start_sec),
                "end_sec": float(end_sec),
                "duration_sec": eff_dur,
                "peaks": peaks,
                "tiers": [TIER_RAW] * (len(peaks) // 2),
                "coverage": None,
            }
        return {"ok": False, "peaks": [], "tiers": []}

    def _broadcast_async_event(self, payload: Dict[str, Any]) -> None:
        loop = self._ws_loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            senders = list(self._client_senders.values())
        for sender in senders:
            try:
                asyncio.run_coroutine_threadsafe(sender(payload), loop)
            except Exception:
                pass

    def _on_processor_cook_status(self, node_id: str, status: Dict[str, Any]) -> None:
        self._broadcast_async_event({"type": "processor_status", **status})

    def _on_processor_cook_hot_swap(self, node_id: str, stage: str) -> None:
        """Silently re-pack & 5ms hot-swap the active node model once a background cook completes."""
        with self._lock:
            payload = copy.deepcopy(self._last_node_model_payload)
            gen = self._load_generation
            cols = self._last_peak_columns
        if payload is None:
            return
        try:
            res = self.load_node_model_plan(
                payload,
                compute_peaks=True,
                peak_columns=cols,
                expected_gen=gen,
                allow_async_cook=True,
            )
            if not res.get("ok") or res.get("superseded"):
                return
            res.pop("_plan", None)
            self._broadcast_async_event({
                "type": "plan_hot_swapped",
                "node_id": str(node_id),
                "stage": stage,
                **res,
            })
        except Exception as exc:
            logger.debug("[%s] Processor hot-swap skipped: %s", self.name, exc)

    def status(self) -> Dict[str, Any]:
        available = is_native_engine_available()
        with self._lock:
            sr = self._engine.sample_rate if self._engine is not None else self._requested_sr
            running = self._engine.is_device_running() if self._engine is not None else False
        return {
            "host": self.name,
            "available": available,
            "sample_rate": sr,
            "device_running": running,
            "clients": len(self._clients),
        }

    def _ensure_engine(self) -> Optional[SinAudioEngine]:
        if not is_native_engine_available():
            return None
        with self._lock:
            if self._engine is None:
                self._engine = SinAudioEngine(
                    sample_rate=self._requested_sr,
                    max_block_size=512,
                    offline_mode=False,
                )
            return self._engine

    def _ensure_device_started(self, eng: SinAudioEngine) -> bool:
        if eng.is_device_running():
            return True
        ok = eng.start_device()
        if not ok:
            logger.warning("[%s] Failed to start OS audio device via miniaudio", self.name)
        return ok

    def stop_and_release(self) -> None:
        self._cook_scheduler.cancel_all()
        self._tile_scheduler.clear_session()
        self._peak_evaluator.clear()
        with self._lock:
            self._load_generation += 1
            if self._engine is not None:
                self._engine.set_transport(playing=False)
                self._engine.set_probes([])
                self._engine.release_all_sources()
                self._engine.stop_device()
            self._active_plan = None
            self._active_probes = []
            self._active_viewport = None
            self._last_node_model_payload = None
            self._active_peak_filepath = None
            self._active_base_pyramid = None
            self._active_peak_window = (0.0, 1.0, 0.0)
            self._last_project_id = None
            self._preview_lru.clear()
            self._preview_slot_pool = list(range(90001, 90017))

    def shutdown(self) -> None:
        self._cook_scheduler.cancel_all()
        self._tile_scheduler.shutdown()
        self._peak_evaluator.close()
        with self._lock:
            self._load_generation += 1
            if self._engine is not None:
                self._engine.close()
                self._engine = None
            self._active_plan = None
            self._active_probes = []
            self._active_viewport = None
            self._last_node_model_payload = None
            self._active_peak_filepath = None
            self._active_base_pyramid = None
            self._active_peak_window = (0.0, 1.0, 0.0)
            self._last_project_id = None
            self._preview_lru.clear()
            self._preview_slot_pool = list(range(90001, 90017))

    def _allocate_preview_source_id(self, norm_path: str) -> int:
        if norm_path in self._preview_lru:
            self._preview_lru.move_to_end(norm_path)
            return self._preview_lru[norm_path]
        if self._preview_slot_pool:
            slot = self._preview_slot_pool.pop(0)
        else:
            _evicted_path, slot = self._preview_lru.popitem(last=False)
        self._preview_lru[norm_path] = slot
        return slot

    def preview_file(
        self,
        filepath: str,
        *,
        expected_gen: Optional[int] = None,
        play: bool = True,
        seek_sec: float = 0.0,
        compute_peaks: bool = False,
        peak_columns: int = 512,
        pre_gain_db: float = 0.0,
        volume: float = 1.0,
        crop_start: float = 0.0,
        crop_end: float = 1.0,
        loop: bool = False,
    ) -> Dict[str, Any]:
        """Load and immediately audition one local audio file via the already-compiled native libsin_dsp."""
        eng, sr = self._prepare_engine_sample_rate()
        if eng is None:
            return {"ok": False, "error": "Native libsin_dsp library unavailable"}

        path = Path(str(filepath or ""))
        if not path.is_file():
            return {"ok": False, "error": "Audio file not found on disk"}
        path_str = str(path.resolve())

        cs = max(0.0, min(1.0, float(crop_start or 0.0)))
        ce = max(cs, min(1.0, float(1.0 if crop_end is None else crop_end)))
        if ce <= cs:
            cs, ce = 0.0, 1.0

        t0 = perf_counter()
        with self._lock:
            if expected_gen is not None and expected_gen != self._load_generation:
                return {"ok": False, "superseded": True}
            source_id = self._allocate_preview_source_id(path_str)
            from core import virtual_cut
            if virtual_cut.is_virtual_cut_path(path):
                try:
                    pcm, cut_sr, chash = virtual_cut.load_cut_layer_pcm(
                        path,
                        layer_index=None,
                        apply_layer_gains=True,
                    )
                except Exception as exc:
                    return {"ok": False, "error": f"Virtual cut source unavailable: {exc}"}
                src_spec = SourceSpec(
                    source_id=source_id,
                    pcm=pcm,
                    sample_rate=cut_sr,
                    content_hash=chash,
                    num_frames=int(pcm.shape[-1]) if pcm.ndim >= 1 else 0,
                )
            else:
                src_spec = SourceSpec(source_id=source_id, filepath=path_str)
            plan = SinRenderPlan(
                sample_rate=sr,
                bpm=120.0,
                explicit_duration_sec=0.0,
                sources=[src_spec],
                buses=[BusSpec(
                    bus_id=1,
                    parent_bus_id=0,
                    node_key="preview",
                    node_type="track",
                    node_name=path.name,
                    pre_gain_db=float(pre_gain_db or 0.0),
                    volume=max(0.0, min(1.0, float(1.0 if volume is None else volume))),
                    crop_start=cs,
                    crop_end=ce,
                )],
                clips=[ClipSpec(
                    clip_id=1,
                    source_id=source_id,
                    target_bus_id=1,
                    timeline_start_frame=0,
                    timeline_length_frames=0,
                    source_start_ratio=cs,
                    source_end_ratio=ce,
                    flags=SIN_CLIP_LIVE_CROP_BOUND | SIN_CLIP_CROP_IN_PLACE,
                )],
                bus_id_map={"preview": 1},
                bus_key_map={1: "preview"},
            )
            self._ensure_monitor_bus(plan)
            ok = eng.load_plan(plan)
            if not ok:
                return {"ok": False, "error": "Failed to decode audio file in libsin_dsp"}
            self._active_plan = plan
            self._apply_monitor_state_locked(eng, ramp_ms=0.0)
            self._apply_active_probes_locked()
            pre_tel = eng.read_telemetry(include_scope=False)
            pre_dur = float(pre_tel.get("duration_sec") or 0.0)
            req_seek = max(0.0, float(seek_sec or 0.0))
            target_seek = min(pre_dur - 0.05, req_seek) if (pre_dur > 0.1 and req_seek > 0.0) else (0.0 if pre_dur <= 0.1 else req_seek)
            target_seek = max(0.0, target_seek)
            eng.set_transport(
                playing=bool(play),
                seek_sec=target_seek,
                loop_start_sec=0.0,
                loop_end_sec=(pre_dur if (loop and pre_dur > 0.0) else 0.0),
                loop_enabled=bool(loop),
            )
            tel = eng.read_telemetry(include_scope=False)

        master_peaks: list[float] = []
        dur_sec = float(tel["duration_sec"] or 0.0)
        if compute_peaks and 0.0 < dur_sec <= 120.0:
            master_peaks, _ = self._compute_plan_peaks(plan, sr, peak_columns)

        elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
        result: Dict[str, Any] = {
            "ok": True,
            "filepath": path_str,
            "duration_sec": tel["duration_sec"],
            "sample_rate": tel["sample_rate"],
            "is_playing": tel["is_playing"],
            "playhead_sec": tel["playhead_sec"],
            "load_ms": elapsed_ms,
        }
        if compute_peaks:
            result["master_peaks"] = master_peaks
        return result

    def preview_item(
        self,
        item_id: int,
        *,
        expected_gen: Optional[int] = None,
        play: bool = True,
        seek_sec: float = 0.0,
        apply_edits: bool = True,
        compute_peaks: bool = False,
        peak_columns: int = 400,
        loop: bool = False,
    ) -> Dict[str, Any]:
        if apply_edits and self._item_preview_resolver is not None:
            spec = self._item_preview_resolver(int(item_id))
            if isinstance(spec, dict):
                if spec.get("kind") == "canonical":
                    res = self.load_canonical_plan(
                        spec.get("graph") or {},
                        project_id=spec.get("project_id"),
                        project_root=spec.get("project_root"),
                        vault_store=spec.get("vault_store"),
                        expected_gen=expected_gen,
                    )
                    if not res.get("ok"):
                        return res
                    with self._lock:
                        eng = self._engine
                        plan_ref = self._active_plan
                        if eng is None:
                            return {"ok": False, "error": "Native libsin_dsp library unavailable"}
                        pre_tel = eng.read_telemetry(include_scope=False)
                        pre_dur = float(pre_tel.get("duration_sec") or 0.0)
                        req_seek = max(0.0, float(seek_sec or 0.0))
                        target_seek = (
                            min(pre_dur - 0.05, req_seek)
                            if (pre_dur > 0.1 and req_seek > 0.0)
                            else (0.0 if pre_dur <= 0.1 else req_seek)
                        )
                        target_seek = max(0.0, target_seek)
                        eng.set_transport(
                            playing=bool(play),
                            seek_sec=target_seek,
                            loop_start_sec=0.0,
                            loop_end_sec=(pre_dur if (loop and pre_dur > 0.0) else 0.0),
                            loop_enabled=bool(loop),
                        )
                        tel = eng.read_telemetry(include_scope=False)
                        sr_val = eng.sample_rate
                    dur_sec = float(tel.get("duration_sec") or 0.0)
                    out = {
                        **res,
                        "item_id": int(item_id),
                        "duration_sec": dur_sec,
                        "is_playing": tel.get("is_playing", False),
                        "playhead_sec": tel.get("playhead_sec", 0.0),
                    }
                    if compute_peaks and 0.0 < dur_sec <= 120.0 and plan_ref is not None:
                        master_peaks, _ = self._compute_plan_peaks(plan_ref, sr_val, peak_columns)
                        out["master_peaks"] = master_peaks
                    return out
                if spec.get("kind") == "file" and spec.get("filepath"):
                    res = self.preview_file(
                        str(spec["filepath"]),
                        expected_gen=expected_gen,
                        play=play,
                        seek_sec=seek_sec,
                        compute_peaks=compute_peaks,
                        peak_columns=peak_columns,
                        pre_gain_db=float(spec.get("pre_gain_db") or 0.0),
                        volume=float(1.0 if spec.get("volume") is None else spec["volume"]),
                        crop_start=float(spec.get("crop_start") or 0.0),
                        crop_end=float(1.0 if spec.get("crop_end") is None else spec["crop_end"]),
                        loop=bool(loop),
                    )
                    if isinstance(res, dict):
                        res["item_id"] = int(item_id)
                    return res

        if self._item_path_resolver is None:
            return {"ok": False, "error": "Item preview resolver is not configured"}
        resolved = self._item_path_resolver(int(item_id))
        if not resolved:
            return {"ok": False, "error": "Audio item not found or unavailable"}
        res = self.preview_file(
            resolved,
            expected_gen=expected_gen,
            play=play,
            seek_sec=seek_sec,
            compute_peaks=compute_peaks,
            peak_columns=peak_columns,
            loop=bool(loop),
        )
        if isinstance(res, dict):
            res["item_id"] = int(item_id)
        return res

    def _prepare_engine_sample_rate(self) -> Tuple[Optional[SinAudioEngine], int]:
        eng = self._ensure_engine()
        if eng is None:
            return None, self._requested_sr
        with self._lock:
            self._ensure_device_started(eng)
            return eng, eng.sample_rate

    def load_canonical_plan(
        self,
        graph: Dict[str, Any],
        *,
        project_id: Optional[int] = None,
        project_root: Optional[Path] = None,
        vault_store: Optional[Path] = None,
        snapshot: Optional[Dict[str, Any]] = None,
        transient_overrides: Optional[Dict[str, Any]] = None,
        workspace: Optional[Dict[str, Any]] = None,
        solo_ids: Optional[list[str]] = None,
        expected_gen: Optional[int] = None,
    ) -> Dict[str, Any]:
        eng, sr = self._prepare_engine_sample_rate()
        if eng is None:
            return {"ok": False, "error": "Native libsin_dsp library unavailable"}

        t0 = perf_counter()
        resolved_root = project_root
        if resolved_root is None and project_id is not None and self._project_root_resolver is not None:
            resolved_root = self._project_root_resolver(project_id)
        resolved_vault_store = vault_store
        if resolved_vault_store is None and project_id is not None and self._vault_store_resolver is not None:
            resolved_vault_store = self._vault_store_resolver(project_id)

        # Pack completely OUTSIDE self._lock so telemetry, set_param, and HTTP never block!
        plan = pack_canonical_graph(
            base_graph=graph,
            snapshot=snapshot,
            transient_overrides=transient_overrides,
            project_root=resolved_root,
            vault_store=resolved_vault_store,
            sample_rate=sr,
            workspace=workspace,
            solo_ids=solo_ids,
            item_path_resolver=self._item_path_resolver,
        )

        with self._lock:
            if expected_gen is not None and expected_gen != self._load_generation:
                return {"ok": False, "superseded": True}
            if project_id is not None and self._last_project_id is not None and int(project_id) != int(self._last_project_id):
                eng.set_transport(playing=False, seek_sec=0.0)
            self._ensure_monitor_bus(plan)
            ok = eng.load_plan(plan)
            if not ok:
                return {"ok": False, "error": "Failed to load plan into libsin_dsp"}
            self._active_plan = plan
            self._apply_monitor_state_locked(eng, ramp_ms=0.0)
            self._active_viewport = None
            self._apply_active_probes_locked()
            self._last_project_id = int(project_id) if project_id is not None else None
            tel = eng.read_telemetry(include_scope=False)

        elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "duration_sec": tel["duration_sec"],
            "sample_rate": tel["sample_rate"],
            "bpm": plan.bpm,
            "bus_ids": list(plan.bus_id_map.keys()),
            "manifest": {"nodes": plan.manifest_nodes},
            "gain_automations": plan.serialize_gain_automations(),
            "pack_ms": elapsed_ms,
        }

    def load_node_model_plan(
        self,
        model_payload: Dict[str, Any],
        *,
        compute_peaks: bool = True,
        peak_columns: int = 512,
        expected_gen: Optional[int] = None,
        allow_async_cook: bool = True,
        force_cook_node_ids: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """Pack & load a SIN AudioNodeModel synchronously (used by tests & direct callers).
        Packing runs outside `self._lock` so real-time telemetry and controls never block."""
        from ermes.py.schemas import AudioNodeModel

        eng, sr = self._prepare_engine_sample_rate()
        if eng is None:
            return {"ok": False, "error": "Native libsin_dsp library unavailable"}

        t0 = perf_counter()
        cur_playhead = 0.0
        try:
            cur_playhead = float(eng.read_telemetry(include_scope=False).get("playhead_sec") or 0.0)
        except Exception:
            cur_playhead = 0.0

        model = AudioNodeModel(**model_payload) if isinstance(model_payload, dict) else model_payload
        sys_obj = System(
            bpm=float(model.bpm or 120.0),
            sample_rate=sr,
            render_mode="preview",
            allow_async_cook=allow_async_cook,
            playhead_sec=cur_playhead,
            force_cook_node_ids=force_cook_node_ids,
        )

        # Heavy procedural packing + Tier-2 Rubber Band cooking happens OUTSIDE self._lock!
        plan = pack_audio_node_model(model, sys_obj)

        with self._lock:
            if expected_gen is not None and expected_gen != self._load_generation:
                return {"ok": False, "superseded": True}
            self._ensure_monitor_bus(plan)
            ok = eng.load_plan(plan)
            if not ok:
                return {"ok": False, "error": "Failed to load node model plan into libsin_dsp"}
            self._active_plan = plan
            self._apply_monitor_state_locked(eng, ramp_ms=0.0)
            self._active_viewport = None
            self._apply_active_probes_locked()
            if isinstance(model_payload, dict):
                self._last_node_model_payload = copy.deepcopy(model_payload)
            tel = eng.read_telemetry(include_scope=False)

        # Start tiled streaming cook session(s) for long tracks, OR legacy short-clip cooks
        has_tiled = bool(getattr(sys_obj, "pending_tiled_cooks", None))
        duration_sec = float(tel["duration_sec"] or 0.0)
        if has_tiled:
            tiled_spec = sys_obj.pending_tiled_cooks[0]
            # Sync exact decoded duration from C++ ma_decoder so crop_start aligns to 0.0ms even on VBR MP3s!
            try:
                src_info = eng.get_source_info(tiled_spec.source_id)
                if src_info and src_info.get("num_frames", 0) > 0 and src_info.get("sample_rate", 0) > 0:
                    ma_sr = int(src_info["sample_rate"])
                    ma_dur = float(src_info["num_frames"]) / float(ma_sr)
                    if ma_dur > 0.0:
                        tiled_spec.file_sample_rate = ma_sr
                        tiled_spec.duration_sec = ma_dur
                        eff_tile_dur = ma_dur * tiled_spec.tile_time_scale
                        tiled_spec.total_frames = min(
                            tiled_spec.total_frames,
                            max(1, int(round(eff_tile_dur * tiled_spec.sample_rate))),
                        )
            except Exception:
                pass
            if duration_sec > 0.0:
                tiled_spec.timeline_duration_sec = duration_sec
            # Scope bus_node_ids strictly to the tiled chain + its downstream ancestor buses up to root
            bus_by_id = {b.bus_id: b for b in plan.buses}
            scoped_keys: list[str] = []
            for k in tiled_spec.bus_node_ids:
                if k != "__monitor__" and k not in scoped_keys:
                    scoped_keys.append(k)
            head_key = tiled_spec.bus_node_ids[0] if tiled_spec.bus_node_ids else None
            cur_bid = plan.bus_id_map.get(head_key) if head_key else None
            visited_bids: set[int] = set()
            while cur_bid is not None and cur_bid not in visited_bids:
                visited_bids.add(cur_bid)
                b_spec = bus_by_id.get(cur_bid)
                if b_spec is None:
                    break
                if b_spec.node_key != "__monitor__" and b_spec.node_key not in scoped_keys:
                    scoped_keys.append(b_spec.node_key)
                cur_bid = b_spec.parent_bus_id if b_spec.parent_bus_id and b_spec.parent_bus_id != 0 else None
            tiled_spec.bus_node_ids = scoped_keys
            self._active_peak_filepath = tiled_spec.base_filepath
            self._active_peak_window = (
                tiled_spec.crop_start_sec,
                max(0.05, float(tiled_spec.playback_rate or 1.0)),
                tiled_spec.active_timeline_sec,
            )
            self._tile_scheduler.start_session(tiled_spec, playhead_sec=cur_playhead)
            sys_obj.processor_statuses.update(self._tile_scheduler.get_all_statuses())
        else:
            self._tile_scheduler.clear_session()
            # Track primary file source for long-file (>60s) peak pyramid support even without RX nodes
            file_sources = [s.filepath for s in plan.sources if s.filepath]
            primary_fp = file_sources[0] if file_sources else None
            self._active_peak_filepath = primary_fp
            self._active_peak_window = (0.0, 1.0, duration_sec)

        for job in sys_obj.pending_cooks:
            self._cook_scheduler.schedule(job)

        master_peaks: list[float] = []
        bus_peaks: Dict[str, list[float]] = {}
        if compute_peaks and not has_tiled and duration_sec > 0.0:
            master_peaks, bus_peaks = self._peak_evaluator.evaluate(
                plan, duration_sec, 0.0, duration_sec, peak_columns
            )

        active_tiled = self._tile_scheduler.active_session
        elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
        is_single_file_pyramid = bool(
            self._active_peak_filepath
            and (has_tiled or (duration_sec > 60.0 and len([s for s in plan.sources if s.filepath]) <= 1))
        )
        return {
            "ok": True,
            "duration_sec": duration_sec,
            "sample_rate": tel["sample_rate"],
            "bpm": plan.bpm,
            "bus_ids": list(plan.bus_id_map.keys()),
            "manifest": {"nodes": plan.manifest_nodes},
            "gain_automations": plan.serialize_gain_automations(),
            "processor_statuses": dict(sys_obj.processor_statuses),
            "master_peaks": master_peaks,
            "bus_peaks": bus_peaks,
            "post_fx": bool(not has_tiled and (master_peaks or bus_peaks)),
            "has_dynamic_peaks": bool(not has_tiled and (master_peaks or bus_peaks)),
            "tiled": has_tiled,
            "tiled_bus_node_ids": list(active_tiled.bus_node_ids) if active_tiled is not None else [],
            "tiled_stage_node_ids": [st.node_id for st in active_tiled.stages] if active_tiled is not None else [],
            "has_peak_pyramid": is_single_file_pyramid,
            "pack_ms": elapsed_ms,
            "_plan": plan,
        }

    def _snapshot_active_plan_locked(self) -> Optional[SinRenderPlan]:
        plan = self._active_plan
        if plan is None:
            return None
        return SinRenderPlan(
            sample_rate=plan.sample_rate,
            bpm=plan.bpm,
            explicit_duration_sec=plan.explicit_duration_sec,
            sources=list(plan.sources),
            buses=[
                copy.copy(b)
                for b in plan.buses
            ],
            clips=list(plan.clips),
            stages=[
                ChainStageSpec(
                    bus_id=st.bus_id,
                    stage_index=st.stage_index,
                    processor_type=st.processor_type,
                    enabled=st.enabled,
                    params=list(st.params),
                )
                for st in plan.stages
            ],
            bus_id_map=dict(plan.bus_id_map),
            bus_key_map=dict(plan.bus_key_map),
            manifest_nodes=plan.manifest_nodes,
            normalize=plan.normalize,
            target_peak_db=plan.target_peak_db,
        )

    def _compute_plan_peaks(
        self, plan: SinRenderPlan, sr: int, peak_columns: int = 512
    ) -> Tuple[list[float], Dict[str, list[float]]]:
        try:
            # Tap intermediate track/bus/sequence/arrangement/null/sample nodes (skipping transparent __monitor__)
            # in the same single C++ offline pass so IRIDE panels get DSP-accurate post-FX waveforms!
            tap_bus_ids = [
                b.bus_id
                for b in plan.buses
                if b.parent_bus_id != 0
                and b.node_key != "__monitor__"
                and b.node_type in ("track", "bus", "master", "sequence", "arrangement", "null", "sample", "preamp_denoise", "voice_isolator")
            ][:64]
            master_buf, tapped = render_plan_offline(
                plan, sample_rate=sr, bus_tap_ids=tap_bus_ids or None
            )
            master_peaks = (
                _fast_waveform_peaks(master_buf, columns=peak_columns)
                if master_buf.size > 0
                else []
            )
            bus_cols = min(256, max(64, int(peak_columns // 2)))
            grouped_buffers: Dict[str, list[np.ndarray]] = {}
            for bid, buf in tapped.items():
                if buf.size > 0:
                    key = plan.bus_key_map.get(bid, str(bid))
                    grouped_buffers.setdefault(key, []).append(buf)
            bus_peaks: Dict[str, list[float]] = {}
            for key, bufs in grouped_buffers.items():
                if len(bufs) == 1:
                    combined = bufs[0]
                else:
                    max_frames = max(int(b.shape[-1]) for b in bufs)
                    ch = max(int(b.shape[0]) if b.ndim > 1 else 1 for b in bufs)
                    combined = np.zeros((ch, max_frames), dtype=np.float32)
                    for b in bufs:
                        n = int(b.shape[-1])
                        if b.ndim == 1:
                            combined[:, :n] += b[None, :]
                        else:
                            combined[:b.shape[0], :n] += b
                bus_peaks[key] = _fast_waveform_peaks(combined, columns=bus_cols)
            return master_peaks, bus_peaks
        except Exception as exc:
            logger.debug("[%s] Master peak extraction skipped: %s", self.name, exc)
        return [], {}

    def _compute_multistem_quick_peaks(
        self, plan: SinRenderPlan, dur_sec: float, peak_columns: int = 512
    ) -> Tuple[list[float], Dict[str, list[float]]]:
        """Fast bottom-up per-bus & summed-master overview peak builder for long (>60s) multi-stem plans.

        Every container bus (`Drums`, `Melodics`, `Vocals`, `Master Output`, etc.) receives the true
        accumulated envelope of ONLY its own contained active children (respecting mute, solo, and
        pre/fader/post gains), never copying the master bus onto subgroup buses.
        """
        try:
            cols = max(64, min(1024, int(peak_columns or 512)))
            src_by_id = {s.source_id: s for s in plan.sources if s.filepath}
            bus_by_id = {b.bus_id: b for b in plan.buses}
            child_buses: Dict[int, list[int]] = {}
            for b in plan.buses:
                child_buses.setdefault(b.parent_bus_id, []).append(b.bus_id)
            any_solo = any(b.solo for b in plan.buses if b.node_key != "__monitor__")

            # Identify buses that participate in solo (self, ancestor, or descendant of a soloed bus)
            solo_active_ids: set[int] = set()
            if any_solo:
                for b in plan.buses:
                    if not b.solo or b.node_key == "__monitor__":
                        continue
                    # Mark self + ancestors
                    cur = b.bus_id
                    while cur and cur not in solo_active_ids:
                        solo_active_ids.add(cur)
                        pb = bus_by_id.get(cur)
                        cur = pb.parent_bus_id if pb is not None else 0
                    # Mark descendants
                    stack = list(child_buses.get(b.bus_id, []))
                    while stack:
                        cid = stack.pop()
                        if cid not in solo_active_ids:
                            solo_active_ids.add(cid)
                            stack.extend(child_buses.get(cid, []))

            def _own_gain(b) -> float:
                return float(b.volume) * (10.0 ** ((float(b.pre_gain_db) + float(b.post_gain_db)) / 20.0))

            def _to_interleaved(mn: np.ndarray, mx: np.ndarray) -> list[float]:
                peak_abs = float(max(np.max(np.abs(mn)), np.max(np.abs(mx)), 1.0))
                if peak_abs > 1.0:
                    mn_out = np.clip(mn / peak_abs, -1.0, 1.0)
                    mx_out = np.clip(mx / peak_abs, -1.0, 1.0)
                else:
                    mn_out = np.clip(mn, -1.0, 1.0)
                    mx_out = np.clip(mx, -1.0, 1.0)
                out = np.empty(cols * 2, dtype=np.float32)
                out[0::2] = np.round(mn_out, 4)
                out[1::2] = np.round(mx_out, 4)
                return out.tolist()

            # 1. Scan raw quick overview peaks for each leaf clip onto its target bus
            leaf_min: Dict[int, np.ndarray] = {}
            leaf_max: Dict[int, np.ndarray] = {}
            for clip in plan.clips[:32]:
                src = src_by_id.get(clip.source_id)
                if src is None or not src.filepath:
                    continue
                b = bus_by_id.get(clip.target_bus_id)
                cs = float(b.crop_start if b else clip.source_start_ratio)
                rate = max(0.05, float(b.playback_rate if b else (clip.playback_rate or 1.0)))
                f_dur = 0.0
                try:
                    import soundfile as _sf
                    f_dur = float(_sf.info(src.filepath).duration or 0.0)
                except Exception:
                    f_dur = 0.0
                s0 = cs * f_dur if f_dur > 0.0 else 0.0
                s1 = min(f_dur, s0 + dur_sec * rate) if f_dur > 0.0 else 0.0
                quick = GLOBAL_PEAK_PYRAMID_CACHE.scan_quick_overview(src.filepath, s0, s1, cols)
                if quick is None or not quick[0]:
                    continue
                arr = np.asarray(quick[0], dtype=np.float32)
                n_pairs = arr.size // 2
                if n_pairs <= 0:
                    continue
                mn = arr[0 : n_pairs * 2 : 2] * float(clip.gain or 1.0)
                mx = arr[1 : n_pairs * 2 : 2] * float(clip.gain or 1.0)
                if n_pairs != cols:
                    idx = np.linspace(0, n_pairs - 1, cols).astype(np.int32)
                    mn = mn[idx]
                    mx = mx[idx]
                bid = clip.target_bus_id
                if bid in leaf_min:
                    leaf_min[bid] = leaf_min[bid] + mn
                    leaf_max[bid] = leaf_max[bid] + mx
                else:
                    leaf_min[bid] = mn.copy()
                    leaf_max[bid] = mx.copy()

            # 2. Recursively accumulate bottom-up per bus (every bus = sum of its own contained lanes!)
            bus_acc: Dict[int, Tuple[np.ndarray, np.ndarray, bool]] = {}
            bus_peaks: Dict[str, list[float]] = {}
            visiting: set[int] = set()

            def _accum_bus(bid: int) -> Tuple[np.ndarray, np.ndarray, bool]:
                if bid in bus_acc:
                    return bus_acc[bid]
                if bid in visiting:
                    return np.zeros(cols, dtype=np.float32), np.zeros(cols, dtype=np.float32), False
                visiting.add(bid)
                b = bus_by_id.get(bid)
                if b is None:
                    visiting.remove(bid)
                    return np.zeros(cols, dtype=np.float32), np.zeros(cols, dtype=np.float32), False

                acc_min = np.zeros(cols, dtype=np.float32)
                acc_max = np.zeros(cols, dtype=np.float32)
                has_signal = False

                if bid in leaf_min:
                    acc_min += leaf_min[bid]
                    acc_max += leaf_max[bid]
                    has_signal = True

                for cid in child_buses.get(bid, []):
                    cb = bus_by_id.get(cid)
                    if cb is None or cb.node_key == "__monitor__":
                        continue
                    c_min, c_max, c_has = _accum_bus(cid)
                    if not c_has:
                        continue
                    if cb.muted or (any_solo and cid not in solo_active_ids):
                        continue
                    acc_min += c_min
                    acc_max += c_max
                    has_signal = True

                gain = _own_gain(b)
                if gain <= 1e-5:
                    out_min = np.zeros(cols, dtype=np.float32)
                    out_max = np.zeros(cols, dtype=np.float32)
                else:
                    out_min = acc_min * gain
                    out_max = acc_max * gain

                if b.node_key != "__monitor__":
                    # Emit this bus's own accumulated waveform (zero array if muted/silent — never another bus!)
                    bus_peaks[b.node_key] = _to_interleaved(out_min, out_max)

                res = (out_min, out_max, has_signal and gain > 1e-5)
                bus_acc[bid] = res
                visiting.remove(bid)
                return res

            # Find root output bus(es) beneath __monitor__ (or top-level parent_bus_id == 0)
            root_bus_ids = [
                b.bus_id for b in plan.buses
                if b.node_key != "__monitor__"
                and (b.parent_bus_id == 0 or (bus_by_id.get(b.parent_bus_id) is not None and bus_by_id[b.parent_bus_id].node_key == "__monitor__"))
            ]
            for b in plan.buses:
                if b.node_key != "__monitor__":
                    _accum_bus(b.bus_id)

            master_min = np.zeros(cols, dtype=np.float32)
            master_max = np.zeros(cols, dtype=np.float32)
            master_has = False
            for rbid in root_bus_ids:
                rb = bus_by_id.get(rbid)
                if rb is None or rb.muted:
                    continue
                r_min, r_max, r_has = _accum_bus(rbid)
                if r_has:
                    master_min += r_min
                    master_max += r_max
                    master_has = True

            master_list = _to_interleaved(master_min, master_max) if master_has else []
            return master_list, bus_peaks
        except Exception as exc:
            logger.debug("[%s] Multistem quick peak extraction skipped: %s", self.name, exc)
            return [], {}

    def _resolve_target_bus_ids_locked(self, node_id: str) -> list[int]:
        key = str(node_id)
        if self._active_plan is not None:
            matched = [int(b.bus_id) for b in self._active_plan.buses if b.node_key == key]
            if matched:
                return matched
        if self._engine is not None:
            bid = self._engine.bus_id_map.get(key)
            if bid is not None:
                return [int(bid)]
        try:
            return [int(node_id)]
        except (TypeError, ValueError):
            return []

    def set_param(self, node_id: str, param: str, value: float, ramp_ms: float = 5.0) -> bool:
        with self._lock:
            pid = PARAM_NAME_TO_ID.get(str(param or "").strip().lower())
            if pid is None:
                return False
            if str(node_id) == "__monitor__":
                if pid == SIN_PARAM_VOLUME:
                    self._monitor_volume = max(0.0, min(2.0, float(value)))
                    if self._engine is not None:
                        self._apply_monitor_state_locked(self._engine, ramp_ms=float(ramp_ms))
                    return True
                if pid == SIN_PARAM_MUTE:
                    self._monitor_muted = (float(value) >= 0.5)
                    if self._engine is not None:
                        self._apply_monitor_state_locked(self._engine, ramp_ms=float(ramp_ms))
                    return True
                return False
            if self._engine is None:
                return False
            target_bids = self._resolve_target_bus_ids_locked(node_id)
            if not target_bids:
                return False
            fval = float(value)
            framp = float(ramp_ms)
            for bid in target_bids:
                self._engine.set_param(bid, pid, fval, framp)
            if self._active_plan is not None:
                bid_set = set(target_bids)
                for b in self._active_plan.buses:
                    if b.bus_id not in bid_set:
                        continue
                    if pid == SIN_PARAM_PRE_GAIN_DB:
                        b.pre_gain_db = fval
                    elif pid == SIN_PARAM_VOLUME:
                        b.volume = max(0.0, fval)
                    elif pid == SIN_PARAM_POST_GAIN_DB:
                        b.post_gain_db = fval
                    elif pid == SIN_PARAM_PAN:
                        b.pan = max(-1.0, min(1.0, fval))
                    elif pid == SIN_PARAM_MUTE:
                        b.muted = (fval >= 0.5)
                    elif pid == SIN_PARAM_SOLO:
                        b.solo = (fval >= 0.5)
                    elif pid == SIN_PARAM_CROP_START:
                        b.crop_start = max(0.0, min(b.crop_end, fval))
                        tl_dur = float(self._engine.read_telemetry(include_scope=False).get("duration_sec") or 0.0)
                        self._tile_scheduler.update_crop_window(
                            crop_start=b.crop_start,
                            timeline_duration_sec=tl_dur,
                        )
                        if self._tile_scheduler.active_session is not None:
                            s = self._tile_scheduler.active_session
                            self._active_peak_window = (s.crop_start_sec, max(0.05, float(s.playback_rate or 1.0)), s.active_timeline_sec)
                        elif self._active_base_pyramid is not None:
                            self._active_peak_window = (b.crop_start * self._active_base_pyramid.duration_sec, max(0.05, float(b.playback_rate or 1.0)), tl_dur or self._active_peak_window[2])
                    elif pid == SIN_PARAM_CROP_END:
                        b.crop_end = max(b.crop_start, min(1.0, fval))
                        tl_dur = float(self._engine.read_telemetry(include_scope=False).get("duration_sec") or 0.0)
                        self._tile_scheduler.update_crop_window(
                            crop_end=b.crop_end,
                            timeline_duration_sec=tl_dur,
                        )
                        if self._tile_scheduler.active_session is not None:
                            s = self._tile_scheduler.active_session
                            self._active_peak_window = (s.crop_start_sec, max(0.05, float(s.playback_rate or 1.0)), s.active_timeline_sec)
                    elif pid == SIN_PARAM_PLAYBACK_RATE:
                        b.playback_rate = max(0.05, fval)
                        tl_dur = float(self._engine.read_telemetry(include_scope=False).get("duration_sec") or 0.0)
                        self._tile_scheduler.update_crop_window(
                            playback_rate=b.playback_rate,
                            timeline_duration_sec=tl_dur,
                        )
                        if self._tile_scheduler.active_session is not None:
                            s = self._tile_scheduler.active_session
                            self._active_peak_window = (s.crop_start_sec, max(0.05, float(s.playback_rate or 1.0)), s.active_timeline_sec)
                        elif self._active_base_pyramid is not None:
                            self._active_peak_window = (self._active_peak_window[0], b.playback_rate, tl_dur or self._active_peak_window[2])
            if pid in (SIN_PARAM_CROP_START, SIN_PARAM_CROP_END, SIN_PARAM_PLAYBACK_RATE):
                self._peak_evaluator.invalidate_geometry()
            else:
                self._peak_evaluator.set_param(target_bids, pid, fval)
            return True

    def set_stage_param(
        self,
        node_id: str,
        stage_index: int,
        param_index: int,
        value: float,
        ramp_ms: float = 5.0,
    ) -> bool:
        with self._lock:
            if self._engine is None:
                return False
            target_bids = self._resolve_target_bus_ids_locked(node_id)
            if not target_bids:
                return False
            sidx = int(stage_index)
            pidx = int(param_index)
            fval = float(value)
            framp = float(ramp_ms)
            for bid in target_bids:
                self._engine.set_stage_param(bid, sidx, pidx, fval, framp)
            if self._active_plan is not None:
                bid_set = set(target_bids)
                for st in self._active_plan.stages:
                    if st.bus_id in bid_set and st.stage_index == sidx and 0 <= pidx < 32:
                        if pidx >= len(st.params):
                            st.params.extend([0.0] * (pidx + 1 - len(st.params)))
                        st.params[pidx] = fval
            self._peak_evaluator.set_stage_param(target_bids, sidx, pidx, fval)
            return True

    def set_stage_enabled(self, node_id: str, stage_index: int, enabled: bool) -> bool:
        with self._lock:
            if self._engine is None:
                return False
            target_bids = self._resolve_target_bus_ids_locked(node_id)
            if not target_bids:
                return False
            sidx = int(stage_index)
            flag = bool(enabled)
            for bid in target_bids:
                self._engine.set_stage_enabled(bid, sidx, flag)
            if self._active_plan is not None:
                bid_set = set(target_bids)
                for st in self._active_plan.stages:
                    if st.bus_id in bid_set and st.stage_index == sidx:
                        st.enabled = flag
            self._peak_evaluator.set_stage_enabled(target_bids, sidx, flag)
            return True

    def set_transport(
        self,
        *,
        playing: bool,
        seek_sec: float = -1.0,
        bpm: float = 0.0,
        loop_start_sec: float = 0.0,
        loop_end_sec: float = 0.0,
        loop: bool = False,
    ) -> Dict[str, Any]:
        eng = self._ensure_engine()
        if eng is None:
            return {"ok": False}
        with self._lock:
            if playing:
                self._ensure_device_started(eng)
            eng.set_transport(
                playing=bool(playing),
                seek_sec=float(seek_sec),
                bpm=float(bpm),
                loop_start_sec=float(loop_start_sec),
                loop_end_sec=float(loop_end_sec),
                loop_enabled=bool(loop),
            )
            return eng.read_telemetry(include_scope=self._include_scope)

    def set_audition(
        self,
        *,
        active: bool,
        node_id: Optional[str] = None,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
    ) -> Dict[str, Any]:
        eng = self._ensure_engine()
        if eng is None:
            return {"ok": False}
        with self._lock:
            if active:
                self._ensure_device_started(eng)
            bid = 0
            if node_id:
                bid = eng.bus_id_map.get(str(node_id), 0)
            eng.set_audition(
                active=bool(active),
                solo_bus_id=int(bid),
                start_sec=float(start_sec),
                end_sec=float(end_sec),
            )
            return eng.read_telemetry(include_scope=self._include_scope)

    def read_telemetry(self) -> Dict[str, Any]:
        # Grab reference under brief lock; C++ read_telemetry only reads atomics!
        with self._lock:
            eng = self._engine
            probes_snap = list(self._active_probes)
        if eng is None:
            return {
                "playhead_sec": 0.0,
                "duration_sec": 0.0,
                "bpm": 120.0,
                "sample_rate": self._requested_sr,
                "is_playing": False,
                "loop_enabled": False,
                "audition_active": False,
                "master_peak_l": 0.0,
                "master_peak_r": 0.0,
                "master_rms_l": 0.0,
                "master_rms_r": 0.0,
                "bus_peaks": {},
                "bus_rms": {},
                "stage_meters": {},
                "stage_in_peaks": {},
                "node_spectra": {},
                "node_peak_freqs": {},
            }
        tel = eng.read_telemetry(include_scope=self._include_scope)
        if tel.get("is_playing") and probes_snap:
            sr = int(tel.get("sample_rate") or self._requested_sr)
            node_spectra: Dict[str, list[int]] = {}
            node_peak_freqs: Dict[str, float] = {}
            for pkey, bid, sidx in probes_snap:
                samples = eng.read_probe_samples(bid, sidx, 4096)
                if samples is not None:
                    bands, peak_hz = compute_log_spectrum_4096(samples, sr)
                    if bands:
                        node_spectra[pkey] = bands
                    if peak_hz > 0.0:
                        node_peak_freqs[pkey] = peak_hz
            tel["node_spectra"] = node_spectra
            tel["node_peak_freqs"] = node_peak_freqs
        else:
            tel["node_spectra"] = {}
            tel["node_peak_freqs"] = {}
        return tel

    async def handle_websocket(self, websocket: WebSocket) -> None:
        await websocket.accept()
        send_lock = asyncio.Lock()

        async def _send_json(payload: Dict[str, Any]) -> None:
            try:
                async with send_lock:
                    await websocket.send_text(json.dumps(payload, separators=(",", ":")))
            except Exception:
                pass

        with self._lock:
            self._clients.add(websocket)
            self._client_senders[websocket] = _send_json

        await _send_json({"type": "hello", **self.status()})

        stop_telemetry = asyncio.Event()
        active_load_task: Optional[asyncio.Task] = None
        active_peaks_task: Optional[asyncio.Task] = None
        peaks_debounce_task: Optional[asyncio.Task] = None
        peaks_enabled = False

        async def _claim_ownership() -> None:
            prev_send = None
            with self._lock:
                if self._owner_ws is not websocket:
                    prev_ws = self._owner_ws
                    self._owner_ws = websocket
                    if prev_ws is not None:
                        prev_send = self._client_senders.get(prev_ws)
            if prev_send is not None:
                tel_snapshot = dict(self.read_telemetry())
                tel_snapshot["is_playing"] = False
                await prev_send({"type": "telemetry", **tel_snapshot})

        async def _telemetry_loop() -> None:
            was_playing = False
            while not stop_telemetry.is_set():
                try:
                    await asyncio.sleep(1.0 / 30.0)
                    if self._owner_ws is not websocket:
                        was_playing = False
                        continue
                    tel = self.read_telemetry()
                    playing = bool(tel.get("is_playing"))
                    if playing:
                        self._tile_scheduler.update_playhead(
                            float(tel.get("playhead_sec") or 0.0),
                            is_playing=True,
                        )
                    elif was_playing:
                        self._tile_scheduler.update_playhead(
                            float(tel.get("playhead_sec") or 0.0),
                            is_playing=False,
                        )
                    if playing or was_playing:
                        await _send_json({"type": "telemetry", **tel})
                    was_playing = playing
                except asyncio.CancelledError:
                    break
                except Exception:
                    break

        telemetry_task = asyncio.create_task(_telemetry_loop())

        def _next_generation() -> int:
            with self._lock:
                self._load_generation += 1
                return self._load_generation

        def _schedule_param_peaks_recompute() -> None:
            nonlocal peaks_debounce_task, active_peaks_task
            if peaks_debounce_task and not peaks_debounce_task.done():
                peaks_debounce_task.cancel()
            if active_peaks_task and not active_peaks_task.done():
                active_peaks_task.cancel()
            with self._lock:
                gen = self._load_generation
                cols = self._last_peak_columns

            async def _debounced_peaks(expected_g: int = gen, peak_cols: int = cols) -> None:
                try:
                    await asyncio.sleep(0.06)
                    with self._lock:
                        if self._load_generation != expected_g:
                            return
                        plan_snap = self._snapshot_active_plan_locked()
                        vp_range = self._active_viewport
                    if plan_snap is None:
                        return
                    dur_sec = float(self.read_telemetry().get("duration_sec") or 0.0)
                    if dur_sec <= 0.0:
                        return
                    sess = self._tile_scheduler.active_session
                    if sess is not None:
                        # Fast pyramid / quick-overview refresh on live crop or rate edits (zero offline full-track render!)
                        ov = self._tile_scheduler.overlay
                        if ov is not None and ov.base_pyramid is None and self._active_peak_filepath:
                            src_s0 = sess.crop_start_sec
                            rate = max(0.05, float(sess.playback_rate or 1.0))
                            quick = await asyncio.to_thread(
                                GLOBAL_PEAK_PYRAMID_CACHE.scan_quick_overview,
                                self._active_peak_filepath,
                                src_s0,
                                src_s0 + dur_sec * rate,
                                peak_cols,
                            )
                            if quick is not None and self._load_generation == expected_g:
                                ov.set_quick_raw_peaks(quick[0])
                        vp = await asyncio.to_thread(self.query_viewport_peaks, 0.0, dur_sec, peak_cols)
                        if vp.get("ok") and vp.get("peaks") and self._load_generation == expected_g:
                            bus_keys = list(sess.bus_node_ids)
                            await _send_json({
                                "type": "master_peaks",
                                "duration_sec": dur_sec,
                                "master_peaks": vp["peaks"],
                                "bus_peaks": {k: vp["peaks"] for k in bus_keys},
                                "peak_tiers": vp.get("tiers"),
                                "has_peak_pyramid": True,
                                "coverage": vp.get("coverage"),
                                "tiled_bus_node_ids": list(sess.bus_node_ids),
                                "tiled_stage_node_ids": [s.node_id for s in sess.stages],
                            })
                        return
                    if vp_range is not None:
                        vs, ve, vcols = vp_range
                        vp_m, vp_b = await asyncio.to_thread(
                            self._peak_evaluator.evaluate, plan_snap, dur_sec, vs, ve, vcols
                        )
                        if (vp_m or vp_b) and self._load_generation == expected_g:
                            await _send_json({
                                "type": "peaks_viewport",
                                "ok": True,
                                "start_sec": vs,
                                "end_sec": ve,
                                "duration_sec": dur_sec,
                                "peaks": vp_m,
                                "bus_peaks": vp_b,
                                "post_fx": True,
                            })
                    peaks, bus_peaks = await asyncio.to_thread(
                        self._peak_evaluator.evaluate, plan_snap, dur_sec, 0.0, dur_sec, peak_cols
                    )
                    if (peaks or bus_peaks) and self._load_generation == expected_g:
                        await _send_json({
                            "type": "master_peaks",
                            "duration_sec": dur_sec,
                            "master_peaks": peaks,
                            "bus_peaks": bus_peaks,
                            "post_fx": True,
                            "has_dynamic_peaks": True,
                        })
                except asyncio.CancelledError:
                    return
                except Exception:
                    return

            peaks_debounce_task = asyncio.create_task(_debounced_peaks())

        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue

                mtype = str(msg.get("type") or "")
                req_id = msg.get("req_id")

                if mtype == "set_probes":
                    self.set_probes(msg.get("probes") or [])
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": True})

                elif mtype == "set_param":
                    node_key = str(msg.get("node_id") or "")
                    ok = self.set_param(
                        node_id=node_key,
                        param=str(msg.get("param") or ""),
                        value=float(msg.get("value", 0.0)),
                        ramp_ms=float(msg.get("ramp_ms", 5.0)),
                    )
                    if ok and peaks_enabled and node_key != "__monitor__" and self._active_plan is not None:
                        _schedule_param_peaks_recompute()
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": ok})

                elif mtype == "set_stage_param":
                    node_key = str(msg.get("node_id") or "")
                    ok = self.set_stage_param(
                        node_id=node_key,
                        stage_index=int(msg.get("stage_index", 0)),
                        param_index=int(msg.get("param_index", 0)),
                        value=float(msg.get("value", 0.0)),
                        ramp_ms=float(msg.get("ramp_ms", 5.0)),
                    )
                    if ok and peaks_enabled and node_key != "__monitor__" and self._active_plan is not None:
                        _schedule_param_peaks_recompute()
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": ok})

                elif mtype == "set_stage_enabled":
                    node_key = str(msg.get("node_id") or "")
                    ok = self.set_stage_enabled(
                        node_id=node_key,
                        stage_index=int(msg.get("stage_index", 0)),
                        enabled=bool(msg.get("enabled", True)),
                    )
                    if ok and peaks_enabled and node_key != "__monitor__" and self._active_plan is not None:
                        _schedule_param_peaks_recompute()
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": ok})

                elif mtype == "set_transport":
                    playing_req = bool(msg.get("playing", False))
                    seek_req = float(msg.get("seek_sec", -1.0))
                    if playing_req or seek_req >= 0.0:
                        await _claim_ownership()
                    target_sec = seek_req if seek_req >= 0.0 else float(self.read_telemetry().get("playhead_sec") or 0.0)
                    self._tile_scheduler.update_playhead(target_sec, is_playing=playing_req)
                    # Optional DAW 'Wait for FX' preroll before transport starts on an uncooked playhead tile
                    if playing_req and self._wait_for_fx and self._tile_scheduler.active_session is not None:
                        await asyncio.to_thread(self._tile_scheduler.wait_for_playhead_tile, target_sec, 2.5)
                    tel = self.set_transport(
                        playing=playing_req,
                        seek_sec=seek_req,
                        bpm=float(msg.get("bpm", 0.0)),
                        loop_start_sec=float(msg.get("loop_start_sec", 0.0)),
                        loop_end_sec=float(msg.get("loop_end_sec", 0.0)),
                        loop=bool(msg.get("loop", False)),
                    )
                    await _send_json({"type": "telemetry", **tel})
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": True})

                elif mtype == "set_audition":
                    if bool(msg.get("active", False)):
                        await _claim_ownership()
                    tel = self.set_audition(
                        active=bool(msg.get("active", False)),
                        node_id=msg.get("node_id"),
                        start_sec=float(msg.get("start_sec", 0.0)),
                        end_sec=float(msg.get("end_sec", 0.0)),
                    )
                    await _send_json({"type": "telemetry", **tel})
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": True})

                elif mtype == "load_canonical":
                    peaks_enabled = False
                    await _claim_ownership()
                    gen = _next_generation()
                    if active_load_task and not active_load_task.done():
                        active_load_task.cancel()
                    if peaks_debounce_task and not peaks_debounce_task.done():
                        peaks_debounce_task.cancel()

                    async def _run_canonical(m=msg, rid=req_id, g=gen) -> None:
                        result = await asyncio.to_thread(
                            self.load_canonical_plan,
                            m.get("graph") or {},
                            project_id=m.get("project_id"),
                            snapshot=m.get("snapshot"),
                            transient_overrides=m.get("transient_overrides"),
                            workspace=m.get("workspace"),
                            solo_ids=m.get("solo_ids"),
                            expected_gen=g,
                        )
                        if not result.get("superseded"):
                            await _send_json({"type": "plan_loaded", "req_id": rid, **result})

                    active_load_task = asyncio.create_task(_run_canonical())

                elif mtype == "load_node_model":
                    self._ws_loop = asyncio.get_running_loop()
                    peaks_enabled = bool(msg.get("compute_peaks", True))
                    await _claim_ownership()
                    gen = _next_generation()
                    if active_load_task and not active_load_task.done():
                        active_load_task.cancel()
                    if active_peaks_task and not active_peaks_task.done():
                        active_peaks_task.cancel()
                    if peaks_debounce_task and not peaks_debounce_task.done():
                        peaks_debounce_task.cancel()
                    self._last_peak_columns = int(msg.get("peak_columns", 512))

                    async def _run_node_model(m=msg, rid=req_id, g=gen) -> None:
                        nonlocal active_peaks_task
                        # 1. Pack & hot-swap live plan WITHOUT waiting for waveform peaks!
                        result = await asyncio.to_thread(
                            self.load_node_model_plan,
                            m.get("model") or {},
                            compute_peaks=False,
                            expected_gen=g,
                        )
                        if result.get("superseded"):
                            return
                        plan_obj = result.pop("_plan", None)
                        await _send_json({"type": "plan_loaded", "req_id": rid, **result})

                        # 2. Compute master peaks asynchronously in background so audio & UI stay 100% fluid
                        want_peaks = bool(m.get("compute_peaks", True))
                        dur_sec = float(result.get("duration_sec") or 0.0)
                        sr = int(result.get("sample_rate") or self._requested_sr)
                        cols = int(m.get("peak_columns", 512))
                        is_tiled = bool(result.get("tiled", False))
                        peak_fp = self._active_peak_filepath

                        if result.get("ok") and want_peaks and plan_obj is not None and dur_sec > 0.0:
                            if not is_tiled:
                                async def _run_peaks(p=plan_obj, p_cols=cols, p_dur=dur_sec, p_g=g) -> None:
                                    peaks, bus_peaks = await asyncio.to_thread(
                                        self._peak_evaluator.evaluate, p, p_dur, 0.0, p_dur, p_cols
                                    )
                                    if (peaks or bus_peaks) and self._load_generation == p_g:
                                        await _send_json({
                                            "type": "master_peaks",
                                            "duration_sec": p_dur,
                                            "master_peaks": peaks,
                                            "bus_peaks": bus_peaks,
                                            "post_fx": True,
                                            "has_dynamic_peaks": True,
                                        })

                                active_peaks_task = asyncio.create_task(_run_peaks())
                            elif peak_fp:
                                # Long track (>60s) or tiled RX track:
                                # - Multi-stem non-tiled (>1 file source): scan each stem's own overview peaks + summed master!
                                # - Single-source or tiled RX: Stage 1 quick overview (<350ms) + Stage 2 background pyramid.
                                async def _run_pyramid_peaks(fp=peak_fp, p=plan_obj, p_cols=cols, p_dur=dur_sec, p_g=g) -> None:
                                    sess = self._tile_scheduler.active_session
                                    file_sources = [s.filepath for s in p.sources if s.filepath]
                                    if sess is None and len(file_sources) > 1:
                                        m_peaks, b_peaks = await asyncio.to_thread(
                                            self._compute_multistem_quick_peaks, p, p_dur, p_cols
                                        )
                                        if (m_peaks or b_peaks) and self._load_generation == p_g:
                                            await _send_json({
                                                "type": "master_peaks",
                                                "duration_sec": p_dur,
                                                "master_peaks": m_peaks,
                                                "bus_peaks": b_peaks,
                                                "has_peak_pyramid": False,
                                            })
                                        return
                                    if sess is not None:
                                        src_s0 = sess.crop_start_sec
                                        rate = max(0.05, float(sess.playback_rate or 1.0))
                                        src_s1 = src_s0 + p_dur * rate
                                        bus_keys = list(sess.bus_node_ids)
                                    else:
                                        # Respect primary clip crop_start/playback_rate even without RX nodes
                                        clip0 = p.clips[0] if p.clips else None
                                        bus0 = next((b for b in p.buses if clip0 and b.bus_id == clip0.target_bus_id), None)
                                        cs = float(bus0.crop_start if bus0 else (clip0.source_start_ratio if clip0 else 0.0))
                                        rate = max(0.05, float(bus0.playback_rate if bus0 else 1.0))
                                        src_s0 = 0.0
                                        src_s1 = p_dur * rate
                                        if cs > 0.0:
                                            f_dur = 0.0
                                            try:
                                                if clip0 is not None and self._engine is not None:
                                                    si = self._engine.get_source_info(clip0.source_id)
                                                    if si and si.get("num_frames", 0) > 0 and si.get("sample_rate", 0) > 0:
                                                        f_dur = float(si["num_frames"]) / float(si["sample_rate"])
                                            except Exception:
                                                f_dur = 0.0
                                            if f_dur <= 0.0:
                                                try:
                                                    import soundfile as _sf
                                                    f_dur = float(_sf.info(fp).duration or 0.0)
                                                except Exception:
                                                    f_dur = 0.0
                                            if f_dur > 0.0:
                                                src_s0 = cs * f_dur
                                                src_s1 = min(f_dur, src_s0 + p_dur * rate)
                                        self._active_peak_window = (src_s0, rate, p_dur)
                                        bus_keys = [k for k in p.bus_id_map.keys() if k != "__monitor__"]

                                    sample_bus_keys = {
                                        b.node_key for b in p.buses if str(b.node_type or "").lower() == "sample"
                                    }

                                    # Stage 1: Fast overview scan (<90-350ms)
                                    quick = await asyncio.to_thread(
                                        GLOBAL_PEAK_PYRAMID_CACHE.scan_quick_overview,
                                        fp,
                                        src_s0,
                                        src_s1,
                                        p_cols,
                                    )
                                    if self._load_generation != p_g:
                                        return
                                    if quick is not None:
                                        q_peaks, _ = quick
                                        ov = self._tile_scheduler.overlay
                                        if ov is not None:
                                            ov.set_quick_raw_peaks(q_peaks)
                                            vp = self.query_viewport_peaks(0.0, p_dur, p_cols)
                                            out_peaks = vp["peaks"] if vp.get("ok") else q_peaks
                                            out_tiers = vp["tiers"] if vp.get("ok") else [TIER_RAW] * (len(out_peaks) // 2)
                                            out_cov = vp.get("coverage")
                                        else:
                                            out_peaks = q_peaks
                                            out_tiers = [TIER_RAW] * (len(q_peaks) // 2)
                                            out_cov = None
                                        # Keep Sample nodes showing dry input peaks while processor/master nodes show post-FX peaks!
                                        b_peaks = {
                                            k: (q_peaks if k in sample_bus_keys else out_peaks)
                                            for k in bus_keys
                                        }
                                        await _send_json({
                                            "type": "master_peaks",
                                            "duration_sec": p_dur,
                                            "master_peaks": out_peaks,
                                            "bus_peaks": b_peaks,
                                            "peak_tiers": out_tiers,
                                            "has_peak_pyramid": True,
                                            "coverage": out_cov,
                                            "tiled_bus_node_ids": list(sess.bus_node_ids) if sess is not None else [],
                                            "tiled_stage_node_ids": [s.node_id for s in sess.stages] if sess is not None else [],
                                        })

                                    # Stage 2: Build/load full sequential multi-res pyramid in background for razor-sharp zoom
                                    pyr = await asyncio.to_thread(GLOBAL_PEAK_PYRAMID_CACHE.get_or_build, fp)
                                    if pyr is None or self._load_generation != p_g:
                                        return
                                    self._active_base_pyramid = pyr
                                    self._tile_scheduler.attach_base_pyramid(pyr)
                                    vp2 = self.query_viewport_peaks(0.0, p_dur, p_cols)
                                    if vp2.get("ok") and self._load_generation == p_g:
                                        raw_pyr_peaks = pyr.query(src_s0, src_s1, p_cols) if sample_bus_keys else None
                                        b_peaks2 = {
                                            k: (raw_pyr_peaks if (k in sample_bus_keys and raw_pyr_peaks) else vp2["peaks"])
                                            for k in bus_keys
                                        }
                                        await _send_json({
                                            "type": "master_peaks",
                                            "duration_sec": p_dur,
                                            "master_peaks": vp2["peaks"],
                                            "bus_peaks": b_peaks2,
                                            "peak_tiers": vp2["tiers"],
                                            "has_peak_pyramid": True,
                                            "coverage": vp2.get("coverage"),
                                            "tiled_bus_node_ids": list(sess.bus_node_ids) if sess is not None else [],
                                            "tiled_stage_node_ids": [s.node_id for s in sess.stages] if sess is not None else [],
                                        })

                                active_peaks_task = asyncio.create_task(_run_pyramid_peaks())

                    active_load_task = asyncio.create_task(_run_node_model())

                elif mtype == "preview_item":
                    peaks_enabled = False
                    await _claim_ownership()
                    gen = _next_generation()
                    if active_load_task and not active_load_task.done():
                        active_load_task.cancel()

                    async def _run_preview_item(m=msg, rid=req_id, g=gen) -> None:
                        item_id_val = m.get("item_id")
                        if item_id_val is None:
                            await _send_json({"type": "preview_loaded", "req_id": rid, "ok": False, "error": "Missing item_id"})
                            return
                        result = await asyncio.to_thread(
                            self.preview_item,
                            int(item_id_val),
                            expected_gen=g,
                            play=bool(m.get("play", True)),
                            seek_sec=float(m.get("seek_sec", 0.0) or 0.0),
                            apply_edits=bool(m.get("apply_edits", True)),
                            compute_peaks=bool(m.get("compute_peaks", False)),
                            peak_columns=int(m.get("peak_columns", 400)),
                            loop=bool(m.get("loop", False)),
                        )
                        if not result.get("superseded"):
                            await _send_json({"type": "preview_loaded", "req_id": rid, **result})

                    active_load_task = asyncio.create_task(_run_preview_item())

                elif mtype == "preview_file":
                    peaks_enabled = False
                    await _claim_ownership()
                    gen = _next_generation()
                    if active_load_task and not active_load_task.done():
                        active_load_task.cancel()

                    async def _run_preview_file(m=msg, rid=req_id, g=gen) -> None:
                        result = await asyncio.to_thread(
                            self.preview_file,
                            str(m.get("filepath") or ""),
                            expected_gen=g,
                            play=bool(m.get("play", True)),
                            seek_sec=float(m.get("seek_sec", 0.0) or 0.0),
                            compute_peaks=bool(m.get("compute_peaks", False)),
                            peak_columns=int(m.get("peak_columns", 512)),
                            loop=bool(m.get("loop", False)),
                        )
                        if not result.get("superseded"):
                            await _send_json({"type": "preview_loaded", "req_id": rid, **result})

                    active_load_task = asyncio.create_task(_run_preview_file())

                elif mtype == "stop_and_release":
                    peaks_enabled = False
                    if active_load_task and not active_load_task.done():
                        active_load_task.cancel()
                    if active_peaks_task and not active_peaks_task.done():
                        active_peaks_task.cancel()
                    if peaks_debounce_task and not peaks_debounce_task.done():
                        peaks_debounce_task.cancel()
                    await asyncio.to_thread(self.stop_and_release)
                    tel = self.read_telemetry()
                    await _send_json({"type": "telemetry", **tel})
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": True})

                elif mtype == "cook_node":
                    await _claim_ownership()
                    target_nid = str(msg.get("node_id") or "")
                    if target_nid and self._tile_scheduler.has_node(target_nid):
                        ok = self._tile_scheduler.request_manual_cook(target_nid)
                        await _send_json({"type": "ack", "req_id": req_id, "ok": ok, "tiled": True})
                        continue
                    model_data = msg.get("model") or self._last_node_model_payload
                    if not target_nid or not model_data:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": False})
                    else:
                        gen = _next_generation()

                        async def _run_forced_cook(m_payload=model_data, nid=target_nid, rid=req_id, g=gen) -> None:
                            self._ws_loop = asyncio.get_running_loop()
                            res = await asyncio.to_thread(
                                self.load_node_model_plan,
                                m_payload,
                                compute_peaks=False,
                                expected_gen=g,
                                allow_async_cook=True,
                                force_cook_node_ids={nid},
                            )
                            if not res.get("superseded"):
                                res.pop("_plan", None)
                                await _send_json({"type": "plan_loaded", "req_id": rid, **res})

                        active_load_task = asyncio.create_task(_run_forced_cook())

                elif mtype == "cook_full_track":
                    target_nid = str(msg.get("node_id") or "")
                    enable = bool(msg.get("enable", True))
                    ok = self._tile_scheduler.request_cook_full_track(target_nid, enable=enable) if target_nid else False
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": ok})

                elif mtype == "update_processor_param":
                    target_nid = str(msg.get("node_id") or "")
                    key = str(msg.get("key") or "")
                    value = msg.get("value")
                    commit = bool(msg.get("commit", True))
                    res = self._tile_scheduler.update_param(target_nid, key, value, commit=commit) if target_nid and key else None
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": bool(res and res.get("ok")), **(res or {})})

                elif mtype == "query_peaks":
                    s_sec = float(msg.get("start_sec", 0.0))
                    e_sec = float(msg.get("end_sec", 0.0))
                    cols = int(msg.get("columns", 512))
                    vp = await asyncio.to_thread(self.query_viewport_peaks, s_sec, e_sec, cols)
                    await _send_json({"type": "peaks_viewport", "req_id": req_id, **vp})

                elif mtype == "set_engine_settings":
                    updated = await asyncio.to_thread(self.update_engine_settings, msg.get("settings") or msg)
                    await _send_json({"type": "engine_settings", "req_id": req_id, "ok": True, **updated})

                elif mtype == "get_engine_settings":
                    cur_settings = await asyncio.to_thread(self.get_engine_settings)
                    await _send_json({"type": "engine_settings", "req_id": req_id, "ok": True, **cur_settings})

                elif mtype == "cancel_cook":
                    target_nid = str(msg.get("node_id") or "")
                    cancelled = False
                    if target_nid:
                        cancelled = self._tile_scheduler.cancel_node(target_nid) or self._cook_scheduler.cancel_node(target_nid)
                    if req_id is not None:
                        await _send_json({"type": "ack", "req_id": req_id, "ok": True, "cancelled": cancelled})

                elif mtype == "ping":
                    await _send_json({"type": "pong", "req_id": req_id})

        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("[%s] WebSocket error: %s", self.name, exc)
        finally:
            stop_telemetry.set()
            telemetry_task.cancel()
            if active_load_task and not active_load_task.done():
                active_load_task.cancel()
            if active_peaks_task and not active_peaks_task.done():
                active_peaks_task.cancel()
            if peaks_debounce_task and not peaks_debounce_task.done():
                peaks_debounce_task.cancel()
            try:
                await telemetry_task
            except Exception:
                pass
            was_owner = False
            no_clients_left = False
            with self._lock:
                self._clients.discard(websocket)
                self._client_senders.pop(websocket, None)
                if self._owner_ws is websocket:
                    self._owner_ws = None
                    was_owner = True
                no_clients_left = (len(self._clients) == 0)
            if no_clients_left:
                await asyncio.to_thread(self.stop_and_release)
            elif was_owner:
                await asyncio.to_thread(self.set_transport, playing=False)
