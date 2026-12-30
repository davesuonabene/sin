import test from 'node:test';
import assert from 'node:assert/strict';

import { SampleNode } from '../src/nodes/SampleNode.ts';
import { SequenceNode } from '../src/nodes/SequenceNode.ts';
import { AssetFilterNode } from '../src/nodes/AssetFilterNode.ts';
import {
    getPoolPermutationOrder,
    isCalculatedPoolQuery,
    isFieldOperatorExpression,
    isExternalPoolItem,
    isInlinePoolItem,
} from '../../ermes/ts/slotLanguage.ts';
import {
    refreshArmedSeeds,
    setGlobalSeed,
    setGlobalSeedLocked,
} from '../../ermes/ts/randomResolver.ts';
import { permutePoolItems, populateOwnerSlotsFromPool, resolveAssetFilterNode, resolveAssignedAssetFilters } from '../../ermes/ts/assetResolver.ts';
import { serializeNodeSubtree } from '../../ermes/ts/serializer.ts';
import { SNAPSHOT_FORMAT } from '../../ermes/ts/snapshot.ts';
import { SnapshotController } from '../src/state/SnapshotController.ts';

test('SampleNode and SequenceNode expose dedicated POOL tab in panel schema and tabs list', () => {
    const sample = new SampleNode();
    const seq = new SequenceNode();

    assert.ok(sample.propertiesTabs.includes('POOL'));
    assert.ok(seq.propertiesTabs.includes('POOL'));

    const samplePoolTab = sample.getPanelSchema().tabs.find(t => t.id === 'POOL');
    const seqPoolTab = seq.getPanelSchema().tabs.find(t => t.id === 'POOL');
    assert.ok(samplePoolTab, 'SampleNode schema should define a POOL tab');
    assert.ok(seqPoolTab, 'SequenceNode schema should define a POOL tab');
    assert.equal(samplePoolTab?.sections[0]?.type, 'pool_editor');
    assert.equal(seqPoolTab?.sections[0]?.type, 'pool_editor');
});

test('SampleNode auto-creates pool on single and multi-slot drops, calls by string name, and disambiguates duplicate basenames', async () => {
    const sample = new SampleNode();
    sample.id = 101;

    await sample.loadDroppedItemsIntoSlots([
        { id: 10, name: 'kick.wav', filepath: '/vault/kit_a/kick.wav', bpm: 120 },
    ]);

    assert.equal(sample.getPoolItems().length, 1);
    assert.equal(sample.properties.pool_query, 'kick.wav');
    assert.equal(isCalculatedPoolQuery(sample.properties.pool_query, sample.getPoolItems()), false);
    assert.equal(sample.findPoolItemRunIndex({ filepath: '/vault/kit_a/kick.wav', id: 10 }), 0);

    // Dropping a second file with the same basename from another folder disambiguates its callable name
    await sample.loadDroppedItemsIntoSlots([
        { id: 11, name: 'kick.wav', filepath: '/vault/kit_b/kick.wav', bpm: 128 },
    ], 'plus');

    const poolItems = sample.getPoolItems();
    assert.equal(poolItems.length, 2);
    assert.equal(poolItems[0].name, 'kick.wav');
    assert.equal(poolItems[1].name, 'kick (2).wav');
    assert.equal(sample.getSlots().length, 2);
    assert.equal(sample.getSlots()[0].pool_query, 'kick.wav');
    assert.equal(sample.getSlots()[1].pool_query, 'kick (2).wav');

    // Direct string call to the disambiguated name with spaces is NOT calculated (not blue)
    assert.equal(isCalculatedPoolQuery('kick (2).wav', poolItems), false);
    assert.equal(isFieldOperatorExpression('kick (2).wav', poolItems), false);

    sample.selectSlot(0);
    const matched = sample.applyPoolQuery('kick (2).wav');
    assert.equal(matched, true);
    assert.equal(sample.properties.filepath, '/vault/kit_b/kick.wav');
    assert.equal(sample.properties.pool_query, 'kick (2).wav');
});

test('Calculated pool queries (indices and operators) propagate across global_seed while direct string names stay pinned', async () => {
    const pool = new AssetFilterNode();
    pool.id = 202;

    const sample = new SampleNode();
    sample.id = 201;
    sample.properties.asset_modifier_id = pool.id;
    pool.properties.parentId = sample.id;

    const mockGraph: any = {
        extra: { global_seed: 0, global_seed_locked: false },
        _nodes: [sample, pool],
        links: {},
        getNodeById: (id: number) => [sample, pool].find(n => n.id === id) || null,
        sendActionToCanvas: () => {},
    };
    sample.graph = mockGraph;
    pool.graph = mockGraph;

    await sample.loadDroppedItemsIntoSlots([
        { id: 1, name: 'Kick 01.wav', filepath: '/vault/Kick 01.wav' },
        { id: 2, name: 'Snare 02.wav', filepath: '/vault/Snare 02.wav' },
        { id: 3, name: 'Hat 03.wav', filepath: '/vault/Hat 03.wav' },
    ], 'plus');

    const poolItems = sample.getPoolItems();
    assert.equal(poolItems.length, 3);

    // Slot 0: direct name call (with space) -> fixed (NOT calculated / NOT blue)
    assert.equal(isCalculatedPoolQuery('Kick 01.wav', poolItems), false);
    assert.equal(sample.getSlots()[0].pool_query, 'Kick 01.wav');

    // Slot 1: integer run index "0" -> calculated (BLUE)
    sample.selectSlot(1);
    assert.equal(sample.applyPoolQuery('0'), true);
    assert.equal(isCalculatedPoolQuery('0', poolItems), true);
    assert.equal(isFieldOperatorExpression('0', poolItems), false);

    // Slot 2: dynamic field operator "rand" -> calculated (BLUE)
    sample.selectSlot(2);
    assert.equal(sample.applyPoolQuery('rand'), true);
    assert.equal(isCalculatedPoolQuery('rand', poolItems), true);
    assert.equal(isFieldOperatorExpression('rand', poolItems), true);

    assert.equal(isCalculatedPoolQuery('[0 1]', poolItems), true);
    assert.equal(isCalculatedPoolQuery('<0 1>', poolItems), true);

    // Advance global_seed multiple times via refreshArmedSeeds and verify exact propagation
    let sawSlot1Change = false;
    const initialSlot1Path = sample.getSlots()[1].filepath;
    for (let step = 0; step < 6; step++) {
        refreshArmedSeeds(mockGraph, false);
        const curSeed = mockGraph.extra.global_seed;
        const expectedOrder = getPoolPermutationOrder(poolItems.length, curSeed, sample.getPoolSalt());
        const expectedRun0Item = poolItems[expectedOrder[0]];

        // Slot 0 (direct string name) stays pinned to Kick 01.wav regardless of global_seed
        assert.equal(sample.getSlots()[0].filepath, '/vault/Kick 01.wav');
        assert.equal(sample.getSlots()[0].pool_query, 'Kick 01.wav');

        // Slot 1 (index "0") propagates to current-run index 0 under global_seed
        assert.equal(sample.getSlots()[1].filepath, expectedRun0Item.filepath);
        assert.equal(sample.getSlots()[1].pool_query, '0');
        if (sample.getSlots()[1].filepath !== initialSlot1Path) {
            sawSlot1Change = true;
        }
    }
    assert.equal(sawSlot1Change, true, 'Index query "0" should track permuted run order across global_seed changes');

    // Verify serializer emits pool_node_id matching getPoolSalt()
    const serialized = serializeNodeSubtree(mockGraph, sample.id);
    assert.equal(serialized.pool_node_id, sample.getPoolSalt());
    assert.equal(serialized.global_seed, mockGraph.extra.global_seed);

    // When global_seed_locked is ON, refreshing must NOT move index "0"
    setGlobalSeed(mockGraph, 3);
    sample.evaluateAllFieldOperators(0);
    const lockedPath = sample.getSlots()[1].filepath;
    setGlobalSeedLocked(mockGraph, true);
    refreshArmedSeeds(mockGraph, false);
    assert.equal(sample.getSlots()[1].filepath, lockedPath);
});

test('External local samples load into pool without GAIA DB or metadata proposal prompts', async () => {
    const sample = new SampleNode();
    sample.id = 301;

    const extItem = {
        id: 'ext:C:\\External\\drum_hit.wav',
        filepath: 'C:\\External\\drum_hit.wav',
        name: 'drum_hit.wav',
        itemType: 'one_shot',
        is_external: true,
        source: 'external' as const,
        duration_seconds: 0.42,
    };
    assert.equal(isExternalPoolItem(extItem), true);

    await sample.loadDroppedItemsIntoSlots([extItem]);
    assert.equal(sample.isActiveAssetExternal(), true);
    assert.equal(sample.properties.pool_query, 'drum_hit.wav');
    assert.equal(sample.getPoolItems().length, 1);
    assert.equal(sample.getPoolItems()[0].is_external, true);

    // Editing metadata on an external sample must never trigger GAIA confirmation/proposals
    let confirmCalled = false;
    const prevWindow = (globalThis as any).window;
    try {
        (globalThis as any).window = {
            confirm: () => { confirmCalled = true; return false; },
            dispatchEvent: () => {},
        };
        const ok = await sample.preparePropertyEdit('key', 'Am');
        assert.equal(ok, true);
        assert.equal(confirmCalled, false);
    } finally {
        (globalThis as any).window = prevWindow;
    }

    // resolveAssetFilterNode handles external-only pool cleanly without calling GAIA /api/library/resolve
    const pool = new AssetFilterNode();
    pool.id = 302;
    pool.properties.parentId = sample.id;
    pool.properties.selected_items = [...sample.getPoolItems()];
    sample.properties.asset_modifier_id = pool.id;

    const prevFetch = globalThis.fetch;
    const requestedUrls: string[] = [];
    let poolResolvePayload: any = null;
    try {
        (globalThis as any).fetch = async (url: string, init?: RequestInit) => {
            requestedUrls.push(String(url));
            if (String(url) === '/api/pool/resolve') {
                poolResolvePayload = JSON.parse(String(init?.body || '{}'));
                return {
                    ok: true,
                    json: async () => ({
                        sample: 'C:\\External\\drum_hit.wav',
                        items: poolResolvePayload.selected_items,
                    }),
                };
            }
            throw new Error(`Unexpected fetch URL: ${url}`);
        };
        const resolved = await resolveAssetFilterNode(pool, sample, {
            kind: 'preview',
            libraryFiles: [],
        });
        assert.equal(resolved, 'C:\\External\\drum_hit.wav');
        assert.deepEqual(requestedUrls, ['/api/pool/resolve']);
        assert.equal(poolResolvePayload.selected_items[0].is_external, true);
    } finally {
        globalThis.fetch = prevFetch;
    }
});

test('SequenceNode written from scratch creates inline pool item, updates in place, forks file-backed edits, and supports rename + index queries', async () => {
    const seq = new SequenceNode();
    seq.id = 401;

    // 1. Written from scratch ("written by zero"): editing steps creates inline pool item at index 0
    seq.updateProperty('sequence', [1, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
    const inline0 = seq.ensureCurrentSequenceInPool({ forkIfFileBacked: true, forkIfSharedByOtherSlot: true });
    assert.ok(inline0);
    assert.equal(isInlinePoolItem(inline0), true);
    assert.equal(seq.getPoolItems().length, 1);
    assert.equal(seq.findPoolItemRunIndex({ id: inline0.id }), 0);

    // 2. Subsequent edit updates the same inline pool item in place (no duplicate pool items)
    seq.updateProperty('sequence', [1, 1, 0, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
    const updatedInline0 = seq.ensureCurrentSequenceInPool({ forkIfFileBacked: true, forkIfSharedByOtherSlot: true });
    assert.equal(updatedInline0.id, inline0.id);
    assert.equal(seq.getPoolItems().length, 1);
    assert.deepEqual(seq.getPoolItems()[0].sequence.slice(0, 4), [1, 1, 0, 0]);

    // 3. Adding Slot 1 and editing forks a separate inline pool item so Slot 0 remains intact
    seq.addSlot();
    assert.equal(seq.activeSlotIndex, 1);
    seq.updateProperty('sequence', [0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0]);
    const inline1 = seq.ensureCurrentSequenceInPool({ forkIfFileBacked: true, forkIfSharedByOtherSlot: true });
    assert.notEqual(inline1.id, inline0.id);
    assert.equal(seq.getPoolItems().length, 2);
    assert.deepEqual(seq.getSlots()[0].sequence.slice(0, 4), [1, 1, 0, 0]);
    assert.deepEqual(seq.getSlots()[1].sequence.slice(0, 4), [0, 0, 1, 1]);

    // 4. Editing a loaded file-backed sequence forks into "<Name> (edit)" while preserving the original file in pool
    const [fileItem] = seq.ensureItemsInPool([{
        id: 88,
        name: 'House Groove.seq',
        filepath: '/vault/House Groove.seq',
        type: 'sequence',
        sequence: [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0],
    }]);
    assert.equal(seq.getPoolItems().length, 3);
    const calledFile = await seq.applyPoolQuery(fileItem.name);
    assert.equal(calledFile, true);
    assert.equal(seq.properties.filepath, '/vault/House Groove.seq');

    seq.updateProperty('sequence', [1, 0, 1, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]);
    const forked = seq.ensureCurrentSequenceInPool({ forkIfFileBacked: true, forkIfSharedByOtherSlot: true });
    assert.equal(isInlinePoolItem(forked), true);
    assert.match(forked.name, /\(edit\)/);
    assert.equal(seq.getPoolItems().length, 4);
    assert.ok(seq.getPoolItems().some(it => it.filepath === '/vault/House Groove.seq'), 'Original file-backed item must stay intact in pool');

    // 5. Creating a new blank inline sequence & renaming updates slot queries
    const acid = seq.createNewInlineSequence('Acid Line');
    assert.ok(acid);
    assert.equal(seq.properties.pool_query, 'Acid Line');
    assert.equal(seq.renamePoolItem(String(acid.id), 'Acid Line v2'), true);
    assert.equal(seq.properties.pool_query, 'Acid Line v2');

    // 6. Index call "0" resolves inline item at run index 0 synchronously without HTTP fetch
    const indexMatched = await seq.applyPoolQuery('0');
    assert.equal(indexMatched, true);
    assert.equal(seq.properties.pool_query, '0');
    assert.equal(isCalculatedPoolQuery('0', seq.getPoolItems()), true);
    assert.deepEqual(seq.properties.sequence.slice(0, 4), [1, 1, 0, 0]);
});

test('Unqueried pool-fed SampleNode re-picks across Refresh after onConfigure while user-pinned assets stay fixed', () => {
    const items = [0, 1, 2, 3, 4].map(i => ({
        id: i + 1,
        name: 'kick_' + i + '.wav',
        filepath: '/pool/kick_' + i + '.wav',
    }));

    const makeGraph = (sample: SampleNode, pool: AssetFilterNode) => {
        const graph: any = {
            extra: { global_seed: 0, global_seed_locked: false },
            _nodes: [sample, pool],
            links: {},
            getNodeById: (id: number) => [sample, pool].find(n => n.id === id) || null,
            sendActionToCanvas: () => {},
        };
        sample.graph = graph;
        pool.graph = graph;
        return graph;
    };

    const configureSample = (sample: SampleNode, props: Record<string, any>) => {
        Object.assign(sample.properties, props);
        sample.onConfigure({ id: sample.id, type: 'Audio/Sample', properties: props });
    };

    // 1. Saved graph with no pool_query (normalized to "" by onConfigure -> applySlotToProperties)
    const sample = new SampleNode();
    sample.id = 2;
    const pool = new AssetFilterNode();
    pool.id = 1;
    pool.properties.parentId = 2;
    pool.properties.refresh_mode = 'global';
    pool.properties.selected_items = [...items];
    const graph = makeGraph(sample, pool);

    configureSample(sample, { node_name: 'Sample', sample_type: 'one_shot' });
    assert.equal(sample.properties.pool_query, '');
    populateOwnerSlotsFromPool(pool, sample);
    assert.equal(sample.properties.filepath, permutePoolItems(items, 0, pool.id)[0].filepath);

    const seen = new Set<string>([sample.properties.filepath]);
    for (let step = 1; step <= 5; step++) {
        refreshArmedSeeds(graph, false);
        const expected = permutePoolItems(items, graph.extra.global_seed, pool.id)[0].filepath;
        assert.equal(sample.properties.filepath, expected);
        assert.equal(sample.getSlots()[0].filepath, expected);
        seen.add(sample.properties.filepath);
    }
    assert.ok(seen.size > 1, 'Expected unqueried pool-fed SampleNode to vary across seeds');

    // 2. Already-saved graph with a pool filepath baked in and empty pool_query still re-picks
    const baked = new SampleNode();
    baked.id = 12;
    const bakedPool = new AssetFilterNode();
    bakedPool.id = 11;
    bakedPool.properties.parentId = 12;
    bakedPool.properties.refresh_mode = 'global';
    bakedPool.properties.selected_items = [...items];
    const bakedGraph = makeGraph(baked, bakedPool);

    configureSample(baked, {
        node_name: 'Sample',
        filepath: '/pool/kick_0.wav',
        pool_query: '',
        slots: [{ slot: 0, index: 0, filepath: '/pool/kick_0.wav', pool_query: '' }],
    });
    const bakedSeen = new Set<string>();
    for (let step = 1; step <= 5; step++) {
        refreshArmedSeeds(bakedGraph, false);
        const expected = permutePoolItems(items, bakedGraph.extra.global_seed, bakedPool.id)[0].filepath;
        assert.equal(baked.properties.filepath, expected);
        bakedSeen.add(baked.properties.filepath);
    }
    assert.ok(bakedSeen.size > 1, 'Expected baked pool filepath with empty pool_query to re-pick');

    // 3. User-pinned asset (direct name query OR filepath outside the pool) stays fixed across Refresh
    const pinned = new SampleNode();
    pinned.id = 22;
    const pinnedPool = new AssetFilterNode();
    pinnedPool.id = 21;
    pinnedPool.properties.parentId = 22;
    pinnedPool.properties.refresh_mode = 'global';
    pinnedPool.properties.selected_items = [...items];
    const pinnedGraph = makeGraph(pinned, pinnedPool);

    configureSample(pinned, {
        node_name: 'Sample',
        filepath: '/custom/user_pinned.wav',
        pool_query: 'user_pinned.wav',
        slots: [{ slot: 0, index: 0, filepath: '/custom/user_pinned.wav', pool_query: 'user_pinned.wav' }],
    });
    for (let step = 1; step <= 3; step++) {
        refreshArmedSeeds(pinnedGraph, false);
        assert.equal(pinned.properties.filepath, '/custom/user_pinned.wav');
    }

    // Also: an unqueried slot whose filepath is NOT in the resolved pool items stays fixed
    pinned.properties.pool_query = '';
    pinned.getSlots()[0].pool_query = '';
    pinnedPool.properties.selected_items = [...items];
    populateOwnerSlotsFromPool(pinnedPool, pinned, items);
    assert.equal(pinned.properties.filepath, '/custom/user_pinned.wav');
    assert.equal(pinned.getSlots()[0].filepath, '/custom/user_pinned.wav');
});

test('Snapshot-pinned pool sample stays pinned while unpinned Base pool sample keeps re-picking', async () => {
    const items = [0, 1, 2, 3, 4].map(i => ({
        id: i + 1,
        name: 'mel_' + i + '.wav',
        filepath: '/pool/mel_' + i + '.wav',
    }));
    const pinnedPath = items[2].filepath;

    const sample = new SampleNode();
    sample.id = 2;
    sample.properties = {
        ...sample.properties,
        canonical_id: 'mel-src',
        node_type: 'sample',
        node_name: 'Melody',
        filepath: '',
        pool_query: '',
        asset_modifier_id: 1,
        slots: [{ slot: 0, index: 0, filepath: '', pool_query: '' }],
    };

    const pool = new AssetFilterNode();
    pool.id = 1;
    pool.properties = {
        ...pool.properties,
        canonical_id: 'mel-pool',
        node_type: 'asset_filter',
        parentId: 2,
        refresh_mode: 'global',
        selected_items: [...items],
    };

    const graph: any = {
        extra: { global_seed: 0, global_seed_locked: false },
        _nodes: [sample, pool],
        links: {},
        getNodeById: (id: number) => [sample, pool].find(n => n.id === id) || null,
        sendActionToCanvas: () => {},
    };
    sample.graph = graph;
    pool.graph = graph;

    const baseGraph = {
        format: 'sin-graph',
        version: 1,
        settings: { bpm: 120, total_bars: 4, key: 'C' },
        output: 'mel-src',
        nodes: [
            { id: 'mel-src', type: 'sample', properties: { node_name: 'Melody', pool_query: '' } },
            { id: 'mel-pool', type: 'asset_filter', properties: { node_name: 'Pool', output_type: 'asset_path', selected_items: [...items], refresh_mode: 'global' } },
        ],
        connections: [],
    };
    const snap = {
        format: SNAPSHOT_FORMAT,
        version: 1,
        id: 'vertigo',
        label: 'VERTIGO',
        overrides: {
            'mel-src': { filepath: pinnedPath, library_item_id: items[2].id },
        },
    };

    const ctrl = new SnapshotController({ getGraph: () => graph });
    ctrl.loadStandaloneStage(graph, 'Workspace', {
        base_graph: baseGraph,
        snapshots: [snap],
        active_snapshot_id: 'vertigo',
    });

    assert.equal(sample.properties.filepath, pinnedPath);
    assert.equal((sample as any)._snapshotPinnedAsset, true);

    // Even when pinned sample IS inside pool.selected_items and pool_query is empty or dynamic, it stays pinned
    populateOwnerSlotsFromPool(pool, sample, items);
    assert.equal(sample.properties.filepath, pinnedPath);
    assert.equal(sample.getSlots()[0].filepath, pinnedPath);

    sample.properties.pool_query = 'random';
    sample.getSlots()[0].pool_query = 'random';
    populateOwnerSlotsFromPool(pool, sample, items);
    assert.equal(sample.properties.filepath, pinnedPath);

    const origFetch = globalThis.fetch;
    let poolResolveCalls = 0;
    globalThis.fetch = (async () => {
        poolResolveCalls++;
        return { ok: true, status: 200, json: async () => ({ sample: items[0].filepath }) } as any;
    }) as typeof fetch;
    try {
        await resolveAssignedAssetFilters(graph, 2, { kind: 'preview', globalPreview: true, globalFreeze: false });
        assert.equal(poolResolveCalls, 0, 'resolveAssignedAssetFilters must not re-pick over snapshot-pinned sample');
        assert.equal(sample.properties.filepath, pinnedPath);

        for (let step = 0; step < 4; step++) {
            refreshArmedSeeds(graph, false);
            assert.equal(sample.properties.filepath, pinnedPath);
        }
    } finally {
        globalThis.fetch = origFetch;
    }

    // Switching back to Base clears the pin so unpinned pool-fed sample re-picks on Refresh (3e889c3 preserved)
    ctrl.selectSnapshot(null);
    assert.equal((sample as any)._snapshotPinnedAsset, false);
    populateOwnerSlotsFromPool(pool, sample, items);
    const seen = new Set<string>([sample.properties.filepath]);
    for (let step = 0; step < 5; step++) {
        refreshArmedSeeds(graph, false);
        const expected = permutePoolItems(items, graph.extra.global_seed, pool.id)[0].filepath;
        assert.equal(sample.properties.filepath, expected);
        seen.add(sample.properties.filepath);
    }
    assert.ok(seen.size > 1, 'Expected unpinned Base pool-fed SampleNode to keep re-picking on Refresh');
});

test('Base -> snapshot -> Base preserves hydrated playlist pool and re-picks on seed change', async () => {
    const items = [0, 1, 2, 3, 4].map(i => ({
        id: 100 + i,
        name: 'pl_' + i + '.wav',
        filepath: '/playlist/pl_' + i + '.wav',
    }));
    const pinnedPath = items[2].filepath;

    const sample = new SampleNode();
    sample.id = 2;
    sample.properties = {
        ...sample.properties,
        canonical_id: 'pl-src',
        node_type: 'sample',
        node_name: 'Playlist Sample',
        filepath: '',
        pool_query: '',
        asset_modifier_id: 1,
        slots: [{ slot: 0, index: 0, filepath: '', pool_query: '' }],
    };

    const pool = new AssetFilterNode();
    pool.id = 1;
    pool.properties = {
        ...pool.properties,
        canonical_id: 'pl-pool',
        node_type: 'asset_filter',
        parentId: 2,
        refresh_mode: 'global',
        source: { type: 'playlist', id: 42, name: 'Live Playlist' },
        selected_items: [...items], // Live hydrated items
    };

    const graph: any = {
        extra: { global_seed: 0, global_seed_locked: false },
        _nodes: [sample, pool],
        links: {},
        getNodeById: (id: number) => [sample, pool].find(n => n.id === id) || null,
        sendActionToCanvas: () => {},
    };
    sample.graph = graph;
    pool.graph = graph;

    // base_graph stores empty selected_items: [] (as saved for playlist pools)
    const baseGraph = {
        format: 'sin-graph',
        version: 1,
        settings: { bpm: 120, total_bars: 4, key: 'C' },
        output: 'pl-src',
        nodes: [
            { id: 'pl-src', type: 'sample', properties: { node_name: 'Playlist Sample', pool_query: '' } },
            {
                id: 'pl-pool',
                type: 'asset_filter',
                properties: {
                    node_name: 'Pool',
                    output_type: 'asset_path',
                    source: { type: 'playlist', id: 42, name: 'Live Playlist' },
                    selected_items: [],
                    refresh_mode: 'global',
                },
            },
        ],
        connections: [],
    };
    const snap = {
        format: SNAPSHOT_FORMAT,
        version: 1,
        id: 'snap-pl',
        label: 'SNAP PL',
        overrides: {
            'pl-src': { filepath: pinnedPath, library_item_id: items[2].id },
        },
    };

    const ctrl = new SnapshotController({ getGraph: () => graph });
    ctrl.loadStandaloneStage(graph, 'Workspace', {
        base_graph: baseGraph,
        snapshots: [snap],
        active_snapshot_id: null,
    });

    // Base -> Snapshot: hydrated playlist items preserved, sample pinned
    assert.equal(ctrl.selectSnapshot('snap-pl'), true);
    assert.equal(pool.properties.selected_items.length, 5);
    assert.deepEqual(pool.properties.source, { type: 'playlist', id: 42, name: 'Live Playlist' });
    assert.equal(sample.properties.filepath, pinnedPath);
    assert.equal((sample as any)._snapshotPinnedAsset, true);

    // Snapshot -> Base: hydrated playlist items MUST NOT be wiped by base_graph's []
    assert.equal(ctrl.selectSnapshot(null), true);
    assert.equal(pool.properties.selected_items.length, 5);
    assert.equal((sample as any)._snapshotPinnedAsset, false);

    // Seed change in Base re-picks from preserved hydrated pool
    populateOwnerSlotsFromPool(pool, sample);
    const seen = new Set<string>([sample.properties.filepath]);
    for (let step = 0; step < 5; step++) {
        refreshArmedSeeds(graph, false);
        const expected = permutePoolItems(items, graph.extra.global_seed, pool.id)[0].filepath;
        assert.equal(sample.properties.filepath, expected);
        seen.add(sample.properties.filepath);
    }
    assert.ok(seen.size > 1, 'Expected Base playlist pool to survive snapshot round-trip and re-pick on seed change');
});

test('SequenceNode snapshot-pinned asset stays pinned across pool resolution & refresh, then resumes re-picking in Base', async () => {
    const seqItems = [
        { id: 'inline:a', name: 'Seq A', is_inline: true, source: 'inline', sequence: [1, 0, 0, 0, 1, 0, 0, 0] },
        { id: 'inline:b', name: 'Seq B', is_inline: true, source: 'inline', sequence: [0, 1, 0, 1, 0, 1, 0, 1] },
        { id: 'inline:c', name: 'Seq C', is_inline: true, source: 'inline', sequence: [1, 1, 0, 0, 1, 1, 0, 0] },
        { id: 'inline:d', name: 'Seq D', is_inline: true, source: 'inline', sequence: [0, 0, 1, 1, 0, 0, 1, 1] },
    ];
    const pinnedSeq = [1, 0, 1, 0, 1, 1, 0, 1];

    const seq = new SequenceNode();
    seq.id = 2;
    seq.properties = {
        ...seq.properties,
        canonical_id: 'seq-src',
        node_type: 'sequence',
        node_name: 'Seq',
        pool_query: '',
        asset_modifier_id: 1,
        sequence: [...seqItems[0].sequence],
        slots: [{ slot: 0, index: 0, pool_query: '', sequence: [...seqItems[0].sequence] }],
    };

    const pool = new AssetFilterNode();
    pool.id = 1;
    pool.properties = {
        ...pool.properties,
        canonical_id: 'seq-pool',
        node_type: 'asset_filter',
        parentId: 2,
        accepted_asset_type: 'sequence_source',
        refresh_mode: 'global',
        selected_items: seqItems.map(it => ({ ...it, sequence: [...it.sequence] })),
    };

    const graph: any = {
        extra: { global_seed: 0, global_seed_locked: false },
        _nodes: [seq, pool],
        links: {},
        getNodeById: (id: number) => [seq, pool].find(n => n.id === id) || null,
        sendActionToCanvas: () => {},
    };
    seq.graph = graph;
    pool.graph = graph;

    const baseGraph = {
        format: 'sin-graph',
        version: 1,
        settings: { bpm: 120, total_bars: 4, key: 'C' },
        output: 'seq-src',
        nodes: [
            { id: 'seq-src', type: 'sequence', properties: { node_name: 'Seq', pool_query: '' } },
            { id: 'seq-pool', type: 'asset_filter', properties: { node_name: 'Seq Pool', output_type: 'asset_path', selected_items: [], refresh_mode: 'global' } },
        ],
        connections: [],
    };
    const snap = {
        format: SNAPSHOT_FORMAT,
        version: 1,
        id: 'snap-seq',
        label: 'SNAP SEQ',
        overrides: {
            'seq-src': { sequence: [...pinnedSeq] },
        },
    };

    const ctrl = new SnapshotController({ getGraph: () => graph });
    ctrl.loadStandaloneStage(graph, 'Workspace', {
        base_graph: baseGraph,
        snapshots: [snap],
        active_snapshot_id: 'snap-seq',
    });

    assert.equal((seq as any)._snapshotPinnedAsset, true);
    assert.deepEqual(seq.properties.sequence, pinnedSeq);
    assert.equal(pool.properties.selected_items.length, 4);

    // Pool population, resolveAssignedAssetFilters, and refreshArmedSeeds (even with dynamic pool_query) respect the pin
    populateOwnerSlotsFromPool(pool, seq, pool.properties.selected_items);
    assert.deepEqual(seq.properties.sequence, pinnedSeq);

    seq.properties.pool_query = 'random';
    seq.getSlots()[0].pool_query = 'random';
    populateOwnerSlotsFromPool(pool, seq, pool.properties.selected_items);
    assert.deepEqual(seq.properties.sequence, pinnedSeq);

    await resolveAssignedAssetFilters(graph, 2, { kind: 'preview', globalPreview: true, globalFreeze: false });
    assert.deepEqual(seq.properties.sequence, pinnedSeq);

    for (let step = 0; step < 4; step++) {
        refreshArmedSeeds(graph, false);
        assert.deepEqual(seq.properties.sequence, pinnedSeq);
    }

    // Back to Base -> pin cleared, pool preserved, re-picks across Refresh
    ctrl.selectSnapshot(null);
    assert.equal((seq as any)._snapshotPinnedAsset, false);
    assert.equal(pool.properties.selected_items.length, 4);
    seq.properties.pool_query = '';
    seq.getSlots()[0].pool_query = '';
    populateOwnerSlotsFromPool(pool, seq, pool.properties.selected_items);
    const seenSeqs = new Set<string>([JSON.stringify(seq.properties.sequence)]);
    for (let step = 0; step < 5; step++) {
        refreshArmedSeeds(graph, false);
        seenSeqs.add(JSON.stringify(seq.properties.sequence));
    }
    assert.ok(seenSeqs.size > 1, 'Expected unpinned Base SequenceNode to re-pick across seed changes');
});
