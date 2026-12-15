import assert from 'node:assert/strict';
import test from 'node:test';
import { HistoryManager, type HistoryStatePayload } from '../src/state/HistoryManager.ts';
import { SnapshotController } from '../src/state/SnapshotController.ts';

function makeState(gainDb: number, nodeCount: number = 1, activeSnap: string | null = null): HistoryStatePayload {
    return {
        liteGraph: {
            nodes: Array.from({ length: nodeCount }, (_, idx) => ({
                id: idx + 1,
                type: 'Audio/Track',
                properties: { gain_db: gainDb },
            })),
            links: [],
            extra: { global_parameters: { bpm: 120, total_bars: 4, key: 'C' } },
        },
        snapshotState: {
            baseGraph: {
                format: 'sin-graph',
                version: 1,
                settings: { bpm: 120, total_bars: 4, key: 'C' },
                output: 'master',
                nodes: [
                    {
                        id: 'n-1',
                        type: 'track',
                        properties: {
                            chain: [{ id: 'pre', type: 'gain', enabled: true, params: { gain_db: gainDb } }],
                        },
                    },
                ],
                connections: [],
            },
            snapshots: [],
            activeSnapshotId: activeSnap,
        },
    };
}

test('HistoryManager supports linear Undo/Redo, redo truncation, and jumpToStep', () => {
    let nowMs = 1_700_000_000_000;
    const hm = new HistoryManager({ now: () => nowMs });
    hm.reset(makeState(0), null, 'Opened');

    assert.equal(hm.canUndo(), false);
    assert.equal(hm.canRedo(), false);

    nowMs += 1000;
    assert.equal(hm.recordEdit({ label: 'Gain → -3 dB', category: 'param' }, makeState(-3)), true);
    nowMs += 1000;
    assert.equal(hm.recordEdit({ label: 'Add Sample', category: 'topology' }, makeState(-3, 2)), true);

    assert.equal(hm.canUndo(), true);
    assert.equal(hm.getState().undoLabel, 'Add Sample');

    // Undo back to -3 dB
    const u1 = hm.undo();
    assert.ok(u1);
    assert.equal(u1.undoneLabel, 'Add Sample');
    assert.equal(u1.state.liteGraph.nodes.length, 1);
    assert.equal(hm.canRedo(), true);
    assert.equal(hm.getState().redoLabel, 'Add Sample');

    // Redo back to 2 nodes
    const r1 = hm.redo();
    assert.ok(r1);
    assert.equal(r1.redoneLabel, 'Add Sample');
    assert.equal(r1.state.liteGraph.nodes.length, 2);

    // Undo once then record a new edit -> truncates redo branch
    hm.undo();
    nowMs += 1000;
    hm.recordEdit({ label: 'Gain → -6 dB', category: 'param' }, makeState(-6));
    assert.equal(hm.canRedo(), false);
    assert.equal(hm.getState().stepCount, 3);

    // Jump directly to baseline (index 0)
    const jumped = hm.jumpToStep(0);
    assert.ok(jumped);
    assert.equal(jumped.state.liteGraph.nodes[0].properties.gain_db, 0);
    assert.equal(hm.canUndo(), false);
    assert.equal(hm.canRedo(), true);
});

test('HistoryManager coalesces rapid slider drags and ignores no-ops', () => {
    let nowMs = 1_700_000_000_000;
    const hm = new HistoryManager({ coalesceWindowMs: 650, now: () => nowMs });
    hm.reset(makeState(0), null, 'Opened');

    // No-op identical state must be ignored
    assert.equal(hm.recordEdit({ label: 'Noop', category: 'param' }, makeState(0)), false);
    assert.equal(hm.canUndo(), false);

    // Continuous slider drag within 650 ms coalesces into 1 undo step and 1 edit log row
    nowMs += 1000;
    hm.recordEdit({ label: 'Pre-Gain → -1 dB', category: 'param', coalesceKey: 'prop:1:gain' }, makeState(-1));
    nowMs += 100;
    hm.recordEdit({ label: 'Pre-Gain → -2 dB', category: 'param', coalesceKey: 'prop:1:gain' }, makeState(-2));
    nowMs += 100;
    hm.recordEdit({ label: 'Pre-Gain → -5 dB', category: 'param', coalesceKey: 'prop:1:gain' }, makeState(-5));

    assert.equal(hm.getState().stepCount, 2);
    assert.equal(hm.getState().persisted.recent_edits.length, 1);
    assert.equal(hm.getState().persisted.recent_edits[0].label, 'Pre-Gain → -5 dB');

    // Pointer release breaks coalesce window -> next drag creates a distinct undo step
    hm.breakCoalesce();
    nowMs += 50;
    hm.recordEdit({ label: 'Pre-Gain → -8 dB', category: 'param', coalesceKey: 'prop:1:gain' }, makeState(-8));
    assert.equal(hm.getState().stepCount, 3);
    assert.equal(hm.getState().persisted.recent_edits.length, 2);

    const undone = hm.undo();
    assert.equal(undone?.state.liteGraph.nodes[0].properties.gain_db, -5);
});

test('HistoryManager bounds recent_edits (50) and save_log (30) to avoid file bloat', () => {
    let nowMs = 1_700_000_000_000;
    const hm = new HistoryManager({ maxSteps: 20, maxRecentEdits: 50, maxSaveLog: 30, now: () => nowMs });
    hm.reset(makeState(0), null, 'Opened');

    for (let i = 1; i <= 75; i++) {
        nowMs += 1000;
        hm.recordEdit({ label: `Edit ${i}`, category: 'param' }, makeState(i));
        if (i % 2 === 0) {
            nowMs += 100;
            hm.markSaved('sin');
        }
    }

    const st = hm.getState();
    assert.equal(st.stepCount, 21); // 20 undo transitions + baseline
    assert.equal(st.persisted.recent_edits.length, 50);
    assert.equal(st.persisted.save_log.length, 30);
    assert.equal(st.persisted.recent_edits[49].label, 'Edit 75');
    assert.ok(st.lastEditedAt);
    assert.ok(st.lastSavedAt);
});

test('SnapshotController restoreHistoryState recalculates dirty flag accurately on Ctrl+Z back to baseline', () => {
    const liteGraph: any = {
        _nodes: [
            {
                id: 1,
                type: 'Audio/Track',
                title: 'Kick',
                pos: [100, 100],
                properties: {
                    canonical_id: 'n-1',
                    node_type: 'track',
                    node_name: 'Kick',
                    chain: [{ id: 'pre', type: 'gain', enabled: true, params: { gain: 1, gain_db: 0 } }],
                },
            },
        ],
        links: {},
        extra: { global_parameters: { bpm: 120, total_bars: 4, key: 'C' } },
    };
    const gaiaSession: any = {
        project_id: 1,
        title: 'Undo Test',
        session_data: {
            graph: {
                format: 'sin-graph',
                version: 1,
                settings: { bpm: 120, total_bars: 4, key: 'C' },
                output: 'n-1',
                nodes: [
                    {
                        id: 'n-1',
                        type: 'track',
                        name: 'Kick',
                        position: [100, 100],
                        properties: {
                            node_name: 'Kick',
                            chain: [{ id: 'pre', type: 'gain', enabled: true, params: { gain: 1, gain_db: 0 } }],
                        },
                    },
                ],
                connections: [],
            },
            snapshots: [],
            active_snapshot_id: null,
        },
    };

    const ctrl = new SnapshotController({ getGraph: () => liteGraph });
    ctrl.loadGaiaSession(gaiaSession, liteGraph);
    const hm = new HistoryManager();
    hm.reset({ liteGraph: JSON.parse(JSON.stringify(liteGraph)), snapshotState: ctrl.exportHistoryState() }, null, 'Opened');

    // Mutate gain
    liteGraph._nodes[0].properties.chain[0].params.gain_db = -4;
    ctrl.onLiteGraphNodePropertyChanged(liteGraph._nodes[0], 'chain');
    assert.equal(ctrl.isDirty(), true);
    hm.recordEdit({ label: 'Kick · Pre-Gain → -4', category: 'fx' }, {
        liteGraph: JSON.parse(JSON.stringify(liteGraph)),
        snapshotState: ctrl.exportHistoryState(),
    });

    // Undo restores baseline and clears dirty flag
    const undone = hm.undo();
    assert.ok(undone);
    ctrl.restoreHistoryState(undone.state.snapshotState, liteGraph);
    assert.equal(ctrl.isDirty(), false);
    assert.equal(liteGraph._nodes[0].properties.chain[0].params.gain_db, 0);
});

test('Transactional node removal keeps node and its links together so single Ctrl+Z restores connections', () => {
    const connectedState: HistoryStatePayload = {
        liteGraph: {
            nodes: [
                { id: 1, type: 'Audio/Sample', outputs: [{ name: 'Output', type: 'audio', links: [10] }], properties: {} },
                { id: 2, type: 'Audio/Track', inputs: [{ name: 'Input', type: 'audio', link: 10 }, { name: 'Input', type: 'audio', link: null }], outputs: [{ name: 'Output', type: 'audio', links: [11] }], properties: {} },
                { id: 3, type: 'Audio/Track', inputs: [{ name: 'Input', type: 'audio', link: 11 }, { name: 'Input', type: 'audio', link: null }], properties: {} },
            ],
            links: [
                [10, 1, 0, 2, 0, 'audio'],
                [11, 2, 0, 3, 0, 'audio'],
            ],
            extra: { global_parameters: { bpm: 120, total_bars: 4, key: 'C' } },
        },
        snapshotState: makeState(0, 3).snapshotState,
    };

    const disconnectedAfterRemove: HistoryStatePayload = {
        liteGraph: {
            nodes: [
                { id: 1, type: 'Audio/Sample', outputs: [{ name: 'Output', type: 'audio', links: [] }], properties: {} },
                { id: 3, type: 'Audio/Track', inputs: [{ name: 'Input', type: 'audio', link: null }], properties: {} },
            ],
            links: [],
            extra: { global_parameters: { bpm: 120, total_bars: 4, key: 'C' } },
        },
        snapshotState: makeState(0, 2).snapshotState,
    };

    const hm = new HistoryManager();
    hm.reset(connectedState, null, 'Opened');

    // Simulate atomic transaction: intermediate disconnect events suppressed, only final post-remove state recorded
    let txDepth = 1;
    const tryRecord = (label: string, payload: HistoryStatePayload) => {
        if (txDepth > 0) return false;
        return hm.recordEdit({ label, category: 'topology' }, payload);
    };
    assert.equal(tryRecord('Update connections', makeState(0, 3)), false);
    txDepth = 0;
    assert.equal(tryRecord('Remove Track 2', disconnectedAfterRemove), true);
    assert.equal(hm.getState().stepCount, 2);

    const undone = hm.undo();
    assert.ok(undone);
    assert.equal(undone.undoneLabel, 'Remove Track 2');
    assert.equal(undone.state.liteGraph.nodes.length, 3);
    assert.deepEqual(undone.state.liteGraph.links, [
        [10, 1, 0, 2, 0, 'audio'],
        [11, 2, 0, 3, 0, 'audio'],
    ]);
    assert.equal(undone.state.liteGraph.nodes[1].inputs[0].link, 10);
    assert.deepEqual(undone.state.liteGraph.nodes[1].outputs[0].links, [11]);
});

