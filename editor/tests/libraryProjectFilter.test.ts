import assert from 'node:assert/strict';
import test from 'node:test';
import {
    assetMatchesFilters,
    getCompatibleAssetFacets,
    getFilterableAssetItems,
} from '../src/ui/libraryFilters.ts';

test('Root and folder-nested GAIA projects appear under Project type facet without recursion', () => {
    const libraryItems = [
        {
            id: 1878,
            vault_id: 2,
            type: 'folder',
            name: 'Recorded',
            contents: [
                {
                    id: 1918,
                    vault_id: 2,
                    type: 'project',
                    name: '2026-10-22 20-42',
                    title: '2026-10-22 20-42',
                    editor_engine: 'sin',
                    snapshot_count: 18,
                    contents: [
                        { id: 1880, vault_id: 2, type: 'track', name: 'Kick.wav' },
                    ],
                },
            ],
        },
        {
            id: 2001,
            vault_id: 1,
            type: 'project',
            name: 'Root Beat Project',
            editor_engine: 'sin',
            snapshot_count: 2,
            contents: [
                { id: 2002, vault_id: 1, type: 'sample', name: 'Loop.wav' },
            ],
        },
    ];

    const facets = getCompatibleAssetFacets(libraryItems, {});
    assert.equal(facets.types.has('project'), true);
    assert.equal(facets.types.has('track'), true);
    assert.equal(facets.types.has('sample'), true);

    // Filtering by Project matches BOTH the Recorded folder (which nests project 1918) and the root project 2001
    assert.equal(assetMatchesFilters(libraryItems[0], { types: ['project'] }), true);
    assert.equal(assetMatchesFilters(libraryItems[1], { types: ['project'] }), true);

    // Every item returned by getFilterableAssetItems is a non-recursive leaf candidate
    const nestedLeaves = getFilterableAssetItems(libraryItems[0]);
    const projLeaf = nestedLeaves.find(x => x.id === 1918);
    assert.ok(projLeaf);
    assert.equal(projLeaf.type, 'project');
    assert.equal(projLeaf.contents, undefined);
    assert.equal(assetMatchesFilters(projLeaf, { types: ['project'] }), true);
    assert.equal(assetMatchesFilters(projLeaf, { types: ['sample'] }), false);

    // Root project leaves contain only its child assets (not itself), while root matching handles type='project'
    const rootLeaves = getFilterableAssetItems(libraryItems[1]);
    assert.deepEqual(rootLeaves.map(x => x.id), [2002]);
});
