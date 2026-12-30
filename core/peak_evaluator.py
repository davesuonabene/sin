"""Unified evaluation-native post-FX waveform peak evaluator using libsin_dsp.

Evaluates true post-FX bus & master min/max waveform peaks across any `[start_sec, end_sec]`
viewport using the exact same C++ `SinAudioEngine` DSP graph (`PreGain -> Stages -> Volume -> Pan -> PostGain -> Mute -> Parent Sum`):
- **Continuous Mode** (`span_sec <= 12.0`s): evaluates the exact `SinRenderPlan` with preroll.
- **Strided Sampled-Window Proxy Mode** (`span_sec > 12.0`s): builds a compact RAM proxy
  (`columns x 384` frames with `128` warmup frames per column) once per `(sources, clip_geometry, viewport)`
  so live FX parameter drags re-evaluate all buses & stages in ~65-95 ms with zero disk reads.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import os
import threading
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import soundfile as sf

from core.audio_engine import SinAudioEngine, is_native_engine_available
from core.render_plan import (
    SIN_CLIP_CROP_IN_PLACE,
    SIN_CLIP_LIVE_CROP_BOUND,
    SIN_CLIP_LIVE_RATE_BOUND,
    SIN_CLIP_LOOP_SOURCE,
    SIN_DEFAULT_SAMPLE_RATE,
    SIN_PARAM_MUTE,
    SIN_PARAM_PAN,
    SIN_PARAM_POST_GAIN_DB,
    SIN_PARAM_PRE_GAIN_DB,
    SIN_PARAM_SOLO,
    SIN_PARAM_VOLUME,
    BusGainAutomation,
    BusSpec,
    ClipSpec,
    GainBreakpoint,
    SinRenderPlan,
    SourceSpec,
)

CONTINUOUS_SPAN_THRESHOLD_SEC = 12.0
PROXY_WINDOW_FRAMES = 384
PROXY_WARMUP_FRAMES = 128


def _file_sig(path: Optional[str]) -> Tuple[str, int, int]:
    if not path:
        return ("", 0, 0)
    try:
        st = os.stat(path)
        return (str(path), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (str(path), 0, 0)


def _bus_topology_sig(plan: SinRenderPlan) -> Tuple[Any, ...]:
    return (
        int(plan.sample_rate),
        tuple(
            (
                b.bus_id,
                b.parent_bus_id,
                b.node_key,
                tuple(
                    (
                        a.target,
                        tuple((round(bp.time_sec, 6), round(bp.gain_lin, 6)) for bp in a.breakpoints),
                    )
                    for a in (getattr(b, "gain_automations", None) or [])
                ),
            )
            for b in plan.buses
        ),
        tuple(
            (st.bus_id, st.stage_index, st.processor_type, st.resource_source_id, _file_sig(st.resource_filepath))
            for st in plan.stages
        ),
    )


def _clip_geometry_sig(plan: SinRenderPlan) -> Tuple[Any, ...]:
    bus_by_id = {b.bus_id: b for b in plan.buses}
    src_by_id = {s.source_id: s for s in plan.sources}
    items = []
    for c in plan.clips:
        b = bus_by_id.get(c.target_bus_id)
        s = src_by_id.get(c.source_id)
        s_sig = _file_sig(s.filepath) if (s and s.filepath) else ("pcm", int(s.content_hash) if s else 0, int(s.num_frames) if s else 0)
        items.append((
            c.clip_id,
            c.source_id,
            c.target_bus_id,
            c.timeline_start_frame,
            c.timeline_length_frames,
            round(float(c.source_start_ratio), 6),
            round(float(c.source_end_ratio), 6),
            round(float(c.gain), 6),
            round(float(c.playback_rate), 6),
            c.fade_in_frames,
            c.fade_out_frames,
            c.release_frames,
            c.flags,
            round(float(b.crop_start), 6) if b else 0.0,
            round(float(b.crop_end), 6) if b else 1.0,
            round(float(b.playback_rate), 6) if b else 1.0,
            s_sig,
        ))
    return (
        int(plan.sample_rate),
        round(float(plan.explicit_duration_sec), 4),
        tuple(items),
    )


@dataclass
class _EvalSlot:
    engine: Optional[SinAudioEngine] = None
    mode: str = ""  # "continuous" | "proxy"
    struct_sig: Optional[Tuple[Any, ...]] = None
    geom_sig: Optional[Tuple[Any, ...]] = None
    viewport_key: Optional[Tuple[float, float, int]] = None
    sample_rate: int = SIN_DEFAULT_SAMPLE_RATE

    def reset(self) -> None:
        if self.engine is not None:
            try:
                self.engine.close()
            except Exception:
                pass
            self.engine = None
        self.mode = ""
        self.struct_sig = None
        self.geom_sig = None
        self.viewport_key = None


def _sync_live_params_onto_engine(eng: SinAudioEngine, plan: SinRenderPlan) -> None:
    """Sync bus parameters & FX stage parameters/enable flags onto an already-loaded engine."""
    for b in plan.buses:
        eng.set_param(b.bus_id, SIN_PARAM_PRE_GAIN_DB, float(b.pre_gain_db), 0.0)
        eng.set_param(b.bus_id, SIN_PARAM_VOLUME, float(b.volume), 0.0)
        eng.set_param(b.bus_id, SIN_PARAM_POST_GAIN_DB, float(b.post_gain_db), 0.0)
        eng.set_param(b.bus_id, SIN_PARAM_PAN, float(b.pan), 0.0)
        eng.set_param(b.bus_id, SIN_PARAM_MUTE, 1.0 if b.muted else 0.0, 0.0)
        eng.set_param(b.bus_id, SIN_PARAM_SOLO, 1.0 if b.solo else 0.0, 0.0)
    for st in plan.stages:
        eng.set_stage_enabled(st.bus_id, st.stage_index, bool(st.enabled))
        for p_idx, val in enumerate(st.params):
            eng.set_stage_param(st.bus_id, st.stage_index, p_idx, float(val), 0.0)


def _read_pcm_window(
    pcm: np.ndarray,
    start_pos: float,
    eff_rate: float,
    out_frames: int,
    win_start: int,
    win_end: int,
    loop_src: bool,
) -> np.ndarray:
    """Slice & linearly resample `out_frames` from an in-memory (C, N) float32 array."""
    ch = 2 if (pcm.ndim > 1 and pcm.shape[0] > 1) else 1
    src_0 = pcm[0] if pcm.ndim > 1 else pcm
    src_1 = pcm[1] if (ch > 1) else None
    win_len = max(1, win_end - win_start)

    rel = start_pos - win_start + np.arange(out_frames, dtype=np.float64) * eff_rate
    if loop_src:
        pos = win_start + np.mod(rel, float(win_len))
        valid = np.ones(out_frames, dtype=bool)
    else:
        pos = win_start + rel
        valid = (rel >= 0.0) & (rel < float(win_len))

    pos_clamped = np.clip(pos, 0.0, float(max(0, src_0.shape[0] - 1)))
    idx0 = np.floor(pos_clamped).astype(np.int64)
    idx1 = np.minimum(src_0.shape[0] - 1, idx0 + 1)
    frac = (pos_clamped - idx0).astype(np.float32)

    out = np.zeros((ch, out_frames), dtype=np.float32)
    s0 = src_0[idx0] * (1.0 - frac) + src_0[idx1] * frac
    out[0] = np.where(valid, s0, 0.0)
    if src_1 is not None:
        s1 = src_1[idx0] * (1.0 - frac) + src_1[idx1] * frac
        out[1] = np.where(valid, s1, 0.0)
    return out


def _build_strided_proxy_plan(
    plan: SinRenderPlan,
    start_sec: float,
    end_sec: float,
    columns: int,
) -> SinRenderPlan:
    """Build a compact sampled-window RAM proxy SinRenderPlan across `[start_sec, end_sec]`."""
    sr = int(plan.sample_rate or SIN_DEFAULT_SAMPLE_RATE)
    cols = max(1, int(columns))
    win = PROXY_WINDOW_FRAMES
    total_proxy_frames = cols * win
    span_sec = max(1e-4, float(end_sec) - float(start_sec))

    bus_by_id = {b.bus_id: b for b in plan.buses}
    src_by_id = {s.source_id: s for s in plan.sources}

    proxy_sources: List[SourceSpec] = []
    proxy_clips: List[ClipSpec] = []

    # Open each distinct file source once across all clips
    opened_files: Dict[str, sf.SoundFile] = {}
    file_infos: Dict[str, Tuple[int, int, int]] = {}  # filepath -> (sr, ch, frames)

    try:
        for src in plan.sources:
            if src.filepath and src.filepath not in opened_files:
                try:
                    sf_obj = sf.SoundFile(src.filepath, mode="r")
                    opened_files[src.filepath] = sf_obj
                    file_infos[src.filepath] = (
                        int(sf_obj.samplerate or sr),
                        int(sf_obj.channels or 1),
                        int(sf_obj.frames or 0),
                    )
                except Exception:
                    continue

        for c_idx, clip in enumerate(plan.clips):
            src = src_by_id.get(clip.source_id)
            if src is None:
                continue

            if src.pcm is not None and src.pcm.size > 0:
                src_sr = int(src.sample_rate or sr)
                src_ch = 2 if (src.pcm.ndim > 1 and src.pcm.shape[0] > 1) else 1
                src_total = int(src.pcm.shape[-1])
                sf_handle = None
            elif src.filepath and src.filepath in opened_files:
                sf_handle = opened_files[src.filepath]
                src_sr, raw_ch, src_total = file_infos[src.filepath]
                src_ch = min(2, max(1, raw_ch))
            else:
                continue

            if src_total <= 0:
                continue

            bus = bus_by_id.get(clip.target_bus_id)
            if bus is not None and (clip.flags & SIN_CLIP_LIVE_CROP_BOUND):
                cs = max(0.0, min(1.0, float(bus.crop_start)))
                ce = max(cs, min(1.0, float(bus.crop_end)))
            else:
                cs = max(0.0, min(1.0, float(clip.source_start_ratio)))
                ce = max(cs, min(1.0, float(clip.source_end_ratio)))

            win_start = int(math.floor(cs * src_total))
            win_end = min(src_total, int(math.ceil(ce * src_total)))
            win_len = max(0, win_end - win_start)
            if win_len <= 0:
                continue

            bus_rate = float(bus.playback_rate) if (bus is not None and (clip.flags & SIN_CLIP_LIVE_RATE_BOUND)) else 1.0
            base_rate = float(clip.playback_rate) if clip.playback_rate > 1e-4 else 1.0
            sr_ratio = float(src_sr) / float(sr) if (sr > 0 and src_sr > 0) else 1.0
            eff_rate = max(1e-4, base_rate * bus_rate * sr_ratio)
            nat_len = int(math.ceil(float(win_len) / eff_rate))

            if clip.flags & SIN_CLIP_CROP_IN_PLACE:
                clip_t0 = int(clip.timeline_start_frame) + int(math.floor(float(win_start) / eff_rate))
            else:
                clip_t0 = int(clip.timeline_start_frame)
            clip_len = int(clip.timeline_length_frames) if clip.timeline_length_frames > 0 else nat_len
            clip_t1 = clip_t0 + clip_len
            if clip_len <= 0 or clip.gain == 0.0:
                continue

            loop_src = bool(clip.flags & SIN_CLIP_LOOP_SOURCE)
            buf = np.zeros((src_ch, total_proxy_frames), dtype=np.float32)
            any_audio = False

            need_src_frames = max(win + 2, int(math.ceil(win * eff_rate)) + 4)
            unity_rate = abs(eff_rate - 1.0) < 1e-4
            fade_in = max(0, int(clip.fade_in_frames))
            fade_out = max(0, int(clip.fade_out_frames))
            rel_len = min(clip_len, max(0, int(clip.release_frames)))
            sustain_len = clip_len - rel_len

            for col in range(cols):
                col_t_sec = start_sec + (col / float(cols)) * span_sec
                tf = int(round(col_t_sec * sr))
                if tf + win <= clip_t0 or tf >= clip_t1:
                    continue

                # Clamp window start inside active clip range
                local_f = max(0, tf - clip_t0)
                rel_src = float(local_f) * eff_rate
                if loop_src:
                    rel_src = math.fmod(rel_src, float(win_len))
                    if rel_src < 0.0:
                        rel_src += float(win_len)
                elif rel_src >= float(win_len):
                    continue

                src_pos = float(win_start) + rel_src
                env = float(clip.gain)
                if rel_len > 0 and local_f >= sustain_len:
                    env *= max(0.0, 1.0 - float(local_f - sustain_len) / max(1.0, float(rel_len - 1)))
                if fade_in > 0 and local_f < fade_in:
                    env *= float(local_f) / float(fade_in)
                if fade_out > 0 and (clip_len - 1 - local_f) < fade_out:
                    env *= max(0.0, float(clip_len - 1 - local_f) / float(fade_out))
                if env == 0.0:
                    continue

                off = col * win
                if sf_handle is not None:
                    read_idx = max(0, min(src_total - 1, int(math.floor(src_pos))))
                    sf_handle.seek(read_idx)
                    chunk = sf_handle.read(need_src_frames, dtype="float32", always_2d=True)
                    n_read = int(chunk.shape[0])
                    if n_read <= 0:
                        continue
                    if unity_rate:
                        n_copy = min(win, n_read)
                        if not loop_src:
                            n_copy = min(n_copy, max(0, win_end - read_idx), max(0, clip_t1 - tf))
                        if n_copy > 0:
                            buf[0, off : off + n_copy] = chunk[:n_copy, 0] * env
                            if src_ch > 1:
                                buf[1, off : off + n_copy] = chunk[:n_copy, 1] * env
                            any_audio = True
                    else:
                        local_pcm = chunk[:, :src_ch].T
                        resamp = _read_pcm_window(
                            local_pcm,
                            src_pos - read_idx,
                            eff_rate,
                            win,
                            0,
                            n_read,
                            loop_src,
                        )
                        buf[:, off : off + win] = resamp * env
                        any_audio = True
                else:
                    win_pcm = _read_pcm_window(
                        src.pcm,
                        src_pos,
                        eff_rate,
                        win,
                        win_start,
                        win_end,
                        loop_src,
                    )
                    buf[:, off : off + win] = win_pcm * env
                    any_audio = True

            if not any_audio:
                continue

            proxy_sid = 500000 + c_idx
            h = int.from_bytes(hashlib.blake2b(buf.tobytes()[:4096], digest_size=8).digest(), "little")
            proxy_sources.append(
                SourceSpec(
                    source_id=proxy_sid,
                    pcm=buf,
                    sample_rate=sr,
                    num_frames=total_proxy_frames,
                    content_hash=h,
                )
            )
            proxy_clips.append(
                ClipSpec(
                    clip_id=c_idx + 1,
                    source_id=proxy_sid,
                    target_bus_id=clip.target_bus_id,
                    timeline_start_frame=0,
                    timeline_length_frames=total_proxy_frames,
                    source_start_ratio=0.0,
                    source_end_ratio=1.0,
                    gain=1.0,
                    playback_rate=1.0,
                    flags=0,
                )
            )
    finally:
        for sf_obj in opened_files.values():
            try:
                sf_obj.close()
            except Exception:
                pass

    # Preserve any auxiliary stage resource sources (e.g. Convolver IRs) in proxy_sources
    needed_stage_sids = {int(st.resource_source_id) for st in plan.stages if getattr(st, "resource_source_id", 0)}
    if needed_stage_sids:
        for sid in sorted(needed_stage_sids):
            src = src_by_id.get(sid)
            if src is not None:
                proxy_sources.append(src)

    proxy_buses = []
    for b in plan.buses:
        b_kwargs = dict(vars(b))
        b_autos = b_kwargs.get("gain_automations") or []
        if b_autos:
            b_kwargs["gain_automations"] = _remap_bus_automations_for_proxy(b_autos, start_sec, span_sec, cols, sr)
        else:
            b_kwargs["gain_automations"] = []
        proxy_buses.append(BusSpec(**b_kwargs))

    return SinRenderPlan(
        sample_rate=sr,
        bpm=plan.bpm,
        explicit_duration_sec=float(total_proxy_frames) / float(sr),
        sources=proxy_sources,
        buses=proxy_buses,
        clips=proxy_clips,
        stages=list(plan.stages),
        bus_id_map=dict(plan.bus_id_map),
        bus_key_map=dict(plan.bus_key_map),
    )


def _remap_bus_automations_for_proxy(
    automations: List[BusGainAutomation],
    start_sec: float,
    span_sec: float,
    cols: int,
    sr: int,
) -> List[BusGainAutomation]:
    if not automations:
        return []
    win_sec = PROXY_WINDOW_FRAMES / float(sr)
    out: List[BusGainAutomation] = []
    for auto in automations:
        bps = auto.breakpoints
        if not bps:
            continue

        def _eval(t_s: float) -> float:
            if t_s < bps[0].time_sec:
                return float(bps[0].gain_lin)
            if t_s >= bps[-1].time_sec:
                return float(bps[-1].gain_lin)
            lo, hi = 0, len(bps)
            while lo < hi:
                mid = (lo + hi) // 2
                if bps[mid].time_sec <= t_s:
                    lo = mid + 1
                else:
                    hi = mid
            p0 = bps[lo - 1]
            p1 = bps[lo]
            if p1.time_sec <= p0.time_sec + 1e-12:
                return float(p1.gain_lin)
            frac = (t_s - p0.time_sec) / (p1.time_sec - p0.time_sec)
            return float(p0.gain_lin + (p1.gain_lin - p0.gain_lin) * frac)

        proxy_bps: List[GainBreakpoint] = []
        for col in range(cols):
            real_t = start_sec + (col / float(cols)) * span_sec
            pt_t0 = col * win_sec
            pt_t1 = pt_t0 + win_sec
            g0 = _eval(real_t)
            g1 = _eval(real_t + win_sec)
            proxy_bps.append(GainBreakpoint(time_sec=pt_t0, gain_lin=g0))
            if abs(g1 - g0) > 1e-4:
                proxy_bps.append(GainBreakpoint(time_sec=pt_t1, gain_lin=g1))
        out.append(BusGainAutomation(
            target=auto.target,
            field_key=auto.field_key,
            module_id=auto.module_id,
            param_key=auto.param_key,
            expression=auto.expression,
            base_value=auto.base_value,
            breakpoints=proxy_bps,
        ))
    return out


class PlanPeakEvaluator:
    """Thread-safe evaluation-native post-FX peak renderer for SIN timelines."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._overview_slot = _EvalSlot()
        self._viewport_slot = _EvalSlot()

    def clear(self) -> None:
        with self._lock:
            self._overview_slot.reset()
            self._viewport_slot.reset()

    def close(self) -> None:
        self.clear()

    def invalidate_geometry(self) -> None:
        with self._lock:
            self._overview_slot.geom_sig = None
            self._overview_slot.viewport_key = None
            self._viewport_slot.geom_sig = None
            self._viewport_slot.viewport_key = None

    def set_param(self, bus_ids: List[int], param_id: int, value: float) -> None:
        with self._lock:
            for slot in (self._overview_slot, self._viewport_slot):
                if slot.engine is not None:
                    for bid in bus_ids:
                        slot.engine.set_param(bid, param_id, float(value), 0.0)

    def set_stage_param(self, bus_ids: List[int], stage_index: int, param_index: int, value: float) -> None:
        with self._lock:
            for slot in (self._overview_slot, self._viewport_slot):
                if slot.engine is not None:
                    for bid in bus_ids:
                        slot.engine.set_stage_param(bid, stage_index, param_index, float(value), 0.0)

    def set_stage_enabled(self, bus_ids: List[int], stage_index: int, enabled: bool) -> None:
        with self._lock:
            for slot in (self._overview_slot, self._viewport_slot):
                if slot.engine is not None:
                    for bid in bus_ids:
                        slot.engine.set_stage_enabled(bid, stage_index, bool(enabled))

    def evaluate(
        self,
        plan: SinRenderPlan,
        duration_sec: float,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        columns: int = 512,
    ) -> Tuple[List[float], Dict[str, List[float]]]:
        """Evaluate true post-FX min/max peaks for master and all non-monitor buses."""
        if not is_native_engine_available():
            return [], {}
        dur = max(0.0, float(duration_sec))
        if dur <= 0.0:
            return [], {}

        s0 = max(0.0, float(start_sec))
        s1 = float(end_sec) if end_sec > s0 else dur
        s1 = min(max(s0 + 1e-3, s1), max(dur, s0 + 1e-3))
        span = s1 - s0
        cols = max(16, min(2048, int(columns or 512)))
        sr = int(plan.sample_rate or SIN_DEFAULT_SAMPLE_RATE)

        is_overview = (s0 <= 0.01 and span >= dur * 0.96)
        use_continuous = (span <= CONTINUOUS_SPAN_THRESHOLD_SEC)

        target_bus_ids = [
            int(b.bus_id)
            for b in plan.buses
            if b.node_key != "__monitor__"
        ]

        with self._lock:
            slot = self._overview_slot if is_overview else self._viewport_slot
            struct_sig = _bus_topology_sig(plan)
            geom_sig = _clip_geometry_sig(plan)
            vp_key = (round(s0, 3), round(s1, 3), cols)

            if slot.engine is None or slot.sample_rate != sr:
                slot.reset()
                slot.engine = SinAudioEngine(sample_rate=sr, max_block_size=2048, offline_mode=True)
                slot.sample_rate = sr

            eng = slot.engine
            assert eng is not None

            if use_continuous:
                need_reload = (
                    slot.mode != "continuous"
                    or slot.struct_sig != struct_sig
                    or slot.geom_sig != geom_sig
                )
                if need_reload:
                    if not eng.load_plan(plan):
                        return [], {}
                    slot.mode = "continuous"
                    slot.struct_sig = struct_sig
                    slot.geom_sig = geom_sig
                    slot.viewport_key = None
                else:
                    _sync_live_params_onto_engine(eng, plan)

                preroll = int(round(0.064 * sr))
                return eng.render_bus_peaks(
                    start_sec=s0,
                    end_sec=s1,
                    columns=cols,
                    bus_ids=target_bus_ids,
                    preroll_frames=preroll,
                    col_warmup_frames=0,
                )

            # Proxy mode (long overview or wide zoomed viewport > 12s)
            need_rebuild = (
                slot.mode != "proxy"
                or slot.struct_sig != struct_sig
                or slot.geom_sig != geom_sig
                or slot.viewport_key != vp_key
            )
            if need_rebuild:
                proxy_plan = _build_strided_proxy_plan(plan, s0, s1, cols)
                if not eng.load_plan(proxy_plan):
                    return [], {}
                slot.mode = "proxy"
                slot.struct_sig = struct_sig
                slot.geom_sig = geom_sig
                slot.viewport_key = vp_key
            else:
                _sync_live_params_onto_engine(eng, plan)

            proxy_dur = (cols * PROXY_WINDOW_FRAMES) / float(sr)
            return eng.render_bus_peaks(
                start_sec=0.0,
                end_sec=proxy_dur,
                columns=cols,
                bus_ids=target_bus_ids,
                preroll_frames=0,
                col_warmup_frames=PROXY_WARMUP_FRAMES,
            )
