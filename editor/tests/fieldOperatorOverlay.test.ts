import test from 'node:test';
import assert from 'node:assert/strict';

import {
    FieldOperatorTimelineCache,
    formatFieldOperatorValue,
    resolveFieldOperatorTimeline,
} from '../../ermes/ts/fieldOperatorTimeline.ts';
import { FieldOperatorOverlayRenderer } from '../../packages/iride/src/renderers/FieldOperatorOverlayRenderer.ts';

function createMockCtx() {
    const texts: string[] = [];
    const calls: string[] = [];
    const ctx = {
        save() { calls.push('save'); },
        restore() { calls.push('restore'); },
        beginPath() { calls.push('beginPath'); },
        rect() { calls.push('rect'); },
        roundRect() { calls.push('roundRect'); },
        clip() { calls.push('clip'); },
        fill() { calls.push('fill'); },
        stroke() { calls.push('stroke'); },
        fillRect() { calls.push('fillRect'); },
        moveTo() { calls.push('moveTo'); },
        lineTo() { calls.push('lineTo'); },
        arc() { calls.push('arc'); },
        setLineDash() { calls.push('setLineDash'); },
        measureText(t: string) { return { width: t.length * 5.2 }; },
        fillText(t: string) { texts.push(t); },
        fillStyle: '',
        strokeStyle: '',
        lineWidth: 1,
        lineJoin: 'miter',
        font: '',
        textAlign: 'left',
        textBaseline: 'alphabetic',
    } as unknown as CanvasRenderingContext2D;
    return { ctx, texts, calls };
}

test('chain param resolves to once_per_render constant across crop window', () => {
    const res = resolveFieldOperatorTimeline({
        expression: '-6..3',
        fieldKey: 'chain.pre_gain_src_67915.gain_db',
        fieldLabel: 'Pre Gain',
        nodeType: 'sample',
        seed: 42,
        bpm: 120,
        totalDurationSec: 4200,
        clipStartSec: 1200,
        clipDurationSec: 180,
        windowStartSec: 1180,
        windowEndSec: 1400,
        unit: 'dB',
        min: -36,
        max: 12,
        step: 0.1,
        fallback: 0,
    });
    assert.equal(res.valid, true);
    assert.equal(res.semantics, 'once_per_render');
    assert.equal(res.semanticsLabel, 'Evaluated once per render');
    assert.equal(res.points.length, 1);
    assert.equal(res.points[0].timeSec, 1200);
    assert.equal(res.points[0].endTimeSec, 1380);
    assert.equal(res.points[0].value, res.constantValue);
});

test('invalid expression returns validator error message and no points', () => {
    const res = resolveFieldOperatorTimeline({
        expression: '<0 1',
        fieldKey: 'transpose',
        nodeType: 'sample',
        seed: 42,
        bpm: 120,
        totalDurationSec: 8,
        windowStartSec: 0,
        windowEndSec: 8,
    });
    assert.equal(res.valid, false);
    assert.ok(res.error && res.error.toLowerCase().includes('unclosed bracket'));
    assert.equal(res.points.length, 0);
});

test('fast-skip windowing matches full walk for per-event operators in 70-min session', () => {
    const full = resolveFieldOperatorTimeline({
        expression: '<0 12 -5 7>',
        fieldKey: 'transpose',
        nodeType: 'sample',
        seed: 42,
        bpm: 120,
        totalDurationSec: 4200,
        windowStartSec: 0,
        windowEndSec: 4200,
        sequenceDriver: {
            sequence: [1, 0, 1, 0, 1, 0, 1, 0],
            stepLength: 0.5,
            totalBars: 2100,
            seed: 42,
            seedMode: 'moving',
            nodeId: 10,
        },
    });
    const winStart = 2400;
    const winEnd = 2410;
    const windowed = resolveFieldOperatorTimeline({
        expression: '<0 12 -5 7>',
        fieldKey: 'transpose',
        nodeType: 'sample',
        seed: 42,
        bpm: 120,
        totalDurationSec: 4200,
        windowStartSec: winStart,
        windowEndSec: winEnd,
        sequenceDriver: {
            sequence: [1, 0, 1, 0, 1, 0, 1, 0],
            stepLength: 0.5,
            totalBars: 2100,
            seed: 42,
            seedMode: 'moving',
            nodeId: 10,
        },
    });
    const expected = full.points.filter(p => p.endTimeSec > winStart && p.timeSec < winEnd);
    assert.equal(windowed.points.length, expected.length);
    for (let i = 0; i < expected.length; i++) {
        assert.equal(windowed.points[i].timeSec, expected[i].timeSec);
        assert.equal(windowed.points[i].value, expected[i].value);
        assert.equal(windowed.points[i].triggerIndex, expected[i].triggerIndex);
    }
});

test('LRU cache hits reuse resolved output and stay bounded', () => {
    const cache = new FieldOperatorTimelineCache(8);
    const input = {
        expression: '<0 12>',
        fieldKey: 'transpose',
        nodeType: 'sample',
        seed: 1,
        bpm: 120,
        totalDurationSec: 4,
        windowStartSec: 0,
        windowEndSec: 4,
    };
    const r1 = cache.getOrResolve('k0', input);
    const r2 = cache.getOrResolve('k0', input);
    assert.equal(r1, r2);
    for (let i = 1; i <= 12; i++) {
        cache.getOrResolve(`k${i}`, input);
    }
    assert.equal(cache.size, 8);
});

test('renderer paints "Evaluated once per render" for chain params and validator error for invalid expr', () => {
    const renderer = new FieldOperatorOverlayRenderer();
    const chainData = resolveFieldOperatorTimeline({
        expression: '6.5',
        fieldKey: 'chain.post_gain_1.gain_db',
        fieldLabel: 'Post Gain',
        unit: 'dB',
        min: -36,
        max: 12,
        step: 0.1,
        bpm: 120,
        totalDurationSec: 120,
        windowStartSec: 0,
        windowEndSec: 120,
    });
    const m1 = createMockCtx();
    renderer.setSignal({
        data: chainData,
        viewStartSec: 0,
        viewEndSec: 120,
        formatValue: formatFieldOperatorValue,
    });
    renderer.render(m1.ctx, { x: 0, y: 0, width: 600, height: 56 });
    assert.ok(m1.texts.some(t => t.includes('Evaluated once per render')));
    assert.ok(m1.texts.some(t => t.includes('+6.5 dB')));

    const badData = resolveFieldOperatorTimeline({
        expression: '<>',
        fieldKey: 'transpose',
        bpm: 120,
        totalDurationSec: 10,
    });
    const m2 = createMockCtx();
    renderer.setSignal({ data: badData, viewStartSec: 0, viewEndSec: 10 });
    renderer.render(m2.ctx, { x: 0, y: 0, width: 420, height: 56 });
    assert.ok(m2.texts.some(t => t.toLowerCase().includes('empty bracket')));
});

test('70-minute session window resolve + render benchmark stays well under 2ms', () => {
    const renderer = new FieldOperatorOverlayRenderer();
    const { ctx } = createMockCtx();
    const iterations = 60;
    const t0 = performance.now();
    for (let i = 0; i < iterations; i++) {
        const start = 1800 + i * 2.5;
        const data = resolveFieldOperatorTimeline({
            expression: '<0 12 -5 7 3 -2>',
            fieldKey: 'transpose',
            nodeType: 'sample',
            seed: 42,
            bpm: 120,
            totalDurationSec: 4200,
            windowStartSec: start,
            windowEndSec: start + 20,
            windowMarginSec: 2,
            sequenceDriver: {
                sequence: [1, 0, 1, 0, 1, 0, 1, 0],
                stepLength: 0.25,
                totalBars: 2100,
                seed: 42,
                seedMode: 'moving',
                nodeId: 99,
            },
        });
        renderer.setSignal({
            data,
            viewStartSec: start,
            viewEndSec: start + 20,
            formatValue: formatFieldOperatorValue,
        });
        renderer.render(ctx, { x: 0, y: 0, width: 1200, height: 56 });
    }
    const elapsedMs = performance.now() - t0;
    const perFrameMs = elapsedMs / iterations;
    assert.ok(perFrameMs < 2.0, `Expected <2ms per 70-min scrolled frame, got ${perFrameMs.toFixed(3)}ms`);
});
