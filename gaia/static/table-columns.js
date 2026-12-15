(function initGaiaTableColumnsModule(globalScope) {
    'use strict';

    const ROOT_SORT_SCOPE = 'root';

    function collectionSortScope(collectionId) {
        return `collection:${Number(collectionId)}`;
    }

    function reorderColumns(order, sourceField, targetField, placeAfter, validFields = null) {
        if (!Array.isArray(order) || !sourceField || !targetField || sourceField === targetField) {
            return { order: Array.isArray(order) ? [...order] : [], changed: false };
        }
        if (validFields && (!validFields.has(sourceField) || !validFields.has(targetField))) {
            return { order: [...order], changed: false };
        }
        const sourceIndex = order.indexOf(sourceField);
        const targetIndex = order.indexOf(targetField);
        if (sourceIndex < 0 || targetIndex < 0) {
            return { order: [...order], changed: false };
        }

        const nextOrder = [...order];
        nextOrder.splice(sourceIndex, 1);
        const adjustedTargetIndex = nextOrder.indexOf(targetField);
        if (adjustedTargetIndex < 0) {
            return { order: [...order], changed: false };
        }
        nextOrder.splice(adjustedTargetIndex + (placeAfter ? 1 : 0), 0, sourceField);

        const changed = nextOrder.some((field, index) => field !== order[index]);
        return { order: nextOrder, changed };
    }

    function wouldVisibleOrderChange(order, visibleFields, sourceField, targetField, placeAfter, validFields = null) {
        if (!visibleFields || typeof visibleFields.has !== 'function') return false;
        const result = reorderColumns(order, sourceField, targetField, placeAfter, validFields);
        if (!result.changed) return false;
        const prevVisible = order.filter(field => visibleFields.has(field));
        const nextVisible = result.order.filter(field => visibleFields.has(field));
        if (prevVisible.length !== nextVisible.length) return true;
        return nextVisible.some((field, index) => field !== prevVisible[index]);
    }

    function nextSortSpec(currentSort, field, validFields = null) {
        if (!field || (validFields && !validFields.has(field))) return null;
        if (!currentSort || currentSort.field !== field) {
            return { field, direction: 'asc' };
        }
        if (currentSort.direction === 'asc') {
            return { field, direction: 'desc' };
        }
        return null;
    }

    function createScopedSortStore(validFields = null) {
        const scopes = new Map();

        function normalizeScope(scopeKey) {
            return scopeKey || ROOT_SORT_SCOPE;
        }

        function get(scopeKey = ROOT_SORT_SCOPE) {
            const spec = scopes.get(normalizeScope(scopeKey));
            return spec ? { field: spec.field, direction: spec.direction } : null;
        }

        function cycle(scopeKey = ROOT_SORT_SCOPE, field) {
            const key = normalizeScope(scopeKey);
            const next = nextSortSpec(scopes.get(key) || null, field, validFields);
            if (next) {
                scopes.set(key, next);
            } else {
                scopes.delete(key);
            }
            return next ? { field: next.field, direction: next.direction } : null;
        }

        function clearField(field) {
            if (!field) return false;
            let removed = false;
            for (const [key, spec] of scopes.entries()) {
                if (spec.field === field) {
                    scopes.delete(key);
                    removed = true;
                }
            }
            return removed;
        }

        function clearScope(scopeKey) {
            return scopes.delete(normalizeScope(scopeKey));
        }

        function clearAll() {
            scopes.clear();
        }

        function entries() {
            return Array.from(scopes.entries()).map(([key, spec]) => [key, { field: spec.field, direction: spec.direction }]);
        }

        return {
            get,
            cycle,
            clearField,
            clearScope,
            clearAll,
            entries,
        };
    }

    function naturalCompareStrings(left, right) {
        return String(left ?? '').localeCompare(String(right ?? ''), undefined, {
            numeric: true,
            sensitivity: 'base',
        });
    }

    function compareEntriesWithSort(a, b, sortSpec, { getSortValue, isNumericField, getTitle }) {
        if (!sortSpec || !sortSpec.field) return 0;
        const field = sortSpec.field;
        const dir = sortSpec.direction === 'desc' ? -1 : 1;
        const titleA = getTitle ? getTitle(a) : (a?.title || '');
        const titleB = getTitle ? getTitle(b) : (b?.title || '');

        if (isNumericField && isNumericField(field)) {
            const va = getSortValue(a, field);
            const vb = getSortValue(b, field);
            const missingA = va === null || va === undefined || !Number.isFinite(va);
            const missingB = vb === null || vb === undefined || !Number.isFinite(vb);
            if (missingA && missingB) return naturalCompareStrings(titleA, titleB);
            if (missingA) return 1;
            if (missingB) return -1;
            if (va !== vb) return (va - vb) * dir;
            return naturalCompareStrings(titleA, titleB);
        }

        const sa = String(getSortValue(a, field) ?? '').trim();
        const sb = String(getSortValue(b, field) ?? '').trim();
        if (!sa && !sb) return naturalCompareStrings(titleA, titleB);
        if (!sa) return 1;
        if (!sb) return -1;
        const cmp = naturalCompareStrings(sa, sb) * dir;
        return cmp !== 0 ? cmp : naturalCompareStrings(titleA, titleB);
    }

    function sortEntriesWithSpec(entries, sortSpec, options) {
        if (!Array.isArray(entries)) return [];
        if (!sortSpec || !sortSpec.field) return entries;
        return [...entries].sort((a, b) => compareEntriesWithSort(a, b, sortSpec, options));
    }

    const api = Object.freeze({
        ROOT_SORT_SCOPE,
        collectionSortScope,
        reorderColumns,
        wouldVisibleOrderChange,
        nextSortSpec,
        createScopedSortStore,
        naturalCompareStrings,
        compareEntriesWithSort,
        sortEntriesWithSpec,
    });

    if (globalScope && typeof globalScope === 'object') {
        globalScope.GaiaTableColumns = api;
    }
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})(typeof globalThis !== 'undefined' ? globalThis : window);
