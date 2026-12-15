import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const loaded = require('../gaia/static/table-columns.js');
const {
    ROOT_SORT_SCOPE,
    collectionSortScope,
    reorderColumns,
    wouldVisibleOrderChange,
    nextSortSpec,
    createScopedSortStore,
    compareEntriesWithSort,
    sortEntriesWithSpec,
} = (loaded && typeof loaded.reorderColumns === 'function') ? loaded : globalThis.GaiaTableColumns;

test('reorderColumns moves columns left-to-right and right-to-left cleanly', () => {
    const valid = new Set(['name', 'type', 'rating', 'size', 'bpm']);
    const initial = ['name', 'type', 'rating', 'size', 'bpm'];

    // Move 'name' after 'rating'
    const res1 = reorderColumns(initial, 'name', 'rating', true, valid);
    assert.equal(res1.changed, true);
    assert.deepEqual(res1.order, ['type', 'rating', 'name', 'size', 'bpm']);

    // Move 'bpm' before 'type'
    const res2 = reorderColumns(res1.order, 'bpm', 'type', false, valid);
    assert.equal(res2.changed, true);
    assert.deepEqual(res2.order, ['bpm', 'type', 'rating', 'name', 'size']);

    // Move 'type' before 'rating' (already immediately before 'rating' -> no-op)
    const noop = reorderColumns(res2.order, 'type', 'rating', false, valid);
    assert.equal(noop.changed, false);
    assert.deepEqual(noop.order, res2.order);

    // Self-drop and unknown fields are safe no-ops
    const selfDrop = reorderColumns(initial, 'type', 'type', true, valid);
    assert.equal(selfDrop.changed, false);
    const invalidDrop = reorderColumns(initial, 'unknown', 'size', true, valid);
    assert.equal(invalidDrop.changed, false);
});

test('wouldVisibleOrderChange checks visible column sequence across hidden columns', () => {
    const order = ['name', 'filename', 'type', 'bpm', 'rating', 'size'];
    const visible = new Set(['name', 'type', 'rating', 'size']);
    const valid = new Set(order);

    // Placing 'type' immediately before 'rating' does not change visible order because 'bpm' is hidden
    assert.equal(wouldVisibleOrderChange(order, visible, 'type', 'rating', false, valid), false);

    // Placing 'type' immediately after 'rating' changes visible order
    assert.equal(wouldVisibleOrderChange(order, visible, 'type', 'rating', true, valid), true);

    // Moving 'size' before 'name' changes visible order
    assert.equal(wouldVisibleOrderChange(order, visible, 'size', 'name', false, valid), true);
});

test('nextSortSpec cycles upwards (asc) -> downwards (desc) -> disabled (null)', () => {
    const valid = new Set(['name', 'type', 'bpm', 'size']);

    const first = nextSortSpec(null, 'bpm', valid);
    assert.deepEqual(first, { field: 'bpm', direction: 'asc' });

    const second = nextSortSpec(first, 'bpm', valid);
    assert.deepEqual(second, { field: 'bpm', direction: 'desc' });

    const third = nextSortSpec(second, 'bpm', valid);
    assert.equal(third, null);

    const fourth = nextSortSpec(third, 'bpm', valid);
    assert.deepEqual(fourth, { field: 'bpm', direction: 'asc' });

    // Switching column resets to ascending
    const switched = nextSortSpec(fourth, 'name', valid);
    assert.deepEqual(switched, { field: 'name', direction: 'asc' });

    // Invalid field returns null
    assert.equal(nextSortSpec(switched, 'nonexistent', valid), null);
});

test('createScopedSortStore isolates root and collection sort scopes', () => {
    const valid = new Set(['name', 'type', 'bpm', 'size']);
    const store = createScopedSortStore(valid);
    const colA = collectionSortScope(10);
    const colB = collectionSortScope(20);

    assert.equal(store.get(ROOT_SORT_SCOPE), null);
    assert.equal(store.get(colA), null);

    // Click column on collection 10 -> only collection 10 changes
    assert.deepEqual(store.cycle(colA, 'bpm'), { field: 'bpm', direction: 'asc' });
    assert.equal(store.get(ROOT_SORT_SCOPE), null);
    assert.equal(store.get(colB), null);

    // Cycle collection 10 to desc, then disable
    assert.deepEqual(store.cycle(colA, 'bpm'), { field: 'bpm', direction: 'desc' });
    assert.equal(store.cycle(colA, 'bpm'), null);
    assert.equal(store.get(colA), null);

    // Clear hidden field across scopes
    store.cycle(ROOT_SORT_SCOPE, 'bpm');
    store.cycle(colB, 'size');
    assert.equal(store.clearField('bpm'), true);
    assert.equal(store.get(ROOT_SORT_SCOPE), null);
    assert.deepEqual(store.get(colB), { field: 'size', direction: 'asc' });
});

test('sortEntriesWithSpec preserves original order when disabled and sorts cleanly when active', () => {
    const numericFields = new Set(['bpm', 'size']);
    const sortOptions = {
        getSortValue: (entry, field) => entry[field],
        isNumericField: field => numericFields.has(field),
        getTitle: entry => entry.title,
    };

    const items = [
        { id: 1, title: 'Track 10', bpm: 120 },
        { id: 2, title: 'Track 2', bpm: null },
        { id: 3, title: 'Track 1', bpm: 95 },
        { id: 4, title: 'Track 3', bpm: 140 },
    ];

    // Disabled sort preserves exact original order
    const disabled = sortEntriesWithSpec(items, null, sortOptions);
    assert.deepEqual(disabled.map(x => x.id), [1, 2, 3, 4]);

    // Numeric asc: 95, 120, 140, null last
    const bpmAsc = sortEntriesWithSpec(items, { field: 'bpm', direction: 'asc' }, sortOptions);
    assert.deepEqual(bpmAsc.map(x => x.id), [3, 1, 4, 2]);
    // Original array is never mutated
    assert.deepEqual(items.map(x => x.id), [1, 2, 3, 4]);

    // Numeric desc: 140, 120, 95, null last
    const bpmDesc = sortEntriesWithSpec(items, { field: 'bpm', direction: 'desc' }, sortOptions);
    assert.deepEqual(bpmDesc.map(x => x.id), [4, 1, 3, 2]);

    // Natural string sort: Track 1, Track 2, Track 3, Track 10
    const nameAsc = sortEntriesWithSpec(items, { field: 'name', direction: 'asc' }, {
        ...sortOptions,
        getSortValue: entry => entry.title,
    });
    assert.deepEqual(nameAsc.map(x => x.id), [3, 2, 4, 1]);
});

test('scoped tree ordering: second-level sort affects only nested siblings and keeps root + other collections intact', () => {
    const valid = new Set(['name', 'bpm']);
    const numericFields = new Set(['bpm']);
    const sortOptions = {
        getSortValue: (entry, field) => (field === 'name' ? entry.title : entry[field]),
        isNumericField: field => numericFields.has(field),
        getTitle: entry => entry.title,
    };
    const store = createScopedSortStore(valid);

    const rootTree = [
        {
            id: 100,
            title: 'Folder Z',
            bpm: null,
            children: [
                { id: 101, title: 'Kick', bpm: 128 },
                { id: 102, title: 'Bass', bpm: 90 },
                { id: 103, title: 'Pad', bpm: 110 },
            ],
        },
        {
            id: 200,
            title: 'Folder A',
            bpm: null,
            children: [
                { id: 201, title: 'Snare', bpm: 135 },
                { id: 202, title: 'Hat', bpm: 105 },
            ],
        },
    ];

    const renderSnapshot = () => {
        const orderedRoots = sortEntriesWithSpec(rootTree, store.get(ROOT_SORT_SCOPE), sortOptions);
        return orderedRoots.map(col => ({
            id: col.id,
            children: sortEntriesWithSpec(col.children, store.get(collectionSortScope(col.id)), sortOptions).map(c => c.id),
        }));
    };

    // Original order before any sort
    assert.deepEqual(renderSnapshot(), [
        { id: 100, children: [101, 102, 103] },
        { id: 200, children: [201, 202] },
    ]);

    // Click 'bpm' on Folder Z (id=100) -> ascends nested siblings in Folder Z only; root stays [100, 200], Folder A stays [201, 202]
    store.cycle(collectionSortScope(100), 'bpm');
    assert.deepEqual(renderSnapshot(), [
        { id: 100, children: [102, 103, 101] },
        { id: 200, children: [201, 202] },
    ]);

    // Click 'bpm' again on Folder Z -> descends nested siblings in Folder Z only
    store.cycle(collectionSortScope(100), 'bpm');
    assert.deepEqual(renderSnapshot(), [
        { id: 100, children: [101, 103, 102] },
        { id: 200, children: [201, 202] },
    ]);

    // Click 'name' on root header -> reorders root [200, 100] while leaving Folder Z's bpm desc sort and Folder A's original order untouched
    store.cycle(ROOT_SORT_SCOPE, 'name');
    assert.deepEqual(renderSnapshot(), [
        { id: 200, children: [201, 202] },
        { id: 100, children: [101, 103, 102] },
    ]);

    // Click 'bpm' a third time on Folder Z -> disables Folder Z sort back to [101, 102, 103]
    store.cycle(collectionSortScope(100), 'bpm');
    assert.deepEqual(renderSnapshot(), [
        { id: 200, children: [201, 202] },
        { id: 100, children: [101, 102, 103] },
    ]);
});
