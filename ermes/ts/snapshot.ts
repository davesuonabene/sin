/**
 * ERMES Generic sin-snapshot Engine (TypeScript).
 * Symmetrical with ermes/py/snapshot.py, plus delta inspection,
 * promotion, revert, and shared-topology FX insertion helpers.
 */

export const SNAPSHOT_FORMAT = 'sin-snapshot';
export const SNAPSHOT_VERSION = 1;

export interface SinSnapshot {
    format: string;
    version: number;
    id: string;
    label?: string;
    root?: string;
    overrides: Record<string, Record<string, any>>;
    meta?: Record<string, any>;
}

export interface SnapshotDeltaEntry {
    nodeId: string;
    nodeName: string;
    path: string;
    companionPath?: string;
    label: string;
    baseValue: any;
    snapshotValue: any;
    isCrop: boolean;
}

export function valuesRoughlyEqual(a: any, b: any, epsilon: number = 1e-5): boolean {
    if (a === b) return true;
    if (typeof a === 'number' && typeof b === 'number') {
        if (Number.isNaN(a) && Number.isNaN(b)) return true;
        return Math.abs(a - b) <= epsilon;
    }
    if (typeof a === 'boolean' && typeof b === 'number') {
        return (a ? 1 : 0) === b;
    }
    if (typeof a === 'number' && typeof b === 'boolean') {
        return a === (b ? 1 : 0);
    }
    if (a == null || b == null) return a == null && b == null;
    if (typeof a === 'object' && typeof b === 'object') {
        try {
            return JSON.stringify(a) === JSON.stringify(b);
        } catch {
            return false;
        }
    }
    return false;
}

export function getNestedProp(properties: Record<string, any> | null | undefined, path: string): any {
    if (!properties || !path) return undefined;
    if (!path.includes('.')) {
        return properties[path];
    }

    const parts = path.split('.');
    if (parts[0] === 'field_operators' && parts.length >= 2) {
        const ops = properties.field_operators;
        if (!ops || typeof ops !== 'object') return undefined;
        return ops[parts.slice(1).join('.')];
    }
    if (parts[0] === 'chain' && parts.length >= 3) {
        const moduleId = parts[1];
        const chain = Array.isArray(properties.chain) ? properties.chain : [];
        const targetModule = chain.find((m: any) => m && String(m.id) === moduleId);
        if (!targetModule) return undefined;
        const subKey = parts[2];
        if (subKey === 'enabled') {
            return targetModule.enabled !== false;
        }
        if (subKey === 'params' && parts.length >= 4) {
            return targetModule.params?.[parts[3]];
        }
        return targetModule[subKey];
    }

    let curr: any = properties;
    for (const part of parts) {
        if (curr == null || typeof curr !== 'object') return undefined;
        curr = curr[part];
    }
    return curr;
}

export function setNestedProp(properties: Record<string, any>, path: string, value: any): void {
    if (!path) return;

    if (!path.includes('.')) {
        properties[path] = value;
        return;
    }

    const parts = path.split('.');
    if (parts[0] === 'field_operators' && parts.length >= 2) {
        const opKey = parts.slice(1).join('.');
        if (value == null || (typeof value === 'string' && !value.trim())) {
            if (properties.field_operators && typeof properties.field_operators === 'object') {
                delete properties.field_operators[opKey];
            }
            return;
        }
        if (!properties.field_operators || typeof properties.field_operators !== 'object') {
            properties.field_operators = {};
        }
        properties.field_operators[opKey] = value;
        return;
    }
    if (parts[0] === 'chain' && parts.length >= 3) {
        const moduleId = parts[1];
        if (!Array.isArray(properties.chain)) {
            properties.chain = [];
        }

        let targetModule = properties.chain.find((m: any) => m && String(m.id) === moduleId);
        if (!targetModule) {
            targetModule = { id: moduleId, type: 'gain', enabled: true, params: {} };
            properties.chain.push(targetModule);
        }

        const subKey = parts[2];
        if (subKey === 'enabled') {
            targetModule.enabled = Boolean(value);
        } else if (subKey === 'params' && parts.length >= 4) {
            const paramKey = parts[3];
            if (!targetModule.params || typeof targetModule.params !== 'object') {
                targetModule.params = {};
            }
            targetModule.params[paramKey] = value;
        } else {
            targetModule[subKey] = value;
        }
        return;
    }

    let curr = properties;
    for (let i = 0; i < parts.length - 1; i++) {
        const part = parts[i];
        if (!curr[part] || typeof curr[part] !== 'object') {
            curr[part] = {};
        }
        curr = curr[part];
    }
    curr[parts[parts.length - 1]] = value;
}

export function findCanonicalNode(graph: Record<string, any> | null | undefined, nodeId: string): Record<string, any> | null {
    if (!graph || !Array.isArray(graph.nodes)) return null;
    return graph.nodes.find((n: any) => n && String(n.id) === String(nodeId)) || null;
}

export function applySnapshot(
    graph: Record<string, any>,
    snapshot?: SinSnapshot | null,
    transientOverrides?: Record<string, Record<string, any>> | null
): Record<string, any> {
    const resolved = JSON.parse(JSON.stringify(graph));
    const nodes = resolved.nodes || [];
    const nodeMap = new Map<string, any>();
    for (const node of nodes) {
        if (node && node.id) {
            nodeMap.set(String(node.id), node);
        }
    }

    if (snapshot && typeof snapshot.overrides === 'object') {
        for (const [nodeId, propOverrides] of Object.entries(snapshot.overrides)) {
            const node = nodeMap.get(String(nodeId));
            if (node && propOverrides && typeof propOverrides === 'object') {
                if (!node.properties || typeof node.properties !== 'object') {
                    node.properties = {};
                }
                for (const [propPath, val] of Object.entries(propOverrides)) {
                    setNestedProp(node.properties, propPath, val);
                }
            }
        }
    }

    if (transientOverrides && typeof transientOverrides === 'object') {
        for (const [nodeId, propOverrides] of Object.entries(transientOverrides)) {
            const node = nodeMap.get(String(nodeId));
            if (node && propOverrides && typeof propOverrides === 'object') {
                if (!node.properties || typeof node.properties !== 'object') {
                    node.properties = {};
                }
                for (const [propPath, val] of Object.entries(propOverrides)) {
                    setNestedProp(node.properties, propPath, val);
                }
            }
        }
    }

    return resolved;
}

export function valuesApproximatelyEqual(a: any, b: any, epsilon: number = 1e-5): boolean {
    return valuesRoughlyEqual(a, b, epsilon);
}

export function isPathOverridden(
    snapshot: SinSnapshot | null | undefined,
    nodeId: string,
    path: string
): boolean {
    if (!snapshot?.overrides || typeof snapshot.overrides !== 'object') return false;
    const nodeOv = snapshot.overrides[nodeId];
    if (!nodeOv || typeof nodeOv !== 'object') return false;
    return path in nodeOv;
}

export function deleteOverridePath(snapshot: SinSnapshot, nodeId: string, path: string): boolean {
    return deleteSnapshotOverride(snapshot, nodeId, path);
}

export function setOverridePath(
    baseGraph: Record<string, any>,
    snapshot: SinSnapshot,
    nodeId: string,
    path: string,
    value: any
): boolean {
    return setSnapshotOverride(baseGraph, snapshot, nodeId, path, value);
}

export function promoteOverrideToBase(
    baseGraph: Record<string, any>,
    snapshots: SinSnapshot[],
    activeSnapshotId: string,
    nodeId: string,
    path: string,
    companionPath?: string
): boolean {
    return promoteSnapshotOverrideToBase(baseGraph, snapshots, activeSnapshotId, nodeId, path, companionPath);
}

export function deleteSnapshotOverride(snapshot: SinSnapshot, nodeId: string, path: string): boolean {
    if (!snapshot.overrides || typeof snapshot.overrides !== 'object') return false;
    const nodeOv = snapshot.overrides[nodeId];
    if (!nodeOv || !(path in nodeOv)) return false;
    delete nodeOv[path];
    if (Object.keys(nodeOv).length === 0) {
        delete snapshot.overrides[nodeId];
    }
    return true;
}

/**
 * Writes an override into `snapshot.overrides[nodeId][path]`, or prunes it if
 * `value` matches the corresponding value in `baseGraph` (resuming inheritance).
 */
export function setSnapshotOverride(
    baseGraph: Record<string, any>,
    snapshot: SinSnapshot,
    nodeId: string,
    path: string,
    value: any
): boolean {
    const baseNode = findCanonicalNode(baseGraph, nodeId);
    const baseVal = getNestedProp(baseNode?.properties, path);
    if (valuesRoughlyEqual(value, baseVal)) {
        return deleteSnapshotOverride(snapshot, nodeId, path);
    }
    if (!snapshot.overrides || typeof snapshot.overrides !== 'object') {
        snapshot.overrides = {};
    }
    const nodeOv = snapshot.overrides[nodeId] || (snapshot.overrides[nodeId] = {});
    if (path in nodeOv && valuesRoughlyEqual(nodeOv[path], value)) {
        return false;
    }
    nodeOv[path] = value;
    return true;
}

/**
 * Promotes a snapshot override value into `baseGraph`, clears it from `activeSnapshotId`,
 * and prunes matching overrides on other snapshots while preserving distinct custom deltas.
 */
export function promoteSnapshotOverrideToBase(
    baseGraph: Record<string, any>,
    snapshots: SinSnapshot[],
    activeSnapshotId: string,
    nodeId: string,
    path: string,
    companionPath?: string
): boolean {
    const activeSnap = snapshots.find(s => s && s.id === activeSnapshotId);
    const baseNode = findCanonicalNode(baseGraph, nodeId);
    if (!activeSnap || !baseNode) return false;

    const nodeOv = activeSnap.overrides?.[nodeId];
    if (!nodeOv || !(path in nodeOv)) return false;

    const pathsToPromote = companionPath && companionPath in nodeOv ? [path, companionPath] : [path];
    if (!baseNode.properties || typeof baseNode.properties !== 'object') {
        baseNode.properties = {};
    }

    for (const p of pathsToPromote) {
        const val = nodeOv[p];
        setNestedProp(baseNode.properties, p, val);
        deleteSnapshotOverride(activeSnap, nodeId, p);
        // Auto-prune any other snapshot whose override now equals the new Base value,
        // without touching snapshots that hold a different customized value.
        for (const other of snapshots) {
            if (!other || other.id === activeSnapshotId) continue;
            const otherVal = other.overrides?.[nodeId]?.[p];
            if (otherVal !== undefined && valuesRoughlyEqual(otherVal, val)) {
                deleteSnapshotOverride(other, nodeId, p);
            }
        }
    }

    return true;
}

/**
 * Shared-topology helper: when adding a new FX module while inside a Snapshot,
 * insert it into Base bypassed (`enabled: false`) and enable it only in `snapshot`.
 */
export function insertFxModuleInSnapshot(
    baseGraph: Record<string, any>,
    snapshot: SinSnapshot,
    nodeId: string,
    moduleDef: Record<string, any>,
    insertIndex?: number
): boolean {
    const baseNode = findCanonicalNode(baseGraph, nodeId);
    if (!baseNode || !moduleDef?.id) return false;

    if (!baseNode.properties || typeof baseNode.properties !== 'object') {
        baseNode.properties = {};
    }
    if (!Array.isArray(baseNode.properties.chain)) {
        baseNode.properties.chain = [];
    }

    const modId = String(moduleDef.id);
    const alreadyExists = baseNode.properties.chain.some((m: any) => m && String(m.id) === modId);
    if (!alreadyExists) {
        const baseCopy = JSON.parse(JSON.stringify(moduleDef));
        baseCopy.enabled = false;
        const chain: any[] = baseNode.properties.chain;
        const idx = typeof insertIndex === 'number'
            ? Math.max(0, Math.min(chain.length, insertIndex))
            : Math.max(0, chain.length - 1);
        chain.splice(idx, 0, baseCopy);
    }

    const desiredEnabled = moduleDef.enabled !== false;
    setSnapshotOverride(baseGraph, snapshot, nodeId, `chain.${modId}.enabled`, desiredEnabled);
    return true;
}

export function pruneRemovedFxModule(snapshots: SinSnapshot[], nodeId: string, moduleId: string): void {
    const prefix = `chain.${moduleId}.`;
    for (const snap of snapshots) {
        const nodeOv = snap?.overrides?.[nodeId];
        if (!nodeOv || typeof nodeOv !== 'object') continue;
        for (const key of Object.keys(nodeOv)) {
            if (key.startsWith(prefix)) {
                delete nodeOv[key];
            }
        }
        if (Object.keys(nodeOv).length === 0) {
            delete snap.overrides[nodeId];
        }
    }
}

export function pruneRemovedNode(snapshots: SinSnapshot[], nodeId: string): void {
    for (const snap of snapshots) {
        if (snap?.overrides && nodeId in snap.overrides) {
            delete snap.overrides[nodeId];
        }
    }
}

function formatModuleParamLabel(baseNode: Record<string, any> | null, path: string): string {
    if (path === 'crop_start') return 'Crop Start';
    if (path === 'crop_end') return 'Crop End';

    const parts = path.split('.');
    if (parts[0] === 'chain' && parts.length >= 3) {
        const modId = parts[1];
        const chain = Array.isArray(baseNode?.properties?.chain) ? baseNode!.properties.chain : [];
        const mod = chain.find((m: any) => m && String(m.id) === modId);
        const modName = String(mod?.name || modId);
        if (parts[2] === 'enabled') {
            return modId === 'mute' ? 'Mute' : `${modName} Bypass`;
        }
        if (parts[2] === 'params' && parts.length >= 4) {
            const paramKey = parts[3];
            if ((modId === 'pre' || modId.startsWith('pre_gain')) && (paramKey === 'gain_db' || paramKey === 'gain')) {
                return 'Pre-Gain';
            }
            if ((modId === 'fader' || modId.startsWith('post_gain')) && (paramKey === 'gain_db' || paramKey === 'gain')) {
                return modId === 'fader' ? 'Fader' : 'Post-Gain';
            }
            const prettyParam = paramKey.replace(/_/g, ' ');
            return `${modName} · ${prettyParam}`;
        }
    }
    return path.replace(/_/g, ' ');
}

export function listSnapshotDeltas(
    baseGraph: Record<string, any> | null | undefined,
    snapshot: SinSnapshot | null | undefined
): SnapshotDeltaEntry[] {
    if (!snapshot || !snapshot.overrides || typeof snapshot.overrides !== 'object') return [];
    const entries: SnapshotDeltaEntry[] = [];

    for (const [nodeId, nodeOv] of Object.entries(snapshot.overrides)) {
        if (!nodeOv || typeof nodeOv !== 'object') continue;
        const baseNode = findCanonicalNode(baseGraph, nodeId);
        const nodeName = String(baseNode?.properties?.node_name || baseNode?.name || nodeId);

        const keys = Object.keys(nodeOv);
        const skipped = new Set<string>();

        for (const path of keys) {
            if (skipped.has(path)) continue;

            // Collapse paired gain + gain_db overrides on the same gain module into a single dB row
            let displayPath = path;
            let companionPath: string | undefined;
            const gainMatch = path.match(/^chain\.([^.]+)\.params\.(gain|gain_db)$/);
            if (gainMatch) {
                const modId = gainMatch[1];
                const dbPath = `chain.${modId}.params.gain_db`;
                const linPath = `chain.${modId}.params.gain`;
                if (dbPath in nodeOv && linPath in nodeOv) {
                    displayPath = dbPath;
                    companionPath = linPath;
                    skipped.add(dbPath);
                    skipped.add(linPath);
                }
            }

            const baseValue = getNestedProp(baseNode?.properties, displayPath);
            const snapshotValue = nodeOv[displayPath];
            entries.push({
                nodeId,
                nodeName,
                path: displayPath,
                companionPath,
                label: formatModuleParamLabel(baseNode, displayPath),
                baseValue,
                snapshotValue,
                isCrop: displayPath === 'crop_start' || displayPath === 'crop_end',
            });
        }
    }

    // Sort non-crop FX/level deltas first, then crops
    entries.sort((a, b) => {
        if (a.isCrop !== b.isCrop) return a.isCrop ? 1 : -1;
        const nCmp = a.nodeName.localeCompare(b.nodeName, undefined, { numeric: true });
        return nCmp !== 0 ? nCmp : a.label.localeCompare(b.label);
    });
    return entries;
}

export function collectPlaylistSnapshotMeta(
    graph: Record<string, any> | null | undefined
): Record<string, { playlist_id: number; playlist_name?: string; item_ids: Array<string | number>; updated_at?: string }> {
    const out: Record<string, { playlist_id: number; playlist_name?: string; item_ids: Array<string | number>; updated_at?: string }> = {};
    if (!graph || typeof graph !== 'object') return out;
    const nodes = graph.format === 'sin-graph'
        ? (Array.isArray(graph.nodes) ? graph.nodes : [])
        : (Array.isArray(graph.graph?.nodes) ? graph.graph.nodes : []);
    for (const node of nodes) {
        if (!node || typeof node !== 'object') continue;
        const props = node.properties && typeof node.properties === 'object' ? node.properties : {};
        const src = props.source;
        if (!src || typeof src !== 'object' || src.type !== 'playlist' || src.id == null) continue;
        const nodeKey = String(props.canonical_id ?? node.id ?? '');
        if (!nodeKey) continue;
        const items = Array.isArray(props.selected_items) ? props.selected_items : [];
        const entry: { playlist_id: number; playlist_name?: string; item_ids: Array<string | number>; updated_at?: string } = {
            playlist_id: Number(src.id),
            playlist_name: src.name,
            item_ids: items.filter((it: any) => it && typeof it === 'object' && it.id != null).map((it: any) => it.id),
        };
        if (props.updated_at != null) entry.updated_at = String(props.updated_at);
        out[nodeKey] = entry;
    }
    return out;
}

export function diffSnapshot(
    baseGraph: Record<string, any>,
    modifiedGraph: Record<string, any>,
    snapshotId: string,
    label: string = '',
    root?: string,
    meta?: Record<string, any>
): SinSnapshot {
    const baseNodes = new Map<string, any>();
    for (const node of baseGraph.nodes || []) {
        if (node && node.id) baseNodes.set(String(node.id), node);
    }

    const overrides: Record<string, Record<string, any>> = {};

    for (const modNode of modifiedGraph.nodes || []) {
        if (!modNode || !modNode.id) continue;
        const nodeId = String(modNode.id);
        const baseNode = baseNodes.get(nodeId);
        if (!baseNode) continue;

        const baseProps = baseNode.properties || {};
        const modProps = modNode.properties || {};
        const nodeOverrides: Record<string, any> = {};

        const allKeys = new Set([...Object.keys(baseProps), ...Object.keys(modProps)]);
        for (const key of allKeys) {
            if (key === 'chain') {
                const baseChain = new Map<string, any>();
                for (const m of baseProps.chain || []) {
                    if (m && m.id) baseChain.set(String(m.id), m);
                }
                for (const mMod of modProps.chain || []) {
                    if (!mMod || !mMod.id) continue;
                    const modId = String(mMod.id);
                    const bMod = baseChain.get(modId) || {};
                    if (Boolean(mMod.enabled !== false) !== Boolean(bMod.enabled !== false)) {
                        nodeOverrides[`chain.${modId}.enabled`] = mMod.enabled !== false;
                    }
                    const mParams = mMod.params || {};
                    const bParams = bMod.params || {};
                    for (const [pKey, pVal] of Object.entries(mParams)) {
                        if (!valuesRoughlyEqual(pVal, bParams[pKey])) {
                            nodeOverrides[`chain.${modId}.params.${pKey}`] = pVal;
                        }
                    }
                }
            } else {
                const bVal = baseProps[key];
                const mVal = modProps[key];
                if (!valuesRoughlyEqual(bVal, mVal) && mVal !== undefined) {
                    nodeOverrides[key] = mVal;
                }
            }
        }

        if (Object.keys(nodeOverrides).length > 0) {
            overrides[nodeId] = nodeOverrides;
        }
    }

    const finalMeta: Record<string, any> = meta ? { ...meta } : {};
    if (!('playlists' in finalMeta)) {
        const plMeta = collectPlaylistSnapshotMeta(modifiedGraph);
        if (Object.keys(plMeta).length > 0) finalMeta.playlists = plMeta;
    }

    return {
        format: SNAPSHOT_FORMAT,
        version: SNAPSHOT_VERSION,
        id: snapshotId,
        label: label || snapshotId,
        root: root || modifiedGraph.output || 'master',
        overrides,
        meta: finalMeta,
    };
}

export function validateSnapshot(
    graph: Record<string, any>,
    snapshot: any
): { valid: boolean; errors: string[] } {
    const errors: string[] = [];

    if (!snapshot || typeof snapshot !== 'object') {
        return { valid: false, errors: ['Snapshot must be an object'] };
    }

    if (snapshot.format !== SNAPSHOT_FORMAT) {
        errors.push(`Invalid format: expected '${SNAPSHOT_FORMAT}', got '${snapshot.format}'`);
    }

    if (!snapshot.id) {
        errors.push("Snapshot must have a non-empty 'id'");
    }

    if (!snapshot.overrides || typeof snapshot.overrides !== 'object') {
        errors.push("Snapshot 'overrides' must be an object");
    } else {
        const nodeIds = new Set((graph?.nodes || []).map((n: any) => n?.id).filter(Boolean));
        for (const [nodeId, propDict] of Object.entries(snapshot.overrides)) {
            if (!nodeIds.has(nodeId)) {
                // Pass rather than hard failure
            }
            if (!propDict || typeof propDict !== 'object') {
                errors.push(`Overrides for node '${nodeId}' must be a dictionary of property paths`);
            }
        }
    }

    return { valid: errors.length === 0, errors };
}
