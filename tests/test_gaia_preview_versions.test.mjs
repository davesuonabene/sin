import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const loaded = require('../gaia/static/preview-version-utils.js');
const utils = (loaded && typeof loaded.isSameLoadedPreviewSource === 'function')
    ? loaded
    : globalThis.GaiaPreviewVersionUtils;

test('isSameLoadedPreviewSource detects version switches sharing the same version group key', () => {
    const groupKey = 'version:root:["/exports","051_cut09",".mp3"]';
    // Same group key + same itemId => same loaded source (toggle play/pause)
    assert.equal(
        utils.isSameLoadedPreviewSource(
            { key: groupKey, itemId: 3138, streamUrl: '/items/3138/stream?v=100' },
            { key: groupKey, itemId: 3138, streamUrl: '/items/3138/stream?v=100' }
        ),
        true
    );
    // Same group key + DIFFERENT itemId (e.g. Original -> .2) => NOT same source (must reload!)
    assert.equal(
        utils.isSameLoadedPreviewSource(
            { key: groupKey, itemId: 3138, streamUrl: '/items/3138/stream?v=100' },
            { key: groupKey, itemId: 3660, streamUrl: '/items/3660/stream?v=200' }
        ),
        false
    );
    // Fallback URL comparison when no numeric itemId
    assert.equal(
        utils.isSameLoadedPreviewSource(
            { key: 'c:1', itemId: null, streamUrl: '/items/1/contents/0/stream?v=1' },
            { key: 'c:1', itemId: null, streamUrl: '/items/1/contents/0/stream?v=2' }
        ),
        false
    );
});

test('appendVersionStamp produces distinct cache-busting stream URLs across versions', () => {
    const e1 = { item: { id: 3138, size_bytes: 8817262, updated_at: '2026-12-09T10:00:00' } };
    const e2 = { item: { id: 3660, size_bytes: 8817284, updated_at: '2026-12-10T10:35:00' } };
    const u1 = utils.appendVersionStamp('/items/3138/stream', utils.entryVersionStamp(e1));
    const u2 = utils.appendVersionStamp('/items/3660/stream', utils.entryVersionStamp(e2));
    assert.notEqual(u1, u2);
    assert.match(u1, /^\/items\/3138\/stream\?v=/);
    assert.match(u2, /^\/items\/3660\/stream\?v=/);
});

test('buildPreviewTargetsForEntry populates transport dropdown for file version groups, multi-selection, and list context', () => {
    const groupKey = 'root:["/exports","051_cut09",".mp3"]';
    const vEntry = {
        id: `version:${groupKey}`,
        itemId: 3660,
        type: 'track',
        title: '051_cut09',
        item: { id: 3660, type: 'track' },
        fileVersionGroup: groupKey,
        fileVersions: [
            { id: '3138', label: 'Original', record: { id: 3138 } },
            { id: '3660', label: '.2', record: { id: 3660 } },
            { id: '3701', label: '.3', record: { id: 3701 } },
        ],
    };

    const singleVerResult = utils.buildPreviewTargetsForEntry(vEntry);
    assert.equal(singleVerResult.targets.length, 3);
    assert.equal(singleVerResult.activeTargetId, `ver:${groupKey}::3660`);
    assert.equal(singleVerResult.displayLabel, '051_cut09 (.2)');
    assert.deepEqual(singleVerResult.targets.map(t => t.role), ['Original', '.2', '.3']);

    // Multi-selection takes precedence when >= 2 rows are selected
    const otherEntry = {
        id: '3110',
        itemId: 3110,
        type: 'track',
        title: '022_cut01',
        item: { id: 3110, type: 'track' },
    };
    const multiResult = utils.buildPreviewTargetsForEntry(vEntry, {
        selectedPlayableEntries: [vEntry, otherEntry],
    });
    assert.equal(multiResult.targets.length, 2);
    assert.equal(multiResult.activeTargetId, `entry:${vEntry.id}`);
    assert.equal(multiResult.targets[0].role, '.2');
    assert.equal(multiResult.targets[1].role, 'track');

    // Single non-versioned track falls back to visible list entries
    const visibleResult = utils.buildPreviewTargetsForEntry(otherEntry, {
        selectedPlayableEntries: [otherEntry],
        visiblePlayableEntries: [otherEntry, vEntry],
    });
    assert.equal(visibleResult.targets.length, 2);
    assert.equal(visibleResult.activeTargetId, 'entry:3110');
});
