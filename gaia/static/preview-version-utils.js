(function initGaiaPreviewVersionUtils(globalScope) {
    'use strict';

    function entryNumericId(entry) {
        if (!entry) return null;
        if (entry.numericId !== undefined && entry.numericId !== null && Number.isFinite(Number(entry.numericId))) {
            return Number(entry.numericId);
        }
        const raw = entry.itemId
            ?? (entry.kind === 'content' ? (entry.content?.child_id || entry.item?.id) : entry.item?.id)
            ?? entry.content?.child_id
            ?? entry.item?.id
            ?? (Number.isFinite(Number(entry.id)) ? Number(entry.id) : null);
        const num = Number(raw);
        return Number.isFinite(num) && num > 0 ? num : null;
    }

    function entryVersionStamp(entry) {
        if (!entry) return '';
        const item = entry.item || entry.content || entry;
        const sz = item?.size_bytes;
        const upd = item?.updated_at;
        const parts = [];
        if (sz !== undefined && sz !== null && sz !== '') parts.push(String(sz));
        if (upd !== undefined && upd !== null && upd !== '') parts.push(String(upd));
        return parts.join('_');
    }

    function appendVersionStamp(url, stamp) {
        if (!url) return '';
        const s = String(stamp || '').trim();
        if (!s) return String(url);
        const sep = String(url).includes('?') ? '&' : '?';
        return `${url}${sep}v=${encodeURIComponent(s)}`;
    }

    function isSameLoadedPreviewSource(active, next) {
        if (!active || !next) return false;
        if (!active.key || !next.key || String(active.key) !== String(next.key)) {
            return false;
        }
        const nextNum = Number(next.itemId);
        const hasNextNum = Number.isFinite(nextNum) && nextNum > 0;
        if (hasNextNum) {
            return Number(active.itemId) === nextNum;
        }
        if (next.streamUrl) {
            return String(active.streamUrl || '') === String(next.streamUrl);
        }
        return true;
    }

    function activeVersionLabelForEntry(entry) {
        if (!entry || !Array.isArray(entry.fileVersions) || entry.fileVersions.length <= 1) {
            return '';
        }
        const activeId = entryNumericId(entry);
        const match = entry.fileVersions.find(v => Number(v.id) === Number(activeId))
            || entry.fileVersions.find(v => String(v.id) === String(activeId))
            || entry.fileVersions[entry.fileVersions.length - 1];
        return match?.label ? String(match.label) : '';
    }

    function buildPreviewTargetsForEntry(entry, { selectedPlayableEntries = [], visiblePlayableEntries = [] } = {}) {
        const selectedList = Array.isArray(selectedPlayableEntries) ? selectedPlayableEntries : [];
        if (selectedList.length > 1) {
            const targets = selectedList.map(itemEntry => {
                const verLabel = activeVersionLabelForEntry(itemEntry);
                return {
                    id: `entry:${String(itemEntry.id)}`,
                    label: itemEntry.title || itemEntry.item?.title || String(itemEntry.id),
                    role: verLabel || itemEntry.type || itemEntry.item?.type || '',
                };
            });
            const activeEntry = (entry && selectedList.some(e => String(e.id) === String(entry.id)))
                ? entry
                : selectedList[0];
            const activeVer = activeVersionLabelForEntry(activeEntry);
            const baseTitle = activeEntry?.title || activeEntry?.item?.title || null;
            return {
                targets,
                activeTargetId: activeEntry ? `entry:${String(activeEntry.id)}` : null,
                displayLabel: baseTitle ? (activeVer ? `${baseTitle} (${activeVer})` : baseTitle) : null,
            };
        }

        if (entry && entry.fileVersionGroup && Array.isArray(entry.fileVersions) && entry.fileVersions.length > 1) {
            const activeId = entryNumericId(entry);
            const activeVer = entry.fileVersions.find(v => Number(v.id) === Number(activeId))
                || entry.fileVersions.find(v => String(v.id) === String(activeId))
                || entry.fileVersions[entry.fileVersions.length - 1];
            const baseTitle = entry.title || entry.item?.title || 'Preview';
            const targets = entry.fileVersions.map(v => ({
                id: `ver:${entry.fileVersionGroup}::${String(v.id)}`,
                label: baseTitle,
                role: String(v.label || ''),
            }));
            return {
                targets,
                activeTargetId: `ver:${entry.fileVersionGroup}::${String(activeVer.id)}`,
                displayLabel: activeVer?.label ? `${baseTitle} (${activeVer.label})` : baseTitle,
            };
        }

        const visibleList = Array.isArray(visiblePlayableEntries) ? visiblePlayableEntries : [];
        if (visibleList.length > 1) {
            const maxItems = 60;
            let slice = visibleList;
            if (visibleList.length > maxItems) {
                const idx = entry ? visibleList.findIndex(e => String(e.id) === String(entry.id)) : 0;
                const center = idx >= 0 ? idx : 0;
                const half = Math.floor(maxItems / 2);
                const start = Math.max(0, Math.min(visibleList.length - maxItems, center - half));
                slice = visibleList.slice(start, start + maxItems);
            }
            const targets = slice.map(itemEntry => {
                const verLabel = activeVersionLabelForEntry(itemEntry);
                return {
                    id: `entry:${String(itemEntry.id)}`,
                    label: itemEntry.title || itemEntry.item?.title || String(itemEntry.id),
                    role: verLabel || itemEntry.type || itemEntry.item?.type || '',
                };
            });
            const baseTitle = entry?.title || entry?.item?.title || null;
            return {
                targets,
                activeTargetId: entry ? `entry:${String(entry.id)}` : null,
                displayLabel: baseTitle,
            };
        }

        const singleTitle = entry?.title || entry?.item?.title || null;
        return {
            targets: [],
            activeTargetId: null,
            displayLabel: singleTitle,
        };
    }

    const api = {
        entryNumericId,
        entryVersionStamp,
        appendVersionStamp,
        isSameLoadedPreviewSource,
        activeVersionLabelForEntry,
        buildPreviewTargetsForEntry,
    };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    if (globalScope && typeof globalScope === 'object') {
        globalScope.GaiaPreviewVersionUtils = api;
    }
})(typeof window !== 'undefined' ? window : globalThis);
