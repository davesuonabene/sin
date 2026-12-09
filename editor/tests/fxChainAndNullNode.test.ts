import test from 'node:test';
import assert from 'node:assert/strict';

import {
    getChainStructureSignature,
    getPrePostGainDb,
    getUserFxStages,
    listAddableProcessors,
    paramDefToFieldSchema,
} from '../src/dsp/processorRegistry.ts';
import {
    EQ_CURVE_OPTIONS,
    computeEqBandMagDb,
    createFxVisualWidget,
    qToSlopeDbPerOct,
    readStageMeterDetail,
    sampleUnipolarIrideColumns,
} from '../src/ui/components/fx/FxVisualWidgets.ts';
import { defaultTransportClock } from '../../packages/iride/src/telemetry/TransportClock.ts';
import { getDefaultFxChain } from '../src/nodes/BaseNode.ts';
import { NullNode } from '../src/nodes/NullNode.ts';
import { SampleNode } from '../src/nodes/SampleNode.ts';
import { validateGraphDocument } from '../../ermes/ts/graphSchema.ts';
import { applyRandomModulation, isFieldMappableToRandom, restoreBaseValues } from '../../ermes/ts/randomResolver.ts';

test('processorRegistry loads manifest.json and separates Pre/Post trim endpoints from serial FX stages', () => {
    const addable = listAddableProcessors().map(p => p.type);
    assert.deepEqual(addable, ['param_eq', 'comp', 'clipper', 'limiter', 'utility', 'noise_gate', 'convolver']);

    const eqDef = listAddableProcessors().find(p => p.type === 'param_eq')!;
    assert.equal(eqDef.params.length, 20);

    const chain = [
        ...getDefaultFxChain(-3),
    ];
    const eqMod = eqDef.createModule('eq_1');
    chain.splice(1, 0, eqMod);

    const stages = getUserFxStages(chain);
    assert.equal(stages.length, 1);
    assert.equal(stages[0].stageIndex, 0);
    assert.equal(stages[0].module.id, 'eq_1');

    const { preDb, postDb } = getPrePostGainDb(chain);
    assert.equal(Math.round(preDb), -3);
    assert.equal(postDb, 0);

    const sig = getChainStructureSignature(chain);
    assert.equal(sig, '0:param_eq:eq_1');
});

test('NullNode enforces single-cable input, CHAIN default tab, and EXPORT tab', () => {
    const nullNode = new NullNode();
    assert.equal(nullNode.nodeType, 'null');
    assert.equal(nullNode.badgeLabel, 'NULL');
    assert.equal(nullNode.defaultPropertiesTab, 'CHAIN');
    assert.deepEqual(nullNode.propertiesTabs, ['CHAIN', 'EXPORT', 'COMMON']);

    const removedLinks: number[] = [];
    nullNode.graph = {
        removeLink(id: number) {
            removedLinks.push(id);
        },
    } as any;
    nullNode.inputs[0].link = 77;
    const allowed = nullNode.onConnectInput(0, 'audio', {}, {}, 0);
    assert.equal(allowed, true);
    assert.deepEqual(removedLinks, [77]);
    assert.equal(nullNode.onConnectInput(1, 'audio', {}, {}, 0), false);

    const validation = validateGraphDocument({
        format: 'sin-graph',
        version: 1,
        settings: { bpm: 120, total_bars: 4, key: 'C' },
        output: 'm',
        nodes: [
            { id: 's1', type: 'sample' },
            { id: 's2', type: 'sample' },
            { id: 'n1', type: 'null' },
            { id: 'm', type: 'track', role: 'master' },
        ],
        connections: [
            { from: 's1', to: 'n1', type: 'audio' },
            { from: 's2', to: 'n1', type: 'audio' },
            { from: 'n1', to: 'm', type: 'audio' },
        ],
    });
    assert.equal(validation.valid, false);
    assert.ok(validation.errors.some(e => e.includes('at most 1 incoming')));
});

test('chain.<moduleId>.<paramKey> integrates with Random modifier and Field Operators', () => {
    const compDef = listAddableProcessors().find(p => p.type === 'comp')!;
    const compMod = compDef.createModule('comp_a', 'Compressor', {
        params: { ...compDef.defaultParams(), threshold_db: -20 },
    });
    const nullNode = new NullNode();
    nullNode.id = 42;
    nullNode.properties.chain = [getDefaultFxChain()[0], compMod, getDefaultFxChain()[1]];

    const compoundKey = 'chain.comp_a.threshold_db';
    assert.equal(isFieldMappableToRandom(nullNode, compoundKey), true);
    assert.equal(isFieldMappableToRandom(nullNode, 'chain.comp_a.mode'), false);

    const fieldSchema = paramDefToFieldSchema('comp_a', compDef.params[0]);
    assert.equal(fieldSchema.key, compoundKey);
    assert.equal(fieldSchema.type, 'db');

    const rndMod: any = {
        id: 43,
        properties: {
            seed: 99,
            destinations: [
                {
                    id: 'd1',
                    paramKey: compoundKey,
                    paramLabel: 'Threshold',
                    minPercent: -50,
                    maxPercent: 50,
                    baseValue: -20,
                    enabled: true,
                },
            ],
        },
    };
    applyRandomModulation(rndMod, nullNode, { randomFactorGenerator: () => 1.0 });
    assert.notEqual(nullNode.properties.chain[1].params.threshold_db, -20);

    restoreBaseValues(rndMod, nullNode);
    assert.equal(nullNode.properties.chain[1].params.threshold_db, -20);

    // Field Operator evaluation on chain parameter
    nullNode.applyFieldOperator(compoundKey, '-24..-12');
    const evaluatedThresh = Number(nullNode.properties.chain[1].params.threshold_db);
    assert.ok(evaluatedThresh >= -24 && evaluatedThresh <= -12);
});

test('SampleNode displays post-FX realtimePeaks in IRIDE when FX stages are present', () => {
    const sample = new SampleNode();
    const clipperDef = listAddableProcessors().find(p => p.type === 'clipper')!;
    const clipMod = clipperDef.createModule('clip_1');

    const prevWin = (globalThis as any).window;
    (globalThis as any).window = { __sinRealtimeLoaded: true };
    try {
        sample.properties.chain = [...getDefaultFxChain(), clipMod];
        (sample as any).realtimePeaks = new Float32Array([-0.25, 0.25, -0.25, 0.25]);
        const sig = (sample as any).resolveVisualizationSignal();
        assert.equal(sig.buffer, undefined);
        assert.ok(sig.peaks instanceof Float32Array);
        assert.equal(sig.peaks.length, 4);

        // Without user FX stages, keeps standard dry/gain buffer behavior
        sample.properties.chain = getDefaultFxChain();
        const drySig = (sample as any).resolveVisualizationSignal();
        assert.equal(drySig.peaks, undefined);
    } finally {
        (globalThis as any).window = prevWin;
    }
});

test('Param EQ supports 6 filter curves with Q-controlled cutoff slope (6..48 dB/oct)', () => {
    assert.equal(EQ_CURVE_OPTIONS.length, 6);
    assert.equal(qToSlopeDbPerOct(0.2), 6);
    assert.equal(qToSlopeDbPerOct(12.0), 48);
    assert.ok(qToSlopeDbPerOct(2.0) > qToSlopeDbPerOct(0.5));

    // Low Cut at 1kHz evaluated at 250Hz (-2 octaves): 48 dB/oct attenuates dramatically more than 6 dB/oct
    const gentleLowCut = computeEqBandMagDb(0, 1000, 0, 0.2, 250);
    const steepLowCut = computeEqBandMagDb(0, 1000, 0, 12.0, 250);
    assert.ok(gentleLowCut < -10 && gentleLowCut > -16, `expected ~-12 dB, got ${gentleLowCut}`);
    assert.ok(steepLowCut < -60, `expected steep attenuation < -60 dB, got ${steepLowCut}`);

    // High Cut at 1kHz evaluated at 4kHz (+2 octaves)
    const steepHighCut = computeEqBandMagDb(5, 1000, 0, 12.0, 4000);
    assert.ok(steepHighCut < -60, `expected steep high-cut attenuation, got ${steepHighCut}`);

    // Notch at 1kHz attenuates strongly at 1kHz even with 0 dB gain
    const notchDip = computeEqBandMagDb(3, 1000, 0, 2.0, 1000);
    assert.ok(notchDip < -40, `expected deep notch dip, got ${notchDip}`);
});

function createMinimalMockDocument() {
    class MockClassList {
        private set = new Set<string>();
        add(...cls: string[]) { cls.forEach(c => this.set.add(c)); }
        remove(...cls: string[]) { cls.forEach(c => this.set.delete(c)); }
        toggle(c: string, force?: boolean) {
            if (force === undefined) {
                if (this.set.has(c)) { this.set.delete(c); return false; }
                this.set.add(c); return true;
            }
            if (force) this.set.add(c); else this.set.delete(c);
            return force;
        }
        contains(c: string) { return this.set.has(c); }
    }
    class MockElement {
        tagName: string;
        className = '';
        classList = new MockClassList();
        style: Record<string, string> = {};
        dataset: Record<string, string> = {};
        children: MockElement[] = [];
        hidden = false;
        disabled = false;
        title = '';
        type = '';
        textContent = '';
        private _innerHTML = '';
        listeners = new Map<string, Array<(e: any) => void>>();
        width = 320;
        height = 120;
        clientWidth = 320;
        constructor(tag: string) { this.tagName = tag.toUpperCase(); }
        get innerHTML() { return this._innerHTML; }
        set innerHTML(v: string) { this._innerHTML = v; }
        appendChild(child: MockElement) { this.children.push(child); return child; }
        append(...els: MockElement[]) { els.forEach(e => this.children.push(e)); }
        replaceChildren(...els: MockElement[]) { this.children = [...els]; }
        addEventListener(evt: string, fn: (e: any) => void) {
            const list = this.listeners.get(evt) || [];
            list.push(fn);
            this.listeners.set(evt, list);
        }
        click() {
            const list = this.listeners.get('click') || [];
            list.forEach(fn => fn({ stopPropagation() {}, preventDefault() {}, button: 0 }));
        }
        querySelector(sel: string): MockElement | null {
            const cls = sel.startsWith('.') ? sel.slice(1) : null;
            for (const c of this.children) {
                if (cls && (c.className.split(/\s+/).includes(cls) || c.classList.contains(cls))) return c;
                const found = c.querySelector(sel);
                if (found) return found;
            }
            return null;
        }
        querySelectorAll(sel: string): MockElement[] {
            const cls = sel.startsWith('.') ? sel.slice(1) : null;
            const out: MockElement[] = [];
            const walk = (el: MockElement) => {
                for (const c of el.children) {
                    if (cls && (c.className.split(/\s+/).includes(cls) || c.classList.contains(cls))) out.push(c);
                    walk(c);
                }
            };
            walk(this);
            return out;
        }
        getContext() { return null; }
        getBoundingClientRect() { return { left: 0, top: 0, width: 320, height: 120 }; }
    }
    return {
        createElement: (tag: string) => new MockElement(tag),
    };
}

test('Ableton EQ Eight band toggle & zero leaked TransportClock listeners on dynamics scope destroy', () => {
    const prevDoc = (globalThis as any).document;
    (globalThis as any).document = createMinimalMockDocument();
    try {
        const eqDef = listAddableProcessors().find(p => p.type === 'param_eq')!;
        const eqMod = eqDef.createModule('eq_ui');
        const eqHandle = createFxVisualWidget({
            module: eqMod,
            def: eqDef,
            onParamChange: (k, v) => { eqMod.params[k] = v; },
        })!;

        const root: any = eqHandle.element;
        const paramsStrip = root.querySelector('.fx-eq8-band-params');
        assert.equal(paramsStrip.hidden, true, 'Band params strip starts hidden until a band is selected');

        const bandPills = root.querySelectorAll('.fx-eq8-band-pill');
        assert.equal(bandPills.length, 4);
        bandPills[0].click();
        assert.equal(paramsStrip.hidden, false, 'Clicking band 1 reveals Freq / Gain / Q params');

        // Select Low Cut curve (value 0) -> Gain pill hides, Q pill becomes Slope (dB/oct)
        const curveBtns = root.querySelectorAll('.fx-eq8-curve-btn');
        assert.equal(curveBtns.length, 6);
        curveBtns[0].click();
        assert.equal(eqMod.params.b1_type, 0);
        const pills = paramsStrip.querySelectorAll('.fx-vis-param-pill');
        assert.equal(pills[1].hidden, true, 'Gain pill hides on Low Cut curve');
        assert.equal(pills[2].children[1].textContent, 'Slope');
        assert.ok(String(pills[2].children[2].textContent).includes('dB/oct'));

        // Clicking selected band pill again hides bottom params
        bandPills[0].click();
        assert.equal(paramsStrip.hidden, true, 'Clicking active band hides bottom params');
        eqHandle.destroy();

        // All 4 visual widgets (EQ RTA + Clipper/Compressor/Limiter scopes) must unsubscribe cleanly from TransportClock on destroy()
        const baselineListeners = ((defaultTransportClock as any).listeners as Set<unknown>).size;
        for (const procType of ['param_eq', 'clipper', 'comp', 'limiter'] as const) {
            const def = listAddableProcessors().find(p => p.type === procType)!;
            const mod = def.createModule(`${procType}_ui`);
            const handle = createFxVisualWidget({
                module: mod,
                def,
                onParamChange: (k, v) => { mod.params[k] = v; },
            })!;
            assert.equal(
                ((defaultTransportClock as any).listeners as Set<unknown>).size,
                baselineListeners + 1,
                `${procType} visual subscribes to TransportClock while mounted`
            );
            handle.destroy();
            assert.equal(
                ((defaultTransportClock as any).listeners as Set<unknown>).size,
                baselineListeners,
                `${procType} visual leaks zero listeners after destroy()`
            );
        }

        // Minimal lightweight Utility module UI: 7 channel buttons + 2 bool toggles (Ø L / Ø R) + bipolar Pan slider pill, zero TransportClock listeners
        const utilDef = listAddableProcessors().find(p => p.type === 'utility')!;
        assert.equal(utilDef.params.length, 4);
        assert.deepEqual(utilDef.defaultParams(), { mode: 0, invert_l: 0, invert_r: 0, pan: 0 });
        const utilMod = utilDef.createModule('util_1');
        const utilHandle = createFxVisualWidget({
            module: utilMod,
            def: utilDef,
            onParamChange: (k, v) => { utilMod.params[k] = v; },
        })!;
        const segBtns = utilHandle.element.querySelectorAll('.fx-vis-seg-btn');
        const toggleBtns = utilHandle.element.querySelectorAll('.fx-vis-toggle-btn');
        const panPills = utilHandle.element.querySelectorAll('.fx-vis-param-pill');
        assert.equal(segBtns.length, 7);
        assert.equal(toggleBtns.length, 2);
        assert.equal(panPills.length, 1);
        assert.equal(panPills[0].className.includes('is-bipolar'), true);
        assert.equal(panPills[0].querySelector('.fx-vis-pill-val')?.textContent, 'C');
        utilMod.params.pan = -0.5;
        utilHandle.syncFromParams();
        assert.equal(panPills[0].querySelector('.fx-vis-pill-val')?.textContent, '-0.50 L');
        utilMod.params.pan = 0.5;
        utilHandle.syncFromParams();
        assert.equal(panPills[0].querySelector('.fx-vis-pill-val')?.textContent, '+0.50 R');
        segBtns[5].click(); // Mid
        assert.equal(utilMod.params.mode, 5);
        toggleBtns[0].click(); // Ø L
        assert.equal(utilMod.params.invert_l, 1);
        assert.equal(toggleBtns[0].classList.contains('is-active'), true);
        toggleBtns[0].click();
        assert.equal(utilMod.params.invert_l, 0);
        assert.equal(((defaultTransportClock as any).listeners as Set<unknown>).size, baselineListeners);
        utilHandle.destroy();
    } finally {
        (globalThis as any).document = prevDoc;
    }
});

test('Compressor scope uses live stage input peaks on long tracks and avoids coarse DC-shelf artifacts', () => {
    // 1. sampleUnipolarIrideColumns on 732.5s track with 512 coarse peaks widens paused window & does not wrap t < 0
    const coarseCols = 512;
    const peaks = new Float32Array(coarseCols * 2);
    for (let c = 0; c < coarseCols; c++) {
        const amp = (c % 2 === 0) ? 0.25 : 0.02;
        peaks[c * 2] = -amp;
        peaks[c * 2 + 1] = amp;
    }
    const outPaused = new Float32Array(160);
    const okPaused = sampleUnipolarIrideColumns(
        { peaks, buffer: null, duration: 732.5, nodeKey: 't1', isPreFx: false },
        outPaused,
        null,
        0.85,
        1.0
    );
    assert.equal(okPaused, true);
    let minVal = Infinity;
    let maxVal = -Infinity;
    for (let i = 0; i < outPaused.length; i++) {
        if (outPaused[i] < minVal) minVal = outPaused[i];
        if (outPaused[i] > maxVal) maxVal = outPaused[i];
    }
    assert.ok(maxVal - minVal > 0.15, `Paused coarse long-track view must resolve peak variation (got ${minVal}..${maxVal})`);

    const outLiveStart = new Float32Array(160);
    sampleUnipolarIrideColumns(
        { peaks, buffer: null, duration: 732.5, nodeKey: 't1', isPreFx: false },
        outLiveStart,
        0.2, // t < 0 on left side of window must be 0, never wrapped to end of track
        0.85,
        1.0
    );
    assert.equal(outLiveStart[0], 0);

    // 2. Live Compressor visual uses stage_in_peaks via updateMeter(grDb, inPeak) and never leaks master realtimeScope
    const prevDoc = (globalThis as any).document;
    (globalThis as any).document = createMinimalMockDocument();
    const drawCalls: Array<{ text: string[]; fillRects: number; strokes: number }> = [];
    const origGetContext = (globalThis as any).document.createElement('canvas').constructor.prototype.getContext;
    (globalThis as any).document.createElement('canvas').constructor.prototype.getContext = function () {
        const snap = { text: [] as string[], fillRects: 0, strokes: 0 };
        drawCalls.push(snap);
        return {
            setTransform() {},
            fillRect() { snap.fillRects++; },
            beginPath() {},
            moveTo() {},
            lineTo() {},
            closePath() {},
            stroke() { snap.strokes++; },
            fill() {},
            rect() {},
            clip() {},
            save() {},
            restore() {},
            createLinearGradient() { return { addColorStop() {} }; },
            fillText(t: string) { snap.text.push(t); },
        };
    };

    try {
        const compDef = listAddableProcessors().find(p => p.type === 'comp')!;
        const compMod = compDef.createModule('comp_long', 'Peak Tamer', {
            params: { ...compDef.defaultParams(), threshold_db: -42 },
        });
        const trackNode: any = {
            id: 1973,
            nodeType: 'track',
            properties: { chain: [...getDefaultFxChain(), compMod] },
            realtimePeaks: peaks,
            realtimePeaksDuration: 732.5,
        };
        const compHandle = createFxVisualWidget({
            node: trackNode,
            module: compMod,
            def: compDef,
            onParamChange: (k, v) => { compMod.params[k] = v; },
        })!;

        // Simulate master realtimeScope having loud audio while track 1973 stage_in_peaks is silent (0)
        defaultTransportClock.setRealtimeScopeData(new Float32Array([0.8, -0.8, 0.8, -0.8]));
        defaultTransportClock.setBusLevels({ '9999': 0.8 }, { '9999': 0.8 });
        compHandle.updateMeter(0, 0);
        defaultTransportClock.update(10.0, 732.5, true);

        const lastSilentDraw = drawCalls[drawCalls.length - 1];
        assert.ok(lastSilentDraw, 'draw should have executed on clock update');
        assert.ok(!lastSilentDraw.text.some(t => t.startsWith('GR ')), 'Silent track must not display GR');

        // Unpack helper handles both { meters, inPeaks } and legacy flat format
        const unpacked = readStageMeterDetail(
            { meters: { '1973': { 0: -3.4 } }, inPeaks: { '1973': { 0: 0.12 } } },
            1973,
            0
        );
        assert.deepEqual(unpacked, { meterValue: -3.4, inputPeak: 0.12 });
        const legacyUnpacked = readStageMeterDetail({ '1973': { 0: -2.1 } }, 1973, 0);
        assert.deepEqual(legacyUnpacked, { meterValue: -2.1, inputPeak: undefined });

        compHandle.destroy();
    } finally {
        defaultTransportClock.update(0, 0, false);
        defaultTransportClock.setRealtimeScopeData(null);
        (globalThis as any).document.createElement('canvas').constructor.prototype.getContext = origGetContext;
        (globalThis as any).document = prevDoc;
    }
});

test('Noise Gate visual scope mounts, formats Inf labels, and toggles Delta cleanly', () => {
    const prevDoc = (globalThis as any).document;
    const mockDoc = createMinimalMockDocument();
    const origGetContext = mockDoc.createElement('canvas').constructor.prototype.getContext;
    const drawCalls: Array<{ text: string[] }> = [];
    mockDoc.createElement('canvas').constructor.prototype.getContext = function () {
        const snap = { text: [] as string[] };
        drawCalls.push(snap);
        return {
            setTransform() {},
            fillRect() {},
            beginPath() {},
            moveTo() {},
            lineTo() {},
            closePath() {},
            stroke() {},
            fill() {},
            rect() {},
            clip() {},
            save() {},
            restore() {},
            createLinearGradient() { return { addColorStop() {} }; },
            fillText(t: string) { snap.text.push(t); },
        };
    };
    (globalThis as any).document = mockDoc;

    try {
        const ngDef = listAddableProcessors().find(p => p.type === 'noise_gate')!;
        assert.equal(ngDef.engineId, 7);
        assert.equal(ngDef.params.length, 9);
        assert.equal(ngDef.defaultParams().floor_db, 0);

        const ngMod = ngDef.createModule('ng_1', 'Noise Gate', {
            params: { ...ngDef.defaultParams(), ratio: 20, floor_db: -96 },
        });
        const handle = createFxVisualWidget({
            module: ngMod,
            def: ngDef,
            onParamChange: (k, v) => { ngMod.params[k] = v; },
        })!;
        assert.ok(handle, 'Noise Gate visual widget should mount');

        const pillTexts = handle.element.querySelectorAll('.fx-vis-pill-val').map((el: any) => el.textContent);
        assert.ok(pillTexts.includes('∞:1'), `expected ∞:1 ratio label, got ${JSON.stringify(pillTexts)}`);
        assert.ok(pillTexts.includes('-∞ dB'), `expected -∞ dB floor label, got ${JSON.stringify(pillTexts)}`);

        const deltaBtn = handle.element.querySelector('.fx-vis-toggle-btn')!;
        assert.ok(deltaBtn, 'Delta toggle button should exist');
        assert.equal(deltaBtn.classList.contains('is-active'), false);
        deltaBtn.click();
        assert.equal(ngMod.params.delta, 1);
        assert.equal(deltaBtn.classList.contains('is-active'), true);

        const lastDraw = drawCalls[drawCalls.length - 1];
        assert.ok(lastDraw.text.some(t => t.startsWith('THR ')), 'expected THR HUD readout');

        handle.destroy();
    } finally {
        mockDoc.createElement('canvas').constructor.prototype.getContext = origGetContext;
        (globalThis as any).document = prevDoc;
    }
});

test('Convolver starts empty, triggers structure sig changes only on ir_id, and mounts visual widget cleanly', () => {
    const convDef = listAddableProcessors().find(p => p.type === 'convolver')!;
    assert.equal(convDef.engineId, 8);
    assert.equal(convDef.params.length, 7);
    assert.deepEqual(convDef.defaultParams(), {
        ir_id: '',
        mix: 35,
        predelay_ms: 0,
        low_cut_hz: 20,
        high_cut_hz: 20000,
        width: 100,
        output_db: 0,
        auto_gain: 1,
    });

    const convMod = convDef.createModule('conv_1');
    const chainA = [...getDefaultFxChain(0)];
    chainA.splice(1, 0, convMod);
    const sigEmpty = getChainStructureSignature(chainA);

    // Changing real-time numeric parameter keeps structure signature identical (no plan reload)
    convMod.params.mix = 80;
    convMod.params.predelay_ms = 25;
    assert.equal(getChainStructureSignature(chainA), sigEmpty);

    // Changing ir_id changes structure signature so plan reloads new IR cleanly
    convMod.params.ir_id = 'default:reverb/small_room.wav';
    const sigLoaded = getChainStructureSignature(chainA);
    assert.notEqual(sigLoaded, sigEmpty);
    assert.equal(sigLoaded, '0:convolver:conv_1:default:reverb/small_room.wav');

    const prevDoc = (globalThis as any).document;
    class MockEl {
        tagName: string;
        className = '';
        textContent = '';
        value = '';
        title = '';
        disabled = false;
        hidden = false;
        width = 0;
        height = 0;
        clientWidth = 320;
        clientHeight = 112;
        style: Record<string, string> = {};
        children: MockEl[] = [];
        listeners = new Map<string, Array<(e?: any) => void>>();
        classList = {
            _set: new Set<string>(),
            add: (...c: string[]) => c.forEach(k => this.classList._set.add(k)),
            remove: (...c: string[]) => c.forEach(k => this.classList._set.delete(k)),
            toggle: (c: string, force?: boolean) => {
                const next = force !== undefined ? force : !this.classList._set.has(c);
                if (next) this.classList._set.add(c);
                else this.classList._set.delete(c);
                return next;
            },
            contains: (c: string) => this.classList._set.has(c),
        };
        constructor(tag: string) { this.tagName = tag.toUpperCase(); }
        append(...els: any[]) { els.forEach(e => { if (e) this.children.push(e); }); }
        appendChild(e: any) { this.children.push(e); return e; }
        replaceChildren(...els: any[]) { this.children = [...els]; }
        addEventListener(ev: string, fn: (e?: any) => void) {
            if (!this.listeners.has(ev)) this.listeners.set(ev, []);
            this.listeners.get(ev)!.push(fn);
        }
        click() {
            (this.listeners.get('click') || []).forEach(fn => fn({ stopPropagation() {}, preventDefault() {} }));
        }
        querySelector(sel: string): MockEl | null {
            const cls = sel.startsWith('.') ? sel.slice(1) : '';
            if (cls && (this.className.split(/\s+/).includes(cls) || this.classList.contains(cls))) return this;
            for (const c of this.children) {
                const found = c.querySelector(sel);
                if (found) return found;
            }
            return null;
        }
        getContext() { return null; }
    }
    (globalThis as any).document = { createElement: (t: string) => new MockEl(t) };

    try {
        const handle = createFxVisualWidget({
            module: convMod,
            def: convDef,
            onParamChange: (k, v) => { convMod.params[k] = v; },
        })!;
        assert.ok(handle, 'Convolver visual widget should mount');
        assert.ok(handle.element.querySelector('.fx-conv-select'), 'IR select dropdown should exist');
        const modeBtn = handle.element.querySelector('.fx-conv-mode-btn')!;
        assert.equal(modeBtn.textContent, 'WAV');
        modeBtn.click();
        assert.equal(modeBtn.textContent, 'SPEC');
        handle.destroy();
    } finally {
        (globalThis as any).document = prevDoc;
    }
});
