/**
 * Zero-allocation 4096-point LUT-accelerated radix-2 FFT and logarithmic frequency mapper
 * for high-precision real-time spectrum analysis in IRIDE (matching `core/spectrum.py`).
 *
 * - 4096-pt FFT (~11.7 Hz bin spacing @ 48 kHz) resolves low fundamentals cleanly
 * - Coherent Hann window normalization (0 dBFS for a 1.0 peak sine)
 * - 20 Hz .. 20 kHz logarithmic bands with 3-point parabolic sub-bin interpolation in dB
 * - True 0 dB/oct flat dBFS mapping across [-80 dB .. 0 dB]
 */

export const FFT_SIZE = 4096;
const FFT_BITS = 12;
const HALF_FFT = FFT_SIZE >> 1;

export const SPECTRUM_MIN_FREQ = 20;
export const SPECTRUM_MAX_FREQ = 20000;
export const SPECTRUM_NUM_BANDS = 128;
export const SPECTRUM_MIN_DB = -80;
export const SPECTRUM_DB_SPAN = 80;

const HANN_WINDOW = new Float32Array(FFT_SIZE);
const BIT_REV = new Uint16Array(FFT_SIZE);
const TWIDDLE_COS = new Float32Array(HALF_FFT);
const TWIDDLE_SIN = new Float32Array(HALF_FFT);

const scratchRe = new Float32Array(FFT_SIZE);
const scratchIm = new Float32Array(FFT_SIZE);
const scratchMag = new Float32Array(HALF_FFT);
const scratchDb = new Float32Array(HALF_FFT);
let HANN_INV_SCALE = 2.0 / (FFT_SIZE * 0.5);

// Precompute Hann window, coherent gain scale, bit-reversal table, and trig LUTs once at module load
(function initFftTables() {
    let winSum = 0;
    for (let i = 0; i < FFT_SIZE; i++) {
        const w = 0.5 * (1 - Math.cos((2 * Math.PI * i) / (FFT_SIZE - 1)));
        HANN_WINDOW[i] = w;
        winSum += w;
        let rev = 0;
        let val = i;
        for (let b = 0; b < FFT_BITS; b++) {
            rev = (rev << 1) | (val & 1);
            val >>= 1;
        }
        BIT_REV[i] = rev;
    }
    HANN_INV_SCALE = winSum > 0 ? (2.0 / winSum) : (4.0 / FFT_SIZE);
    for (let k = 0; k < HALF_FFT; k++) {
        const angle = (-2 * Math.PI * k) / FFT_SIZE;
        TWIDDLE_COS[k] = Math.cos(angle);
        TWIDDLE_SIN[k] = Math.sin(angle);
    }
})();

function parabolicDbAtBin(centerBin: number, maxIdx: number): number {
    const k = Math.round(centerBin);
    if (k <= 1 || k >= maxIdx) {
        const i0 = Math.max(1, Math.min(maxIdx, Math.floor(centerBin)));
        const i1 = Math.min(maxIdx, i0 + 1);
        const frac = centerBin - i0;
        return scratchDb[i0] + (scratchDb[i1] - scratchDb[i0]) * frac;
    }
    const ym1 = scratchDb[k - 1];
    const y0 = scratchDb[k];
    const yp1 = scratchDb[k + 1];
    const d = centerBin - k;
    return 0.5 * d * (d - 1) * ym1 + (1 - d * d) * y0 + 0.5 * d * (d + 1) * yp1;
}

/**
 * Computes normalized [0..1] logarithmic frequency points (20 Hz - 20 kHz, -80..0 dBFS)
 * from a time-domain sample slice using a 4096-point LUT radix-2 FFT.
 */
export function computeLogSpectrum(
    samples: Float32Array,
    outBands: Float32Array,
    sampleRate = 48000
): void {
    const numBands = outBands.length;
    if (numBands === 0) return;

    // Fast silence short-circuit
    let energy = 0;
    const len = Math.min(FFT_SIZE, samples.length);
    for (let i = 0; i < len; i++) {
        const s = samples[i];
        energy += s * s;
    }
    if (energy < 1e-11 || len === 0) {
        outBands.fill(0);
        scratchDb.fill(-120);
        return;
    }

    // Window and bit-reverse copy (center short slices if len < FFT_SIZE)
    let invScale = HANN_INV_SCALE;
    if (len < FFT_SIZE) {
        for (let i = 0; i < FFT_SIZE; i++) {
            scratchRe[i] = 0;
            scratchIm[i] = 0;
        }
        const offset = (FFT_SIZE - len) >> 1;
        let localWinSum = 0;
        const denom = len > 1 ? (2 * Math.PI) / (len - 1) : 0;
        for (let i = 0; i < len; i++) {
            const w = len > 1 ? 0.5 * (1 - Math.cos(denom * i)) : 1;
            localWinSum += w;
            const revIdx = BIT_REV[offset + i];
            scratchRe[revIdx] = samples[i] * w;
        }
        invScale = localWinSum > 0 ? (2.0 / localWinSum) : 1.0;
    } else {
        for (let i = 0; i < FFT_SIZE; i++) {
            const revIdx = BIT_REV[i];
            scratchRe[revIdx] = samples[i] * HANN_WINDOW[i];
            scratchIm[revIdx] = 0;
        }
    }

    // In-place radix-2 Cooley-Tukey FFT using precomputed twiddle LUTs
    for (let size = 2; size <= FFT_SIZE; size <<= 1) {
        const half = size >> 1;
        const stride = FFT_SIZE / size;

        for (let start = 0; start < FFT_SIZE; start += size) {
            for (let k = 0; k < half; k++) {
                const twiddleIdx = k * stride;
                const wRe = TWIDDLE_COS[twiddleIdx];
                const wIm = TWIDDLE_SIN[twiddleIdx];

                const evenIdx = start + k;
                const oddIdx = evenIdx + half;

                const oRe = scratchRe[oddIdx];
                const oIm = scratchIm[oddIdx];

                const tRe = wRe * oRe - wIm * oIm;
                const tIm = wRe * oIm + wIm * oRe;

                scratchRe[oddIdx] = scratchRe[evenIdx] - tRe;
                scratchIm[oddIdx] = scratchIm[evenIdx] - tIm;
                scratchRe[evenIdx] += tRe;
                scratchIm[evenIdx] += tIm;
            }
        }
    }

    // Normalized magnitudes & dBFS for positive frequencies (DC suppressed)
    scratchMag[0] = 0;
    scratchDb[0] = -120;
    for (let k = 1; k < HALF_FFT; k++) {
        const re = scratchRe[k];
        const im = scratchIm[k];
        const m = Math.sqrt(re * re + im * im) * invScale;
        scratchMag[k] = m;
        scratchDb[k] = m > 1e-6 ? 20 * Math.log10(m) : -120;
    }

    // Map FFT bins to logarithmic frequency coordinates (20 Hz to 20 kHz)
    const sr = Math.max(8000, sampleRate);
    const minFreq = SPECTRUM_MIN_FREQ;
    const maxFreq = Math.min(SPECTRUM_MAX_FREQ, sr * 0.48);
    const freqRatio = maxFreq / minFreq;
    const binHz = sr / FFT_SIZE;
    const maxIdx = HALF_FFT - 1;
    const invDbRange = 1 / SPECTRUM_DB_SPAN;

    for (let b = 0; b < numBands; b++) {
        const t0 = b / numBands;
        const t1 = (b + 1) / numBands;
        const f0 = minFreq * Math.pow(freqRatio, t0);
        const f1 = minFreq * Math.pow(freqRatio, t1);
        const centerFreq = Math.sqrt(f0 * f1);

        const bin0 = Math.max(1, Math.min(maxIdx, f0 / binHz));
        const bin1 = Math.max(bin0, Math.min(maxIdx, f1 / binHz));

        let db: number;
        if (bin1 - bin0 < 1.0) {
            // Sub-bin parabolic interpolation in dB at exact band center frequency
            const centerBin = Math.max(1, Math.min(maxIdx, centerFreq / binHz));
            db = parabolicDbAtBin(centerBin, maxIdx);
        } else {
            const i0 = Math.max(1, Math.floor(bin0));
            const i1 = Math.min(maxIdx, Math.ceil(bin1));
            db = -120;
            for (let k = i0; k <= i1; k++) {
                if (scratchDb[k] > db) db = scratchDb[k];
            }
        }

        if (db <= SPECTRUM_MIN_DB) {
            outBands[b] = 0;
        } else {
            outBands[b] = Math.max(0, Math.min(1, (db - SPECTRUM_MIN_DB) * invDbRange));
        }
    }
}

/**
 * Returns the dominant peak / fundamental frequency in Hz from the last `computeLogSpectrum` call,
 * using 3-point parabolic sub-bin interpolation in dB (returns 0 when peak < -60 dBFS).
 */
export function detectDominantPeakFreq(sampleRate = 48000): number {
    const sr = Math.max(8000, sampleRate);
    const binHz = sr / FFT_SIZE;
    const maxIdx = HALF_FFT - 1;
    const kMin = Math.max(1, Math.floor(25 / binHz));
    const kMax = Math.min(maxIdx - 1, Math.ceil(16000 / binHz));
    if (kMax <= kMin) return 0;

    let kBest = kMin;
    let bestDb = -120;
    for (let k = kMin; k <= kMax; k++) {
        if (scratchDb[k] > bestDb) {
            bestDb = scratchDb[k];
            kBest = k;
        }
    }
    if (bestDb <= -60) return 0;

    const ym1 = scratchDb[kBest - 1];
    const y0 = scratchDb[kBest];
    const yp1 = scratchDb[kBest + 1];
    const denom = ym1 - 2 * y0 + yp1;
    const delta = Math.abs(denom) > 1e-6 ? Math.max(-0.5, Math.min(0.5, 0.5 * (ym1 - yp1) / denom)) : 0;
    return Math.round((kBest + delta) * binHz * 10) / 10;
}

/**
 * Maps WebAudio AnalyserNode byte frequency bins (0..255) into true logarithmic coordinates (20 Hz - 20 kHz).
 */
export function computeLogSpectrumFromByteBins(
    byteBins: Uint8Array,
    outBands: Float32Array,
    sampleRate = 48000
): void {
    const numBands = outBands.length;
    const binCount = byteBins.length;
    if (numBands === 0 || binCount <= 1) {
        outBands.fill(0);
        return;
    }

    const sr = Math.max(8000, sampleRate);
    const nyquist = sr * 0.5;
    const minFreq = SPECTRUM_MIN_FREQ;
    const maxFreq = Math.min(SPECTRUM_MAX_FREQ, sr * 0.48);
    const freqRatio = maxFreq / minFreq;
    const binHz = nyquist / binCount;
    const maxIdx = binCount - 1;

    for (let b = 0; b < numBands; b++) {
        const f0 = minFreq * Math.pow(freqRatio, b / numBands);
        const f1 = minFreq * Math.pow(freqRatio, (b + 1) / numBands);
        const fCenter = Math.sqrt(f0 * f1);
        const bin0 = Math.max(1, Math.min(maxIdx, f0 / binHz));
        const bin1 = Math.max(bin0, Math.min(maxIdx, f1 / binHz));

        if (bin1 - bin0 < 1.0) {
            const cBin = Math.max(1, Math.min(maxIdx, fCenter / binHz));
            const i0 = Math.floor(cBin);
            const frac = cBin - i0;
            const v0 = byteBins[i0] || 0;
            const v1 = byteBins[Math.min(maxIdx, i0 + 1)] || 0;
            outBands[b] = (v0 + (v1 - v0) * frac) / 255;
        } else {
            const i0 = Math.floor(bin0);
            const i1 = Math.min(maxIdx, Math.ceil(bin1));
            let maxVal = 0;
            for (let k = i0; k <= i1; k++) {
                if (byteBins[k] > maxVal) maxVal = byteBins[k];
            }
            outBands[b] = maxVal / 255;
        }
    }
}
