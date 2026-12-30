from abc import ABC, abstractmethod
import logging
import math
from typing import Any, Dict, List, Optional, Tuple
import numpy as np


class DspProcessor(ABC):
    """Minimal In -> Out stereo/planar audio processor contract."""

    type_id: str = ""

    @abstractmethod
    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        """Transform `audio_in` (float32 planar) -> `audio_out` (float32 planar)."""
        raise NotImplementedError


def _db_to_lin(db: float) -> float:
    return 0.0 if db <= -120.0 else float(10.0 ** (db / 20.0))


def _ensure_planar(audio: np.ndarray) -> Tuple[np.ndarray, bool]:
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 1:
        return arr[np.newaxis, :], True
    return arr, False


def _q_to_cutoff_order(q: float) -> int:
    min_q, max_q = 0.2, 12.0
    clamped = max(min_q, min(max_q, float(q)))
    t = (math.log(clamped) - math.log(min_q)) / (math.log(max_q) - math.log(min_q))
    return max(1, min(8, int(round(1.0 + max(0.0, min(1.0, t)) * 7.0))))


def _param_eq_band_sections(
    band_type: int,
    freq: float,
    gain_db: float,
    q: float,
    sr: int,
) -> List[Tuple[float, float, float, float, float]]:
    sr_f = float(max(1000, sr))
    f0 = max(20.0, min(0.45 * sr_f, float(freq)))
    w0 = 2.0 * math.pi * (f0 / sr_f)
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    qv = max(0.1, float(q))

    if band_type in (0, 5):  # Low Cut (HPF) / High Cut (LPF)
        is_hp = (band_type == 0)
        order = _q_to_cutoff_order(qv)
        sections: List[Tuple[float, float, float, float, float]] = []
        if order % 2 == 1:
            k = math.tan(math.pi * (f0 / sr_f))
            norm = 1.0 / (1.0 + k)
            if is_hp:
                sections.append((norm, -norm, 0.0, (k - 1.0) * norm, 0.0))
            else:
                sections.append((k * norm, k * norm, 0.0, (k - 1.0) * norm, 0.0))
        pairs = order // 2
        for m in range(pairs):
            pole_sin = math.sin(math.pi * (2 * m + 1) / (2 * order))
            q_m = 1.0 / max(1e-4, 2.0 * pole_sin)
            alpha = sin_w0 / (2.0 * q_m)
            a0 = 1.0 + alpha
            inv_a0 = 1.0 / max(1e-12, a0)
            if is_hp:
                c = 0.5 * (1.0 + cos_w0)
                sections.append((c * inv_a0, -(1.0 + cos_w0) * inv_a0, c * inv_a0, (-2.0 * cos_w0) * inv_a0, (1.0 - alpha) * inv_a0))
            else:
                c = 0.5 * (1.0 - cos_w0)
                sections.append((c * inv_a0, (1.0 - cos_w0) * inv_a0, c * inv_a0, (-2.0 * cos_w0) * inv_a0, (1.0 - alpha) * inv_a0))
        return sections

    A = 10.0 ** (float(gain_db) / 40.0)
    if band_type == 2:  # Bell
        alpha = sin_w0 / (2.0 * qv)
        b0, b1, b2 = 1.0 + alpha * A, -2.0 * cos_w0, 1.0 - alpha * A
        a0, a1, a2 = 1.0 + alpha / A, -2.0 * cos_w0, 1.0 - alpha / A
    elif band_type == 3:  # Notch
        alpha = sin_w0 / (2.0 * qv)
        b0, b1, b2 = 1.0, -2.0 * cos_w0, 1.0
        a0, a1, a2 = 1.0 + alpha, -2.0 * cos_w0, 1.0 - alpha
    elif band_type == 1:  # Low Shelf
        alpha = (sin_w0 / 2.0) * math.sqrt(max(0.01, (A + 1.0 / A) * (1.0 / qv - 1.0) + 2.0))
        two_sqrt_a_alpha = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) - (A - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = 2.0 * A * ((A - 1.0) - (A + 1.0) * cos_w0)
        b2 = A * ((A + 1.0) - (A - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (A + 1.0) + (A - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = -2.0 * ((A - 1.0) + (A + 1.0) * cos_w0)
        a2 = (A + 1.0) + (A - 1.0) * cos_w0 - two_sqrt_a_alpha
    else:  # High Shelf (4)
        alpha = (sin_w0 / 2.0) * math.sqrt(max(0.01, (A + 1.0 / A) * (1.0 / qv - 1.0) + 2.0))
        two_sqrt_a_alpha = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) + (A - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cos_w0)
        b2 = A * ((A + 1.0) + (A - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (A + 1.0) - (A - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cos_w0)
        a2 = (A + 1.0) - (A - 1.0) * cos_w0 - two_sqrt_a_alpha

    inv_a0 = 1.0 / max(1e-12, a0)
    return [(b0 * inv_a0, b1 * inv_a0, b2 * inv_a0, a1 * inv_a0, a2 * inv_a0)]


def _apply_biquad_1d(x: np.ndarray, b0: float, b1: float, b2: float, a1: float, a2: float) -> np.ndarray:
    try:
        from scipy.signal import lfilter
        return lfilter([b0, b1, b2], [1.0, a1, a2], x).astype(np.float32, copy=False)
    except Exception:
        out = np.empty_like(x, dtype=np.float32)
        z1 = 0.0
        z2 = 0.0
        for i in range(x.shape[0]):
            xi = float(x[i])
            yi = b0 * xi + z1
            z1 = b1 * xi - a1 * yi + z2
            z2 = b2 * xi - a2 * yi
            out[i] = yi
        return out


class GainProcessor(DspProcessor):
    """Linear / decibel gain staging processor (`type_id = "gain"`)."""

    type_id: str = "gain"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        if "gain" in params and params["gain"] is not None:
            gain = float(params["gain"])
        elif "gain_db" in params and params["gain_db"] is not None:
            gain_db = float(params["gain_db"])
            gain = 0.0 if gain_db <= -35.9 else float(10.0 ** (gain_db / 20.0))
        else:
            gain = 1.0
        if gain == 1.0:
            return audio_in
        return (audio_in * gain).astype(np.float32, copy=False)


class ParamEqProcessor(DspProcessor):
    """Lightweight 4-band RBJ parametric EQ fallback (`type_id = "param_eq"`)."""

    type_id: str = "param_eq"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        buf, was_1d = _ensure_planar(audio_in)
        if buf.shape[-1] == 0:
            return audio_in
        out = buf.copy()
        bands = [
            (1, "b1", 100.0, 0.71),
            (2, "b2", 400.0, 1.0),
            (2, "b3", 2500.0, 1.0),
            (4, "b4", 8000.0, 0.71),
        ]
        for def_type, prefix, def_f, def_q in bands:
            enabled = float(params.get(f"{prefix}_enabled", 1.0)) >= 0.5
            if not enabled:
                continue
            band_type = max(0, min(5, int(round(float(params.get(f"{prefix}_type", def_type))))))
            gain_db = float(params.get(f"{prefix}_gain", 0.0))
            if band_type in (1, 2, 4) and abs(gain_db) < 1e-4:
                continue
            freq = float(params.get(f"{prefix}_freq", def_f))
            q = float(params.get(f"{prefix}_q", def_q))
            sections = _param_eq_band_sections(band_type, freq, gain_db, q, sample_rate)
            for coeffs in sections:
                for ch in range(out.shape[0]):
                    out[ch] = _apply_biquad_1d(out[ch], *coeffs)
        return out[0] if was_1d else out


class CompressorProcessor(DspProcessor):
    """Lightweight stereo-linked feed-forward compressor fallback (`type_id = "comp"`)."""

    type_id: str = "comp"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        buf, was_1d = _ensure_planar(audio_in)
        n = buf.shape[-1]
        if n == 0:
            return audio_in

        sr = max(1000, int(sample_rate))
        thresh = float(params.get("threshold_db", -18.0))
        ratio = max(1.0, float(params.get("ratio", 4.0)))
        attack_ms = max(0.1, float(params.get("attack_ms", 10.0)))
        release_ms = max(5.0, float(params.get("release_ms", 100.0)))
        knee = max(0.0, float(params.get("knee_db", 3.0)))
        makeup_lin = _db_to_lin(float(params.get("makeup_db", 0.0)))
        mix = max(0.0, min(1.0, float(params.get("mix", 100.0)) * 0.01))

        att_c = math.exp(-1.0 / max(1.0, (attack_ms * 0.001) * sr))
        rel_c = math.exp(-1.0 / max(1.0, (release_ms * 0.001) * sr))
        dc_r = math.exp(-2.0 * math.pi * 10.0 / sr)
        slope = 1.0 - (1.0 / ratio)
        half_knee = 0.5 * knee

        try:
            from scipy.signal import lfilter
            det_buf = lfilter([1.0, -1.0], [1.0, -dc_r], buf, axis=-1)
        except Exception:
            det_buf = np.empty_like(buf, dtype=np.float32)
            for ch in range(buf.shape[0]):
                x1 = 0.0
                y1 = 0.0
                row = buf[ch]
                out_row = det_buf[ch]
                for i in range(n):
                    xi = float(row[i])
                    yi = xi - x1 + dc_r * y1
                    x1 = xi
                    y1 = yi
                    out_row[i] = yi

        det_lin = np.max(np.abs(det_buf), axis=0)
        det_db = np.where(det_lin > 1e-6, 20.0 * np.log10(np.maximum(1e-6, det_lin)), -120.0)

        env = np.empty(n, dtype=np.float32)
        e = -120.0
        for i in range(n):
            d = float(det_db[i])
            if d > e:
                e = att_c * e + (1.0 - att_c) * d
            else:
                e = rel_c * e + (1.0 - rel_c) * d
            env[i] = e

        over = env - thresh
        if knee > 1e-4:
            gr_db = np.where(
                over <= -half_knee,
                0.0,
                np.where(
                    over >= half_knee,
                    -slope * over,
                    -slope * ((over + half_knee) ** 2) / (2.0 * knee),
                ),
            )
        else:
            gr_db = np.where(over > 0.0, -slope * over, 0.0)

        comp_gain = (10.0 ** (gr_db / 20.0)) * makeup_lin
        eff_gain = ((1.0 - mix) + mix * comp_gain).astype(np.float32, copy=False)
        out = (buf * eff_gain[np.newaxis, :]).astype(np.float32, copy=False)
        return out[0] if was_1d else out


class ClipperProcessor(DspProcessor):
    """Lightweight Hard/Soft/Tanh waveshaper clipper fallback (`type_id = "clipper"`)."""

    type_id: str = "clipper"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        buf, was_1d = _ensure_planar(audio_in)
        if buf.shape[-1] == 0:
            return audio_in

        mode = int(round(float(params.get("mode", 1))))
        drive_lin = _db_to_lin(float(params.get("drive_db", 0.0)))
        ceil_lin = max(1e-6, _db_to_lin(float(params.get("ceiling_db", 0.0))))
        softness = max(0.0, min(1.0, float(params.get("softness", 0.5))))
        out_lin = _db_to_lin(float(params.get("output_db", 0.0)))

        x = (buf * drive_lin) / ceil_lin
        if mode == 0:
            y = np.clip(x, -1.0, 1.0)
        elif mode == 1:
            knee = max(0.0, min(0.99, softness))
            t = 1.0 - knee
            ax = np.abs(x)
            span = max(1e-4, knee)
            sat = t + span * np.tanh(np.maximum(0.0, ax - t) / span)
            y = np.where(ax <= t, x, np.sign(x) * np.minimum(1.0, sat))
        else:
            k = 1.0 + (1.0 - softness) * 2.5
            norm = math.tanh(k)
            y = np.tanh(x * k) / norm if norm > 1e-6 else np.tanh(x)
            y = np.clip(y, -1.0, 1.0)

        out = (y * ceil_lin * out_lin).astype(np.float32, copy=False)
        return out[0] if was_1d else out


class LimiterProcessor(DspProcessor):
    """Lightweight brickwall lookahead peak limiter fallback (`type_id = "limiter"`)."""

    type_id: str = "limiter"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        buf, was_1d = _ensure_planar(audio_in)
        n = buf.shape[-1]
        if n == 0:
            return audio_in

        sr = max(1000, int(sample_rate))
        in_gain = _db_to_lin(float(params.get("input_gain_db", 0.0)))
        ceil_lin = max(1e-6, _db_to_lin(float(params.get("ceiling_db", -0.3))))
        release_ms = max(5.0, min(500.0, float(params.get("release_ms", 60.0))))
        lookahead_ms = max(0.0, min(10.0, float(params.get("lookahead_ms", 2.0))))

        la = int(round((lookahead_ms * 0.001) * sr))
        la_sec = max(0.0002, lookahead_ms * 0.001)
        att_c = math.exp(-1.0 / max(1.0, 0.25 * la_sec * sr))
        rel_c = math.exp(-1.0 / max(1.0, (release_ms * 0.001) * sr))

        driven = buf * in_gain
        if la > 0:
            delayed = np.zeros_like(driven)
            if la < n:
                delayed[:, la:] = driven[:, : n - la]
        else:
            delayed = driven

        det = np.maximum(np.max(np.abs(driven), axis=0), np.max(np.abs(delayed), axis=0))
        gain_env = 1.0
        eff_gains = np.ones(n, dtype=np.float32)
        for i in range(n):
            dp = float(det[i])
            target_g = (ceil_lin / dp) if dp > ceil_lin else 1.0
            if target_g < gain_env:
                gain_env = att_c * gain_env + (1.0 - att_c) * target_g
                if gain_env > target_g and la == 0:
                    gain_env = target_g
            else:
                gain_env = rel_c * gain_env + (1.0 - rel_c) * target_g
            gain_env = max(0.0, min(1.0, gain_env))
            eff_gains[i] = min(gain_env, target_g)

        out = np.clip(delayed * eff_gains[np.newaxis, :], -ceil_lin, ceil_lin).astype(np.float32, copy=False)
        return out[0] if was_1d else out


class UtilityProcessor(DspProcessor):
    """Lightweight stereo channel routing / Mid-Side / polarity / pan fallback (`type_id = "utility"`)."""

    type_id: str = "utility"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        buf, was_1d = _ensure_planar(audio_in)
        n = buf.shape[-1]
        if n == 0:
            return audio_in

        mode = max(0, min(6, int(round(float(params.get("mode", 0))))))
        inv_l = float(params.get("invert_l", 0.0)) >= 0.5
        inv_r = float(params.get("invert_r", 0.0)) >= 0.5
        pan = max(-1.0, min(1.0, float(params.get("pan", 0.0))))
        if abs(pan) < 1e-6:
            pan_l = 1.0
            pan_r = 1.0
        else:
            angle = (pan * 0.5 + 0.5) * (math.pi * 0.5)
            sqrt2 = math.sqrt(2.0)
            pan_l = min(1.0, math.cos(angle) * sqrt2)
            pan_r = min(1.0, math.sin(angle) * sqrt2)

        l = -buf[0] if inv_l else buf[0]
        r_src = buf[1] if buf.shape[0] > 1 else buf[0]
        r = -r_src if inv_r else r_src

        if mode == 0:
            yl, yr = l, r
        elif mode in (1, 5):  # Mono / Mid
            m = 0.5 * (l + r)
            yl, yr = m, m
        elif mode == 2:  # L
            yl, yr = l, l
        elif mode == 3:  # R
            yl, yr = r, r
        elif mode == 4:  # Swap
            yl, yr = r, l
        else:  # Side (6)
            s = 0.5 * (l - r)
            yl, yr = s, -s

        if was_1d or buf.shape[0] == 1:
            out = (yl * pan_l).astype(np.float32, copy=False)
            return out if was_1d else out[np.newaxis, :]

        out = np.empty_like(buf, dtype=np.float32)
        out[0] = yl * pan_l
        out[1] = yr * pan_r
        if buf.shape[0] > 2:
            out[2:] = buf[2:]
        return out


class NoiseGateProcessor(DspProcessor):
    """Lightweight stereo-linked downward expander + noise gate fallback (`type_id = "noise_gate"`)."""

    type_id: str = "noise_gate"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        buf, was_1d = _ensure_planar(audio_in)
        n = buf.shape[-1]
        if n == 0:
            return audio_in

        sr = max(1000, int(sample_rate))
        open_thresh = max(-80.0, min(0.0, float(params.get("threshold_db", -40.0))))
        hysteresis = max(0.0, min(24.0, float(params.get("hysteresis_db", 3.0))))
        ratio = max(1.0, min(20.0, float(params.get("ratio", 3.0))))
        floor_db = max(-96.0, min(0.0, float(params.get("floor_db", 0.0))))
        knee = max(0.0, min(18.0, float(params.get("knee_db", 6.0))))
        attack_ms = max(0.1, min(100.0, float(params.get("attack_ms", 1.0))))
        hold_ms = max(0.0, min(500.0, float(params.get("hold_ms", 30.0))))
        release_ms = max(5.0, min(1500.0, float(params.get("release_ms", 120.0))))
        delta = 1.0 if float(params.get("delta", 0.0)) >= 0.5 else 0.0

        att_c = math.exp(-1.0 / max(1.0, (attack_ms * 0.001) * sr))
        rel_c = math.exp(-1.0 / max(1.0, (release_ms * 0.001) * sr))
        det_rel_ms = max(2.0, min(15.0, release_ms * 0.5))
        det_rel_c = math.exp(-1.0 / max(1.0, (det_rel_ms * 0.001) * sr))
        dc_r = math.exp(-2.0 * math.pi * 10.0 / sr)
        hold_samples = int(round((hold_ms * 0.001) * sr))

        close_thresh = open_thresh - hysteresis
        use_hyst = hysteresis > 1e-4
        is_kill = floor_db <= -95.5
        is_hard_gate = ratio >= 19.95
        exp_slope = max(0.0, ratio - 1.0)
        neutral_floor = floor_db >= -1e-4

        try:
            from scipy.signal import lfilter
            det_buf = lfilter([1.0, -1.0], [1.0, -dc_r], buf, axis=-1)
        except Exception:
            det_buf = np.empty_like(buf, dtype=np.float32)
            for ch in range(buf.shape[0]):
                x1 = 0.0
                y1 = 0.0
                row = buf[ch]
                out_row = det_buf[ch]
                for i in range(n):
                    xi = float(row[i])
                    yi = xi - x1 + dc_r * y1
                    x1 = xi
                    y1 = yi
                    out_row[i] = yi

        det_lin_arr = np.max(np.abs(det_buf), axis=0)

        det_env = 0.0
        gate_open = False
        hold_counter = 0
        gain_env = 1.0
        eff_gains = np.empty(n, dtype=np.float32)

        for i in range(n):
            dl = float(det_lin_arr[i])
            if dl >= det_env:
                det_env = dl
            else:
                det_env = det_rel_c * det_env + (1.0 - det_rel_c) * dl

            det_db = -120.0 if det_env <= 1e-6 else 20.0 * math.log10(det_env)

            if use_hyst:
                if gate_open:
                    if det_db >= close_thresh:
                        hold_counter = hold_samples
                    elif hold_counter > 0:
                        hold_counter -= 1
                    else:
                        gate_open = False
                else:
                    if det_db >= open_thresh:
                        gate_open = True
                        hold_counter = hold_samples
            else:
                if det_db >= open_thresh:
                    gate_open = True
                    hold_counter = hold_samples
                elif hold_counter > 0:
                    hold_counter -= 1
                else:
                    gate_open = False

            target_gain = 1.0
            if not neutral_floor and not gate_open:
                under = open_thresh - det_db
                target_gr_db = 0.0
                if under > 0.0:
                    if is_hard_gate:
                        if knee > 1e-4 and under < knee:
                            t = under / knee
                            target_gr_db = floor_db * (t * t)
                        else:
                            target_gr_db = floor_db
                    else:
                        if knee > 1e-4 and under < knee:
                            target_gr_db = -0.5 * exp_slope * (under * under) / knee
                        else:
                            target_gr_db = -exp_slope * (under - 0.5 * knee)
                if target_gr_db < floor_db:
                    target_gr_db = floor_db
                elif target_gr_db > 0.0:
                    target_gr_db = 0.0

                if is_kill and target_gr_db <= -95.5:
                    target_gain = 0.0
                elif target_gr_db >= -1e-5:
                    target_gain = 1.0
                else:
                    target_gain = _db_to_lin(target_gr_db)

            if target_gain > gain_env:
                gain_env = att_c * gain_env + (1.0 - att_c) * target_gain
                if target_gain == 1.0 and (1.0 - gain_env) < 1e-6:
                    gain_env = 1.0
            elif target_gain < gain_env:
                gain_env = rel_c * gain_env + (1.0 - rel_c) * target_gain
                if target_gain == 0.0 and gain_env < 1e-6:
                    gain_env = 0.0
            if gain_env < 0.0:
                gain_env = 0.0
            elif gain_env > 1.0:
                gain_env = 1.0

            eff_gains[i] = gain_env + delta * (1.0 - 2.0 * gain_env)

        out = (buf * eff_gains[np.newaxis, :]).astype(np.float32, copy=False)
        return out[0] if was_1d else out


class ConvolverProcessor(DspProcessor):
    """Lightweight zero-latency stereo partitioned-FFT convolver fallback (`type_id = "convolver"`)."""

    type_id: str = "convolver"

    def process(
        self,
        audio_in: np.ndarray,
        params: Dict[str, Any],
        sample_rate: int = 44100,
    ) -> np.ndarray:
        buf, was_1d = _ensure_planar(audio_in)
        n = buf.shape[-1]
        if n == 0:
            return audio_in

        sr = max(1000, int(sample_rate))
        out_gain = _db_to_lin(max(-24.0, min(12.0, float(params.get("output_db", 0.0)))))

        ir_id = str(params.get("ir_id") or params.get("ir_path") or "").strip()
        if not ir_id:
            if out_gain == 1.0:
                return audio_in
            out = (buf * out_gain).astype(np.float32, copy=False)
            return out[0] if was_1d else out

        from core.ir_library import MAX_IR_DURATION_SEC, load_ir_audio, resolve_ir_path

        resolved = resolve_ir_path(ir_id)
        if resolved is None:
            if out_gain == 1.0:
                return audio_in
            out = (buf * out_gain).astype(np.float32, copy=False)
            return out[0] if was_1d else out

        ir_planar, auto_gain_lin = load_ir_audio(resolved, target_sr=sr, max_duration_sec=MAX_IR_DURATION_SEC)
        if ir_planar.shape[-1] == 0:
            if out_gain == 1.0:
                return audio_in
            out = (buf * out_gain).astype(np.float32, copy=False)
            return out[0] if was_1d else out

        mix = max(0.0, min(1.0, float(params.get("mix", 35.0)) * 0.01))
        predelay_ms = max(0.0, min(250.0, float(params.get("predelay_ms", 0.0))))
        low_cut_hz = max(20.0, min(2000.0, float(params.get("low_cut_hz", 20.0))))
        high_cut_hz = max(500.0, min(20000.0, float(params.get("high_cut_hz", 20000.0))))
        width = max(0.0, min(2.0, float(params.get("width", 100.0)) * 0.01))
        auto_gain = float(params.get("auto_gain", 1.0)) >= 0.5

        dry_l = buf[0]
        dry_r = buf[1] if buf.shape[0] > 1 else buf[0]

        # Pre-delay wet input
        pd_samples = int(round((predelay_ms * 0.001) * sr))
        if pd_samples > 0:
            pd_l = np.zeros(n, dtype=np.float32)
            pd_r = np.zeros(n, dtype=np.float32)
            if pd_samples < n:
                pd_l[pd_samples:] = dry_l[: n - pd_samples]
                pd_r[pd_samples:] = dry_r[: n - pd_samples]
        else:
            pd_l = dry_l
            pd_r = dry_r

        from scipy.signal import oaconvolve

        wet_l = oaconvolve(pd_l, ir_planar[0], mode="full")[:n].astype(np.float32, copy=False)
        wet_r = oaconvolve(pd_r, ir_planar[1], mode="full")[:n].astype(np.float32, copy=False)

        if auto_gain:
            wet_l = wet_l * auto_gain_lin
            wet_r = wet_r * auto_gain_lin

        butter_q = 0.7071067811865476
        if low_cut_hz > 20.5:
            f0 = max(20.0, min(0.45 * sr, low_cut_hz))
            w0 = 2.0 * math.pi * (f0 / float(sr))
            cw, sw = math.cos(w0), math.sin(w0)
            alpha = sw / (2.0 * butter_q)
            inv_a0 = 1.0 / max(1e-12, 1.0 + alpha)
            c = 0.5 * (1.0 + cw)
            coeffs = (c * inv_a0, -(1.0 + cw) * inv_a0, c * inv_a0, (-2.0 * cw) * inv_a0, (1.0 - alpha) * inv_a0)
            wet_l = _apply_biquad_1d(wet_l, *coeffs)
            wet_r = _apply_biquad_1d(wet_r, *coeffs)
        if high_cut_hz < 19950.0:
            f0 = max(20.0, min(0.45 * sr, high_cut_hz))
            w0 = 2.0 * math.pi * (f0 / float(sr))
            cw, sw = math.cos(w0), math.sin(w0)
            alpha = sw / (2.0 * butter_q)
            inv_a0 = 1.0 / max(1e-12, 1.0 + alpha)
            c = 0.5 * (1.0 - cw)
            coeffs = (c * inv_a0, (1.0 - cw) * inv_a0, c * inv_a0, (-2.0 * cw) * inv_a0, (1.0 - alpha) * inv_a0)
            wet_l = _apply_biquad_1d(wet_l, *coeffs)
            wet_r = _apply_biquad_1d(wet_r, *coeffs)

        if abs(width - 1.0) > 1e-5:
            mid = 0.5 * (wet_l + wet_r)
            side = 0.5 * (wet_l - wet_r) * width
            wet_l = mid + side
            wet_r = mid - side

        out_l = ((1.0 - mix) * dry_l + mix * wet_l) * out_gain
        out_r = ((1.0 - mix) * dry_r + mix * wet_r) * out_gain

        if was_1d:
            return out_l.astype(np.float32, copy=False)
        if buf.shape[0] == 1:
            # Preserve stereo wet width if stereo IR was applied, or keep 2ch if input was planar
            return np.stack([out_l, out_r], axis=0).astype(np.float32, copy=False)
        out = np.empty_like(buf, dtype=np.float32)
        out[0] = out_l
        out[1] = out_r
        if buf.shape[0] > 2:
            out[2:] = buf[2:] * out_gain
        return out


class ProcessorRegistry:
    """Single source of truth for registered offline/real-time DSP processors."""

    def __init__(self) -> None:
        self._processors: Dict[str, DspProcessor] = {}

    def register(self, processor: DspProcessor) -> None:
        key = str(processor.type_id).strip().lower()
        if not key:
            raise ValueError("DspProcessor.type_id cannot be empty")
        self._processors[key] = processor

    def get(self, type_id: str) -> Optional[DspProcessor]:
        return self._processors.get(str(type_id or "").strip().lower())

    def types(self) -> frozenset[str]:
        return frozenset(self._processors.keys())


PROCESSOR_REGISTRY = ProcessorRegistry()
PROCESSOR_REGISTRY.register(GainProcessor())
PROCESSOR_REGISTRY.register(ParamEqProcessor())
PROCESSOR_REGISTRY.register(CompressorProcessor())
PROCESSOR_REGISTRY.register(ClipperProcessor())
PROCESSOR_REGISTRY.register(LimiterProcessor())
PROCESSOR_REGISTRY.register(UtilityProcessor())
PROCESSOR_REGISTRY.register(NoiseGateProcessor())
PROCESSOR_REGISTRY.register(ConvolverProcessor())
KNOWN_PROCESSOR_TYPES = PROCESSOR_REGISTRY.types()
_GAIN_PROCESSOR = PROCESSOR_REGISTRY.get("gain")


def apply_gain(audio: np.ndarray, params: Dict[str, Any]) -> np.ndarray:
    assert _GAIN_PROCESSOR is not None
    return _GAIN_PROCESSOR.process(audio, params)


def _is_fixed_pre_or_post_gain(module: Dict[str, Any]) -> bool:
    mod_id = str(module.get("id") or "").strip().lower()
    mod_name = str(module.get("name") or "").strip().lower()
    mod_type = str(module.get("type") or "").strip().lower()
    if mod_id in ("mute", "fader"):
        return True
    if mod_type != "gain":
        return False
    return (
        mod_id == "pre" or mod_id.startswith("pre_gain")
        or mod_id == "post" or mod_id.startswith("post_gain")
        or (bool(module.get("fixed")) and mod_name in ("pre gain", "post gain"))
        or bool(module.get("fixed"))
    )


def _eval_automation_envelope(breakpoints: List[Dict[str, Any]], num_frames: int, sample_rate: int) -> np.ndarray:
    """Vectorized piecewise-linear gain multiplier curve matching C++ BusGainLane::eval."""
    n_bp = len(breakpoints)
    if n_bp == 0 or num_frames <= 0 or sample_rate <= 0:
        return np.ones(num_frames, dtype=np.float32)
    frames = np.array(
        [int(round(float(bp.get("time_sec", bp.get("cut_time_sec", 0.0))) * sample_rate)) for bp in breakpoints],
        dtype=np.int64,
    )
    gains = np.array([max(0.0, float(bp.get("gain_lin", 1.0))) for bp in breakpoints], dtype=np.float32)
    order = np.argsort(frames, kind="stable")
    frames = frames[order]
    gains = gains[order]

    idx = np.arange(num_frames, dtype=np.int64)
    pos = np.searchsorted(frames, idx, side="right")
    out = np.empty(num_frames, dtype=np.float32)

    low_mask = pos <= 0
    high_mask = pos >= n_bp
    mid_mask = ~(low_mask | high_mask)
    if np.any(low_mask):
        out[low_mask] = gains[0]
    if np.any(high_mask):
        out[high_mask] = gains[-1]
    if np.any(mid_mask):
        p = pos[mid_mask]
        f0 = frames[p - 1]
        f1 = frames[p]
        g0 = gains[p - 1]
        g1 = gains[p]
        span = f1 - f0
        safe_span = np.where(span > 0, span, 1)
        frac = np.where(span > 0, (idx[mid_mask] - f0) / safe_span, 1.0).astype(np.float32)
        out[mid_mask] = g0 + (g1 - g0) * frac
    return out


def _apply_automations_for_targets(
    buffer: np.ndarray,
    gain_automations: Optional[List[Dict[str, Any]]],
    targets: frozenset[str],
    sample_rate: int,
) -> np.ndarray:
    if not gain_automations or buffer.shape[-1] == 0:
        return buffer
    out = buffer
    n_frames = int(buffer.shape[-1])
    for auto in gain_automations:
        if not isinstance(auto, dict):
            continue
        if str(auto.get("target") or "").lower() not in targets:
            continue
        raw_bps = auto.get("breakpoints") or []
        if not raw_bps:
            continue
        base_lin = float(auto.get("base_gain_lin", 1.0)) if auto.get("base_gain_lin") is not None else 1.0
        bps = []
        for bp in raw_bps:
            if not isinstance(bp, dict):
                continue
            abs_lin = float(bp.get("gain_lin", 1.0))
            rel_lin = (abs_lin / base_lin) if base_lin > 1e-6 else abs_lin
            t_sec = bp.get("time_sec") if bp.get("time_sec") is not None else bp.get("cut_time_sec", 0.0)
            bps.append({"time_sec": float(t_sec), "gain_lin": rel_lin})
        env = _eval_automation_envelope(bps, n_frames, sample_rate)
        out = (out * env if out.ndim == 1 else out * env[np.newaxis, :]).astype(np.float32, copy=False)
    return out


def process_chain(
    audio_data: np.ndarray,
    chain_config: List[Dict[str, Any]],
    sample_rate: int = 44100,
    gain_automations: Optional[List[Dict[str, Any]]] = None,
) -> np.ndarray:
    """Execute registered In -> Out DspProcessor modules sequentially on `audio_data`."""
    if audio_data.shape[-1] == 0 or (not chain_config and not gain_automations):
        return audio_data

    buffer = np.asarray(audio_data, dtype=np.float32)

    if not gain_automations:
        for module in chain_config:
            if not isinstance(module, dict) or not module.get("enabled", True):
                continue

            mod_type = str(module.get("type", "")).strip().lower()
            processor = PROCESSOR_REGISTRY.get(mod_type)
            if processor is not None:
                try:
                    buffer = processor.process(
                        buffer,
                        module.get("params", {}) or {},
                        sample_rate=sample_rate,
                    )
                except Exception as e:
                    logging.getLogger("beat_generator.dsp").error(
                        f"Error processing DSP module {mod_type}: {e}"
                    )
        return buffer.astype(np.float32, copy=False)

    zero_base_mod_ids = {
        str(a.get("module_id") or "")
        for a in gain_automations
        if isinstance(a, dict)
        and a.get("base_gain_lin") is not None
        and float(a["base_gain_lin"]) <= 1e-6
    }
    pre_modules = [m for m in chain_config if isinstance(m, dict) and str(m.get("id") or "").lower().startswith("pre")]
    post_modules = [m for m in chain_config if isinstance(m, dict) and m not in pre_modules and _is_fixed_pre_or_post_gain(m)]
    mid_modules = [m for m in chain_config if isinstance(m, dict) and m not in pre_modules and m not in post_modules]

    for module in pre_modules:
        if not module.get("enabled", True) or str(module.get("id") or "") in zero_base_mod_ids:
            continue
        proc = PROCESSOR_REGISTRY.get(str(module.get("type", "")).strip().lower())
        if proc is not None:
            buffer = proc.process(buffer, module.get("params", {}) or {}, sample_rate=sample_rate)
    buffer = _apply_automations_for_targets(buffer, gain_automations, frozenset({"pre_gain"}), sample_rate)

    for module in mid_modules:
        if not module.get("enabled", True):
            continue
        mod_type = str(module.get("type", "")).strip().lower()
        proc = PROCESSOR_REGISTRY.get(mod_type)
        if proc is not None:
            try:
                buffer = proc.process(buffer, module.get("params", {}) or {}, sample_rate=sample_rate)
            except Exception as e:
                logging.getLogger("beat_generator.dsp").error(f"Error processing DSP module {mod_type}: {e}")

    for module in post_modules:
        if not module.get("enabled", True) or str(module.get("id") or "") in zero_base_mod_ids:
            continue
        proc = PROCESSOR_REGISTRY.get(str(module.get("type", "")).strip().lower())
        if proc is not None:
            buffer = proc.process(buffer, module.get("params", {}) or {}, sample_rate=sample_rate)
    buffer = _apply_automations_for_targets(buffer, gain_automations, frozenset({"volume", "post_gain"}), sample_rate)

    return buffer.astype(np.float32, copy=False)
