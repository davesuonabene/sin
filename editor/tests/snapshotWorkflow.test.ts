import assert from 'node:assert/strict';
import test from 'node:test';
import {
    SNAPSHOT_FORMAT,
    applySnapshot,
    type SinSnapshot,
} from '../../ermes/ts/snapshot.ts';
import { SnapshotController } from '../src/state/SnapshotController.ts';

function makeLiveFixture() {
    const baseGraph = {
        format: 'sin-graph',
        version: 1,
        settings: { bpm: 120, total_bars: 'auto', key: 'C' },
        output: 'master',
        nodes: [
            {
                id: 'src-1880',
                type: 'sample',
                name: 'Kick',
                properties: {
                    node_name: 'Kick',
                    filepath: 'stems/kick.wav',
                    duration_seconds: 1000,
                    crop_start: 0,
                    crop_end: 1,
                },
            },
            {
                id: 'ch-1880',
                type: 'track',
                name: 'Kick',
                properties: {
                    node_name: 'Kick',
                    chain: [
                        { id: 'pre', type: 'gain', name: 'Pre-Gain', enabled: true, fixed: true, params: { gain: 1.0, gain_db: 0.0 } },
                        { id: 'eq_1880', type: 'param_eq', name: 'Clean-up EQ', enabled: true, params: { b1_freq: 32, b2_gain: -3.0, b3_gain: 1.5 } },
                        { id: 'comp_1880', type: 'comp', name: 'Compressor', enabled: true, params: { threshold_db: -20.0, ratio: 3.5 } },
                        { id: 'fader', type: 'gain', name: 'Fader', enabled: true, params: { gain: 1.0 } },
                        { id: 'mute', type: 'gain', name: 'Mute', enabled: false, params: { gain: 0.0 } },
                    ],
                },
            },
            {
                id: 'master',
                type: 'track',
                role: 'master',
                name: 'Master Output',
                properties: {
                    node_name: 'Master Output',
                    chain: [
                        { id: 'master_limiter', type: 'limiter', name: 'Limiter', enabled: true, params: { ceiling_db: -0.3 } },
                    ],
                },
            },
        ],
        connections: [
            { from: 'src-1880', to: 'ch-1880', type: 'audio' },
            { from: 'ch-1880', to: 'master', type: 'audio' },
        ],
    };

    const snapshots: SinSnapshot[] = [
        {
            format: SNAPSHOT_FORMAT,
            version: 1,
            id: 'song-01',
            label: 'Song 01',
            root: 'master',
            overrides: {
                'src-1880': { crop_start: 0.1, crop_end: 0.2 },
                'ch-1880': { 'chain.eq_1880.params.b2_gain': -5.5 },
            },
            meta: { source_engine: 'sin_timeline', start_sec: 100, end_sec: 200, duration_sec: 100 },
        },
        {
            format: SNAPSHOT_FORMAT,
            version: 1,
            id: 'song-02',
            label: 'Song 02',
            root: 'master',
            overrides: {
                'src-1880': { crop_start: 0.3, crop_end: 0.45 },
            },
            meta: { source_engine: 'sin_timeline', start_sec: 300, end_sec: 450, duration_sec: 150 },
        },
    ];

    const liteGraph = {
        _nodes: [
            {
                id: 1,
                type: 'Audio/Sample',
                title: 'Kick',
                pos: [100, 100],
                properties: {
                    canonical_id: 'src-1880',
                    node_type: 'sample',
                    node_name: 'Kick',
                    filepath: '/abs/stems/kick.wav',
                    duration_seconds: 1000,
                    crop_start: 0,
                    crop_end: 1,
                    active_slot: 0,
                    slots: [{ filepath: '/abs/stems/kick.wav', crop_start: 0, crop_end: 1 }],
                },
            },
            {
                id: 2,
                type: 'Audio/Track',
                title: 'Kick',
                pos: [350, 100],
                properties: {
                    canonical_id: 'ch-1880',
                    node_type: 'track',
                    node_name: 'Kick',
                    chain: JSON.parse(JSON.stringify(baseGraph.nodes[1].properties.chain)),
                },
            },
            {
                id: 3,
                type: 'Audio/Track',
                title: 'Master Output',
                pos: [600, 100],
                properties: {
                    canonical_id: 'master',
                    node_type: 'track',
                    role: 'master',
                    node_name: 'Master Output',
                    chain: JSON.parse(JSON.stringify(baseGraph.nodes[2].properties.chain)),
                },
            },
        ],
        links: {
            1: { origin_id: 1, target_id: 2 },
            2: { origin_id: 2, target_id: 3 },
        },
        extra: { global_parameters: { bpm: 120, total_bars: -1, key: 'C' }, main_preview: { node_id: 3 } },
    };

    const gaiaSession = {
        project_id: 1918,
        title: '2026-10-22 20-42',
        project_root: '/abs',
        layers: [{ item_id: 1880, src_node_id: 'src-1880', duration_seconds: 1000, sample_rate: 48000 }],
        session_data: {
            graph: baseGraph,
            workspace: null,
            snapshots,
            active_snapshot_id: null,
        },
    };

    return { liteGraph, gaiaSession };
}

test('Base edits propagate to non-overridden snapshots without clobbering customized snapshot deltas', () => {
    const { liteGraph, gaiaSession } = makeLiveFixture();
    const ctrl = new SnapshotController({ getGraph: () => liteGraph });
    ctrl.loadGaiaSession(gaiaSession, liteGraph);

    // Edit BOTH b1_freq (not overridden anywhere) AND b2_gain (overridden ONLY in song-01) in Base mode
    const chNode = liteGraph._nodes[1];
    const eq = chNode.properties.chain.find((m: any) => m.id === 'eq_1880');
    eq.params.b1_freq = 48;
    eq.params.b2_gain = -1.5;
    ctrl.onLiteGraphNodePropertyChanged(chNode, 'chain');

    assert.equal(ctrl.isDirty(), true);

    // Switch to song-01: b1_freq MUST inherit Base (48), b2_gain MUST keep song-01's custom delta (-5.5)!
    ctrl.selectSnapshot('song-01');
    const eqS1 = chNode.properties.chain.find((m: any) => m.id === 'eq_1880');
    assert.equal(eqS1.params.b1_freq, 48);
    assert.equal(eqS1.params.b2_gain, -5.5);
    // SampleNode should also be cropped to song-01's range
    assert.equal(liteGraph._nodes[0].properties.crop_start, 0.1);
    assert.equal(liteGraph._nodes[0].properties.crop_end, 0.2);

    // Switch to song-02: neither b1_freq nor b2_gain was customized, so BOTH inherit the new Base values!
    ctrl.selectSnapshot('song-02');
    const eqS2 = chNode.properties.chain.find((m: any) => m.id === 'eq_1880');
    assert.equal(eqS2.params.b1_freq, 48);
    assert.equal(eqS2.params.b2_gain, -1.5);
    assert.equal(liteGraph._nodes[0].properties.crop_start, 0.3);
    assert.equal(liteGraph._nodes[0].properties.crop_end, 0.45);
});

test('Snapshot edits write only deltas without mutating Base and auto-prune when matching Base', () => {
    const { liteGraph, gaiaSession } = makeLiveFixture();
    const ctrl = new SnapshotController({ getGraph: () => liteGraph });
    ctrl.loadGaiaSession(gaiaSession, liteGraph);

    ctrl.selectSnapshot('song-02');
    const chNode = liteGraph._nodes[1];
    const comp = chNode.properties.chain.find((m: any) => m.id === 'comp_1880');
    comp.params.threshold_db = -14.0;
    ctrl.onLiteGraphNodePropertyChanged(chNode, 'chain');

    // Delta recorded in song-02, Base untouched
    const info = ctrl.getParamDeltaInfo(chNode, 'chain.comp_1880.threshold_db');
    assert.equal(info.isOverridden, true);
    assert.equal(info.baseValue, -20.0);
    assert.equal(info.currentValue, -14.0);

    // Setting back to Base value (-20.0) auto-prunes the override
    comp.params.threshold_db = -20.0;
    ctrl.onLiteGraphNodePropertyChanged(chNode, 'chain');
    const infoAfter = ctrl.getParamDeltaInfo(chNode, 'chain.comp_1880.threshold_db');
    assert.equal(infoAfter.isOverridden, false);
});

test('Adding an FX module while in a Snapshot inserts it into Base bypassed and enables it only in that Snapshot', () => {
    const { liteGraph, gaiaSession } = makeLiveFixture();
    const ctrl = new SnapshotController({ getGraph: () => liteGraph });
    ctrl.loadGaiaSession(gaiaSession, liteGraph);

    ctrl.selectSnapshot('song-01');
    const chNode = liteGraph._nodes[1];
    const satMod = { id: 'sat_abc', type: 'saturator', name: 'Saturator', enabled: true, params: { drive_db: 4.0 } };
    chNode.properties.chain.splice(3, 0, satMod);
    ctrl.onLiteGraphNodePropertyChanged(chNode, 'chain');

    // Base has sat_abc bypassed (enabled: false)
    const baseCh = ctrl.getBaseGraph().nodes.find((n: any) => n.id === 'ch-1880');
    const baseSat = baseCh.properties.chain.find((m: any) => m.id === 'sat_abc');
    assert.ok(baseSat, 'New FX module must exist in Base shared topology');
    assert.equal(baseSat.enabled, false);

    // Active song-01 has sat_abc enabled via delta
    const bypassDelta = ctrl.getModuleBypassDeltaInfo(chNode, 'sat_abc');
    assert.equal(bypassDelta.isOverridden, true);
    assert.equal(bypassDelta.currentValue, true);

    // Switching to song-02 inherits Base (enabled: false)
    ctrl.selectSnapshot('song-02');
    const s2Sat = chNode.properties.chain.find((m: any) => m.id === 'sat_abc');
    assert.equal(s2Sat.enabled, false);

    // Switching back to song-01 restores enabled: true
    ctrl.selectSnapshot('song-01');
    const s1Sat = chNode.properties.chain.find((m: any) => m.id === 'sat_abc');
    assert.equal(s1Sat.enabled, true);
});

test('Promote to Base, Revert to Base, and full Revert work cleanly without affecting distinct overrides', () => {
    const { liteGraph, gaiaSession } = makeLiveFixture();
    // Give song-02 its own distinct b2_gain override (-8.0)
    gaiaSession.session_data.snapshots[1].overrides['ch-1880'] = { 'chain.eq_1880.params.b2_gain': -8.0 };

    const ctrl = new SnapshotController({ getGraph: () => liteGraph });
    ctrl.loadGaiaSession(gaiaSession, liteGraph);

    // Promote song-01's b2_gain (-5.5) to Base
    ctrl.selectSnapshot('song-01');
    assert.equal(ctrl.promoteOverride('ch-1880', 'chain.eq_1880.params.b2_gain'), true);

    const baseResolved = applySnapshot(ctrl.getBaseGraph(), null);
    const baseEq = baseResolved.nodes.find((n: any) => n.id === 'ch-1880').properties.chain.find((m: any) => m.id === 'eq_1880');
    assert.equal(baseEq.params.b2_gain, -5.5);
    // song-01 delta is cleared since it now matches Base
    assert.equal(ctrl.getParamDeltaInfo(liteGraph._nodes[1], 'chain.eq_1880.b2_gain').isOverridden, false);
    // song-02 kept its distinct custom override (-8.0)!
    ctrl.selectSnapshot('song-02');
    const s2Eq = liteGraph._nodes[1].properties.chain.find((m: any) => m.id === 'eq_1880');
    assert.equal(s2Eq.params.b2_gain, -8.0);

    // Revert song-02's override -> immediately inherits Base (-5.5)
    assert.equal(ctrl.revertOverride('ch-1880', 'chain.eq_1880.params.b2_gain'), true);
    assert.equal(liteGraph._nodes[1].properties.chain.find((m: any) => m.id === 'eq_1880').params.b2_gain, -5.5);

    // Full Revert restores original saved baseline (-3.0 Base, -5.5 song-01, -8.0 song-02) and clears dirty
    assert.equal(ctrl.revert(), true);
    assert.equal(ctrl.isDirty(), false);
    assert.equal(ctrl.getActiveSnapshotId(), null);
    assert.equal(liteGraph._nodes[1].properties.chain.find((m: any) => m.id === 'eq_1880').params.b2_gain, -3.0);
});

test('Concurrent save() preserves mid-flight edits and queues follow-up saves cleanly', async () => {
    const { liteGraph, gaiaSession } = makeLiveFixture();
    let resolveFirst!: () => void;
    const savedPayloads: any[] = [];
    const origFetch = globalThis.fetch;
    globalThis.fetch = (async (_url: any, init?: any) => {
        const body = JSON.parse(String(init?.body || '{}'));
        savedPayloads.push(body.data);
        if (savedPayloads.length === 1) {
            await new Promise<void>((r) => { resolveFirst = r; });
        }
        return { ok: true, status: 200, json: async () => ({ ok: true }) } as any;
    }) as typeof fetch;

    try {
        const ctrl = new SnapshotController({ getGraph: () => liteGraph });
        ctrl.loadGaiaSession(gaiaSession, liteGraph);

        // Edit 1 on Base (-4.5 dB) -> start save #1 (in-flight)
        const chNode = liteGraph._nodes[1];
        chNode.properties.chain[1].params.b2_gain = -4.5;
        ctrl.onLiteGraphNodePropertyChanged(chNode, 'chain');
        assert.equal(ctrl.isDirty(), true);

        const save1 = ctrl.save();
        assert.equal(savedPayloads.length, 1);

        // Edit 2 arrives while save #1 is still in-flight (-7.0 dB)
        chNode.properties.chain[1].params.b2_gain = -7.0;
        ctrl.onLiteGraphNodePropertyChanged(chNode, 'chain');

        // Concurrent save #2 is queued behind save #1 rather than silently dropped
        const save2 = ctrl.save();
        resolveFirst();
        const [ok1, ok2] = await Promise.all([save1, save2]);
        assert.equal(ok1, true);
        assert.equal(ok2, true);
        assert.equal(savedPayloads.length, 2);
        assert.equal(savedPayloads[0].graph.nodes[1].properties.chain[1].params.b2_gain, -4.5);
        assert.equal(savedPayloads[1].graph.nodes[1].properties.chain[1].params.b2_gain, -7.0);
        assert.equal(ctrl.isDirty(), false);
    } finally {
        globalThis.fetch = origFetch;
    }
});
