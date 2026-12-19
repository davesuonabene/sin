import test from 'node:test';
import assert from 'node:assert/strict';

import { GaiaCatalogStore } from '../packages/gaia-catalog-client/src/catalog-store.js';

const COLUMNS = [
    'id', 'vault_id', 'parent_id', 'type', 'title', 'absolute_path',
    'size_bytes', 'mime_type', 'storage_mode', 'availability', 'updated_at',
    'bpm', 'key', 'is_loop', 'duration_seconds', 'source_kind', 'source_path',
    'project_kind', 'editor_engine', 'content_count', 'tag_ids', 'audio_meta',
    'extra', 'rating', 'color',
];

function makeRow({ id, parentId = null, type = 'sample', title, color = null, isFolder = false }) {
    return [
        id,
        1,
        parentId,
        type,
        title,
        `/vault/${title}`,
        1024,
        null,
        'managed',
        'ready',
        '2026-01-01T00:00:00Z',
        null,
        null,
        null,
        null,
        type === 'folder' ? 'managed' : null,
        null,
        null,
        null,
        null,
        [],
        null,
        isFolder ? { is_folder: true } : null,
        null,
        color,
    ];
}

function buildTestStore(rows) {
    const store = new GaiaCatalogStore({ cacheKey: 'test-colors' });
    store._loadSnapshotData({
        schema: 'gaia-catalog-v2',
        rev: 1,
        columns: COLUMNS,
        tags: {},
        vaults: [{ id: 1, name: 'Main', preview: 'quick' }],
        playlists: [],
        types: [],
        rows,
    }, { persist: false });
    return store;
}

test('folder color cascades to children and nested subfolders until atom recoloring or explicit none', () => {
    const store = buildTestStore([
        makeRow({ id: 1, parentId: null, type: 'folder', title: 'Drums', color: 'blue', isFolder: true }),
        makeRow({ id: 2, parentId: 1, type: 'sample', title: 'Kick.wav', color: null }),
        makeRow({ id: 3, parentId: 1, type: 'sample', title: 'Snare.wav', color: 'red' }),
        makeRow({ id: 4, parentId: 1, type: 'sample', title: 'Click.wav', color: 'none' }),
        makeRow({ id: 5, parentId: 1, type: 'folder', title: 'Hats', color: null, isFolder: true }),
        makeRow({ id: 6, parentId: 5, type: 'sample', title: 'ClosedHat.wav', color: null }),
        makeRow({ id: 7, parentId: 5, type: 'sample', title: 'OpenHat.wav', color: 'yellow' }),
    ]);

    const drums = store.getItem(1);
    const kick = store.getItem(2);
    const snare = store.getItem(3);
    const click = store.getItem(4);
    const hats = store.getItem(5);
    const closedHat = store.getItem(6);
    const openHat = store.getItem(7);

    assert.equal(drums.effective_color, 'blue');
    assert.equal(drums.inherited_color, null);

    assert.equal(kick.effective_color, 'blue');
    assert.equal(kick.inherited_color, 'blue');

    assert.equal(snare.effective_color, 'red');
    assert.equal(snare.inherited_color, 'blue');

    assert.equal(click.effective_color, null);
    assert.equal(click.inherited_color, 'blue');

    assert.equal(hats.effective_color, 'blue');
    assert.equal(closedHat.effective_color, 'blue');
    assert.equal(openHat.effective_color, 'yellow');
    assert.deepEqual(drums.content_colors, ['blue', 'red', 'yellow']);
    assert.deepEqual(hats.content_colors, ['blue', 'yellow']);

    // Recoloring parent folder updates non-overridden descendants while preserving atom overrides
    store.patchItemLocal(1, { color: 'green' });
    assert.equal(kick.effective_color, 'green');
    assert.equal(hats.effective_color, 'green');
    assert.equal(closedHat.effective_color, 'green');
    assert.equal(snare.effective_color, 'red');
    assert.equal(openHat.effective_color, 'yellow');
    assert.equal(click.effective_color, null);
    assert.deepEqual(drums.content_colors, ['green', 'red', 'yellow']);

    // Resetting atom override back to null restores folder inheritance
    store.patchItemLocal(3, { color: null });
    assert.equal(snare.effective_color, 'green');
    assert.equal(snare.inherited_color, 'green');

    // Explicit "none" on subfolder stops inheritance for its descendants
    store.patchItemLocal(5, { color: 'none' });
    assert.equal(hats.effective_color, null);
    assert.equal(closedHat.effective_color, null);
    assert.equal(openHat.effective_color, 'yellow');
});

test('computeFilterMatches filters by effective_color accurately across inheritance and overrides', () => {
    const store = buildTestStore([
        makeRow({ id: 1, parentId: null, type: 'folder', title: 'Drums', color: 'blue', isFolder: true }),
        makeRow({ id: 2, parentId: 1, type: 'sample', title: 'Kick.wav', color: null }),
        makeRow({ id: 3, parentId: 1, type: 'sample', title: 'Snare.wav', color: 'red' }),
        makeRow({ id: 4, parentId: 1, type: 'sample', title: 'Click.wav', color: 'none' }),
        makeRow({ id: 10, parentId: null, type: 'folder', title: 'Synth', color: null, isFolder: true }),
        makeRow({ id: 11, parentId: 10, type: 'sample', title: 'Lead.wav', color: 'red' }),
    ]);

    const roots = store.getScopedRoots({ vaultId: 1 });

    // Filter for red: matches Snare inside blue folder + Lead inside uncolored Synth folder
    const redMatches = store.computeFilterMatches({ roots, selectedColors: new Set(['red']) });
    assert.deepEqual([...redMatches.matchingItemIds].sort((a, b) => a - b), [3, 11]);
    assert.deepEqual([...redMatches.matchingBranchIds].sort((a, b) => a - b), [1, 3, 10, 11]);

    // Filter for blue: matches Drums folder and inherited Kick, NOT Snare (red) or Click (none)
    const blueMatches = store.computeFilterMatches({ roots, selectedColors: new Set(['blue']) });
    assert.deepEqual([...blueMatches.matchingItemIds].sort((a, b) => a - b), [1, 2]);
    assert.deepEqual([...blueMatches.matchingBranchIds].sort((a, b) => a - b), [1, 2]);
});
