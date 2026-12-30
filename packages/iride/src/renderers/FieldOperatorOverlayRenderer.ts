import { BaseSignalRenderer } from './BaseSignalRenderer.ts';
import {
    type FieldOperatorOverlayPoint,
    type FieldOperatorOverlaySignal,
    type RenderBox,
    type RendererOptions,
    type SignalTelemetry,
} from '../types.ts';
import { drawRoundRect } from '../utils/drawingUtils.ts';

function defaultFormatValue(
    value: number,
    unit: string,
    isInteger: boolean,
    displayScale: number
): string {
    if (!Number.isFinite(value)) return '—';
    const scaled = value * (Number.isFinite(displayScale) && displayScale > 0 ? displayScale : 1);
    const u = String(unit || '').trim();
    if (u === 'slot') return `slot ${Math.round(scaled)}`;
    if (u === 'dB') {
        if (scaled <= -35.9) return '-inf dB';
        return `${scaled > 0.05 ? '+' : ''}${scaled.toFixed(1)} dB`;
    }
    if (u === 'st') return `${Math.round(scaled) > 0 ? '+' : ''}${Math.round(scaled)} st`;
    if (u === 'ct') return `${Math.round(scaled) > 0 ? '+' : ''}${Math.round(scaled)} ct`;
    if (u === '×') return `${scaled.toFixed(2)}×`;
    if (u === '%') return `${isInteger ? Math.round(scaled) : Number(scaled.toFixed(1))}%`;
    if (u === 'Hz') return Math.abs(scaled) >= 1000 ? `${(scaled / 1000).toFixed(2)} kHz` : `${Math.round(scaled)} Hz`;
    if (u === 'ms') return `${isInteger ? Math.round(scaled) : Number(scaled.toFixed(1))} ms`;
    if (u === 'beats') return `${Number(scaled.toFixed(3))} beats`;
    const numStr = isInteger ? String(Math.round(scaled)) : String(Number(scaled.toFixed(3)));
    return u ? `${numStr} ${u}` : numStr;
}

function findPointAtTime(points: FieldOperatorOverlayPoint[], timeSec: number): FieldOperatorOverlayPoint | null {
    const n = points.length;
    if (n === 0 || !Number.isFinite(timeSec)) return null;
    let lo = 0;
    let hi = n - 1;
    while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        const p = points[mid];
        if (timeSec < p.timeSec) {
            hi = mid - 1;
        } else if (timeSec >= p.endTimeSec) {
            lo = mid + 1;
        } else {
            return p;
        }
    }
    return null;
}

function truncateText(ctx: CanvasRenderingContext2D, text: string, maxWidth: number): string {
    if (!text || maxWidth <= 0) return '';
    if (typeof ctx.measureText !== 'function') {
        return text.length > 40 ? `${text.slice(0, 39)}…` : text;
    }
    if (ctx.measureText(text).width <= maxWidth) return text;
    let lo = 0;
    let hi = text.length;
    while (lo < hi) {
        const mid = Math.ceil((lo + hi) / 2);
        const cand = `${text.slice(0, mid)}…`;
        if (ctx.measureText(cand).width <= maxWidth) lo = mid;
        else hi = mid - 1;
    }
    return lo > 0 ? `${text.slice(0, lo)}…` : '…';
}

function withAlpha(hex: string, alpha: number): string {
    if (!hex || !hex.startsWith('#')) return `rgba(217, 119, 6, ${alpha})`;
    let c = hex.slice(1);
    if (c.length === 3) c = c.split('').map(ch => ch + ch).join('');
    const num = parseInt(c, 16);
    if (!Number.isFinite(num)) return `rgba(217, 119, 6, ${alpha})`;
    return `rgba(${(num >> 16) & 255}, ${(num >> 8) & 255}, ${num & 255}, ${alpha})`;
}

/**
 * Pure transparent overlay renderer showing what an ERMES field-operator expression
 * actually resolves to over time (never clears the underlying waveform/meter/timeline).
 *
 * - `once_per_render` (chain params): flat horizontal line + "Evaluated once per render" badge.
 * - `per_event` / `per_cycle`: exact step function aligned to `[viewStartSec, viewEndSec]`.
 * - Invalid expression: compact warning pill with the validator error message.
 */
export class FieldOperatorOverlayRenderer extends BaseSignalRenderer {
    private signal: FieldOperatorOverlaySignal | null = null;

    constructor(options: RendererOptions = {}) {
        super({
            accentColor: '#d97706',
            backgroundColor: 'transparent',
            ...options,
        });
    }

    setSignal(signal: FieldOperatorOverlaySignal | null): void {
        this.signal = signal;
        this.markDirty();
    }

    render(
        ctx: CanvasRenderingContext2D,
        bounds: RenderBox,
        telemetry?: SignalTelemetry
    ): void {
        const signal = this.signal;
        if (!signal) return;
        const { x, y, width, height } = bounds;
        if (width < 24 || height < 14) return;

        const data = signal.data;
        const compact = Boolean(signal.compact || this.options.minified || height < 36 || width < 180);
        const accent = signal.accentColor || this.options.accentColor || '#d97706';
        const fmt = signal.formatValue || defaultFormatValue;

        ctx.save();
        ctx.beginPath();
        ctx.rect(x, y, width, height);
        ctx.clip();

        // 1. Invalid expression state: compact warning badge with validator message
        if (!data.valid) {
            const msg = `⚠ ${data.error || 'Invalid expression'}`;
            const fontSize = compact ? 8.5 : 9.5;
            ctx.font = `600 ${fontSize}px Inter, ui-sans-serif, system-ui, sans-serif`;
            const padX = 7;
            const pillH = Math.min(height - 4, compact ? 16 : 20);
            const maxW = Math.max(20, width - 8);
            const text = truncateText(ctx, msg, maxW - padX * 2);
            const textW = typeof ctx.measureText === 'function' ? ctx.measureText(text).width : text.length * 5.2;
            const pillW = Math.min(maxW, textW + padX * 2);
            const px = x + 4;
            const py = y + Math.max(2, (height - pillH) * 0.5);

            ctx.fillStyle = 'rgba(254, 243, 199, 0.94)';
            drawRoundRect(ctx, px, py, pillW, pillH, 4);
            ctx.fill();
            ctx.strokeStyle = 'rgba(180, 83, 9, 0.82)';
            ctx.lineWidth = 1;
            drawRoundRect(ctx, px + 0.5, py + 0.5, Math.max(1, pillW - 1), Math.max(1, pillH - 1), 4);
            ctx.stroke();

            ctx.fillStyle = '#92400e';
            ctx.textAlign = 'left';
            ctx.textBaseline = 'middle';
            ctx.fillText(text, px + padX, py + pillH * 0.5 + 0.5);
            ctx.restore();
            return;
        }

        const viewStart = Number.isFinite(signal.viewStartSec) ? signal.viewStartSec : 0;
        const viewEnd = Number.isFinite(signal.viewEndSec) && signal.viewEndSec > viewStart
            ? signal.viewEndSec
            : viewStart + 1;
        const spanSec = viewEnd - viewStart;
        const secToX = (sec: number) => x + ((sec - viewStart) / spanSec) * width;

        const padTop = compact ? 3 : 6;
        const padBottom = compact ? 3 : 6;
        const plotH = Math.max(6, height - padTop - padBottom);
        const minV = data.min;
        const maxV = data.max > data.min ? data.max : data.min + 1;
        const valSpan = maxV - minV;
        const valToY = (v: number) => {
            const norm = Math.max(0, Math.min(1, (v - minV) / valSpan));
            return y + padTop + (1 - norm) * plotH;
        };

        // Baseline Y: 0 if inside [min, max], otherwise bottom of plot
        const zeroInRange = minV < 0 && maxV > 0;
        const baselineY = zeroInRange ? valToY(0) : (y + padTop + plotH);

        // Optional subtle zero reference line when bipolar
        if (zeroInRange) {
            ctx.strokeStyle = withAlpha(accent, 0.32);
            ctx.lineWidth = 1;
            ctx.setLineDash([3, 3]);
            ctx.beginPath();
            ctx.moveTo(x, Math.round(baselineY) + 0.5);
            ctx.lineTo(x + width, Math.round(baselineY) + 0.5);
            ctx.stroke();
            ctx.setLineDash([]);
        }

        const points = data.points;
        const isOnce = data.semantics === 'once_per_render';

        // 2. Active crop/render span subtle tint behind flat line
        if (signal.cropStartSec !== undefined && signal.cropEndSec !== undefined && signal.cropEndSec > signal.cropStartSec) {
            const cx0 = Math.max(x, secToX(signal.cropStartSec));
            const cx1 = Math.min(x + width, secToX(signal.cropEndSec));
            if (cx1 > cx0) {
                ctx.fillStyle = withAlpha(accent, 0.05);
                ctx.fillRect(cx0, y, cx1 - cx0, height);
            }
        }

        // 3. Draw step curve or flat horizontal line
        if (points.length > 0 && data.semantics === 'time_region') {
            // 3-region. Piecewise-linear polyline through breakpoint vertices (+ closing vertex at the last span end)
            const verts: Array<[number, number]> = points.map(p => [p.timeSec, p.value]);
            const last = points[points.length - 1];
            if (last.endTimeSec > last.timeSec) verts.push([last.endTimeSec, last.value]);

            ctx.fillStyle = withAlpha(accent, 0.14);
            ctx.beginPath();
            ctx.moveTo(secToX(verts[0][0]), baselineY);
            for (const [t, v] of verts) ctx.lineTo(secToX(t), valToY(v));
            ctx.lineTo(secToX(verts[verts.length - 1][0]), baselineY);
            ctx.closePath();
            ctx.fill();

            ctx.strokeStyle = accent;
            ctx.lineWidth = compact ? 1.5 : 2;
            ctx.lineJoin = 'round';
            ctx.beginPath();
            verts.forEach(([t, v], i) => {
                const px = secToX(t);
                const py = valToY(v);
                if (i === 0) ctx.moveTo(px, py);
                else ctx.lineTo(px, py);
            });
            ctx.stroke();
        } else if (points.length > 0) {
            // 3a. Soft translucent fill toward baseline
            ctx.fillStyle = withAlpha(accent, isOnce ? 0.11 : 0.14);
            for (let i = 0; i < points.length; i++) {
                const p = points[i];
                const px0 = Math.max(x, secToX(p.timeSec));
                const px1 = Math.min(x + width, secToX(p.endTimeSec));
                if (px1 <= px0) continue;
                const py = valToY(p.value);
                const top = Math.min(py, baselineY);
                const fillH = Math.max(1, Math.abs(baselineY - py));
                ctx.fillRect(px0, top, px1 - px0, fillH);
            }

            // 3b. Crisp step-function stroke (exact horizontal holds + vertical transitions)
            ctx.strokeStyle = accent;
            ctx.lineWidth = compact ? 1.5 : 2;
            ctx.lineJoin = 'miter';
            if (isOnce) {
                ctx.setLineDash([6, 3]);
            }
            ctx.beginPath();
            let prevXEnd: number | null = null;
            let prevY: number | null = null;
            for (let i = 0; i < points.length; i++) {
                const p = points[i];
                const px0 = Math.max(x, secToX(p.timeSec));
                const px1 = Math.min(x + width, secToX(p.endTimeSec));
                if (px1 <= px0) continue;
                const py = valToY(p.value);
                if (prevXEnd === null || Math.abs(px0 - prevXEnd) > 0.75) {
                    ctx.moveTo(px0, py);
                } else if (prevY !== null && Math.abs(py - prevY) > 0.25) {
                    ctx.lineTo(px0, py);
                }
                ctx.lineTo(px1, py);
                prevXEnd = px1;
                prevY = py;
            }
            ctx.stroke();
            if (isOnce) {
                ctx.setLineDash([]);
            }

            // 3c. Step onset dots when sparse enough for crisp legibility
            if (!isOnce && !compact && points.length <= Math.max(12, Math.floor(width / 8))) {
                ctx.fillStyle = accent;
                for (let i = 0; i < points.length; i++) {
                    const p = points[i];
                    const px0 = secToX(p.timeSec);
                    if (px0 < x || px0 > x + width) continue;
                    const py = valToY(p.value);
                    ctx.beginPath();
                    ctx.arc(px0, py, 2.1, 0, Math.PI * 2);
                    ctx.fill();
                }
            }
        }

        // 4. Left-edge unit scale ticks (min / max)
        if (!compact && height >= 36 && width >= 110) {
            ctx.font = '600 8px ui-monospace, SFMono-Regular, Consolas, monospace';
            ctx.textAlign = 'left';
            const maxLabel = fmt(maxV, data.unit, data.isInteger, data.displayScale);
            const minLabel = fmt(minV, data.unit, data.isInteger, data.displayScale);
            const drawScaleChip = (text: string, chipY: number, baseline: CanvasTextBaseline) => {
                const tw = typeof ctx.measureText === 'function' ? ctx.measureText(text).width : text.length * 4.8;
                ctx.fillStyle = 'rgba(255, 255, 255, 0.80)';
                ctx.fillRect(x + 2, baseline === 'top' ? chipY - 1 : chipY - 10, tw + 4, 11);
                ctx.fillStyle = '#475569';
                ctx.textBaseline = baseline;
                ctx.fillText(text, x + 4, chipY);
            };
            drawScaleChip(maxLabel, y + 3, 'top');
            drawScaleChip(minLabel, y + height - 3, 'bottom');
        }

        // 5. Top-right readout pill (always clear on chain params: "Evaluated once per render")
        const playheadSec = signal.playheadSec !== undefined && signal.playheadSec !== null
            ? signal.playheadSec
            : (telemetry?.isPlaying ? telemetry.time : null);
        const livePt = playheadSec !== null ? findPointAtTime(points, playheadSec) : null;
        const readoutVal = isOnce && data.constantValue !== undefined
            ? data.constantValue
            : (livePt ? livePt.value : (points.length > 0 ? points[0].value : data.constantValue));
        const valText = readoutVal !== undefined
            ? fmt(readoutVal, data.unit, data.isInteger, data.displayScale)
            : '—';

        let badgeText: string;
        if (isOnce) {
            badgeText = width < 220
                ? `${valText} · 1×/render`
                : `${data.fieldLabel}: ${valText} · Evaluated once per render`;
        } else if (compact) {
            badgeText = `${valText} · ${data.semanticsLabel}`;
        } else {
            badgeText = `${data.fieldLabel}: ${valText} · ${data.semanticsLabel} (${data.expression})`;
        }

        const pillFontSize = compact ? 8 : 9;
        ctx.font = `600 ${pillFontSize}px Inter, ui-monospace, SFMono-Regular, Consolas, monospace`;
        const maxPillW = Math.max(36, width - (compact ? 8 : 68));
        const finalText = truncateText(ctx, badgeText, maxPillW - 10);
        const tw = typeof ctx.measureText === 'function' ? ctx.measureText(finalText).width : finalText.length * 5.2;
        const pillW = Math.min(maxPillW, tw + 10);
        const pillH = compact ? 13 : 16;
        const px = x + width - pillW - 4;
        const py = y + 3;

        ctx.fillStyle = isOnce ? 'rgba(15, 23, 42, 0.88)' : 'rgba(15, 23, 42, 0.80)';
        drawRoundRect(ctx, px, py, pillW, pillH, 3);
        ctx.fill();
        ctx.strokeStyle = withAlpha(accent, 0.9);
        ctx.lineWidth = 1;
        drawRoundRect(ctx, px + 0.5, py + 0.5, Math.max(1, pillW - 1), Math.max(1, pillH - 1), 3);
        ctx.stroke();

        ctx.fillStyle = '#f8fafc';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        ctx.fillText(finalText, px + 5, py + pillH * 0.5 + 0.5);

        ctx.restore();
    }
}
