import { BaseSignalRenderer } from './BaseSignalRenderer.ts';
import { type RenderBox, type SignalTelemetry, type WaveformSignal, type RendererOptions } from '../types.ts';
import {
    drawRoundRect,
    drawSlotBadge,
    extractRealtimeSliceFromSignal
} from '../utils/drawingUtils.ts';
import {
    FFT_SIZE,
    SPECTRUM_MAX_FREQ,
    SPECTRUM_MIN_FREQ,
    SPECTRUM_NUM_BANDS,
    computeLogSpectrum,
    computeLogSpectrumFromByteBins,
    detectDominantPeakFreq
} from '../utils/fft.ts';

const NUM_POINTS = SPECTRUM_NUM_BANDS;
const MIN_FREQ = SPECTRUM_MIN_FREQ;
const MAX_FREQ = SPECTRUM_MAX_FREQ;
const LOG_FREQ_SPAN = Math.log(MAX_FREQ / MIN_FREQ);

const MINOR_FREQ_MARKERS: ReadonlyArray<{ hz: number; normX: number }> = [
    { hz: 50, normX: Math.log(50 / MIN_FREQ) / LOG_FREQ_SPAN },
    { hz: 200, normX: Math.log(200 / MIN_FREQ) / LOG_FREQ_SPAN },
    { hz: 500, normX: Math.log(500 / MIN_FREQ) / LOG_FREQ_SPAN },
    { hz: 2000, normX: Math.log(2000 / MIN_FREQ) / LOG_FREQ_SPAN },
    { hz: 5000, normX: Math.log(5000 / MIN_FREQ) / LOG_FREQ_SPAN }
];

const FREQ_MARKERS: ReadonlyArray<{ hz: number; label: string; normX: number }> = [
    { hz: 100, label: '100', normX: Math.log(100 / MIN_FREQ) / LOG_FREQ_SPAN },
    { hz: 1000, label: '1k', normX: Math.log(1000 / MIN_FREQ) / LOG_FREQ_SPAN },
    { hz: 10000, label: '10k', normX: Math.log(10000 / MIN_FREQ) / LOG_FREQ_SPAN }
];

export class SpectrumRenderer extends BaseSignalRenderer {
    private signal: WaveformSignal | null = null;
    private readonly rawSlice = new Float32Array(FFT_SIZE);
    private readonly targetPoints = new Float32Array(NUM_POINTS);
    private readonly smoothedPoints = new Float32Array(NUM_POINTS);
    private readonly peakEnvelope = new Float32Array(NUM_POINTS);
    private lastFrameMs = 0;

    constructor(options: RendererOptions = {}) {
        super({
            accentColor: '#111111',
            ...options
        });
    }

    setSignal(signal: WaveformSignal | null): void {
        this.signal = signal;
        this.markDirty();
    }

    render(
        ctx: CanvasRenderingContext2D,
        bounds: RenderBox,
        telemetry?: SignalTelemetry
    ): void {
        const { x, y, width, height } = bounds;
        if (width <= 0 || height <= 0) return;

        ctx.save();
        drawRoundRect(ctx, x, y, width, height, 4);
        ctx.clip();

        if (this.options.backgroundColor && this.options.backgroundColor !== 'transparent') {
            ctx.fillStyle = this.options.backgroundColor;
            ctx.fillRect(x, y, width, height);
        }

        const signal = this.signal;
        const gain = Number(this.options.scopeGain) || 1.0;
        const bottomY = y + height - 1;
        const topPad = 3;
        const usableH = Math.max(8, height - topPad - 1);

        // Minor log-frequency guides (50, 200, 500, 2k, 5k)
        ctx.strokeStyle = 'rgba(0, 0, 0, 0.06)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        for (const m of MINOR_FREQ_MARKERS) {
            const gx = Math.floor(x + m.normX * width) + 0.5;
            ctx.moveTo(gx, y);
            ctx.lineTo(gx, y + height);
        }
        ctx.stroke();

        // Analytical dB reference grid (-20 dB, -40 dB, -60 dB) and major log-frequency lines (100Hz, 1kHz, 10kHz)
        ctx.strokeStyle = 'rgba(0, 0, 0, 0.13)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        for (let d = 1; d <= 3; d++) {
            const gy = Math.floor(y + topPad + (d / 4) * usableH) + 0.5;
            ctx.moveTo(x, gy);
            ctx.lineTo(x + width, gy);
        }
        for (const m of FREQ_MARKERS) {
            const gx = Math.floor(x + m.normX * width) + 0.5;
            ctx.moveTo(gx, y);
            ctx.lineTo(gx, y + height);
        }
        ctx.stroke();

        // Resolve isolated per-node spectrum (never leak global master onto non-master nodes)
        const probeKey = signal?.probeKey || signal?.nodeId;
        const probeSpectrum = (telemetry?.isPlaying && probeKey)
            ? telemetry.nodeSpectra?.get(probeKey)
            : undefined;
        let peakFreqHz = 0;

        if (probeSpectrum && probeSpectrum.length > 0) {
            const len = Math.min(NUM_POINTS, probeSpectrum.length);
            for (let i = 0; i < len; i++) {
                this.targetPoints[i] = probeSpectrum[i];
            }
            for (let i = len; i < NUM_POINTS; i++) {
                this.targetPoints[i] = 0;
            }
            peakFreqHz = (probeKey && telemetry?.nodePeakFreqs?.get(probeKey)) || 0;
        } else if (signal?.buffer && extractRealtimeSliceFromSignal(signal, telemetry, this.rawSlice, gain)) {
            const sr = signal.buffer.sampleRate || signal.sampleRate || 48000;
            computeLogSpectrum(this.rawSlice, this.targetPoints, sr);
            peakFreqHz = detectDominantPeakFreq(sr);
        } else if (
            telemetry?.isPlaying &&
            signal?.isTriggered !== false &&
            (signal?.isMaster === true || signal?.nodeId == null) &&
            telemetry.realtimeSpectrum &&
            telemetry.realtimeSpectrum.length > 0
        ) {
            computeLogSpectrumFromByteBins(telemetry.realtimeSpectrum, this.targetPoints, signal?.sampleRate || 48000);
        } else {
            this.targetPoints.fill(0);
        }

        // Frame-rate independent attack/release smoothing and peak-hold envelope
        const nowMs = typeof performance !== 'undefined' ? performance.now() : Date.now();
        const dt = this.lastFrameMs > 0
            ? Math.max(0.008, Math.min(0.1, (nowMs - this.lastFrameMs) / 1000))
            : 0.016;
        this.lastFrameMs = nowMs;

        const attackAlpha = 1 - Math.exp(-dt / 0.018);
        const releaseDecay = Math.exp(-dt / 0.140);
        const peakDrop = 0.36 * dt;

        let hasVisibleEnergy = false;
        for (let i = 0; i < NUM_POINTS; i++) {
            const target = this.targetPoints[i];
            const prev = this.smoothedPoints[i];
            const next = target > prev
                ? prev + (target - prev) * attackAlpha
                : prev * releaseDecay;
            this.smoothedPoints[i] = next < 0.003 ? 0 : next;

            if (this.smoothedPoints[i] >= this.peakEnvelope[i]) {
                this.peakEnvelope[i] = this.smoothedPoints[i];
            } else {
                this.peakEnvelope[i] = Math.max(0, this.peakEnvelope[i] - peakDrop);
            }

            if (this.peakEnvelope[i] > 0.005) {
                hasVisibleEnergy = true;
            }
        }

        const stepX = width / (NUM_POINTS - 1);
        const strokeColor = signal?.isInvalidated ? 'rgba(17, 17, 17, 0.48)' : '#111111';

        if (hasVisibleEnergy) {
            // 1. Secondary Peak-Hold Envelope Trace
            ctx.strokeStyle = 'rgba(17, 17, 17, 0.34)';
            ctx.lineWidth = 1;
            ctx.beginPath();
            for (let i = 0; i < NUM_POINTS; i++) {
                const px = x + i * stepX;
                const py = bottomY - this.peakEnvelope[i] * usableH;
                if (i === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
            }
            ctx.stroke();

            // 2. Filled Area Under Live FFT Curve
            ctx.fillStyle = 'rgba(17, 17, 17, 0.15)';
            ctx.beginPath();
            ctx.moveTo(x, bottomY);
            for (let i = 0; i < NUM_POINTS; i++) {
                const px = x + i * stepX;
                const py = bottomY - this.smoothedPoints[i] * usableH;
                ctx.lineTo(px, py);
            }
            ctx.lineTo(x + width, bottomY);
            ctx.closePath();
            ctx.fill();

            // 3. Primary Live FFT Curve Stroke
            ctx.strokeStyle = strokeColor;
            ctx.lineWidth = 1.35;
            ctx.lineJoin = 'round';
            ctx.beginPath();
            for (let i = 0; i < NUM_POINTS; i++) {
                const px = x + i * stepX;
                const py = bottomY - this.smoothedPoints[i] * usableH;
                if (i === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
            }
            ctx.stroke();
        }

        // Frequency axis micro-labels & dominant peak readout in normal view
        if (!this.options.minified && height >= 36) {
            ctx.fillStyle = 'rgba(0, 0, 0, 0.55)';
            ctx.font = '7.5px Inter, monospace';
            ctx.textAlign = 'left';
            ctx.textBaseline = 'bottom';
            for (const m of FREQ_MARKERS) {
                const gx = Math.floor(x + m.normX * width) + 2;
                ctx.fillText(m.label, gx, y + height - 1);
            }

            if (hasVisibleEnergy && peakFreqHz >= 25 && width >= 92) {
                const hzText = peakFreqHz >= 1000
                    ? `${(peakFreqHz / 1000).toFixed(2)}k`
                    : `${Math.round(peakFreqHz)} Hz`;
                ctx.fillStyle = 'rgba(17, 17, 17, 0.72)';
                ctx.font = '600 8px Inter, monospace';
                ctx.textAlign = 'right';
                ctx.textBaseline = 'top';
                ctx.fillText(hzText, x + width - 4, y + 3);
            }
        }

        if (!this.options.minified) {
            drawSlotBadge(ctx, x, y, signal?.activeSlot, signal?.slotCount);
        }

        ctx.restore();
    }
}
