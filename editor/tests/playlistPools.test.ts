import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
    GRAPH_DOCUMENT_FORMAT,
    GRAPH_DOCUMENT_VERSION,
    graphDocumentToWorkspacePreset,
    validateGraphDocument,
    type GraphDocument,
} from '../../ermes/ts/graphSchema.ts';
import { hydratePlaylistPoolSource } from '../../ermes/ts/assetResolver.ts';
import { getPoolPermutationOrder, permutePoolItems } from '../../ermes/ts/slotLanguage.ts';
import { serializeNodeSubtree } from '../../ermes/ts/serializer.ts';
import { applySnapshot, diffSnapshot } from '../../ermes/ts/snapshot.ts';

function makePlaylistDoc(source: any): GraphDocument {
    return {
        format: GRAPH_DOCUMENT_FORMAT,
        version: GRAPH_DOCUMENT_VERSION,
        settings: { bpm: 140, total_bars: 4, key: 'F#m' },
        output: 'master',
        nodes: [
            {
                id: 'pool-1',
                type: 'asset_filter',
                name: 'Kick Pool',
                properties: {
                    source,
                    playbackMode: 'Random',
                    refresh_mode: 'global',
                },
            },
            {
                id: 'src-1',
                type: 'sample',
                name: 'Kick',
                properties: { sample_type: 'one_shot' },
            },
            {
                id: 'master',
                type: 'track',
                role: 'master',
                name: 'Master',
            },
        ],
        connections: [{ from: 'src-1', to: 'master', type: 'audio' }],
        attachments: [{ owner: 'src-1', modifier: 'pool-1', type: 'asset_pool' }],
    };
}

test('validateGraphDocument accepts valid playlist source without selected_items and rejects invalid source', () => {
    const validDoc = makePlaylistDoc({ type: 'playlist', id: 4, name: 'ronald · switch · kick' });
    const res = validateGraphDocument(validDoc);
    assert.equal(res.valid, true, res.errors.join('; '));

    const preset = graphDocumentToWorkspacePreset(validDoc, '2026-12-30T00:00:00.000Z');
    const poolProps = preset.graph.nodes[0].properties as Record<string, any>;
    assert.deepEqual(poolProps.source, { type: 'playlist', id: 4, name: 'ronald · switch · kick' });

    const badType = validateGraphDocument(makePlaylistDoc({ type: 'folder', id: 4 }));
    assert.equal(badType.valid, false);
    assert.ok(badType.errors.some(e => e.includes('source.type')));

    const badId = validateGraphDocument(makePlaylistDoc({ type: 'playlist', id: -2 }));
    assert.equal(badId.valid, false);
    assert.ok(badId.errors.some(e => e.includes('source.id')));

    const badName = validateGraphDocument(makePlaylistDoc({ type: 'playlist', id: 4, name: 123 }));
    assert.equal(badName.valid, false);
    assert.ok(badName.errors.some(e => e.includes('source.name')));
});

test('hydratePlaylistPoolSource preserves server order and fails fast on 404 or empty', async () => {
    const node: any = {
        id: 1,
        properties: {
            source: { type: 'playlist', id: 7, name: 'old-name' },
            selected_items: [{ id: 999, filepath: '/stale.wav', name: 'stale.wav' }],
        },
    };
    const items = await hydratePlaylistPoolSource(node, async (id) => {
        assert.equal(id, 7);
        return {
            id: 7,
            name: 'ronald · switch · glitch-perc',
            updated_at: '2026-12-30T10:00:00',
            items: [
                { id: 30, absolute_path: '/a/first.wav', type: 'sample', key: 'C', bpm: 120 },
                { id: 10, absolute_path: '/a/second.wav', type: 'sample', key: 'none', bpm: null },
            ],
        };
    });
    assert.ok(items);
    assert.deepEqual(items.map(i => i.id), [30, 10]); // exact server order preserved
    assert.equal(node.properties.source.name, 'ronald · switch · glitch-perc');
    assert.equal(node.properties.selected_items[1].key, null);
    assert.equal(node._playlistError, null);
    assert.equal(node._playlistUpdatedAt, '2026-12-30T10:00:00');

    // 404 throws, sets _playlistError, and clears stale selected_items
    await assert.rejects(
        () => hydratePlaylistPoolSource(node, async () => {
            const err: any = new Error('Not found');
            err.status = 404;
            throw err;
        }),
        /deleted or not found/i
    );
    assert.match(String(node._playlistError), /deleted or not found/i);
    assert.deepEqual(node.properties.selected_items, []);

    // Empty playlist throws and clears stale selected_items
    node.properties.selected_items = [{ id: 888, filepath: '/stale2.wav', name: 'stale2.wav' }];
    await assert.rejects(
        () => hydratePlaylistPoolSource(node, async () => ({ id: 7, name: 'empty', items: [] })),
        /empty/i
    );
    assert.match(String(node._playlistError), /empty/i);
    assert.deepEqual(node.properties.selected_items, []);
});

test('serializer and snapshot round-trip source and record playlist meta', () => {
    const src = { type: 'playlist' as const, id: 5, name: 'ronald · switch · snare-clap' };
    const poolNode = {
        id: 1,
        type: 'Audio/AssetFilter',
        title: 'Snare Pool',
        properties: { source: src, selected_items: [{ id: 11, filepath: '/snare.wav', name: 'snare.wav' }], playbackMode: 'Random', seed: 42 },
    };
    const sampleNode = {
        id: 2,
        type: 'Audio/Sample',
        title: 'Snare',
        inputs: [],
        properties: { node_type: 'sample', node_name: 'Snare', asset_modifier_id: 1, filepath: '/snare.wav' },
    };
    const graph = {
        extra: { global_parameters: { bpm: 140, total_bars: 4, key: 'F#m' } },
        links: {},
        getNodeById: (id: number) => (id === 1 ? poolNode : id === 2 ? sampleNode : null),
    };
    const model = serializeNodeSubtree(graph, 2, new Map());
    assert.deepEqual(model.source, src);

    const baseDoc = makePlaylistDoc(src);
    const modDoc = JSON.parse(JSON.stringify(baseDoc));
    modDoc.nodes[0].properties.selected_items = [{ id: 11 }, { id: 22 }];
    modDoc.nodes[1].properties.filepath = '/snare.wav';
    const snap = diffSnapshot(baseDoc, modDoc, 's1', 'Snap 1');
    assert.deepEqual(snap.meta?.playlists?.['pool-1']?.item_ids, [11, 22]);
    const applied = applySnapshot(baseDoc, snap);
    assert.deepEqual(applied.nodes[0].properties.source, src);
});

test('shared playlist parity fixture matches Python permutation order exactly', () => {
    const fixturePath = path.resolve(process.cwd(), '..', 'tests', 'fixtures', 'playlist_pool_parity.json');
    const fixture = JSON.parse(fs.readFileSync(fixturePath, 'utf-8'));
    const nodeId = fixture.node_id;
    for (const seed of fixture.seeds) {
        const exp = fixture.expected[String(seed)];
        assert.deepEqual(getPoolPermutationOrder(fixture.canonical_items.length, seed, nodeId), exp.order);
        assert.deepEqual(permutePoolItems(fixture.canonical_items, seed, nodeId).map((it: any) => it.id), exp.ids);
    }
});
