/**
 * SnapshotController — Lightweight Base + Delta Snapshot state manager for SIN.
 *
 * Works uniformly for:
 * - Linked GAIA projects (`project.json`: canonical `graph` + `snapshots[]` + `active_snapshot_id`)
 * - Standalone SIN workspaces (`saves/*.json` & `/api/stage`)
 *
 * Core invariants:
 * 1. `baseGraph` (canonical `sin-graph`) is always the authoritative shared Base.
 * 2. Each `SinSnapshot` stores ONLY explicit deltas (`overrides`) relative to `baseGraph`.
 * 3. Editing in Base mode updates `baseGraph`; every snapshot without an override on that path
 *    automatically inherits the new Base value, while customized snapshot overrides stay intact.
 * 4. Editing in Snapshot mode writes ONLY changed params/bypasses/crops to `activeSnapshot.overrides`
 *    (auto-pruning when matching Base). Adding a new FX module in a Snapshot inserts it into Base
 *    bypassed (`enabled: false`) and enables it only in the active Snapshot.
 * 5. Live edits apply immediately to playback/timeline in memory, mark `dirty = true`, and
 *    persist to GAIA `project.json` only on explicit `save()` (`Cmd/Ctrl+S` or Footer Save).
 */

import {
    SNAPSHOT_FORMAT,
    SNAPSHOT_VERSION,
    type SinSnapshot,
    type SnapshotDeltaEntry,
    applySnapshot,
    deleteSnapshotOverride,
    findCanonicalNode,
    getNestedProp,
    insertFxModuleInSnapshot,
    listSnapshotDeltas,
    promoteSnapshotOverrideToBase,
    pruneRemovedFxModule,
    pruneRemovedNode,
    setSnapshotOverride,
    valuesRoughlyEqual,
} from '../../../ermes/ts/snapshot.ts';
import { dbToLinear, linearToDb, parseChainParamFieldKey } from '../dsp/processorRegistry.ts';

export type SnapshotControllerMode = 'gaia' | 'standalone';

export interface ParamDeltaInfo {
    isSnapshotMode: boolean;
    isOverridden: boolean;
    canonicalNodeId: string | null;
    path: string | null;
    companionPath?: string;
    baseValue: any;
    currentValue: any;
    snapshotLabel: string;
}

export interface SnapshotControllerState {
    mode: SnapshotControllerMode;
    projectId: number | null;
    projectTitle: string;
    projectRoot: string | null;
    activeSnapshotId: string | null;
    snapshots: SinSnapshot[];
    dirty: boolean;
    saving: boolean;
    lastError: string | null;
}

export interface SnapshotControllerCallbacks {
    getGraph: () => any | null;
    onApplyEffectiveComplete?: (opts: { resetTimelineZoom: boolean; snapshotChanged: boolean; hydrating?: boolean }) => void;
    onSaveStandalone?: () => Promise<void> | void;
    onNotifyStatus?: (message: string, isError?: boolean) => void;
    getHistoryPayloadForSave?: () => Record<string, any> | null;
    onSaveSuccess?: (serverHistory: any | null) => void;
    onSnapshotMutated?: (info: { label: string; snapshotId?: string | null }) => void;
    gaiaApiBase?: string;
}

const UI_ONLY_CHAIN_KEYS = new Set(['expanded', 'viewMode']);

const SHARED_UI_BASE_KEYS = new Set([
    'visualization_enabled',
    'visual_width',
    'visual_height',
    'color',
    'color_is_custom',
    'user_color',
    'shape',
    'icon',
    'render_enabled',
    'freeze_refresh',
    'scope_mode',
    'scope_window',
    'scope_gain',
    'visualization_type',
]);

const NON_SNAPSHOT_OVERRIDE_KEYS = new Set([
    ...SHARED_UI_BASE_KEYS,
    'canonical_id',
    'node_type',
    'node_name',
    'role',
    'parentId',
    'asset_modifier_id',
    'modifier_kind',
    'output_type',
    'is_main_preview',
    'selected_items',
    'source',
    'collapsed',
    'collapsed_step_modifiers',
    'collapsedDotMode',
    'pinned',
    'selected',
    'pos',
    'size',
    'bgcolor',
    'boxcolor',
    'waveform_info_open',
    'waveform_snap_enabled',
    'export_directory',
    'export_root',
    'export_subfolder',
    'export_pattern',
    'export_overwrite_mode',
    'key_proposal',
    'original_bpm_proposal',
    'key_is_local_override',
    'original_bpm_is_local_override',
    'field_units',
    'field_static_values',
    'field_dynamic_expressions',
    'field_dynamic_enabled',
    'trigger_count',
    'seed_salt',
    'locked_pool_seed',
    'locked_random_seed',
    'locked_field_seed',
    'chain',
    'field_operators',
]);

const NON_CAPTURE_OVERRIDE_KEYS = new Set([
    ...NON_SNAPSHOT_OVERRIDE_KEYS,
    'output_value',
    'output_item_id',
    'output_bpm',
    'output_key',
    'duration_seconds',
]);

const SAMPLE_FLAG_PAIRS = [
    ['repeat', 'sample_type', 'loop', 'one_shot'],
    ['warp', 'stretch_mode', 'time_stretch', 'pitch_shift'],
] as const;

const nodeDefaultsCache = new WeakMap<Function, Record<string, any>>();

function getNodeDefaultProperties(ln: any): Record<string, any> {
    const ctor = ln?.constructor;
    if (typeof ctor !== 'function' || ctor === Object) return {};
    const cached = nodeDefaultsCache.get(ctor);
    if (cached) return cached;
    const defaults: Record<string, any> = {};
    if (Array.isArray(ctor.fields)) {
        for (const f of ctor.fields) {
            if (f && f.key && f.default !== undefined) {
                defaults[f.key] = deepClone(f.default);
            }
        }
    }
    try {
        const inst = new ctor();
        if (inst?.properties && typeof inst.properties === 'object') {
            for (const [k, v] of Object.entries(inst.properties)) {
                if (v !== undefined) defaults[k] = deepClone(v);
            }
        }
    } catch {
        // Ignore constructors that require browser globals; field defaults still apply.
    }
    nodeDefaultsCache.set(ctor, defaults);
    return defaults;
}

function isAbsoluteOrPortablePath(raw: string): boolean {
    return /^([a-zA-Z]:[\\/]|\/|\\\\|volume:\/\/|vault:\/\/)/i.test(raw);
}

function deepClone<T>(value: T): T {
    return JSON.parse(JSON.stringify(value));
}

function isValidPositionTuple(pos: any): pos is [number, number] {
    return Array.isArray(pos)
        && pos.length >= 2
        && typeof pos[0] === 'number'
        && typeof pos[1] === 'number'
        && Number.isFinite(pos[0])
        && Number.isFinite(pos[1]);
}

function readCanonicalNodePosition(ln: any): [number, number] | null {
    if (!ln || typeof ln !== 'object') return null;
    if (typeof ln.getCanonicalPosition === 'function') {
        const pos = ln.getCanonicalPosition();
        if (isValidPositionTuple(pos)) return pos;
    }
    const rawPos = ln.pos;
    if (!rawPos || typeof rawPos[0] !== 'number' || typeof rawPos[1] !== 'number') {
        return null;
    }
    if (!Number.isFinite(rawPos[0]) || !Number.isFinite(rawPos[1])) {
        return null;
    }
    const off = ln._distanceCollapseOffset;
    const dx = (off && typeof off[0] === 'number' && Number.isFinite(off[0])) ? off[0] : 0;
    const dy = (off && typeof off[1] === 'number' && Number.isFinite(off[1])) ? off[1] : 0;
    return [Math.round(rawPos[0] - dx), Math.round(rawPos[1] - dy)];
}

function normalizeSharedUiProp(key: string, raw: unknown): { valid: boolean; value: any } {
    if (raw === undefined) return { valid: false, value: undefined };
    if (key === 'visualization_enabled') {
        return { valid: true, value: Boolean(raw) };
    }
    if (key === 'visual_width' || key === 'visual_height') {
        const num = Number(raw);
        if (!Number.isFinite(num) || num <= 0) return { valid: false, value: undefined };
        return { valid: true, value: Math.round(num) };
    }
    return { valid: true, value: deepClone(raw) };
}

function syncNodeUiPropsToBase(bn: Record<string, any>, ln: any, seedMissingOnly: boolean = false): boolean {
    if (!bn || !ln?.properties) return false;
    if (!bn.properties || typeof bn.properties !== 'object') bn.properties = {};
    let changed = false;
    for (const key of SHARED_UI_BASE_KEYS) {
        if (seedMissingOnly && bn.properties[key] !== undefined) continue;
        const norm = normalizeSharedUiProp(key, ln.properties[key]);
        if (!norm.valid) continue;
        if (!valuesRoughlyEqual(bn.properties[key], norm.value)) {
            bn.properties[key] = norm.value;
            changed = true;
        }
    }
    return changed;
}

function stripUiChainMeta(chain: any[]): any[] {
    if (!Array.isArray(chain)) return [];
    return chain
        .filter((m: any) => m && typeof m === 'object' && m.id)
        .map((m: any) => {
            const copy: Record<string, any> = {};
            for (const [k, v] of Object.entries(m)) {
                if (UI_ONLY_CHAIN_KEYS.has(k)) continue;
                copy[k] = k === 'params' && v && typeof v === 'object' ? { ...v } : deepClone(v);
            }
            return copy;
        });
}

function normalizeGainModuleParams(mod: any): void {
    if (!mod || mod.type !== 'gain' || !mod.params || typeof mod.params !== 'object') return;
    if (String(mod.id || '').toLowerCase() === 'mute') return;
    const p = mod.params;
    if (typeof p.gain_db === 'number' && Number.isFinite(p.gain_db)) {
        p.gain = Number(dbToLinear(p.gain_db).toFixed(6));
    } else if (typeof p.gain === 'number' && Number.isFinite(p.gain)) {
        p.gain_db = Number(linearToDb(p.gain).toFixed(2));
    }
}

function liteNodeTypeToCanonical(liteNode: any): string {
    const declared = String(liteNode?.properties?.node_type || '').trim();
    if (declared) return declared;
    const t = String(liteNode?.type || '');
    if (t === 'Audio/Sample') return 'sample';
    if (t === 'Audio/Sequence') return 'sequence';
    if (t === 'Audio/Arrangement') return 'arrangement';
    if (t === 'Audio/AssetFilter') return 'asset_filter';
    if (t === 'Audio/Random') return 'random';
    if (t === 'Audio/Modulator') return 'modulator';
    if (t === 'Audio/PreampDenoise') return 'preamp_denoise';
    if (t === 'Audio/VoiceIsolator') return 'voice_isolator';
    if (t === 'Audio/Null') return 'null';
    return 'track';
}

export function fieldKeyToSnapshotPath(fieldKey: string, node?: any): { path: string; companionPath?: string } {
    const chainParsed = parseChainParamFieldKey(fieldKey);
    if (chainParsed) {
        const path = `chain.${chainParsed.moduleId}.params.${chainParsed.paramKey}`;
        if (chainParsed.paramKey === 'gain_db') {
            return { path, companionPath: `chain.${chainParsed.moduleId}.params.gain` };
        }
        if (chainParsed.paramKey === 'gain') {
            const chain = Array.isArray(node?.properties?.chain) ? node.properties.chain : [];
            const mod = chain.find((m: any) => m && String(m.id) === chainParsed.moduleId);
            if (mod?.type === 'gain' && String(mod.id).toLowerCase() !== 'mute') {
                return { path: `chain.${chainParsed.moduleId}.params.gain_db`, companionPath: path };
            }
        }
        return { path };
    }
    return { path: fieldKey };
}

export class SnapshotController {
    private mode: SnapshotControllerMode = 'standalone';
    private projectId: number | null = null;
    private projectTitle: string = 'Workspace';
    private projectRoot: string | null = null;
    private gaiaSession: any | null = null;
    private baseGraph: Record<string, any> = { format: 'sin-graph', version: 1, settings: { bpm: 120, total_bars: 'auto' }, output: 'master', nodes: [], connections: [] };
    private snapshots: SinSnapshot[] = [];
    private activeSnapshotId: string | null = null;
    private dirty: boolean = false;
    private saving: boolean = false;
    private editVersion: number = 0;
    private activeSavePromise: Promise<boolean> | null = null;
    private lastError: string | null = null;
    private savedBaseline: {
        baseGraph: Record<string, any>;
        snapshots: SinSnapshot[];
        activeSnapshotId: string | null;
    } | null = null;
    private isApplying: boolean = false;
    private lastProjectedOverrideKeys = new Map<string, Set<string>>();
    private listeners = new Set<(state: SnapshotControllerState) => void>();
    private readonly callbacks: SnapshotControllerCallbacks;

    constructor(callbacks: SnapshotControllerCallbacks) {
        this.callbacks = callbacks;
    }

    public subscribe(listener: (state: SnapshotControllerState) => void): () => void {
        this.listeners.add(listener);
        listener(this.getState());
        return () => this.listeners.delete(listener);
    }

    private emit(): void {
        const state = this.getState();
        for (const fn of this.listeners) {
            try { fn(state); } catch { /* ignore listener errors */ }
        }
        if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('snapshot-state-changed', { detail: state }));
        }
    }

    public getState(): SnapshotControllerState {
        return {
            mode: this.mode,
            projectId: this.projectId,
            projectTitle: this.projectTitle,
            projectRoot: this.projectRoot,
            activeSnapshotId: this.activeSnapshotId,
            snapshots: this.snapshots,
            dirty: this.dirty,
            saving: this.saving,
            lastError: this.lastError,
        };
    }

    public isGaiaProject(): boolean {
        return this.mode === 'gaia' && this.projectId !== null;
    }

    public isDirty(): boolean {
        return this.dirty;
    }

    public isApplyingSnapshot(): boolean {
        return this.isApplying;
    }

    public getBaseGraph(): Record<string, any> {
        return this.baseGraph;
    }

    public getSnapshots(): SinSnapshot[] {
        return this.snapshots;
    }

    public getActiveSnapshotId(): string | null {
        return this.activeSnapshotId;
    }

    public getActiveSnapshot(): SinSnapshot | null {
        if (!this.activeSnapshotId) return null;
        return this.snapshots.find(s => s && s.id === this.activeSnapshotId) || null;
    }

    public getGaiaSession(): any | null {
        return this.gaiaSession;
    }

    public getProjectId(): number | null {
        return this.projectId;
    }

    public getProjectTitle(): string {
        return this.projectTitle;
    }

    public getCanonicalIdForNode(node: any): string | null {
        if (!node) return null;
        const existing = node.properties?.canonical_id;
        if (typeof existing === 'string' && existing.trim()) {
            return existing.trim();
        }
        if (node.id != null) {
            return `n-${node.id}`;
        }
        return null;
    }

    /**
     * Ensures every node in a LiteGraph has a stable `properties.canonical_id`
     * matching `this.baseGraph`. Used both after loading a GAIA session and on standalone stages.
     */
    public ensureLiteGraphCanonicalIds(graph: any): void {
        const nodes: any[] = Array.isArray(graph?._nodes) ? graph._nodes : [];
        const baseNodes: any[] = Array.isArray(this.baseGraph?.nodes) ? this.baseGraph.nodes : [];

        // If converting from an older saved workspace lacking canonical_id, fall back to
        // matching by asset_ref / library_item_id or node_name + type where unique.
        const usedIds = new Set<string>();
        for (const n of nodes) {
            if (typeof n?.properties?.canonical_id === 'string' && n.properties.canonical_id.trim()) {
                usedIds.add(n.properties.canonical_id.trim());
            }
        }

        for (const n of nodes) {
            if (!n || typeof n !== 'object') continue;
            if (!n.properties) n.properties = {};
            if (typeof n.properties.canonical_id === 'string' && n.properties.canonical_id.trim()) {
                continue;
            }
            // Try best-effort match against baseGraph
            const nType = liteNodeTypeToCanonical(n);
            const itemId = n.properties.asset_ref ?? n.properties.library_item_id;
            let matchedId: string | null = null;
            if (nType === 'sample' && itemId != null) {
                const hit = baseNodes.find(bn => bn && !usedIds.has(bn.id) && bn.type === 'sample' && String(bn.properties?.asset_ref ?? bn.properties?.library_item_id) === String(itemId));
                if (hit) matchedId = String(hit.id);
            }
            if (!matchedId && n.properties.node_name) {
                const candidates = baseNodes.filter(bn => bn && !usedIds.has(bn.id) && bn.type === nType && (bn.properties?.node_name || bn.name) === n.properties.node_name);
                if (candidates.length === 1) {
                    matchedId = String(candidates[0].id);
                }
            }
            const assigned = matchedId || `n-${n.id}`;
            n.properties.canonical_id = assigned;
            usedIds.add(assigned);
        }
    }

    /**
     * Builds a canonical `sin-graph` representation from a standalone LiteGraph canvas.
     */
    public buildCanonicalFromLiteGraph(graph: any): Record<string, any> {
        this.ensureLiteGraphCanonicalIds(graph);
        const liteNodes: any[] = Array.isArray(graph?._nodes) ? graph._nodes : [];
        const gp = graph?.extra?.global_parameters || { bpm: 120, total_bars: 4, key: 'C' };
        const idByNum = new Map<number, string>();
        const nodes: any[] = [];

        for (const n of liteNodes) {
            const cid = this.getCanonicalIdForNode(n) || `n-${n.id}`;
            idByNum.set(Number(n.id), cid);
            const ntype = liteNodeTypeToCanonical(n);
            const props: Record<string, any> = {};
            for (const [k, v] of Object.entries(n.properties || {})) {
                if (k === 'canonical_id') continue;
                if (k === 'chain' && Array.isArray(v)) {
                    const cleaned = stripUiChainMeta(v);
                    cleaned.forEach(normalizeGainModuleParams);
                    props.chain = cleaned;
                } else if (v !== undefined) {
                    props[k] = deepClone(v);
                }
            }
            nodes.push({
                id: cid,
                type: ntype,
                name: String(n.properties?.node_name || n.title || cid),
                ...(n.properties?.role ? { role: n.properties.role } : {}),
                position: readCanonicalNodePosition(n) || [0, 0],
                properties: props,
            });
        }

        const linksObj = graph?.links || {};
        const linkList = Array.isArray(linksObj) ? linksObj : Object.values(linksObj);
        const connections: any[] = [];
        for (const l of linkList) {
            if (!l) continue;
            const orig = Array.isArray(l) ? Number(l[1]) : Number((l as any).origin_id);
            const targ = Array.isArray(l) ? Number(l[3]) : Number((l as any).target_id);
            const fromCid = idByNum.get(orig);
            const toCid = idByNum.get(targ);
            if (fromCid && toCid) {
                connections.push({ from: fromCid, to: toCid, type: 'audio' });
            }
        }

        const mainPreviewNum = graph?.extra?.main_preview?.node_id;
        const outputId = (mainPreviewNum != null && idByNum.get(Number(mainPreviewNum)))
            || nodes.find(n => n.role === 'master')?.id
            || nodes[0]?.id
            || 'master';

        return {
            format: 'sin-graph',
            version: 1,
            settings: {
                bpm: Number(gp.bpm || 120),
                total_bars: Number(gp.total_bars) <= 0 ? 'auto' : Number(gp.total_bars || 4),
                key: String(gp.key || 'C'),
            },
            output: outputId,
            nodes,
            connections,
        };
    }

    /**
     * Loads a linked GAIA project session into the controller.
     * Call after `graph.configure(...)` so LiteGraph nodes are ready to receive `activeSnapshotId`.
     */
    public loadGaiaSession(gaiaSession: any, liteGraph: any): void {
        this.mode = 'gaia';
        this.projectId = Number(gaiaSession.project_id);
        this.projectTitle = String(gaiaSession.title || `Project #${this.projectId}`);
        this.projectRoot = typeof gaiaSession.project_root === 'string' ? gaiaSession.project_root : null;
        this.gaiaSession = gaiaSession;

        const rawGraph = gaiaSession.session_data?.graph;
        this.baseGraph = rawGraph && typeof rawGraph === 'object'
            ? deepClone(rawGraph)
            : this.buildCanonicalFromLiteGraph(liteGraph);

        // Normalize gain_db alongside gain on baseGraph gain modules so SIN inspector & deltas stay consistent
        for (const bn of this.baseGraph.nodes || []) {
            if (Array.isArray(bn?.properties?.chain)) {
                for (const mod of bn.properties.chain) {
                    normalizeGainModuleParams(mod);
                }
            }
        }

        const rawSnaps = Array.isArray(gaiaSession.session_data?.snapshots)
            ? deepClone(gaiaSession.session_data.snapshots)
            : [];
        this.snapshots = rawSnaps;

        const initialSnapId = gaiaSession.session_data?.active_snapshot_id ?? null;
        this.activeSnapshotId = initialSnapId && this.snapshots.some(s => s.id === initialSnapId)
            ? initialSnapId
            : null;

        this.ensureLiteGraphCanonicalIds(liteGraph);
        this.syncLayoutFromLiteGraph(liteGraph, { silent: true, seedMissingOnly: true });
        this.lastProjectedOverrideKeys.clear();
        this.captureBaseline();
        this.dirty = false;
        this.lastError = null;

        if (this.activeSnapshotId) {
            this.applyEffectiveToLiteGraph(liteGraph, { resetTimelineZoom: true, snapshotChanged: true, hydrating: true });
        }
        this.emit();
    }

    /**
     * Loads a standalone SIN workspace/stage (optionally restoring embedded `snapshots_state`).
     */
    public loadStandaloneStage(
        liteGraph: any,
        title: string = 'Workspace',
        embeddedState?: { base_graph?: any; snapshots?: SinSnapshot[]; active_snapshot_id?: string | null } | null
    ): void {
        this.mode = 'standalone';
        this.projectId = null;
        this.projectTitle = title || 'Workspace';
        this.projectRoot = null;
        this.gaiaSession = null;

        if (embeddedState?.base_graph && typeof embeddedState.base_graph === 'object') {
            this.baseGraph = deepClone(embeddedState.base_graph);
            this.snapshots = Array.isArray(embeddedState.snapshots) ? deepClone(embeddedState.snapshots) : [];
            const activeId = embeddedState.active_snapshot_id ?? null;
            this.activeSnapshotId = activeId && this.snapshots.some(s => s.id === activeId) ? activeId : null;
            this.ensureLiteGraphCanonicalIds(liteGraph);
            this.syncLayoutFromLiteGraph(liteGraph, { silent: true, seedMissingOnly: true });
        } else {
            this.baseGraph = this.buildCanonicalFromLiteGraph(liteGraph);
            this.snapshots = [];
            this.activeSnapshotId = null;
        }

        this.lastProjectedOverrideKeys.clear();
        this.captureBaseline();
        this.dirty = false;
        this.lastError = null;
        if (this.activeSnapshotId) {
            this.applyEffectiveToLiteGraph(liteGraph, { resetTimelineZoom: true, snapshotChanged: true, hydrating: true });
        }
        this.emit();
    }

    public exportStandaloneSnapshotState(): {
        base_graph: Record<string, any>;
        snapshots: SinSnapshot[];
        active_snapshot_id: string | null;
    } | null {
        if (this.snapshots.length === 0) return null;
        return {
            base_graph: deepClone(this.baseGraph),
            snapshots: deepClone(this.snapshots),
            active_snapshot_id: this.activeSnapshotId,
        };
    }

    public exportHistoryState(): {
        baseGraph: Record<string, any>;
        snapshots: SinSnapshot[];
        activeSnapshotId: string | null;
    } {
        return {
            baseGraph: deepClone(this.baseGraph),
            snapshots: deepClone(this.snapshots),
            activeSnapshotId: this.activeSnapshotId,
        };
    }

    public restoreHistoryState(
        slice: {
            baseGraph: Record<string, any>;
            snapshots: SinSnapshot[];
            activeSnapshotId: string | null;
        },
        liteGraph: any,
        opts: { applyToGraph?: boolean; restoreLayout?: boolean; snapshotChanged?: boolean } = {}
    ): void {
        if (!slice) return;
        this.baseGraph = deepClone(slice.baseGraph || { format: 'sin-graph', version: 1, settings: { bpm: 120, total_bars: 'auto' }, output: 'master', nodes: [], connections: [] });
        this.snapshots = Array.isArray(slice.snapshots) ? deepClone(slice.snapshots) : [];
        const nextSnapId = slice.activeSnapshotId ?? null;
        const prevSnapId = this.activeSnapshotId;
        this.activeSnapshotId = nextSnapId && this.snapshots.some(s => s && s.id === nextSnapId) ? nextSnapId : null;
        this.editVersion += 1;

        if (this.savedBaseline) {
            const matchesBaseline = (
                JSON.stringify(this.baseGraph) === JSON.stringify(this.savedBaseline.baseGraph)
                && JSON.stringify(this.snapshots) === JSON.stringify(this.savedBaseline.snapshots)
                && this.activeSnapshotId === this.savedBaseline.activeSnapshotId
            );
            this.dirty = !matchesBaseline;
        } else {
            this.dirty = true;
        }
        this.lastError = null;

        if (opts.applyToGraph !== false && liteGraph) {
            this.applyEffectiveToLiteGraph(liteGraph, {
                resetTimelineZoom: prevSnapId !== this.activeSnapshotId,
                snapshotChanged: opts.snapshotChanged ?? (prevSnapId !== this.activeSnapshotId),
                restoreLayout: opts.restoreLayout ?? true,
            });
        }
        this.emit();
    }

    private captureBaseline(): void {
        this.savedBaseline = {
            baseGraph: deepClone(this.baseGraph),
            snapshots: deepClone(this.snapshots),
            activeSnapshotId: this.activeSnapshotId,
        };
    }

    public setTitle(title: string): void {
        this.projectTitle = title || 'Workspace';
        this.emit();
    }

    /**
     * Switches the active editing/audition view between Base (`null`) and a Snapshot (`id`).
     * Preserves all unsaved in-memory edits across Base and Snapshots until Save or Revert.
     */
    public selectSnapshot(snapshotId: string | null): boolean {
        const nextId = snapshotId && this.snapshots.some(s => s.id === snapshotId) ? snapshotId : null;
        if (nextId === this.activeSnapshotId) return false;
        this.activeSnapshotId = nextId;

        const graph = this.callbacks.getGraph();
        if (graph) {
            this.applyEffectiveToLiteGraph(graph, { resetTimelineZoom: true, snapshotChanged: true });
        }
        this.emit();
        return true;
    }

    private resolveCanonicalFilepath(rawPath: string, itemIdHint?: unknown): string {
        if (!rawPath || isAbsoluteOrPortablePath(rawPath)) {
            return rawPath;
        }
        const normStr = rawPath.replace(/\\/g, '/');
        const cleanedHint = (itemIdHint != null && !String(itemIdHint).startsWith('ext:')) ? String(itemIdHint) : '';
        const layers: any[] = Array.isArray(this.gaiaSession?.layers) ? this.gaiaSession.layers : [];
        const matchedLayer = layers.find((layer: any) => {
            if (!layer || typeof layer !== 'object') return false;
            if (cleanedHint && layer.item_id != null && String(layer.item_id) === cleanedHint) return true;
            if (typeof layer.filepath === 'string' && layer.filepath.replace(/\\/g, '/') === normStr) return true;
            return false;
        });
        if (matchedLayer?.absolute_path) {
            return String(matchedLayer.absolute_path);
        }
        if (this.projectRoot) {
            return `${this.projectRoot.replace(/[\\/]+$/, '')}/${normStr.replace(/^\/+/, '')}`;
        }
        return rawPath;
    }

    /**
     * Applies `applySnapshot(baseGraph, activeSnapshot)` in-place onto live LiteGraph nodes,
     * preserving UI-only state (`expanded`, `viewMode`, absolute filepaths, Dockview panels).
     */
    public applyEffectiveToLiteGraph(
        liteGraph: any,
        opts: { resetTimelineZoom?: boolean; snapshotChanged?: boolean; restoreLayout?: boolean; hydrating?: boolean } = {}
    ): void {
        if (!liteGraph) return;
        const activeSnap = this.getActiveSnapshot();
        const effective = activeSnap ? applySnapshot(this.baseGraph, activeSnap) : deepClone(this.baseGraph);
        const effNodeMap = new Map<string, any>();
        for (const cn of effective.nodes || []) {
            if (cn && cn.id) effNodeMap.set(String(cn.id), cn);
        }

        // Collect all top-level keys overridden by any snapshot (or previously projected)
        // so switching back to Base or another snapshot cleanly restores absent keys.
        const touchedKeysByNode = new Map<string, Set<string>>();
        const addTouched = (nodeId: string, key: string) => {
            if (!key || NON_SNAPSHOT_OVERRIDE_KEYS.has(key) || key.startsWith('chain.') || key.startsWith('field_operators.')) return;
            let set = touchedKeysByNode.get(nodeId);
            if (!set) {
                set = new Set<string>();
                touchedKeysByNode.set(nodeId, set);
            }
            set.add(key);
        };
        for (const snap of this.snapshots) {
            if (!snap?.overrides || typeof snap.overrides !== 'object') continue;
            for (const [nodeId, nodeOv] of Object.entries(snap.overrides)) {
                if (!nodeOv || typeof nodeOv !== 'object') continue;
                for (const rawKey of Object.keys(nodeOv)) {
                    addTouched(String(nodeId), rawKey);
                }
            }
        }
        for (const [nodeId, prevKeys] of this.lastProjectedOverrideKeys.entries()) {
            for (const k of prevKeys) {
                addTouched(nodeId, k);
            }
        }

        const liteNodes: any[] = Array.isArray(liteGraph._nodes) ? liteGraph._nodes : [];
        const nextProjectedKeys = new Map<string, Set<string>>();
        this.isApplying = true;
        try {
            for (const ln of liteNodes) {
                const cid = this.getCanonicalIdForNode(ln);
                if (!cid) continue;
                const cn = effNodeMap.get(cid);
                if (!cn || !cn.properties) continue;
                if (!ln.properties || typeof ln.properties !== 'object') ln.properties = {};

                const prevFilepath = String(ln.properties.filepath || '');
                const prevSlotPaths = Array.isArray(ln.properties.slots)
                    ? ln.properties.slots.map((s: any) => String(s?.filepath || ''))
                    : [];

                if (opts.restoreLayout) {
                    if (isValidPositionTuple(cn.position) && ln.pos) {
                        ln.pos[0] = cn.position[0];
                        ln.pos[1] = cn.position[1];
                    }
                    let layoutPropsChanged = false;
                    for (const uiKey of SHARED_UI_BASE_KEYS) {
                        if (uiKey in cn.properties) {
                            const nextUiVal = deepClone(cn.properties[uiKey]);
                            if (!valuesRoughlyEqual(ln.properties[uiKey], nextUiVal)) {
                                ln.properties[uiKey] = nextUiVal;
                                layoutPropsChanged = true;
                            }
                        } else if (uiKey in ln.properties) {
                            delete ln.properties[uiKey];
                            layoutPropsChanged = true;
                        }
                    }
                    if (layoutPropsChanged || isValidPositionTuple(cn.position)) {
                        if (typeof ln.computeSize === 'function') {
                            ln.size = ln.computeSize();
                        }
                        if ('isVisualizationActive' in ln) {
                            ln.resizable = Boolean(ln.isVisualizationActive);
                        }
                        if (typeof ln.updateButtonLayout === 'function') {
                            ln.updateButtonLayout();
                        }
                        if (typeof ln.setDirtyCanvas === 'function') {
                            ln.setDirtyCanvas(true, true);
                        }
                    }
                }

                // Preserve existing UI expansion/viewMode per FX module
                const uiMetaByModId = new Map<string, { expanded?: boolean; viewMode?: string }>();
                if (Array.isArray(ln.properties?.chain)) {
                    for (const m of ln.properties.chain) {
                        if (m && m.id) {
                            uiMetaByModId.set(String(m.id), {
                                expanded: m.expanded,
                                viewMode: m.viewMode,
                            });
                        }
                    }
                }

                // 1. Update FX chain if present on canonical node
                if (Array.isArray(cn.properties.chain)) {
                    const nextChain = deepClone(cn.properties.chain).map((m: any) => {
                        if (!m || typeof m !== 'object') return m;
                        normalizeGainModuleParams(m);
                        const ui = uiMetaByModId.get(String(m.id));
                        if (ui) {
                            if (ui.expanded !== undefined) m.expanded = ui.expanded;
                            if (ui.viewMode !== undefined) m.viewMode = ui.viewMode;
                        }
                        return m;
                    });
                    ln.properties.chain = nextChain;
                    if (typeof ln.onPropertyChanged === 'function') {
                        ln.onPropertyChanged('chain', nextChain);
                    }
                }

                // 2. Project all canonical overridable properties (excluding UI/topology/special keys)
                const itemIdHint = cn.properties.asset_ref ?? cn.properties.library_item_id;
                const isSampleNode = ln.type === 'Audio/Sample' || ln.properties?.node_type === 'sample' || cn.type === 'sample';
                const isSequenceNode = ln.type === 'Audio/Sequence' || ln.properties?.node_type === 'sequence' || cn.type === 'sequence';
                const nodeDefaults = getNodeDefaultProperties(ln);
                const setProp = (key: string, nextVal: any) => {
                    if (!valuesRoughlyEqual(ln.properties[key], nextVal)) {
                        ln.properties[key] = nextVal;
                        ln.onPropertyChanged?.(key, nextVal);
                    }
                };

                for (const [key, rawVal] of Object.entries(cn.properties)) {
                    if (NON_SNAPSHOT_OVERRIDE_KEYS.has(key) || rawVal === undefined) continue;
                    let nextVal: any;
                    if (key === 'filepath') {
                        nextVal = this.resolveCanonicalFilepath(String(rawVal ?? ''), itemIdHint);
                    } else if (key === 'slots' && Array.isArray(rawVal)) {
                        nextVal = deepClone(rawVal).map((slot: any) => {
                            if (slot && typeof slot === 'object' && typeof slot.filepath === 'string' && slot.filepath.trim()) {
                                slot.filepath = this.resolveCanonicalFilepath(slot.filepath, slot.library_item_id ?? itemIdHint);
                            }
                            return slot;
                        });
                    } else {
                        nextVal = deepClone(rawVal);
                    }
                    setProp(key, nextVal);
                }

                // Restore/remove any key touched by a snapshot that is absent from the target effective node
                const touchedKeys = touchedKeysByNode.get(cid);
                if (touchedKeys) {
                    for (const key of touchedKeys) {
                        if (key in cn.properties) continue;
                        if (key === 'slots') {
                            ln.properties.active_slot = 0;
                            if ('activeSlotIndex' in ln) ln.activeSlotIndex = 0;
                            if ('selectedSlotIndices' in ln) ln.selectedSlotIndices = [0];
                            delete ln.properties.slots;
                            ln.onPropertyChanged?.('slots', undefined);
                        } else if (key in nodeDefaults) {
                            setProp(key, deepClone(nodeDefaults[key]));
                        } else if (key in ln.properties) {
                            delete ln.properties[key];
                            ln.onPropertyChanged?.(key, undefined);
                        }
                    }
                }

                // Keep paired SampleNode flags coherent (repeat/sample_type, warp/stretch_mode)
                if (isSampleNode) {
                    for (const [boolKey, strKey, trueVal, falseVal] of SAMPLE_FLAG_PAIRS) {
                        const hasBool = boolKey in cn.properties;
                        const hasStr = strKey in cn.properties;
                        const touched = Boolean(touchedKeys && (touchedKeys.has(boolKey) || touchedKeys.has(strKey)));
                        if (hasStr && !hasBool) {
                            setProp(boolKey, String(cn.properties[strKey]).toLowerCase() === trueVal);
                        } else if (hasBool && !hasStr) {
                            setProp(strKey, ln.properties[boolKey] ? trueVal : falseVal);
                        } else if (!hasBool && !hasStr && touched) {
                            const defBool = boolKey in nodeDefaults
                                ? Boolean(nodeDefaults[boolKey])
                                : String(nodeDefaults[strKey] ?? falseVal).toLowerCase() === trueVal;
                            setProp(boolKey, defBool);
                            setProp(strKey, defBool ? trueVal : falseVal);
                        }
                    }
                    if (!('crop_start' in cn.properties) && ln.properties.crop_start !== 0) ln.properties.crop_start = 0;
                    if (!('crop_end' in cn.properties) && ln.properties.crop_end !== 1) ln.properties.crop_end = 1;
                }

                // 2b. Hydrate read-only `field_operators` overrides from canonical effective node (snapshot-scoped)
                if (cn.properties.field_operators && typeof cn.properties.field_operators === 'object') {
                    const nextOps = deepClone(cn.properties.field_operators);
                    if (!valuesRoughlyEqual(ln.properties.field_operators, nextOps)) {
                        ln.properties.field_operators = nextOps;
                    }
                } else if (ln.properties.field_operators !== undefined) {
                    delete ln.properties.field_operators;
                }

                // Record active snapshot's overridden keys for restoration on subsequent switches
                const nodeOv = activeSnap?.overrides?.[cid];
                if (nodeOv && typeof nodeOv === 'object') {
                    const projKeys = new Set<string>();
                    for (const rawKey of Object.keys(nodeOv)) {
                        if (!NON_SNAPSHOT_OVERRIDE_KEYS.has(rawKey) && !rawKey.startsWith('chain.') && !rawKey.startsWith('field_operators.')) {
                            projKeys.add(rawKey);
                        }
                    }
                    if (projKeys.size > 0) {
                        nextProjectedKeys.set(cid, projKeys);
                    }
                }

                // 3. Keep SampleNode/SequenceNode slots[] & top-level properties synchronized, invalidate stale caches, and pin snapshot assets
                if (isSampleNode || isSequenceNode) {
                    const hasSlotsOverride = Boolean(nodeOv && 'slots' in nodeOv);
                    const slotsArr = Array.isArray(ln.properties.slots) ? ln.properties.slots : null;
                    const activeIdx = Math.min(
                        Math.max(0, Number(ln.properties.active_slot ?? 0) || 0),
                        Math.max(0, (slotsArr?.length || 1) - 1)
                    );
                    ln.properties.active_slot = activeIdx;
                    if ('activeSlotIndex' in ln) ln.activeSlotIndex = activeIdx;
                    if ('selectedSlotIndices' in ln) ln.selectedSlotIndices = [activeIdx];

                    const activeSlot = slotsArr && slotsArr[activeIdx] && typeof slotsArr[activeIdx] === 'object'
                        ? slotsArr[activeIdx]
                        : null;
                    const declaredSlotKeys = (ln.constructor as any)?.slotPropertyKeys as readonly string[] | undefined;
                    const slotKeys: string[] = Array.isArray(declaredSlotKeys)
                        ? declaredSlotKeys.filter(k => !NON_SNAPSHOT_OVERRIDE_KEYS.has(k))
                        : [...new Set([...(activeSlot ? Object.keys(activeSlot) : []), 'filepath', 'crop_start', 'crop_end'])];

                    if (hasSlotsOverride && activeSlot) {
                        for (const sKey of slotKeys) {
                            if (nodeOv && sKey in nodeOv) {
                                if (ln.properties[sKey] !== undefined) activeSlot[sKey] = deepClone(ln.properties[sKey]);
                            } else if (activeSlot[sKey] !== undefined) {
                                ln.properties[sKey] = deepClone(activeSlot[sKey]);
                            }
                        }
                    } else {
                        if (activeSlot && isSampleNode) {
                            if (ln.properties.library_item_id == null) delete activeSlot.library_item_id;
                            if (ln.properties.original_bpm == null) delete activeSlot.original_bpm;
                            if (ln.properties.duration_seconds == null) delete activeSlot.duration_seconds;
                        }
                        if (typeof ln.syncActiveSlotFromProperties === 'function') {
                            ln.syncActiveSlotFromProperties();
                        } else if (activeSlot) {
                            for (const sKey of slotKeys) {
                                if (sKey in ln.properties && ln.properties[sKey] !== undefined) {
                                    activeSlot[sKey] = deepClone(ln.properties[sKey]);
                                } else if (isSampleNode) {
                                    delete activeSlot[sKey];
                                }
                            }
                        }
                    }

                    const nextFilepath = String(ln.properties.filepath || '');
                    if (isSampleNode) {
                        if (nextFilepath !== prevFilepath && !('duration_seconds' in cn.properties)) {
                            delete ln.properties.duration_seconds;
                            if (Array.isArray(ln.properties.slots) && ln.properties.slots[activeIdx]) {
                                delete ln.properties.slots[activeIdx].duration_seconds;
                            }
                        }
                        const nextSlotPaths = Array.isArray(ln.properties.slots)
                            ? ln.properties.slots.map((s: any) => String(s?.filepath || ''))
                            : [];
                        const slotPathsChanged = nextSlotPaths.length !== prevSlotPaths.length
                            || nextSlotPaths.some((p: string, i: number) => p !== prevSlotPaths[i]);
                        if (nextFilepath !== prevFilepath || slotPathsChanged) {
                            if (typeof ln.invalidateAudioCaches === 'function') {
                                ln.invalidateAudioCaches();
                            } else {
                                if ('audioBuffer' in ln && ln.loadedFilepath !== nextFilepath) ln.audioBuffer = null;
                                if ('loadedFilepath' in ln && ln.loadedFilepath !== nextFilepath) ln.loadedFilepath = '';
                                if ('audioPeaks' in ln && ln.loadedPeaksFilepath !== nextFilepath) ln.audioPeaks = null;
                                if ('loadedPeaksFilepath' in ln && ln.loadedPeaksFilepath !== nextFilepath) ln.loadedPeaksFilepath = '';
                            }
                        }
                    } else if ('_cachedCompositedBuffer' in ln) {
                        ln._cachedCompositedBuffer = null;
                    }

                    // Mark snapshot-pinned SampleNode/SequenceNode assets so pool resolution does not overwrite them
                    const hasSlotAsset = (s: any) => Boolean(s?.filepath)
                        || (isSequenceNode && Array.isArray(s?.sequence) && s.sequence.length > 0);
                    const hasSnapshotAssetPin = Boolean(
                        activeSnap
                        && nodeOv
                        && (
                            ('filepath' in nodeOv && Boolean(nodeOv.filepath))
                            || (isSequenceNode && 'sequence' in nodeOv && Array.isArray(nodeOv.sequence) && nodeOv.sequence.length > 0)
                            || ('slots' in nodeOv && Array.isArray(nodeOv.slots) && nodeOv.slots.some(hasSlotAsset))
                        )
                    );
                    ln._snapshotPinnedAsset = hasSnapshotAssetPin;

                    // Keep attached AssetFilterNode output metadata in sync with pin / Base state
                    const modId = ln.properties.asset_modifier_id;
                    const modifier = (modId != null && typeof liteGraph.getNodeById === 'function'
                        ? liteGraph.getNodeById(modId)
                        : null)
                        || liteNodes.find((m: any) => m && (m.type === 'Audio/AssetFilter' || m.properties?.node_type === 'asset_filter') && (
                            (modId != null && String(m.id) === String(modId))
                            || (ln.id != null && String(m.properties?.parentId) === String(ln.id))
                        ));
                    if (modifier?.properties) {
                        if (hasSnapshotAssetPin && nextFilepath) {
                            modifier.properties.output_value = nextFilepath;
                            if (ln.properties.library_item_id != null) modifier.properties.output_item_id = ln.properties.library_item_id;
                            if (ln.properties.original_bpm != null) modifier.properties.output_bpm = ln.properties.original_bpm;
                            if (ln.properties.key) modifier.properties.output_key = ln.properties.key;
                        } else if (!nextFilepath) {
                            modifier.properties.output_value = '';
                            delete modifier.properties.output_item_id;
                            delete modifier.properties.output_bpm;
                            delete modifier.properties.output_key;
                        }
                    }
                }

                // Notify Inspector / Timeline without triggering user-edit capture
                if (typeof window !== 'undefined' && ln.id != null) {
                    window.dispatchEvent(new CustomEvent('node-properties-refreshed', {
                        detail: { nodeId: ln.id, fromSnapshot: true },
                    }));
                }
            }
            this.lastProjectedOverrideKeys = nextProjectedKeys;
        } finally {
            this.isApplying = false;
        }

        this.callbacks.onApplyEffectiveComplete?.({
            resetTimelineZoom: Boolean(opts.resetTimelineZoom),
            snapshotChanged: Boolean(opts.snapshotChanged),
            hydrating: Boolean(opts.hydrating),
        });
    }

    /**
     * Captures a live LiteGraph node property edit into either Base or the active Snapshot.
     */
    public onLiteGraphNodePropertyChanged(node: any, key: string): void {
        if (this.isApplying || !node || !key) return;
        const cid = this.getCanonicalIdForNode(node);
        if (!cid) return;

        let baseNode = findCanonicalNode(this.baseGraph, cid);
        if (!baseNode) {
            // Standalone or newly added node — ensure it exists in baseGraph
            const graph = this.callbacks.getGraph();
            if (graph) {
                this.syncTopologyFromLiteGraph(graph, { silent: true });
                baseNode = findCanonicalNode(this.baseGraph, cid);
            }
            if (!baseNode) return;
        }
        if (!baseNode.properties) baseNode.properties = {};

        const activeSnap = this.getActiveSnapshot();

        if (key === 'chain' && Array.isArray(node.properties?.chain)) {
            this.captureChainEdit(baseNode, node, activeSnap);
            return;
        }

        if (key === 'node_name') {
            const nextName = String(node.properties?.node_name || '');
            if (baseNode.properties.node_name !== nextName) {
                baseNode.properties.node_name = nextName;
                baseNode.name = nextName;
                this.markDirty();
            }
            return;
        }

        if (SHARED_UI_BASE_KEYS.has(key)) {
            const norm = normalizeSharedUiProp(key, node.properties?.[key]);
            if (norm.valid && !valuesRoughlyEqual(baseNode.properties[key], norm.value)) {
                baseNode.properties[key] = norm.value;
                this.markDirty();
            }
            return;
        }

        if (NON_CAPTURE_OVERRIDE_KEYS.has(key)) {
            return;
        }

        const nextVal = node.properties?.[key];
        if (!activeSnap) {
            // Base mode: update baseGraph directly -> all non-overridden snapshots inherit automatically!
            if (!valuesRoughlyEqual(baseNode.properties[key], nextVal)) {
                baseNode.properties[key] = deepClone(nextVal);
                this.markDirty();
            }
        } else {
            // Snapshot mode: record delta in activeSnapshot.overrides (auto-prunes if equal to Base)
            const changed = setSnapshotOverride(this.baseGraph, activeSnap, cid, key, deepClone(nextVal));
            if (changed) {
                if (key === 'crop_start' || key === 'crop_end') {
                    this.refreshSnapshotCutMeta(activeSnap);
                }
                this.markDirty();
            }
        }
    }

    private captureChainEdit(baseNode: Record<string, any>, liteNode: any, activeSnap: SinSnapshot | null): void {
        const cid = String(baseNode.id);
        const rawNextChain = stripUiChainMeta(liteNode.properties.chain);
        rawNextChain.forEach(normalizeGainModuleParams);

        const baseChain: any[] = Array.isArray(baseNode.properties.chain) ? baseNode.properties.chain : [];
        const baseById = new Map<string, any>(baseChain.filter(m => m?.id).map(m => [String(m.id), m]));

        // Filter out auto-injected default unity `post_gain_0` added by FxChainSection if not touched
        const isUnmodifiedAutoPost = (m: any): boolean => {
            if (!m || m.id !== 'post_gain_0' || baseById.has('post_gain_0')) return false;
            const db = Number(m.params?.gain_db ?? 0);
            return Math.abs(db) < 1e-4 && m.enabled !== false;
        };

        const effectiveNextChain = rawNextChain.filter(m => !isUnmodifiedAutoPost(m));
        const effectiveNextById = new Map<string, any>(effectiveNextChain.map(m => [String(m.id), m]));

        if (!activeSnap) {
            // Base mode: update Base chain directly; prune overrides for any deleted module
            for (const oldId of baseById.keys()) {
                if (!effectiveNextById.has(oldId)) {
                    pruneRemovedFxModule(this.snapshots, cid, oldId);
                }
            }
            if (JSON.stringify(baseChain) !== JSON.stringify(effectiveNextChain)) {
                baseNode.properties.chain = effectiveNextChain;
                this.markDirty();
            }
            return;
        }

        // Snapshot mode:
        // 1. Structural additions -> insert into Base bypassed (enabled: false), enable in activeSnap!
        let changed = false;
        for (let idx = 0; idx < effectiveNextChain.length; idx++) {
            const mod = effectiveNextChain[idx];
            const modId = String(mod.id);
            if (!baseById.has(modId)) {
                insertFxModuleInSnapshot(this.baseGraph, activeSnap, cid, mod, idx);
                baseById.set(modId, findCanonicalNode(this.baseGraph, cid)?.properties?.chain?.find((m: any) => String(m?.id) === modId));
                changed = true;
            }
        }

        // 2. Structural deletions -> remove from Base and prune across all snapshots
        for (const oldId of Array.from(baseById.keys())) {
            if (!effectiveNextById.has(oldId)) {
                baseNode.properties.chain = (baseNode.properties.chain || []).filter((m: any) => String(m?.id) !== oldId);
                pruneRemovedFxModule(this.snapshots, cid, oldId);
                baseById.delete(oldId);
                changed = true;
            }
        }

        // 3. Reordering -> preserve shared module order in Base
        const baseOrder = (baseNode.properties.chain || []).map((m: any) => String(m.id));
        const nextOrder = effectiveNextChain.map((m: any) => String(m.id)).filter(id => baseById.has(id));
        if (baseOrder.length === nextOrder.length && baseOrder.some((id: string, i: number) => id !== nextOrder[i])) {
            const reordered = nextOrder.map(id => baseById.get(id)).filter(Boolean);
            baseNode.properties.chain = reordered;
            changed = true;
        }

        // 4. Parameter & bypass deltas -> write ONLY diffs to activeSnap.overrides
        for (const mod of effectiveNextChain) {
            const modId = String(mod.id);
            const bMod = baseById.get(modId);
            if (!bMod) continue;

            const nextEnabled = mod.enabled !== false;
            if (setSnapshotOverride(this.baseGraph, activeSnap, cid, `chain.${modId}.enabled`, nextEnabled)) {
                changed = true;
            }

            const mParams = mod.params || {};
            const bParams = bMod.params || {};
            const allParamKeys = new Set([...Object.keys(bParams), ...Object.keys(mParams)]);
            for (const pKey of allParamKeys) {
                if (mParams[pKey] === undefined) continue;
                if (setSnapshotOverride(this.baseGraph, activeSnap, cid, `chain.${modId}.params.${pKey}`, mParams[pKey])) {
                    changed = true;
                }
            }
        }

        if (changed) {
            this.markDirty();
        }
    }

    /**
     * Syncs node additions, removals, connections, and canvas positions into `baseGraph`.
     * Structural graph topology is always owned by Base.
     */
    public syncTopologyFromLiteGraph(liteGraph: any, opts: { silent?: boolean } = {}): void {
        if (this.isApplying || !liteGraph) return;
        this.ensureLiteGraphCanonicalIds(liteGraph);
        const liteNodes: any[] = Array.isArray(liteGraph._nodes) ? liteGraph._nodes : [];
        const liveIds = new Set<string>();
        const idByNum = new Map<number, string>();
        let changed = false;

        for (const ln of liteNodes) {
            const cid = this.getCanonicalIdForNode(ln);
            if (!cid) continue;
            liveIds.add(cid);
            idByNum.set(Number(ln.id), cid);

            let bn = findCanonicalNode(this.baseGraph, cid);
            if (!bn) {
                // New node added to canvas -> add to Base
                const props: Record<string, any> = {};
                for (const [k, v] of Object.entries(ln.properties || {})) {
                    if (k === 'canonical_id') continue;
                    if (k === 'chain' && Array.isArray(v)) {
                        const cleaned = stripUiChainMeta(v);
                        cleaned.forEach(normalizeGainModuleParams);
                        props.chain = cleaned;
                    } else if (v !== undefined) {
                        props[k] = deepClone(v);
                    }
                }
                bn = {
                    id: cid,
                    type: liteNodeTypeToCanonical(ln),
                    name: String(ln.properties?.node_name || ln.title || cid),
                    ...(ln.properties?.role ? { role: ln.properties.role } : {}),
                    position: readCanonicalNodePosition(ln) || [0, 0],
                    properties: props,
                };
                if (!Array.isArray(this.baseGraph.nodes)) this.baseGraph.nodes = [];
                this.baseGraph.nodes.push(bn);
                changed = true;
            } else {
                const nextPos = readCanonicalNodePosition(ln);
                if (nextPos && (!isValidPositionTuple(bn.position) || bn.position[0] !== nextPos[0] || bn.position[1] !== nextPos[1])) {
                    bn.position = nextPos;
                    // Position updates alone only mark dirty when explicitly requested (not on silent hydrate)
                    if (!opts.silent) changed = true;
                }
                if (syncNodeUiPropsToBase(bn, ln, false) && !opts.silent) {
                    changed = true;
                }
            }
        }

        const mainPreviewNum = liteGraph?.extra?.main_preview?.node_id;
        if (mainPreviewNum != null) {
            const outputCid = idByNum.get(Number(mainPreviewNum));
            if (outputCid && this.baseGraph.output !== outputCid) {
                this.baseGraph.output = outputCid;
                changed = true;
            }
        }

        // Remove deleted nodes from Base and prune their overrides across snapshots
        const beforeCount = (this.baseGraph.nodes || []).length;
        const removedIds: string[] = [];
        this.baseGraph.nodes = (this.baseGraph.nodes || []).filter((bn: any) => {
            if (!bn?.id) return false;
            if (!liveIds.has(String(bn.id))) {
                removedIds.push(String(bn.id));
                return false;
            }
            return true;
        });
        if (this.baseGraph.nodes.length !== beforeCount) {
            removedIds.forEach(rid => pruneRemovedNode(this.snapshots, rid));
            changed = true;
        }

        // Sync connections
        const linksObj = liteGraph.links || {};
        const linkList = Array.isArray(linksObj) ? linksObj : Object.values(linksObj);
        const nextConns: any[] = [];
        for (const l of linkList) {
            if (!l) continue;
            const orig = Array.isArray(l) ? Number(l[1]) : Number((l as any).origin_id);
            const targ = Array.isArray(l) ? Number(l[3]) : Number((l as any).target_id);
            const fromCid = idByNum.get(orig);
            const toCid = idByNum.get(targ);
            if (fromCid && toCid) {
                nextConns.push({ from: fromCid, to: toCid, type: 'audio' });
            }
        }
        if (JSON.stringify(this.baseGraph.connections || []) !== JSON.stringify(nextConns)) {
            this.baseGraph.connections = nextConns;
            changed = true;
        }

        if (changed && !opts.silent) {
            this.markDirty();
        }
    }

    private refreshSnapshotCutMeta(snap: SinSnapshot): void {
        const layers: any[] = Array.isArray(this.gaiaSession?.layers) ? this.gaiaSession.layers : [];
        let refDur = 0;
        let refSr = 48000;
        for (const l of layers) {
            if (Number(l?.duration_seconds) > refDur) {
                refDur = Number(l.duration_seconds);
                if (Number(l?.sample_rate) > 0) refSr = Number(l.sample_rate);
            }
        }
        if (refDur <= 0) {
            const graph = this.callbacks.getGraph();
            for (const n of (graph?._nodes || [])) {
                if (n?.type === 'Audio/Sample' && Number(n.properties?.duration_seconds) > refDur) {
                    refDur = Number(n.properties.duration_seconds);
                }
            }
        }
        if (refDur <= 0) return;

        for (const ov of Object.values(snap.overrides || {})) {
            if (ov && (ov.crop_start != null || ov.crop_end != null)) {
                const s0 = Number(ov.crop_start ?? 0) * refDur;
                const s1 = Number(ov.crop_end ?? 1) * refDur;
                snap.meta = {
                    ...(snap.meta || {}),
                    source_engine: snap.meta?.source_engine || 'sin_timeline',
                    start_sec: Math.round(s0 * 1000) / 1000,
                    end_sec: Math.round(s1 * 1000) / 1000,
                    duration_sec: Math.round(Math.max(0, s1 - s0) * 1000) / 1000,
                    start_frame: Math.round(s0 * refSr),
                    end_frame: Math.round(s1 * refSr),
                };
                break;
            }
        }
    }

    public getParamDeltaInfo(node: any, fieldKey: string): ParamDeltaInfo {
        const activeSnap = this.getActiveSnapshot();
        const cid = this.getCanonicalIdForNode(node);
        if (!activeSnap || !cid) {
            return {
                isSnapshotMode: false,
                isOverridden: false,
                canonicalNodeId: cid,
                path: null,
                baseValue: undefined,
                currentValue: undefined,
                snapshotLabel: '',
            };
        }

        const { path, companionPath } = fieldKeyToSnapshotPath(fieldKey, node);
        const nodeOv = activeSnap.overrides?.[cid];
        const hasPrimary = Boolean(nodeOv && path in nodeOv);
        const hasCompanion = Boolean(nodeOv && companionPath && companionPath in nodeOv);
        const isOverridden = hasPrimary || hasCompanion;
        const effectivePath = hasPrimary ? path : (hasCompanion && companionPath ? companionPath : path);
        const baseNode = findCanonicalNode(this.baseGraph, cid);
        const baseValue = getNestedProp(baseNode?.properties, effectivePath);
        const currentValue = isOverridden ? nodeOv?.[effectivePath] : baseValue;

        return {
            isSnapshotMode: true,
            isOverridden,
            canonicalNodeId: cid,
            path: effectivePath,
            companionPath: effectivePath === path ? companionPath : path,
            baseValue,
            currentValue,
            snapshotLabel: activeSnap.label || activeSnap.id,
        };
    }

    public getModuleBypassDeltaInfo(node: any, moduleId: string): ParamDeltaInfo {
        const activeSnap = this.getActiveSnapshot();
        const cid = this.getCanonicalIdForNode(node);
        const path = `chain.${moduleId}.enabled`;
        if (!activeSnap || !cid) {
            return {
                isSnapshotMode: false,
                isOverridden: false,
                canonicalNodeId: cid,
                path: null,
                baseValue: undefined,
                currentValue: undefined,
                snapshotLabel: '',
            };
        }
        const nodeOv = activeSnap.overrides?.[cid];
        const isOverridden = Boolean(nodeOv && path in nodeOv);
        const baseNode = findCanonicalNode(this.baseGraph, cid);
        const baseValue = getNestedProp(baseNode?.properties, path);
        return {
            isSnapshotMode: true,
            isOverridden,
            canonicalNodeId: cid,
            path,
            baseValue,
            currentValue: isOverridden ? nodeOv?.[path] : baseValue,
            snapshotLabel: activeSnap.label || activeSnap.id,
        };
    }

    public getActiveDeltas(): SnapshotDeltaEntry[] {
        const active = this.getActiveSnapshot();
        if (!active) return [];
        return listSnapshotDeltas(this.baseGraph, active);
    }

    public getDeltaCount(snapshotId: string): number {
        const snap = this.snapshots.find(s => s.id === snapshotId);
        if (!snap) return 0;
        return listSnapshotDeltas(this.baseGraph, snap).filter(d => !d.isCrop).length;
    }

    /**
     * Reverts a single override in the active Snapshot back to inheriting Base.
     */
    public revertOverride(nodeId: string, path: string, companionPath?: string): boolean {
        const activeSnap = this.getActiveSnapshot();
        if (!activeSnap) return false;
        let removed = deleteSnapshotOverride(activeSnap, nodeId, path);
        if (companionPath) {
            removed = deleteSnapshotOverride(activeSnap, nodeId, companionPath) || removed;
        }
        if (!removed) return false;

        this.markDirty();
        const graph = this.callbacks.getGraph();
        if (graph) {
            this.applyEffectiveToLiteGraph(graph, {
                resetTimelineZoom: path === 'crop_start' || path === 'crop_end',
                snapshotChanged: false,
            });
        }
        this.callbacks.onSnapshotMutated?.({
            label: `Revert ${activeSnap.label || activeSnap.id} override (${path.split('.').pop() || path})`,
            snapshotId: activeSnap.id,
        });
        this.emit();
        return true;
    }

    /**
     * Promotes an active Snapshot override into Base (non-overridden snapshots inherit it;
     * snapshots with their own distinct custom override keep theirs).
     */
    public promoteOverride(nodeId: string, path: string, companionPath?: string): boolean {
        if (!this.activeSnapshotId) return false;
        const ok = promoteSnapshotOverrideToBase(
            this.baseGraph,
            this.snapshots,
            this.activeSnapshotId,
            nodeId,
            path,
            companionPath
        );
        if (!ok) return false;

        this.markDirty();
        const graph = this.callbacks.getGraph();
        if (graph) {
            this.applyEffectiveToLiteGraph(graph, { resetTimelineZoom: false, snapshotChanged: false });
        }
        this.callbacks.onSnapshotMutated?.({
            label: `Push override to Base (${path.split('.').pop() || path})`,
            snapshotId: this.activeSnapshotId,
        });
        this.emit();
        return true;
    }

    // ─── Snapshot CRUD ──────────────────────────────────────────────────────────

    public createSnapshot(label?: string, opts: { cloneFromId?: string | null; activate?: boolean } = {}): SinSnapshot {
        const idx = this.snapshots.length + 1;
        const id = `snap-${Date.now().toString(36)}-${idx}`;
        const source = opts.cloneFromId
            ? this.snapshots.find(s => s.id === opts.cloneFromId)
            : null;
        const snap: SinSnapshot = {
            format: SNAPSHOT_FORMAT,
            version: SNAPSHOT_VERSION,
            id,
            label: (label || '').trim() || (source ? `${source.label || source.id} (Copy)` : `Snapshot ${idx}`),
            root: source?.root || this.baseGraph.output || 'master',
            overrides: source ? deepClone(source.overrides || {}) : {},
            meta: source?.meta ? deepClone(source.meta) : { source_engine: 'sin_editor' },
        };
        this.snapshots.push(snap);
        this.markDirty();
        if (opts.activate !== false) {
            this.activeSnapshotId = snap.id;
            const graph = this.callbacks.getGraph();
            if (graph) {
                this.applyEffectiveToLiteGraph(graph, { resetTimelineZoom: true, snapshotChanged: true });
            }
        }
        this.callbacks.onSnapshotMutated?.({
            label: `Create snapshot "${snap.label || snap.id}"`,
            snapshotId: snap.id,
        });
        this.emit();
        return snap;
    }

    public duplicateSnapshot(snapshotId: string): SinSnapshot | null {
        const src = this.snapshots.find(s => s.id === snapshotId);
        if (!src) return null;
        return this.createSnapshot(`${src.label || src.id} Copy`, { cloneFromId: snapshotId, activate: true });
    }

    public renameSnapshot(snapshotId: string, nextLabel: string): boolean {
        const trimmed = nextLabel.trim();
        if (!trimmed) return false;
        const snap = this.snapshots.find(s => s.id === snapshotId);
        if (!snap || snap.label === trimmed) return false;
        snap.label = trimmed;
        this.markDirty();
        this.callbacks.onSnapshotMutated?.({
            label: `Rename snapshot → "${trimmed}"`,
            snapshotId: snap.id,
        });
        this.emit();
        return true;
    }

    public deleteSnapshot(snapshotId: string): boolean {
        const idx = this.snapshots.findIndex(s => s.id === snapshotId);
        if (idx < 0) return false;
        const [removedSnap] = this.snapshots.splice(idx, 1);
        const wasActive = this.activeSnapshotId === snapshotId;
        if (wasActive) {
            this.activeSnapshotId = null;
        }
        this.markDirty();
        if (wasActive) {
            const graph = this.callbacks.getGraph();
            if (graph) {
                this.applyEffectiveToLiteGraph(graph, { resetTimelineZoom: true, snapshotChanged: true });
            }
        }
        this.callbacks.onSnapshotMutated?.({
            label: `Delete snapshot "${removedSnap?.label || snapshotId}"`,
            snapshotId: this.activeSnapshotId,
        });
        this.emit();
        return true;
    }

    // ─── Explicit Save & Revert ─────────────────────────────────────────────────

    public markDirty(): void {
        this.editVersion += 1;
        if (!this.dirty) {
            this.dirty = true;
        }
        this.lastError = null;
        this.emit();
    }

    public revert(): boolean {
        if (!this.savedBaseline) return false;
        this.baseGraph = deepClone(this.savedBaseline.baseGraph);
        this.snapshots = deepClone(this.savedBaseline.snapshots);
        this.activeSnapshotId = this.savedBaseline.activeSnapshotId;
        this.editVersion += 1;
        this.dirty = false;
        this.lastError = null;

        const graph = this.callbacks.getGraph();
        if (graph) {
            this.applyEffectiveToLiteGraph(graph, { resetTimelineZoom: true, snapshotChanged: true, restoreLayout: true });
        }
        this.callbacks.onSnapshotMutated?.({
            label: 'Revert to last save',
            snapshotId: this.activeSnapshotId,
        });
        this.callbacks.onNotifyStatus?.('Reverted unsaved changes');
        this.emit();
        return true;
    }

    public async save(): Promise<boolean> {
        if (this.activeSavePromise) {
            const prevOk = await this.activeSavePromise;
            if (!this.dirty) return prevOk;
            return await this.save();
        }
        const runSave = async (): Promise<boolean> => {
            this.saving = true;
            this.lastError = null;
            this.emit();

            try {
                const graph = this.callbacks.getGraph();
                if (graph) {
                    // Capture latest topology, coordinates, dimensions, and hide/show into baseGraph
                    this.syncTopologyFromLiteGraph(graph, { silent: true });
                    this.syncLayoutFromLiteGraph(graph, { silent: true });
                }

                // Freeze the exact payload & editVersion BEFORE awaiting network I/O
                // so any concurrent edit made mid-flight is never silently marked saved!
                const saveVersion = this.editVersion;
                const payloadBase = deepClone(this.baseGraph);
                const payloadSnapshots = deepClone(this.snapshots);
                const payloadActiveId = this.activeSnapshotId;

                if (this.isGaiaProject() && this.projectId !== null) {
                    const apiBase = this.callbacks.gaiaApiBase || 'http://127.0.0.1:8001';
                    const historyPayload = this.callbacks.getHistoryPayloadForSave?.();
                    const res = await fetch(`${apiBase}/projects/${this.projectId}/editor-session`, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            engine: 'sin',
                            data: {
                                graph: payloadBase,
                                workspace: null,
                                snapshots: payloadSnapshots,
                                active_snapshot_id: payloadActiveId,
                            },
                            ...(historyPayload ? { history: historyPayload } : {}),
                        }),
                    });
                    const resBody = await res.json().catch(() => ({}));
                    if (!res.ok) {
                        throw new Error(resBody.detail || `Failed saving GAIA project #${this.projectId} (${res.status})`);
                    }
                    this.callbacks.onSaveSuccess?.(resBody?.history ?? null);
                } else {
                    await this.callbacks.onSaveStandalone?.();
                }

                this.savedBaseline = {
                    baseGraph: payloadBase,
                    snapshots: payloadSnapshots,
                    activeSnapshotId: payloadActiveId,
                };
                if (this.editVersion === saveVersion) {
                    this.dirty = false;
                }
                this.callbacks.onNotifyStatus?.(
                    this.isGaiaProject()
                        ? `Saved "${this.projectTitle}" to project.json`
                        : 'Saved workspace & snapshots'
                );
                return true;
            } catch (err) {
                const msg = err instanceof Error ? err.message : String(err);
                this.lastError = msg;
                this.callbacks.onNotifyStatus?.(msg, true);
                return false;
            } finally {
                this.saving = false;
                this.activeSavePromise = null;
                this.emit();
            }
        };

        this.activeSavePromise = runSave();
        return await this.activeSavePromise;
    }

    /**
     * Syncs node canvas coordinates, dimensions, hide/show (`visualization_enabled`),
     * and shared appearance properties from LiteGraph into `baseGraph`.
     */
    public syncLayoutFromLiteGraph(
        liteGraph: any,
        opts: { silent?: boolean; seedMissingOnly?: boolean } = {}
    ): boolean {
        if (this.isApplying || !liteGraph) return false;
        const liteNodes: any[] = Array.isArray(liteGraph._nodes) ? liteGraph._nodes : [];
        const seedMissingOnly = Boolean(opts.seedMissingOnly);
        let changed = false;

        for (const ln of liteNodes) {
            const cid = this.getCanonicalIdForNode(ln);
            if (!cid) continue;
            const bn = findCanonicalNode(this.baseGraph, cid);
            if (!bn) continue;

            const nextPos = readCanonicalNodePosition(ln);
            if (nextPos) {
                const hasPos = isValidPositionTuple(bn.position);
                if (!seedMissingOnly || !hasPos) {
                    if (!hasPos || bn.position[0] !== nextPos[0] || bn.position[1] !== nextPos[1]) {
                        bn.position = nextPos;
                        changed = true;
                    }
                }
            }

            if (syncNodeUiPropsToBase(bn, ln, seedMissingOnly)) {
                changed = true;
            }
        }

        if (changed && !opts.silent) {
            this.markDirty();
        }
        return changed;
    }
}
