import { LiteGraph, LGraphNode } from 'litegraph.js';
import { CanvasButton } from '../ui/CanvasButton.ts';
import { getGhostSource, isGhostFieldLinked } from '../ghosts.ts';
import { type FieldSchema } from '../fields/FieldSchema.ts';
import { type NodePanelSchema, type PanelTabConfig } from '../fields/NodePanelSchema.ts';
import {
    drawNeonIcon,
    normalizeNeonIcon,
    traceNodeShape,
    type NodeShape
} from './NodeVisuals.ts';
import {
    defaultTransportClock,
    deriveMatteNodePalette,
    WaveformRenderer,
    OscilloscopeRenderer,
    SpectrumRenderer,
    FieldOperatorOverlayRenderer,
    type RenderBox,
    type SignalTelemetry,
    type WaveformSignal,
    type VisualizationTypeId,
    type VisualizationTypeOption
} from '../../../packages/iride/src/index.ts';
import { globalAudioScheduler } from '../audioScheduler.ts';
import { irideProbeRegistry } from '../irideProbeRegistry.ts';
import { fieldOperatorOverlayState } from '../ui/fieldOperatorOverlayState.ts';
import {
    evaluateNumericFieldOperator,
    evaluateSelectFieldOperator,
    getPoolItemIdentityKey,
    getPoolPermutationOrder,
    hashSeed,
    isCalculatedPoolQuery,
    isFieldOperatorExpression,
    normalizeNumericSeed,
    wrapSlotIndex,
} from '../../../ermes/ts/slotLanguage.ts';
import { resolveEffectivePoolSeed } from '../../../ermes/ts/assetResolver.ts';
import { getEffectiveFieldSeed, restoreBaseValues } from '../../../ermes/ts/randomResolver.ts';
import { findChainModuleParam, parseChainParamFieldKey, computeGainMultiplier } from '../dsp/processorRegistry.ts';
import { extractPeaksFromAudioBufferQuick, mixPeakEnvelopes, type CompositePeakEntry } from '../audioCompositor.ts';

export const VISUALIZATION_TYPE_LABELS: Record<VisualizationTypeId, string> = {
    loop: 'Loop Waveform',
    realtime: 'Real Time Scope',
    spectrum: 'Spectrum Real Time',
    sample: 'Sample with Handles',
    sequence: 'Sequence Grid',
    arrangement: 'Arrangement Timeline'
};

/** Default attenuation applied before processing newly-created sample nodes. */
export const DEFAULT_SAMPLE_INPUT_GAIN_DB = -6;

export type CompactCardVisualizerKind =
    | 'waveform_crop'
    | 'sequence_grid'
    | 'arrangement'
    | 'preamp'
    | 'voice_isolator'
    | 'bus_meter';

export interface CompactCardSpec {
    visualizer: CompactCardVisualizerKind;
    paramKeys: readonly string[];
}

export type NodeToolbarControl =
    | {
        kind: 'toggle';
        id: string;
        label: string;
        title?: string;
        icon?: string;
        active: boolean;
        tone?: 'neutral' | 'amber' | 'sky' | 'emerald' | 'danger';
        onToggle: () => void;
    }
    | {
        kind: 'button';
        id: string;
        label: string;
        title?: string;
        icon?: string;
        tone?: 'neutral' | 'danger';
        disabled?: boolean;
        onClick: () => void;
    }
    | {
        kind: 'segmented';
        id: string;
        label?: string;
        title?: string;
        value: string;
        options: Array<{ value: string; label: string; title?: string }>;
        onChange: (value: string) => void;
    }
    | {
        kind: 'select';
        id: string;
        label?: string;
        title?: string;
        value: string;
        options: Array<{ value: string; label: string }>;
        onChange: (value: string) => void;
    }
    | {
        kind: 'slot-strip';
        id: string;
        count: number;
        activeIndex: number;
        selectedIndices?: number[];
        onSelect: (index: number) => void;
        onAdd: () => void;
        onRemove?: () => void;
    };

export function isModifierNode(node: any): boolean {
    if (!node) return false;
    return Boolean(
        node.isModifier ||
        node.properties?.parentId != null ||
        node.type === 'Audio/Modulator' ||
        node.type === 'Audio/AssetFilter' ||
        node.type === 'Audio/Random'
    );
}

export function getDefaultFxChain(preGainDb = 0) {
    const preGain = Math.pow(10, preGainDb / 20);

    return [
        { id: "pre_gain_" + Math.random().toString(36).substring(2, 8), type: "gain", name: "Pre Gain", enabled: true, fixed: true, params: { gain: preGain, gain_db: preGainDb } },
        { id: "post_gain_" + Math.random().toString(36).substring(2, 8), type: "gain", name: "Post Gain", enabled: true, fixed: true, params: { gain: 1.0 } }
    ];
}

function clonePropertyValue<T>(value: T, seen = new WeakMap<object, any>()): T {
    if (value == null || typeof value !== 'object') return value;
    if (seen.has(value as object)) return seen.get(value as object);
    const copy: any = Array.isArray(value) ? [] : {};
    seen.set(value as object, copy);
    for (const key of Reflect.ownKeys(value as object)) {
        copy[key as any] = clonePropertyValue((value as any)[key], seen);
    }
    return copy;
}

function isPropertyValueEqual(a: any, b: any): boolean {
    if (Object.is(a, b)) return true;
    if (a == null || b == null) return a === b;
    if (typeof a !== 'object' || typeof b !== 'object') return false;
    if (Array.isArray(a) !== Array.isArray(b)) return false;
    if (Array.isArray(a)) {
        if (a.length !== b.length) return false;
        for (let i = 0; i < a.length; i++) {
            if (!isPropertyValueEqual(a[i], b[i])) return false;
        }
        return true;
    }
    const keysA = Object.keys(a);
    const keysB = Object.keys(b);
    if (keysA.length !== keysB.length) return false;
    for (const key of keysA) {
        if (!Object.prototype.hasOwnProperty.call(b, key)) return false;
        if (!isPropertyValueEqual(a[key], b[key])) return false;
    }
    return true;
}

export abstract class BaseNode extends LGraphNode {
    static readonly visualSize = 44;
    static readonly bodySize: number = BaseNode.visualSize;
    static readonly visualPanelWidth = 220;
    static readonly visualPanelHeight = 76;
    static readonly minVisualWidth = 140;
    static readonly minVisualHeight = 56;
    static readonly distanceCollapseScaleRef = 0.40;
    static readonly distanceExpandScaleRef = 0.44;
    static readonly distanceHysteresisRatio = BaseNode.distanceExpandScaleRef / BaseNode.distanceCollapseScaleRef;
    static readonly distanceCollapseScreenDim = Math.sqrt(BaseNode.visualPanelWidth * BaseNode.visualPanelHeight) * BaseNode.distanceCollapseScaleRef;
    static readonly distanceMinScreenWidth = 48;
    static readonly distanceMinScreenHeight = 18;
    buttons: CanvasButton[] = [];
    previewBtn: CanvasButton;
    renderBtn: CanvasButton;
    renderToggleBtn: CanvasButton;
    freezeToggleBtn: CanvasButton;
    removeBtn: CanvasButton;
    eyeBtn: CanvasButton;
    poolBtn: CanvasButton;
    randomBtn: CanvasButton;
    selectedModifierBadge: 'pool' | 'random' | null = null;

    static createNode<T extends BaseNode>(this: new () => T, properties?: Record<string, any>): T {
        const instance = new this();
        if (properties) {
            instance.properties = clonePropertyValue({ ...instance.properties, ...properties });
        }
        return instance;
    }

    static defaultColor = "#4f46e5";
    static defaultIcon = "mixer";
    static defaultShape: NodeShape = "through";
    static badgeLabel = "NODE";
    static nodeType = "track";
    static defaultTab = "PARAMS";
    static tabs = ["TRACK", "CHAIN", "EXPORT", "COMMON"];
    static defaultVisualizationType: VisualizationTypeId = 'loop';
    static supportedVisualizationTypes: readonly VisualizationTypeId[] = ['loop', 'realtime', 'spectrum'];
    static compactCardSpec: CompactCardSpec = {
        visualizer: 'bus_meter',
        paramKeys: [],
    };

    getCompactCardSpec(): CompactCardSpec {
        const ctor = this.constructor as typeof BaseNode;
        return ctor.compactCardSpec || BaseNode.compactCardSpec;
    }

    private _sharedWaveformRenderer?: WaveformRenderer;
    private _sharedOscilloscopeRenderer?: OscilloscopeRenderer;
    private _sharedSpectrumRenderer?: SpectrumRenderer;
    private _sharedFieldOverlayRenderer?: FieldOperatorOverlayRenderer;

    protected get sharedFieldOverlayRenderer(): FieldOperatorOverlayRenderer {
        if (!this._sharedFieldOverlayRenderer) {
            this._sharedFieldOverlayRenderer = new FieldOperatorOverlayRenderer({ accentColor: '#d97706' });
        }
        return this._sharedFieldOverlayRenderer;
    }

    protected drawFieldOperatorOverlay(ctx: CanvasRenderingContext2D, bounds: RenderBox, telemetry?: SignalTelemetry): void {
        const target = fieldOperatorOverlayState.getTarget();
        if (!target || target.nodeId !== Number(this.id)) return;
        const graph = (this as any).graph;
        const duration = Math.max(0.1, Number(telemetry?.duration || this.properties?.duration_seconds || 4));
        const signal = fieldOperatorOverlayState.resolveForContext(graph, this, {
            viewStartSec: 0,
            viewEndSec: duration,
            totalDurationSec: duration,
            cropStart: typeof this.properties?.crop_start === 'number' ? this.properties.crop_start : undefined,
            cropEnd: typeof this.properties?.crop_end === 'number' ? this.properties.crop_end : undefined,
            isLooped: Boolean(this.properties?.repeat ?? this.properties?.sample_type === 'loop'),
            playheadSec: telemetry?.isPlaying ? telemetry.time : null,
            compact: bounds.height < 42 || bounds.width < 190,
            accentColor: '#d97706',
        });
        if (!signal) return;
        this.sharedFieldOverlayRenderer.setSignal(signal);
        this.sharedFieldOverlayRenderer.render(ctx, bounds, telemetry);
    }

    protected get sharedWaveformRenderer(): WaveformRenderer {
        if (!this._sharedWaveformRenderer) {
            this._sharedWaveformRenderer = new WaveformRenderer({ accentColor: this.nodeColor });
        }
        return this._sharedWaveformRenderer;
    }

    protected get sharedOscilloscopeRenderer(): OscilloscopeRenderer {
        if (!this._sharedOscilloscopeRenderer) {
            this._sharedOscilloscopeRenderer = new OscilloscopeRenderer({ accentColor: this.nodeColor });
        }
        return this._sharedOscilloscopeRenderer;
    }

    protected get sharedSpectrumRenderer(): SpectrumRenderer {
        if (!this._sharedSpectrumRenderer) {
            this._sharedSpectrumRenderer = new SpectrumRenderer({ accentColor: this.nodeColor });
        }
        return this._sharedSpectrumRenderer;
    }

    static exportFields: FieldSchema[] = [
        {
            key: 'export_root',
            label: 'Root Folder',
            type: 'directory',
            default: 'exports',
            tab: 'EXPORT',
            description: 'Root folder for rendered audio'
        },
        {
            key: 'export_subfolder',
            label: 'Subfolder',
            type: 'string',
            default: '',
            tab: 'EXPORT',
            placeholder: 'e.g. stems (creates if new)',
            description: 'Subfolder search or naming (auto-created if new)'
        },
        {
            key: 'export_pattern',
            label: 'Pattern',
            type: 'string',
            default: '{project}_{name}_{idx}',
            tab: 'EXPORT',
            description: 'Filename pattern with variables: {project}, {name}, {idx}, {bpm}, {bars}, {key}, {date}, {time}, {type}'
        },
        {
            key: 'export_overwrite_mode',
            label: 'Conflict',
            type: 'radio',
            default: 'incremental',
            options: [
                { value: 'incremental', label: 'Incremental' },
                { value: 'overwrite', label: 'Overwrite' }
            ],
            tab: 'EXPORT',
            description: 'How to handle existing files with the same name'
        },
        {
            key: 'export_directory',
            label: 'Target Directory',
            type: 'string',
            default: 'exports',
            tab: 'EXPORT',
            description: 'Resolved target directory path'
        }
    ];

    get nodeColor(): string {
        if (this.properties?.disabled || this.type === "Audio/Disabled") {
            return "#64748b";
        }
        const ctor = this.constructor as typeof BaseNode;
        return this.properties?.color || this.color || ctor.defaultColor || "#4f46e5";
    }

    get nodeIcon(): string {
        if (this.properties?.disabled || this.type === "Audio/Disabled") {
            return "warning";
        }
        const ctor = this.constructor as typeof BaseNode;
        return normalizeNeonIcon(ctor.defaultIcon);
    }

    get isMasterNode(): boolean {
        return Boolean(this.properties?.is_main_preview)
            || this.properties?.role === 'master'
            || this.properties?.node_name === 'Master Output'
            || this.title === 'Master Output';
    }

    get supportsStepLighting(): boolean {
        return false;
    }

    protected updateLiveVisualState(_telemetry?: SignalTelemetry): void { }

    onParametersOpened(): void { }

    protected isParametersPanelOpen(): boolean {
        if (typeof window === 'undefined') return false;
        const win = window as any;
        if (win.activeParamNodeId === this.id) return true;
        return Boolean(win.dockview?.getGroupPanel?.(`properties_${this.id}`));
    }

    public invalidateDownstreamVisualCaches(): void {
        const graph = this.graph || (typeof window !== 'undefined' ? (window as any).editorGraph : null);
        if (!graph) return;
        const win = typeof window !== 'undefined' ? (window as any) : undefined;
        const nativeRealtimeLoaded = Boolean(win?.__sinRealtimeLoaded);
        const visited = new Set<number>([this.id]);
        const queue: any[] = [this];
        while (queue.length > 0) {
            const curr = queue.pop();
            if (!curr || !curr.outputs) continue;
            for (const out of curr.outputs) {
                for (const linkId of out?.links || []) {
                    const link = (graph as any).links?.[linkId];
                    const targetId = Array.isArray(link) ? link[3] : link?.target_id;
                    if (targetId == null || visited.has(targetId)) continue;
                    visited.add(targetId);
                    const target = graph.getNodeById?.(targetId) as any;
                    if (!target) continue;
                    target._cachedMixedInput = null;
                    if (Array.isArray(target._lastMixedSources)) {
                        target._lastMixedSources = [];
                    }
                    target._cachedCompositedBuffer = null;
                    target._cachedGainedBuffer = null;
                    target._cachedSlotBuffersMap = null;
                    if (!nativeRealtimeLoaded) {
                        target._lastRenderedBuffer = null;
                        delete target.manifestStemBuffer;
                        delete target.realtimePeaks;
                    }
                    target.setDirtyCanvas?.(true, true);
                    queue.push(target);
                }
            }
        }
    }

    protected drawClosedIconOverlay(_ctx: CanvasRenderingContext2D, _telemetry?: SignalTelemetry): boolean {
        return false;
    }

    protected drawAlertBorder(_ctx: CanvasRenderingContext2D, _isOpenedPanel: boolean, _telemetry?: SignalTelemetry): void { }

    protected readonly _headerDeco = {
        titleColor: '#0f172a',
        titleOffsetX: 0,
        borderColor: '',
        borderWidth: 0
    };

    protected drawPanelHeaderDecorations(
        _ctx: CanvasRenderingContext2D,
        _width: number,
        _headerHeight: number,
        _titleX: number,
        _telemetry?: SignalTelemetry
    ): void { }

    calculateFlowShape(): NodeShape {
        if (this.isModifier || this.type === 'Audio/Disabled' || this.properties?.disabled) {
            return 'isolated';
        }
        const hasInputs = Boolean(this.inputs?.length);
        const hasOutputs = Boolean(this.outputs?.length) && !this.isMasterNode;
        if (hasInputs && hasOutputs) return 'through';
        if (hasOutputs) return 'source';
        if (hasInputs) return 'sink';
        return 'isolated';
    }

    get nodeShape(): NodeShape {
        return this.calculateFlowShape();
    }

    get nodeBodySize(): number {
        return BaseNode.visualSize;
    }

    get badgeLabel(): string {
        const ctor = this.constructor as typeof BaseNode;
        return ctor.badgeLabel || "NODE";
    }

    get nodeType(): string {
        if (this.properties?.disabled || this.type === "Audio/Disabled") {
            return "disabled";
        }
        const ctor = this.constructor as typeof BaseNode;
        return this.properties?.node_type || ctor.nodeType || "track";
    }

    get isRenderable(): boolean {
        return !this.isModifier && this.type !== 'Audio/Disabled';
    }

    get propertiesTabs(): string[] {
        const schema = this.getPanelSchema();
        if (schema?.tabs?.length) {
            return schema.tabs.map(t => t.id);
        }
        const ctor = this.constructor as typeof BaseNode;
        return ctor.tabs || ["TRACK", "CHAIN", "EXPORT", "COMMON"];
    }

    get defaultPropertiesTab(): string {
        const ctor = this.constructor as typeof BaseNode;
        return ctor.defaultTab || "PARAMS";
    }

    get isModifier(): boolean {
        return Boolean(this.properties?.parentId);
    }

    get modifierKind(): string | null {
        return null;
    }

    get visualPanelWidth(): number {
        const ctor = this.constructor as any;
        return ctor.panelWidth || BaseNode.visualPanelWidth;
    }

    get visualPanelHeight(): number {
        const ctor = this.constructor as any;
        return ctor.panelHeight || BaseNode.visualPanelHeight;
    }

    get isVisualizationSupported(): boolean {
        return !this.isModifier && this.type !== 'Audio/Disabled';
    }

    get isPoolSupported(): boolean {
        if (this.isModifier) return false;
        const t = this.type || '';
        const nt = this.nodeType || '';
        return t === 'Audio/Sample' || t === 'Audio/Sequence' || nt === 'sample' || nt === 'sequence';
    }

    getAttachedPoolNode(): any | null {
        if (!this.isPoolSupported) return null;
        const graph = this.graph || ((typeof window !== 'undefined') ? (window as any).editorGraph : null);
        if (this.properties?.asset_modifier_id != null && graph?.getNodeById) {
            const mod = graph.getNodeById(this.properties.asset_modifier_id);
            if (mod) return mod;
        }
        const nodes: any[] = (graph as any)?._nodes || [];
        return nodes.find(n =>
            n &&
            (n.type === 'Audio/AssetFilter' || n.properties?.node_type === 'asset_filter') &&
            n.properties?.parentId === this.id
        ) || null;
    }

    hasAttachedPool(): boolean {
        if (!this.isPoolSupported) return false;
        const graph = this.graph || ((typeof window !== 'undefined') ? (window as any).editorGraph : null);
        if (this.properties?.asset_modifier_id != null && !graph) {
            return true;
        }
        return Boolean(this.getAttachedPoolNode());
    }

    get isPoolViewOpen(): boolean {
        return Boolean(this.isPoolSupported && this.properties?.pool_view_open);
    }

    togglePoolView(forceState?: boolean): boolean {
        if (!this.isPoolSupported) return false;
        if (!this.properties) this.properties = {};
        const next = forceState !== undefined ? Boolean(forceState) : !this.isPoolViewOpen;
        this.properties.pool_view_open = next;
        if (!next && !this.isPoolDefinitelyCreated()) {
            this.resetModifier('pool');
        }
        this.setDirtyCanvas(true, true);
        return next;
    }

    getAttachedRandomModNode(): any | null {
        if (this.isModifier) return null;
        const graph = this.graph || ((typeof window !== 'undefined') ? (window as any).editorGraph : null);
        const nodes: any[] = (graph as any)?._nodes || [];
        return nodes.find(n =>
            n &&
            (n.type === 'Audio/Random' || n.properties?.node_type === 'random' || n.properties?.modifier_kind === 'random') &&
            n.properties?.parentId === this.id
        ) || null;
    }

    hasAttachedRandomMod(): boolean {
        return Boolean(this.getAttachedRandomModNode());
    }

    getPoolItems(): any[] {
        if (!this.isPoolSupported) return [];
        const modNode = this.getAttachedPoolNode();
        if (Array.isArray(modNode?.properties?.selected_items) && modNode.properties.selected_items.length > 0) {
            return modNode.properties.selected_items;
        }
        if (Array.isArray(this.properties?.selected_items) && this.properties.selected_items.length > 0) {
            return this.properties.selected_items;
        }
        return Array.isArray(modNode?.properties?.selected_items) ? modNode.properties.selected_items : [];
    }

    getPoolSalt(): number {
        const modNode = this.getAttachedPoolNode();
        return Number(modNode?.id || this.id || 0);
    }

    getOrderedPoolItems(): Array<{ item: any; runIndex: number; baseIndex: number }> {
        const baseItems = this.getPoolItems();
        if (baseItems.length === 0) return [];
        const modNode = this.getAttachedPoolNode();
        const effPoolSeed = resolveEffectivePoolSeed(modNode, this);
        const permOrder = getPoolPermutationOrder(baseItems.length, effPoolSeed, this.getPoolSalt());
        return permOrder.map((baseIndex, runIndex) => ({
            item: baseItems[baseIndex],
            runIndex,
            baseIndex,
        }));
    }

    findPoolItemRunIndex(target: { id?: any; filepath?: string; absolute_path?: string; name?: string; is_inline?: boolean } | null | undefined): number {
        if (!target) return -1;
        const ordered = this.getOrderedPoolItems();
        if (ordered.length === 0) return -1;
        const targetKey = getPoolItemIdentityKey(target);
        if (targetKey) {
            const byKey = ordered.find(entry => getPoolItemIdentityKey(entry.item) === targetKey);
            if (byKey) return byKey.runIndex;
        }
        if (target.id != null && String(target.id).trim()) {
            const idStr = String(target.id).trim();
            const byId = ordered.find(entry => entry.item?.id != null && String(entry.item.id).trim() === idStr);
            if (byId) return byId.runIndex;
        }
        const nameLower = String(target.name || '').trim().toLowerCase();
        if (nameLower) {
            const byName = ordered.find(entry => String(entry.item?.name || '').trim().toLowerCase() === nameLower);
            if (byName) return byName.runIndex;
        }
        return -1;
    }

    isPoolDefinitelyCreated(): boolean {
        return this.getPoolItems().length > 0;
    }

    isRandomModDefinitelyCreated(): boolean {
        const dests = this.getAttachedRandomModNode()?.properties?.destinations;
        return Array.isArray(dests) && dests.length > 0;
    }

    get isPoolPanelOpen(): boolean {
        if (!this.isPoolSupported) return false;
        if (typeof window !== 'undefined') {
            const activeTabMap = (window as any).__sinActiveParamTabByNode as Map<number, string> | undefined;
            if ((window as any).activeParamNodeId === this.id && activeTabMap?.get(this.id) === 'POOL') {
                return true;
            }
        }
        if (this.isPoolViewOpen) return true;
        const poolId = this.getAttachedPoolNode()?.id;
        return poolId != null && (typeof window !== 'undefined') && (window as any).activeParamNodeId === poolId;
    }

    get isRandomPanelOpen(): boolean {
        if (this.isModifier) return false;
        const rndId = this.getAttachedRandomModNode()?.id;
        return rndId != null && (typeof window !== 'undefined') && (window as any).activeParamNodeId === rndId;
    }

    resetModifier(modKind: 'pool' | 'random'): void {
        const graph = this.graph || ((typeof window !== 'undefined') ? (window as any).editorGraph : null);
        if (this.selectedModifierBadge === modKind) this.selectedModifierBadge = null;
        if (modKind === 'pool') {
            const poolNode = this.getAttachedPoolNode();
            this.updateProperty('asset_modifier_id', null);
            if (this.properties) this.properties.pool_view_open = false;
            if (poolNode && graph) graph.remove(poolNode);
        } else {
            const rndNode = this.getAttachedRandomModNode();
            if (rndNode) {
                restoreBaseValues(rndNode, this);
                if (graph) graph.remove(rndNode);
            }
        }
        if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('modifier-assignment-changed', { detail: { nodeId: this.id } }));
            window.dispatchEvent(new CustomEvent('node-properties-refreshed', { detail: { nodeId: this.id } }));
        }
        this.setDirtyCanvas(true, true);
    }

    getModifierBadgeAtPos(localX: number, localY: number): 'pool' | 'random' | null {
        if (this.flags?.collapsed || (this.flags as any)?.hidden || this.isModifier) return null;
        for (const btn of this.getVisibleCanvasButtons()) {
            if (btn.checkHit(localX, localY, this)) {
                return btn === this.poolBtn ? 'pool' : (btn === this.randomBtn ? 'random' : null);
            }
        }
        return null;
    }

    private _distanceStage: 1 | 2 | 3 = 1;
    private _distanceCollapseOffset: [number, number] | null = null;

    get currentDistanceStage(): 1 | 2 | 3 {
        return this._distanceStage;
    }

    isNodeSelected(canvas?: any): boolean {
        const activeCanvas = canvas || ((typeof window !== 'undefined') ? (window as any).editorCanvas : null);
        if (activeCanvas?.selected_nodes) {
            return Boolean(activeCanvas.selected_nodes[this.id] || activeCanvas.selected_nodes[String(this.id)]);
        }
        return Boolean(this.is_selected);
    }

    getExpandedPanelSize(): [number, number] {
        const rawW = Number(this.properties?.visual_width);
        const rawH = Number(this.properties?.visual_height);
        const w = Math.max(
            BaseNode.minVisualWidth,
            Math.round(Number.isFinite(rawW) && rawW > 0 ? rawW : this.visualPanelWidth)
        );
        const h = Math.max(
            BaseNode.minVisualHeight,
            Math.round(Number.isFinite(rawH) && rawH > 0 ? rawH : this.visualPanelHeight)
        );
        return [w, h];
    }

    getDistanceThresholds(): { collapseScale: number; expandScale: number } {
        const [w, h] = this.getExpandedPanelSize();
        const effectiveDim = Math.sqrt(w * h);
        const collapseScale = Math.max(
            BaseNode.distanceCollapseScreenDim / effectiveDim,
            BaseNode.distanceMinScreenWidth / w,
            BaseNode.distanceMinScreenHeight / h
        );
        return {
            collapseScale,
            expandScale: collapseScale * BaseNode.distanceHysteresisRatio
        };
    }

    /**
     * Evaluates the distance tier from canvas zoom scale relative to this node's
     * expanded panel dimensions, with hysteresis to prevent flickering near the boundary.
     */
    resolveDistanceStage(scale: number): 1 | 2 | 3 {
        if (!Number.isFinite(scale) || scale <= 0) return 1;
        const { collapseScale, expandScale } = this.getDistanceThresholds();
        if (this._distanceStage === 3) {
            return scale >= expandScale ? 1 : 3;
        }
        return scale < collapseScale ? 3 : 1;
    }

    syncDistanceStage(scale: number, options?: { deferCollapse?: boolean }): boolean {
        const nextStage = this.resolveDistanceStage(scale);
        if (options?.deferCollapse && this._distanceStage !== 3 && nextStage === 3) {
            return false;
        }
        if (nextStage === this._distanceStage) return false;

        const prevActive = this.isVisualizationActive;
        const [expandedW, expandedH] = this.getExpandedPanelSize();
        const prevW = Number(this.size?.[0]) || (prevActive ? expandedW : BaseNode.visualSize);
        const prevH = Number(this.size?.[1]) || (prevActive ? expandedH : BaseNode.visualSize);

        this._distanceStage = nextStage;
        const nextActive = this.isVisualizationActive;
        if (prevActive !== nextActive) {
            this.resizable = nextActive;
            const nextSize = this.computeSize();
            if (this.pos && this.pos.length >= 2) {
                if (prevActive && !nextActive) {
                    const dx = (prevW - nextSize[0]) * 0.5;
                    const dy = (prevH - nextSize[1]) * 0.5;
                    this.pos[0] += dx;
                    this.pos[1] += dy;
                    this._distanceCollapseOffset = [dx, dy];
                } else if (!prevActive && nextActive && this._distanceCollapseOffset) {
                    const dx = (nextSize[0] - prevW) * 0.5;
                    const dy = (nextSize[1] - prevH) * 0.5;
                    this.pos[0] -= dx;
                    this.pos[1] -= dy;
                    this._distanceCollapseOffset = null;
                }
            }
            this.size = nextSize;
            this.updateButtonLayout();
        } else if (nextStage !== 3 && this._distanceCollapseOffset) {
            this._distanceCollapseOffset = null;
        }
        return true;
    }

    /**
     * Per-node "Viewer Cook" state controlled by the Eye button.
     */
    get isViewerCookEnabled(): boolean {
        const val = this.properties?.visualization_enabled;
        const enabled = val !== undefined ? Boolean(val) : true;
        return enabled && this.isVisualizationSupported;
    }

    /**
     * True when the Iride viewer should render.
     * At Stage 3 (maximum distance), the viewer is force-shut for all nodes and cannot be toggled back on.
     */
    get isVisualizationActive(): boolean {
        return this.isViewerCookEnabled && this._distanceStage !== 3;
    }

    get isMinifiedStage(): boolean {
        return false;
    }

    toggleVisualization(): void {
        // At Stage 3 (maximum distance), visualization is shut off and not toggleable back
        if (!this.isVisualizationSupported || this._distanceStage === 3) return;
        const nextState = !this.isViewerCookEnabled;
        this.updateProperty('visualization_enabled', nextState);
        this.resizable = this.isVisualizationActive;
        this.updateButtonLayout();
        this.size = this.computeSize();
        this.setDirtyCanvas(true, true);
        if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('node-visualization-toggled', {
                detail: { nodeId: this.id, enabled: nextState }
            }));
        }
        this.onVisualizationToggled?.(nextState);
    }

    getLiveActivityState(_telemetry?: SignalTelemetry): { isTriggered: boolean; progress?: number } {
        if (!_telemetry?.isPlaying) return { isTriggered: false };
        const isActive = _telemetry.activeNodeIds ? _telemetry.activeNodeIds.has(this.id) : true;
        const progress = _telemetry.duration > 0
            ? Math.max(0, Math.min(1, _telemetry.time / _telemetry.duration))
            : undefined;
        return { isTriggered: isActive, progress };
    }

    onVisualizationToggled?(_enabled: boolean): void;

    // Backwards compatibility & polymorphic node hooks
    getDefaultColor(): string { return (this.constructor as typeof BaseNode).defaultColor; }
    getDefaultIcon(): string { return (this.constructor as typeof BaseNode).defaultIcon; }
    getDefaultShape(): NodeShape { return this.calculateFlowShape(); }
    getBodySize(): number { return this.nodeBodySize; }
    getNodeType(): string { return this.nodeType; }
    getNodeBadgeLabel(): string { return this.badgeLabel; }
    getNodeColor(): string { return this.nodeColor; }
    getNodeIcon(): string { return this.nodeIcon; }
    getPropertiesTabs(): string[] { return this.propertiesTabs; }
    getDefaultPropertiesTab(): string { return this.defaultPropertiesTab; }
    get acceptedPoolAssetType(): 'audio' | 'sequence_source' { return 'audio'; }
    shouldRefreshTabOnGraphChange(_tab: string): boolean { return false; }
    getGhostBoundFieldOverrides(): Record<string, string[]> { return {}; }
    getToolbarControls(): NodeToolbarControl[] { return []; }

    getInputNodes(): any[] {
        const graph = this.graph || ((typeof window !== 'undefined') ? (window as any).editorGraph : null);
        if (!graph) return [];
        const originNodes: any[] = [];
        const addOrigin = (id: number | null | undefined) => {
            if (id == null) return;
            const origin = graph.getNodeById?.(id);
            if (origin && !originNodes.includes(origin)) {
                originNodes.push(origin);
            }
        };

        if (this.inputs) {
            const links = (graph as any).links || {};
            for (const input of this.inputs) {
                if (input && input.link != null) {
                    const link = links[input.link];
                    const originId = Array.isArray(link) ? link[1] : link?.origin_id;
                    addOrigin(originId);
                }
            }
        }

        const allLinks = (graph as any).links;
        if (allLinks) {
            for (const key in allLinks) {
                const link = allLinks[key];
                if (!link) continue;
                const targetId = Array.isArray(link) ? link[3] : link?.target_id;
                if (targetId === this.id) {
                    const originId = Array.isArray(link) ? link[1] : link?.origin_id;
                    addOrigin(originId);
                }
            }
        }
        return originNodes;
    }

    getAudioBuffer(_visited?: Set<number>): AudioBuffer | null {
        return (this as any).manifestStemBuffer
            || (this as any)._lastRenderedBuffer
            || (this as any).audioBuffer
            || null;
    }

    getFields(tab?: string): FieldSchema[] {
        const ctor = this.constructor as any;
        const baseFields: FieldSchema[] = ctor.fields || [];
        const combined = tab === 'EXPORT'
            ? BaseNode.exportFields
            : [...baseFields, ...BaseNode.exportFields];
        if (tab) {
            return combined.filter(f => !f.tab || f.tab === tab);
        }
        return combined;
    }

    hasMixedSlotValues(_key: string): boolean {
        return false;
    }

    public _liveTriggerIteration: number | null = null;
    public _liveTriggeredFilepath: string | null = null;

    getTriggerCount(): number {
        if (this._liveTriggerIteration !== null && Number.isFinite(this._liveTriggerIteration)) {
            return Math.max(0, Math.floor(this._liveTriggerIteration));
        }
        return Math.max(0, Math.floor(Number(this.properties?.trigger_count) || 0));
    }

    getEffectiveSeed(): number {
        const g = (this as any).graph || (typeof window !== 'undefined' ? ((window as any).editorGraph || (window as any).graph) : undefined);
        const poolNode = this.getAttachedPoolNode?.();
        const salt = Number(this.properties?.seed_salt ?? poolNode?.properties?.seed_salt ?? 0) * 9973;
        if (this.properties?.locked_field_seed !== undefined || (g?.extra && (g.extra.global_seed !== undefined || g.extra.field_refresh_epoch !== undefined))) {
            const base = getEffectiveFieldSeed(g, this);
            return hashSeed(base, Number(this.id || 1), salt);
        }
        const rawSeed = this.properties?.seed ?? poolNode?.properties?.seed ?? 0;
        const base = normalizeNumericSeed(rawSeed, 0);
        return hashSeed(base, Number(this.id || 1), salt);
    }

    getFieldOperator(key: string): string {
        if (this.properties?.field_dynamic_enabled?.[key] === false) {
            return '';
        }
        const ops = this.properties?.field_operators;
        if (ops && typeof ops === 'object') {
            const expr = String(ops[key] ?? '').trim();
            if (key === 'pool_query') {
                if (isCalculatedPoolQuery(expr, this.getPoolItems())) return expr;
            } else if (isFieldOperatorExpression(expr)) {
                return expr;
            }
        }
        if (key === 'pool_query') {
            const raw = String(this.properties?.pool_query ?? '').trim();
            return isCalculatedPoolQuery(raw, this.getPoolItems()) ? raw : '';
        }
        if (key === 'sample_slot' || key === 'seed') {
            const raw = String(this.properties?.[key] ?? '').trim();
            return isFieldOperatorExpression(raw) ? raw : '';
        }
        return '';
    }

    hasFieldOperator(key: string): boolean {
        return Boolean(this.getFieldOperator(key));
    }

    getStaticFieldValue(key: string): any {
        return this.properties?.field_static_values?.[key];
    }

    hasStaticFieldValue(key: string): boolean {
        const map = this.properties?.field_static_values;
        return Boolean(map && typeof map === 'object' && Object.prototype.hasOwnProperty.call(map, key) && map[key] !== undefined);
    }

    setStaticFieldValue(key: string, value: any): void {
        if (!this.properties) this.properties = {};
        if (!this.properties.field_static_values || typeof this.properties.field_static_values !== 'object') {
            this.properties.field_static_values = {};
        }
        if (value === undefined) {
            delete this.properties.field_static_values[key];
        } else {
            this.properties.field_static_values[key] = value;
        }
    }

    getSavedDynamicExpression(key: string): string {
        const activeOp = this.getFieldOperator(key);
        if (activeOp) return activeOp;
        const saved = this.properties?.field_dynamic_expressions?.[key];
        return typeof saved === 'string' ? saved : '';
    }

    setSavedDynamicExpression(key: string, expr: string): void {
        if (!this.properties) this.properties = {};
        if (!this.properties.field_dynamic_expressions || typeof this.properties.field_dynamic_expressions !== 'object') {
            this.properties.field_dynamic_expressions = {};
        }
        const trimmed = String(expr ?? '').trim();
        if (trimmed) {
            this.properties.field_dynamic_expressions[key] = trimmed;
        } else {
            delete this.properties.field_dynamic_expressions[key];
        }
    }

    isFieldDynamicActive(key: string): boolean {
        const explicit = this.properties?.field_dynamic_enabled?.[key];
        if (explicit === true) return true;
        if (explicit === false) return false;
        if (key === 'pool_query') {
            const raw = String(this.properties?.pool_query ?? '').trim();
            if (!raw) return false;
            const fp = String(this.properties?.filepath ?? '').trim();
            if (fp) {
                const base = (fp.split(/[\\/]/).pop() || '').toLowerCase();
                const baseStem = base.replace(/\.[^.]+$/, '');
                const rawLower = raw.toLowerCase();
                if (rawLower === base || rawLower === baseStem || rawLower === fp.toLowerCase()) {
                    return false;
                }
            }
            return isCalculatedPoolQuery(raw, this.getPoolItems());
        }
        return this.hasFieldOperator(key);
    }

    setFieldDynamicActive(key: string, active: boolean): void {
        if (!this.properties) this.properties = {};
        if (!this.properties.field_dynamic_enabled || typeof this.properties.field_dynamic_enabled !== 'object') {
            this.properties.field_dynamic_enabled = {};
        }
        this.properties.field_dynamic_enabled[key] = Boolean(active);
    }

    setFieldOperator(key: string, expr: string): void {
        if (!this.properties) this.properties = {};
        if (!this.properties.field_operators || typeof this.properties.field_operators !== 'object') {
            this.properties.field_operators = {};
        }
        const trimmed = String(expr ?? '').trim();
        const isOp = key === 'pool_query'
            ? isCalculatedPoolQuery(trimmed, this.getPoolItems())
            : isFieldOperatorExpression(trimmed);
        if (isOp) {
            this.properties.field_operators[key] = trimmed;
            this.setSavedDynamicExpression(key, trimmed);
            this.setFieldDynamicActive(key, true);
        } else {
            delete this.properties.field_operators[key];
            this.setFieldDynamicActive(key, false);
        }
    }

    clearFieldOperator(key: string): void {
        this.setFieldOperator(key, '');
    }

    private readFieldCurrentValue(key: string, field?: FieldSchema): any {
        if (typeof field?.getValue === 'function') {
            return field.getValue(this);
        }
        const chainKey = parseChainParamFieldKey(key);
        if (chainKey) {
            const found = findChainModuleParam(this, key);
            if (found) {
                const raw = found.module.params?.[chainKey.paramKey];
                if (raw !== undefined && raw !== null) {
                    if (field?.type === 'boolean') return typeof raw === 'boolean' ? raw : Number(raw) >= 0.5;
                    return raw;
                }
            }
        }
        const val = this.properties?.[key];
        return val !== undefined ? val : field?.default;
    }

    private writeFieldDirectValue(key: string, value: any, field?: FieldSchema): any {
        if (typeof field?.setValue === 'function') {
            return field.setValue(this, value);
        }
        const chainKey = parseChainParamFieldKey(key);
        if (chainKey && Array.isArray(this.properties?.chain)) {
            const nextChain = this.properties.chain.map((m: any) =>
                m && typeof m === 'object' ? { ...m, params: { ...(m.params || {}) } } : m
            );
            const mod = nextChain.find((m: any) => m && String(m.id) === chainKey.moduleId);
            if (mod) {
                mod.params[chainKey.paramKey] = typeof value === 'boolean' ? (value ? 1 : 0) : Number(value);
                this.updateProperty('chain', nextChain);
            }
            return value;
        }
        this.updateProperty(key, value);
        return value;
    }

    evaluateFieldOperatorForKey(key: string, expr: string, field?: FieldSchema, triggerOverride?: number): any {
        const chainField = !field ? findChainModuleParam(this, key)?.schema : undefined;
        const schema = field || chainField || this.getFields().find(f => f.key === key);
        const triggerCount = triggerOverride !== undefined ? triggerOverride : this.getTriggerCount();
        const seed = this.getEffectiveSeed();
        const salt = normalizeNumericSeed(key, 0xF1E1);

        if (key === 'sample_slot') {
            const inputNodes = this.getInputNodes?.() || [];
            const upstreamSlots = Math.max(
                1,
                Array.isArray(inputNodes[0]?.properties?.slots) ? inputNodes[0].properties.slots.length : 1
            );
            const rawSlot = evaluateNumericFieldOperator(expr, {
                triggerCount,
                seed,
                salt: 43,
                min: 0,
                max: Math.max(0, upstreamSlots - 1),
                step: 1,
                isInteger: true,
                fallback: 0,
            });
            return wrapSlotIndex(rawSlot, upstreamSlots);
        }

        if (schema?.type === 'boolean') {
            const res = evaluateSelectFieldOperator(
                expr,
                [
                    { value: false, label: 'off' },
                    { value: true, label: 'on' },
                ],
                {
                    triggerCount,
                    seed,
                    salt,
                    fallback: Boolean(schema.default),
                }
            );
            return res === true || String(res).toLowerCase() === 'true' || String(res) === '1' || String(res).toLowerCase() === 'on';
        }

        if (schema?.type === 'select' || schema?.type === 'radio') {
            const res = evaluateSelectFieldOperator(expr, schema.options || [], {
                triggerCount,
                seed,
                salt,
                fallback: schema.default,
            });
            if (typeof schema.default === 'boolean') {
                return res === true || String(res).toLowerCase() === 'true';
            }
            if (typeof schema.default === 'number') {
                const asNum = Number(res);
                return Number.isFinite(asNum) ? asNum : schema.default;
            }
            return res;
        }

        const isDb = schema?.type === 'db' || key === 'gain';
        return evaluateNumericFieldOperator(expr, {
            triggerCount,
            seed,
            salt,
            min: schema?.min ?? (isDb ? -36 : undefined),
            max: schema?.max ?? (isDb ? 12 : undefined),
            step: schema?.step ?? (schema?.type === 'int' ? 1 : 0.1),
            isInteger: schema?.type === 'int',
            fallback: typeof schema?.default === 'number' ? schema.default : 0,
        });
    }

    applyFieldOperator(key: string, expr: string, field?: FieldSchema): any {
        const trimmed = String(expr ?? '').trim();
        const isOp = key === 'pool_query'
            ? isCalculatedPoolQuery(trimmed, this.getPoolItems())
            : isFieldOperatorExpression(trimmed);
        if (!isOp) {
            this.clearFieldOperator(key);
            return undefined;
        }
        if (!this.isFieldDynamicActive(key) && !this.hasStaticFieldValue(key)) {
            const cur = this.readFieldCurrentValue(key, field);
            if (cur !== undefined) {
                this.setStaticFieldValue(key, cur);
            }
        }
        this.setFieldOperator(key, trimmed);
        const resolved = key === 'pool_query' ? trimmed : this.evaluateFieldOperatorForKey(key, trimmed, field);
        if (key === 'sample_slot' || key === 'pool_query' || key === 'seed') {
            this.updateProperty(key, trimmed);
        } else {
            this.writeFieldDirectValue(key, resolved, field);
        }
        return resolved;
    }

    toggleFieldDynamic(
        key: string,
        enabled: boolean,
        field?: FieldSchema,
        options?: { currentStaticFallback?: any; currentResolvedValue?: any }
    ): { active: boolean; value: any; expression: string; changed: boolean } {
        const schema = field || findChainModuleParam(this, key)?.schema || this.getFields().find(f => f.key === key);
        const currentVal = options?.currentResolvedValue !== undefined
            ? options.currentResolvedValue
            : this.readFieldCurrentValue(key, schema);

        if (enabled) {
            if (!this.isFieldDynamicActive(key)) {
                const staticSnapshot = options?.currentStaticFallback !== undefined
                    ? options.currentStaticFallback
                    : currentVal;
                if (staticSnapshot !== undefined) {
                    this.setStaticFieldValue(key, staticSnapshot);
                }
            }
            this.setFieldDynamicActive(key, true);
            const savedExpr = this.getSavedDynamicExpression(key);
            if (!savedExpr) {
                return { active: true, value: currentVal, expression: '', changed: false };
            }
            if (key === 'pool_query') {
                const sampleAny = this as any;
                if (typeof sampleAny.applyPoolQuery === 'function' && this.getPoolItems().length > 0) {
                    if (isFieldOperatorExpression(savedExpr, this.getPoolItems())) {
                        this.resetTriggerCount?.();
                    }
                    sampleAny.applyPoolQuery(savedExpr, false, { forceDynamic: true });
                } else {
                    this.updateProperty('pool_query', savedExpr);
                }
                this.setSavedDynamicExpression('pool_query', savedExpr);
                this.setFieldDynamicActive('pool_query', true);
                return { active: true, value: savedExpr, expression: savedExpr, changed: true };
            }
            if (isFieldOperatorExpression(savedExpr)) {
                this.resetTriggerCount?.();
                const resolved = this.applyFieldOperator(key, savedExpr, schema);
                const nextVal = (key === 'sample_slot' || key === 'seed') ? savedExpr : resolved;
                return { active: true, value: nextVal, expression: savedExpr, changed: !Object.is(nextVal, currentVal) };
            }
            // Non-operator literal stored in dynamic expression box
            const resolved = (key === 'sample_slot' || key === 'seed')
                ? savedExpr
                : this.evaluateFieldOperatorForKey(key, savedExpr, schema);
            this.writeFieldDirectValue(key, resolved, schema);
            this.setSavedDynamicExpression(key, savedExpr);
            this.setFieldDynamicActive(key, true);
            return { active: true, value: resolved, expression: savedExpr, changed: !Object.is(resolved, currentVal) };
        }

        // Turning Dynamic OFF -> preserve expression, fall back to saved static (or inherit last dynamic / blank)
        const currentOp = this.getFieldOperator(key);
        if (currentOp) {
            this.setSavedDynamicExpression(key, currentOp);
        }

        let inheritedStatic = currentVal;
        if (key === 'sample_slot' && currentOp) {
            inheritedStatic = String(this.evaluateFieldOperatorForKey('sample_slot', currentOp, schema));
        } else if (key === 'seed' && currentOp) {
            inheritedStatic = this.evaluateFieldOperatorForKey('seed', currentOp, schema);
        }

        this.clearFieldOperator(key);

        let fallbackVal: any;
        if (this.hasStaticFieldValue(key)) {
            fallbackVal = this.getStaticFieldValue(key);
        } else {
            if (key === 'pool_query') {
                fallbackVal = typeof inheritedStatic === 'string' ? inheritedStatic : '';
            } else if (inheritedStatic !== undefined) {
                fallbackVal = inheritedStatic;
            } else {
                fallbackVal = schema?.default ?? '';
            }
            this.setStaticFieldValue(key, fallbackVal);
        }

        if (key === 'pool_query') {
            const fallbackStr = String(fallbackVal ?? '').trim();
            const sampleAny = this as any;
            if (fallbackStr && typeof sampleAny.applyPoolQuery === 'function' && this.getPoolItems().length > 0) {
                sampleAny.applyPoolQuery(fallbackStr, false, { forceStatic: true });
            } else {
                this.updateProperty('pool_query', fallbackStr);
            }
            this.setFieldDynamicActive('pool_query', false);
            return {
                active: false,
                value: fallbackStr,
                expression: this.getSavedDynamicExpression('pool_query'),
                changed: true,
            };
        }

        const written = this.writeFieldDirectValue(key, fallbackVal, schema);
        return {
            active: false,
            value: written,
            expression: this.getSavedDynamicExpression(key),
            changed: !Object.is(written, currentVal),
        };
    }

    evaluateAllFieldOperators(triggerOverride?: number): void {
        const ops = this.properties?.field_operators;
        if (ops && typeof ops === 'object') {
            let chainDirty = false;
            const nextChain = Array.isArray(this.properties?.chain)
                ? this.properties.chain.map((m: any) =>
                    m && typeof m === 'object' ? { ...m, params: { ...(m.params || {}) } } : m
                )
                : null;
            for (const [key, expr] of Object.entries(ops)) {
                if (key === 'sample_slot' || key === 'pool_query' || key === 'seed') continue;
                if (typeof expr === 'string' && isFieldOperatorExpression(expr)) {
                    const resolved = this.evaluateFieldOperatorForKey(key, expr, undefined, triggerOverride);
                    const chainKey = parseChainParamFieldKey(key);
                    if (chainKey && nextChain) {
                        const mod = nextChain.find((m: any) => m && String(m.id) === chainKey.moduleId);
                        if (mod) {
                            mod.params[chainKey.paramKey] = typeof resolved === 'boolean' ? (resolved ? 1 : 0) : Number(resolved);
                            chainDirty = true;
                        }
                    } else {
                        this.updateProperty(key, resolved);
                    }
                }
            }
            if (chainDirty && nextChain) {
                this.updateProperty('chain', nextChain);
            }
        }
        const poolQuery = String(this.properties?.pool_query ?? '').trim();
        if (isCalculatedPoolQuery(poolQuery, this.getPoolItems()) && typeof (this as any).applyPoolQuery === 'function') {
            (this as any).applyPoolQuery(poolQuery, false);
        }
    }

    resetTriggerCount(): void {
        if (!this.properties) this.properties = {};
        this._liveTriggerIteration = null;
        this._liveTriggeredFilepath = null;
        this.properties.trigger_count = 0;
        this.evaluateAllFieldOperators(0);
    }

    advanceTriggerCount(step: number = 1): number {
        if (!this.properties) this.properties = {};
        const current = Math.max(0, Math.floor(Number(this.properties?.trigger_count) || 0));
        const next = Math.max(0, current + step);
        this.properties.trigger_count = next;
        this.evaluateAllFieldOperators(next);
        return next;
    }

    getPanelSchema(): NodePanelSchema {
        const ctor = this.constructor as any;
        let schema: NodePanelSchema;

        if (ctor.panelSchema) {
            schema = {
                tabs: ctor.panelSchema.tabs.map((t: any) => ({
                    ...t,
                    sections: [...t.sections]
                }))
            };
        } else {
            const tabs = ctor.tabs || ["TRACK", "CHAIN", "EXPORT", "COMMON"];
            schema = {
                tabs: tabs.map((tabId: string) => ({
                    id: tabId,
                    label: tabId.charAt(0) + tabId.slice(1).toLowerCase(),
                    sections: tabId === 'COMMON'
                        ? [
                            { type: 'appearance' },
                            { type: 'info_table' },
                            {
                                type: 'fields',
                                fields: this.getFields('COMMON').filter(field => field.key !== 'node_name')
                            }
                        ]
                        : tabId === 'EXPORT'
                            ? [{ type: 'export_panel' }]
                            : [{ type: 'fields', fields: this.getFields(tabId) }]
                }))
            };
        }

        if (this.isRenderable && !schema.tabs.some(t => t.id === 'EXPORT')) {
            const exportTab: PanelTabConfig = {
                id: 'EXPORT',
                label: 'Export',
                sections: [
                    { type: 'export_panel' }
                ]
            };
            const commonIndex = schema.tabs.findIndex(t => t.id === 'COMMON');
            if (commonIndex >= 0) {
                schema.tabs.splice(commonIndex, 0, exportTab);
            } else {
                schema.tabs.push(exportTab);
            }
        }

        return schema;
    }

    private _committedPropertySnapshots = new Map<string, any>();

    public resetPropertySnapshots(): void {
        this._committedPropertySnapshots.clear();
    }

    protected onBeforePropertyChanged?(key: string, value: any): void;

    updateProperty(key: string, value: any): void {
        if (!this.properties) this.properties = {};
        const previousValue = this.properties[key];
        const nextValue = clonePropertyValue(value);
        const hasSnapshot = this._committedPropertySnapshots.has(key);
        const isObjectOrArray = nextValue !== null && typeof nextValue === 'object';
        const baselineValue = (isObjectOrArray && hasSnapshot) ? this._committedPropertySnapshots.get(key) : previousValue;
        // If no snapshot was recorded yet and the value is an object/array, a caller may have
        // mutated this.properties[key] in place before calling updateProperty, so do not skip.
        if ((hasSnapshot || !isObjectOrArray) && isPropertyValueEqual(baselineValue, nextValue)) {
            return;
        }
        this._committedPropertySnapshots.set(key, clonePropertyValue(nextValue));
        this.properties[key] = nextValue;
        this.onBeforePropertyChanged?.(key, nextValue);

        if (key === 'node_name' || key === 'name') {
            this.title = String(value);
            this.properties.node_name = String(value);
        }

        const source = getGhostSource(this);
        const propertyField = key === 'name' ? 'node_name' : key;
        if (source && isGhostFieldLinked(this, propertyField)) {
            const clonedForSource = clonePropertyValue(value);
            source.properties[propertyField] = clonedForSource;
            (source as any)._committedPropertySnapshots?.set?.(propertyField, clonePropertyValue(clonedForSource));
            if (key === 'name' || key === 'node_name') source.title = String(value);
            (source as any)._cachedCompositedBuffer = null;
            source.setDirtyCanvas?.(true, true);
            if (typeof window !== 'undefined' && source.id != null) {
                window.dispatchEvent(new CustomEvent('node-property-changed', {
                    detail: { nodeId: source.id, key: propertyField, value: clonePropertyValue(clonedForSource) }
                }));
            }
        }

        (this as any)._cachedCompositedBuffer = null;
        if (key === 'chain' || key === 'gain' || key === 'muted' || key === 'mute') {
            (this as any)._cachedMixedInput = null;
            if (Array.isArray((this as any)._lastMixedSources)) {
                (this as any)._lastMixedSources = [];
            }
            (this as any)._cachedGainedBuffer = null;
            (this as any)._cachedSlotBuffersMap = null;
            const win = typeof window !== 'undefined' ? (window as any) : undefined;
            if (!win?.__sinRealtimeLoaded || this.type === 'Audio/Sample') {
                (this as any)._lastRenderedBuffer = null;
                delete (this as any).manifestStemBuffer;
                delete (this as any).realtimePeaks;
            }
            this.invalidateDownstreamVisualCaches();
        }
        if (typeof this.computeSize === 'function') {
            this.size = this.computeSize();
        }
        this.setDirtyCanvas(true, true);
        if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('node-property-changed', {
                detail: { nodeId: this.id, key, value: clonePropertyValue(value) }
            }));
        }
    }

    async onPropertyEdited(_key: string, _value: any, _previousValue: any): Promise<void> {
        // Subclasses may persist or coordinate field-specific edits.
    }

    /**
     * Gives a node a chance to confirm or reject an inspector edit before the
     * shared widget writes to its serialized properties.
     */
    preparePropertyEdit(_key: string, _value: any, _previousValue: any): boolean {
        return true;
    }

    onGlobalParametersChanged(_parameters: Record<string, any>): void {
        // Subclasses may react to graph-wide parameter changes.
    }

    prepareSerializedModel(model: any): any {
        return model;
    }

    drawCanvas(ctx: CanvasRenderingContext2D, canvas: any): void {
        if ((this.flags as any)?.hidden || (this as any).collapsedDotMode || this.isModifier) return;

        const prevX = this.pos?.[0] ?? 0;
        const prevY = this.pos?.[1] ?? 0;
        const stageChanged = canvas?.ds?.scale != null
            ? this.syncDistanceStage(Number(canvas.ds.scale), { deferCollapse: canvas?.resizing_node === this })
            : false;
        const shiftX = stageChanged && this.pos ? (this.pos[0] - prevX) : 0;
        const shiftY = stageChanged && this.pos ? (this.pos[1] - prevY) : 0;

        if (!this.size || this.size[0] === 0) {
            this.size = this.computeSize();
            this.updateButtonLayout();
        }
        const dragPreview = canvas?.__sinDragSelectPreview as { ids: Set<any>; additive: boolean } | null | undefined;
        const isExistingSelected = canvas?.selected_nodes
            ? Boolean(canvas.selected_nodes[this.id] || canvas.selected_nodes[String(this.id)])
            : Boolean(this.is_selected);
        const isSelected = dragPreview
            ? (dragPreview.additive ? (isExistingSelected || dragPreview.ids.has(this.id)) : dragPreview.ids.has(this.id))
            : isExistingSelected;
        const isHovered = canvas?.node_over === this;
        const isLibraryDropTarget = canvas?.library_drop_node === this;
        const isMainPreview = Boolean(this.properties?.is_main_preview);
        const telemetry = defaultTransportClock.getTelemetry();
        this.updateLiveVisualState(telemetry);

        ctx.save();
        if ((shiftX !== 0 || shiftY !== 0) && typeof ctx.translate === 'function') {
            ctx.translate(shiftX, shiftY);
        }
        if (this.isVisualizationActive) {
            this.drawPanelFrame(
                ctx,
                isSelected,
                isHovered,
                isLibraryDropTarget,
                isMainPreview,
                telemetry,
                Number(canvas?.ds?.scale) || 1
            );
            if (!this.isModifier) {
                this.drawSlots(ctx);
            }
            const shape = this.nodeShape;
            const padLeft = (shape === 'source' || shape === 'isolated') ? 14 : 8;
            const padRight = (shape === 'sink' || shape === 'isolated') ? 14 : 8;
            const viewport: RenderBox = {
                x: padLeft,
                y: 23,
                width: Math.max(16, this.size[0] - padLeft - padRight),
                height: Math.max(16, this.size[1] - 29)
            };
            this.drawVisualization(ctx, viewport, telemetry);
        } else {
            if (!this.isModifier) {
                this.drawBody(ctx, telemetry);
            }
            this.drawSelectionRing(ctx, isSelected, isHovered, isLibraryDropTarget, isMainPreview);
            if (!this.isModifier) {
                this.drawMinimalBorderFeedback(ctx, telemetry, isSelected, isMainPreview);
            }
            const drewCustomCenter = !this.isModifier && this.drawClosedIconOverlay(ctx, telemetry);
            if (!drewCustomCenter && (this._distanceStage !== 3 || isSelected || isHovered)) {
                this.drawIcon(ctx);
            }
            if (!this.isModifier) {
                if (this._distanceStage !== 3 || isSelected || isHovered) {
                    this.drawSlots(ctx);
                }
                this.drawBadges(ctx, isMainPreview);
                this.drawNameBadge(ctx, isSelected, isHovered, canvas);
            }
        }

        if (!this.isModifier) {
            this.onDrawForeground?.(ctx, canvas);
        }
        ctx.restore();
    }

    get defaultVisualizationType(): VisualizationTypeId {
        const ctor = this.constructor as typeof BaseNode;
        return ctor.defaultVisualizationType || 'loop';
    }

    get supportedVisualizationTypes(): readonly VisualizationTypeId[] {
        const ctor = this.constructor as typeof BaseNode;
        return ctor.supportedVisualizationTypes || ['loop', 'realtime', 'spectrum'];
    }

    getSupportedVisualizationOptions(): VisualizationTypeOption[] {
        return this.supportedVisualizationTypes.map(id => ({
            id,
            label: VISUALIZATION_TYPE_LABELS[id] || id
        }));
    }

    getVisualizationType(): VisualizationTypeId {
        const raw = String(this.properties?.visualization_type || '').toLowerCase() as VisualizationTypeId;
        const supported = this.supportedVisualizationTypes;
        if (raw && supported.includes(raw)) {
            return raw;
        }
        if (this.properties?.scope_mode === 'drawn' && supported.includes('realtime')) {
            return 'realtime';
        }
        return this.defaultVisualizationType;
    }

    setVisualizationType(type: VisualizationTypeId | string): void {
        if (!this.isVisualizationSupported) return;
        const normalized = String(type || '').toLowerCase() as VisualizationTypeId;
        const nextType = this.supportedVisualizationTypes.includes(normalized)
            ? normalized
            : this.defaultVisualizationType;
        this.updateProperty('visualization_type', nextType);
        if (!this.isViewerCookEnabled && this._distanceStage !== 3) {
            this.updateProperty('visualization_enabled', true);
            this.resizable = this.isVisualizationActive;
            this.updateButtonLayout();
            this.size = this.computeSize();
        }
        this.setDirtyCanvas(true, true);
        if (typeof window !== 'undefined') {
            (window as any).editorCanvas?.setDirty?.(true, true);
            window.dispatchEvent(new CustomEvent('node-visualization-changed', {
                detail: { nodeId: this.id, visualizationType: nextType }
            }));
        }
    }

    protected resolveInputTotalBars(): number | null {
        const inputs = this.getInputNodes();
        let maxBars = 0;
        for (const inputNode of inputs) {
            const bars = Number(inputNode?.properties?.total_bars);
            if (Number.isFinite(bars) && bars > maxBars) {
                maxBars = bars;
            }
        }
        return maxBars > 0 ? maxBars : null;
    }

    public getCompositePeaks(visited?: Set<number>): { peaks: Float32Array; duration: number } | null {
        const cycleSet = visited || new Set<number>();
        if (this.id != null) {
            if (cycleSet.has(this.id)) return null;
            cycleSet.add(this.id);
        }
        const ownMuted = Boolean(this.properties?.muted);
        const ownGain = computeGainMultiplier(this);
        if (ownMuted || ownGain <= 1e-5) {
            return null;
        }
        const inputs = this.getInputNodes();
        if (inputs.length > 0) {
            const entries: CompositePeakEntry[] = [];
            for (const inputNode of inputs) {
                const sub = (inputNode as any)?.getCompositePeaks?.(cycleSet);
                if (sub && sub.peaks && sub.peaks.length >= 2) {
                    entries.push(sub);
                }
            }
            if (entries.length > 0) {
                return mixPeakEnvelopes(entries, 256, ownGain);
            }
        }
        const ownRt = (this as any).realtimePeaks as Float32Array | undefined;
        if (ownRt instanceof Float32Array && ownRt.length >= 2) {
            return {
                peaks: ownRt,
                duration: Number((this as any).realtimePeaksDuration || 0) || 1.0,
            };
        }
        const buf = this.getAudioBuffer(cycleSet);
        if (buf && buf.length > 0) {
            return {
                peaks: extractPeaksFromAudioBufferQuick(buf, 256),
                duration: buf.duration || 1.0,
            };
        }
        return null;
    }

    resolveVisualizationSignal(telemetry?: SignalTelemetry): WaveformSignal {
        const win = (typeof window !== 'undefined') ? (window as any) : undefined;
        const activePreviewId = win?.activeRamPreviewNodeId;
        const isMainPreview = Boolean(this.properties?.is_main_preview)
            || this.properties?.role === 'master'
            || this.properties?.node_name === 'Master Track'
            || this.title === 'Master Track'
            || this.properties?.node_name === 'Master Output'
            || this.title === 'Master Output'
            || (typeof win?.isMainPreviewNode === 'function' && win.isMainPreviewNode(this.id));
        const isPreviewTarget = this.id === activePreviewId
            || (activePreviewId == null && isMainPreview);

        const getGlobal = win?.getGlobalParameter;
        const globalBars = typeof getGlobal === 'function' ? Number(getGlobal('total_bars')) : 4;
        const globalBpm = typeof getGlobal === 'function' ? Number(getGlobal('bpm')) : 120;

        const inputBars = this.resolveInputTotalBars();
        const totalBarsSetting = this.properties?.total_bars;
        const totalBars = (totalBarsSetting === 'global' || !Number.isFinite(Number(totalBarsSetting)))
            ? (inputBars ?? (Number.isFinite(globalBars) && globalBars > 0 ? globalBars : 4))
            : Math.max(0.25, Number(totalBarsSetting));

        const bpmSetting = this.properties?.bpm;
        const resolvedBpm = (bpmSetting === 'global' || !Number.isFinite(Number(bpmSetting)))
            ? (Number(this.properties?.target_bpm) || (Number.isFinite(globalBpm) && globalBpm > 0 ? globalBpm : 120))
            : Math.max(20, Number(bpmSetting));

        const autoTrackWindow = totalBars * 4 * (60 / resolvedBpm);

        const isInvalidated = Boolean((this as any).isInvalidated);
        const schedulerBuf = (isPreviewTarget && !isInvalidated) ? globalAudioScheduler.getFullAudioBuffer() : undefined;
        const masterBuf = (!isInvalidated && (isPreviewTarget || (activePreviewId == null && isMainPreview)))
            ? (win?.activeRamPreviewBuffer as AudioBuffer | undefined)
            : undefined;
        if (isPreviewTarget && !isInvalidated && (schedulerBuf || masterBuf)) {
            (this as any)._lastRenderedBuffer = schedulerBuf || masterBuf;
        }

        const manifestStem = (this as any).manifestStemBuffer as AudioBuffer | undefined;
        const lastRenderedBuf = (this as any)._lastRenderedBuffer as AudioBuffer | undefined;
        const nodeRealtimePeaks = (this as any).realtimePeaks as Float32Array | undefined;
        const realtimeMasterPeaks = (isPreviewTarget || (activePreviewId == null && isMainPreview))
            ? (win?.activeRealtimeMasterPeaks as Float32Array | undefined)
            : undefined;
        const compositeResult = (!isInvalidated && nodeRealtimePeaks) ? null : this.getCompositePeaks();
        const ownInputComposite = (!nodeRealtimePeaks && this.getInputNodes().length > 0)
            ? (compositeResult || this.getCompositePeaks())
            : compositeResult;
        const resolvedPeaks = (isInvalidated && ownInputComposite?.peaks)
            ? ownInputComposite.peaks
            : (nodeRealtimePeaks || ownInputComposite?.peaks || realtimeMasterPeaks);

        const nativeRealtimeLoaded = Boolean(win?.__sinRealtimeLoaded);
        const preferRealtimePeaks = nativeRealtimeLoaded && Boolean(resolvedPeaks) && this.getVisualizationType() === 'loop';
        let displayBuffer = preferRealtimePeaks
            ? undefined
            : (isPreviewTarget
                ? (schedulerBuf || masterBuf || manifestStem || lastRenderedBuf)
                : (manifestStem || lastRenderedBuf || (isMainPreview && activePreviewId == null && !isInvalidated ? masterBuf : undefined)));

        // Only evaluate JS client-side buffer synthesis if we don't already have rendered buffer or native C++ peaks!
        if (!displayBuffer && !resolvedPeaks && !nativeRealtimeLoaded) {
            displayBuffer = this.getAudioBuffer() || undefined;
        }

        const explicitProgress = (this as any).bufferedProgress;
        const schedulerProgress = isPreviewTarget ? globalAudioScheduler.getBufferedProgress() : 0;
        const bufferedProgress = explicitProgress != null
            ? explicitProgress
            : (schedulerProgress > 0 ? schedulerProgress : 1.0);

        const bufferDuration = (this as any).manifestStemDuration
            || displayBuffer?.duration
            || (nodeRealtimePeaks ? Number((this as any).realtimePeaksDuration || 0) : 0)
            || (ownInputComposite?.duration || 0)
            || (realtimeMasterPeaks ? Number(win?.activeRealtimeMasterDuration || 0) : 0);
        const expectedDuration = bufferDuration > 0
            ? bufferDuration
            : (autoTrackWindow > 0 ? autoTrackWindow : (telemetry?.duration || 0));

        let playbackProgress: number | undefined;
        if (telemetry && telemetry.isPlaying && expectedDuration > 0) {
            const curTime = ((telemetry.time % expectedDuration) + expectedDuration) % expectedDuration;
            playbackProgress = curTime / expectedDuration;
        }

        const accent = '#111111';

        const slots = typeof (this as any).getSlots === 'function' ? (this as any).getSlots() : undefined;
        const activeSlot = typeof (this as any).activeSlotIndex === 'number' ? (this as any).activeSlotIndex : undefined;

        const explicitLoading = Boolean((this as any)._isLoadingPreview);
        const pendingPeaksOnLive = Boolean(
            nativeRealtimeLoaded
            && !displayBuffer
            && !resolvedPeaks
            && (isPreviewTarget || Boolean(win?.__sinRealtimePeaksPending))
            && (Boolean(this.properties?.filepath) || this.getInputNodes().length > 0 || isPreviewTarget)
        );
        const isLoading = explicitLoading || pendingPeaksOnLive;
        const loadingLabel = isLoading
            ? (String((this as any)._loadingPreviewLabel || '') || (telemetry?.isPlaying ? 'Loading · Raw' : 'Loading…'))
            : undefined;

        return {
            nodeId: this.id != null ? String(this.id) : undefined,
            probeKey: this.id != null ? String(this.id) : undefined,
            isMaster: Boolean(isPreviewTarget || isMainPreview),
            buffer: displayBuffer,
            peaks: (!displayBuffer && resolvedPeaks) ? resolvedPeaks : undefined,
            duration: expectedDuration,
            accentColor: accent,
            bufferedProgress,
            isInvalidated,
            isLoading,
            loadingLabel,
            playbackProgress,
            slotCount: Array.isArray(slots) ? slots.length : undefined,
            activeSlot
        };
    }

    drawVisualization(ctx: CanvasRenderingContext2D, bounds: RenderBox, telemetry?: SignalTelemetry): void {
        const vizType = this.getVisualizationType();
        if (vizType === 'realtime') {
            const signal = this.resolveVisualizationSignal(telemetry);
            const scopeGain = Number(this.properties?.scope_gain) || 1.0;
            this.sharedOscilloscopeRenderer.setOptions({
                accentColor: '#111111',
                backgroundColor: 'transparent',
                minified: this.isMinifiedStage,
                scopeGain
            });
            this.sharedOscilloscopeRenderer.setSignal(signal);
            this.sharedOscilloscopeRenderer.render(ctx, bounds, telemetry);
            this.drawFieldOperatorOverlay(ctx, bounds, telemetry);
            return;
        }
        if (vizType === 'spectrum') {
            if (this.id != null) {
                irideProbeRegistry.touch(String(this.id), -1);
            }
            const signal = this.resolveVisualizationSignal(telemetry);
            const scopeGain = Number(this.properties?.scope_gain) || 1.0;
            this.sharedSpectrumRenderer.setOptions({
                accentColor: '#111111',
                backgroundColor: 'transparent',
                minified: this.isMinifiedStage,
                scopeGain
            });
            this.sharedSpectrumRenderer.setSignal(signal);
            this.sharedSpectrumRenderer.render(ctx, bounds, telemetry);
            this.drawFieldOperatorOverlay(ctx, bounds, telemetry);
            return;
        }
        if (vizType === 'loop') {
            const signal = this.resolveVisualizationSignal(telemetry);
            this.sharedWaveformRenderer.setOptions({
                accentColor: '#111111',
                backgroundColor: 'transparent',
                minified: this.isMinifiedStage
            });
            this.sharedWaveformRenderer.setSignal(signal);
            this.sharedWaveformRenderer.render(ctx, bounds, telemetry);
            this.drawFieldOperatorOverlay(ctx, bounds, telemetry);
            return;
        }
        this.drawDedicatedVisualization(ctx, bounds, telemetry);
        this.drawFieldOperatorOverlay(ctx, bounds, telemetry);
    }

    protected drawDedicatedVisualization(ctx: CanvasRenderingContext2D, bounds: RenderBox, telemetry?: SignalTelemetry): void {
        const signal = this.resolveVisualizationSignal(telemetry);
        this.sharedWaveformRenderer.setOptions({
            accentColor: '#111111',
            backgroundColor: 'transparent',
            minified: this.isMinifiedStage
        });
        this.sharedWaveformRenderer.setSignal(signal);
        this.sharedWaveformRenderer.render(ctx, bounds, telemetry);
    }

    private _cachedTruncTitleSrc = '';
    private _cachedTruncTitleMaxW = -1;
    private _cachedTruncTitleResult = '';

    protected truncateTextToWidth(ctx: CanvasRenderingContext2D, text: string, maxWidth: number): string {
        if (!text || maxWidth <= 0) return '';
        const wKey = Math.floor(maxWidth);
        if (this._cachedTruncTitleSrc === text && this._cachedTruncTitleMaxW === wKey) {
            return this._cachedTruncTitleResult;
        }
        let result: string;
        if (typeof ctx.measureText !== 'function') {
            result = text.length > 18 ? text.slice(0, 16) + '…' : text;
        } else if (ctx.measureText(text).width <= maxWidth) {
            result = text;
        } else {
            let low = 0;
            let high = text.length;
            while (low < high) {
                const mid = Math.ceil((low + high) / 2);
                const candidate = text.slice(0, mid) + '…';
                if (ctx.measureText(candidate).width <= maxWidth) {
                    low = mid;
                } else {
                    high = mid - 1;
                }
            }
            result = low > 0 ? text.slice(0, low) + '…' : '…';
        }
        this._cachedTruncTitleSrc = text;
        this._cachedTruncTitleMaxW = wKey;
        this._cachedTruncTitleResult = result;
        return result;
    }

    protected drawPanelFrame(
        ctx: CanvasRenderingContext2D,
        isSelected: boolean,
        isHovered: boolean,
        isLibraryDropTarget: boolean,
        _isMainPreview: boolean,
        telemetry?: SignalTelemetry,
        scale: number = 1
    ): void {
        const [width, height] = this.size;
        const shape = this.nodeShape;
        const invScale = scale > 0 && scale < 0.75 ? Math.min(3.0, 0.75 / Math.max(0.15, scale)) : 1;
        const palette = deriveMatteNodePalette(this.nodeColor);
        const deco = this._headerDeco;
        deco.titleColor = '#111111';
        deco.titleOffsetX = 0;
        deco.borderColor = '';
        deco.borderWidth = 0;

        // Library drop target indicator only (no out-of-tone blue/amber selection outer ring)
        if (isLibraryDropTarget) {
            ctx.save();
            ctx.lineWidth = 1.75 * invScale;
            ctx.strokeStyle = "#22c55e";
            traceNodeShape(ctx, shape, -2, -2, width + 4, height + 4);
            ctx.stroke();
            ctx.restore();
        }

        // Matte native-tone panel background
        ctx.fillStyle = palette.panelBg;
        traceNodeShape(ctx, shape, 0, 0, width, height);
        ctx.fill();

        const headerHeight = 22;
        const baseTitleX = (shape === 'source' || shape === 'isolated') ? 14 : 8;

        ctx.save();
        traceNodeShape(ctx, shape, 0, 0, width, height);
        ctx.clip?.();
        if (telemetry?.isPlaying && this.supportsStepLighting && this.getLiveActivityState(telemetry).isTriggered) {
            ctx.fillStyle = 'rgba(0, 0, 0, 0.07)';
            ctx.fillRect(0, 0, width, headerHeight);
        }
        this.drawPanelHeaderDecorations(ctx, width, headerHeight, baseTitleX, telemetry);
        ctx.restore();

        // Border matches background when deselected; highlights in native tone when selected/hovered
        if (isSelected) {
            ctx.strokeStyle = palette.borderSelected;
            ctx.lineWidth = 2 * invScale;
        } else if (isHovered) {
            ctx.strokeStyle = palette.borderHover;
            ctx.lineWidth = 1.25 * invScale;
        } else if (deco.borderColor) {
            ctx.strokeStyle = deco.borderColor;
            ctx.lineWidth = (deco.borderWidth || 1.25) * invScale;
        } else {
            ctx.strokeStyle = palette.panelBg;
            ctx.lineWidth = 1 * invScale;
        }
        traceNodeShape(ctx, shape, 0, 0, width, height);
        ctx.stroke();

        // Node Title (clean black/dark text with no header background or icon, dynamically truncated before buttons)
        const nodeName = this.properties?.node_name || this.title || "Node";
        ctx.font = "600 11px Inter, system-ui, sans-serif";
        ctx.fillStyle = deco.titleColor;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        const titleX = baseTitleX + deco.titleOffsetX;
        const visibleBtns = this.getVisibleCanvasButtons(isSelected, isHovered);
        const leftmostBtnX = visibleBtns.reduce((minX, btn) => (btn.x < 0 ? Math.min(minX, btn.x) : minX), 0);
        const reservedRight = leftmostBtnX < 0 ? Math.abs(leftmostBtnX) + 4 : 8;
        const maxTitleWidth = Math.max(20, width - titleX - reservedRight);
        const displayTitle = this.truncateTextToWidth(ctx, nodeName, maxTitleWidth);
        ctx.fillText(displayTitle, titleX, headerHeight / 2 + 0.5);

        // Subtle resize grip at bottom-right corner when selected
        if (isSelected && this.isVisualizationActive) {
            const gripNear = Math.min(18, Math.round(9 * invScale));
            const gripFar = Math.min(10, Math.round(5 * invScale));
            const gripPad = Math.min(5, Math.round(3 * invScale));
            ctx.strokeStyle = "rgba(0, 0, 0, 0.30)";
            ctx.lineWidth = 1.25 * invScale;
            ctx.beginPath();
            ctx.moveTo(width - gripNear, height - gripPad);
            ctx.lineTo(width - gripPad, height - gripNear);
            ctx.moveTo(width - gripFar, height - gripPad);
            ctx.lineTo(width - gripPad, height - gripFar);
            ctx.stroke();
        }

        this.drawAlertBorder(ctx, true, telemetry);
    }

    protected drawSelectionRing(
        ctx: CanvasRenderingContext2D,
        isSelected: boolean,
        isHovered: boolean,
        isLibraryDropTarget: boolean,
        _isMainPreview: boolean
    ): void {
        const size = BaseNode.visualSize;
        const palette = deriveMatteNodePalette(this.nodeColor);
        if (isLibraryDropTarget) {
            traceNodeShape(ctx, this.nodeShape, -2, -2, size + 4);
            ctx.lineWidth = 2;
            ctx.strokeStyle = "#22c55e";
            ctx.stroke();
        }
        traceNodeShape(ctx, this.nodeShape, 0, 0, size);
        if (isSelected) {
            ctx.lineWidth = 2;
            ctx.strokeStyle = palette.borderSelected;
        } else if (isHovered) {
            ctx.lineWidth = 1.25;
            ctx.strokeStyle = palette.borderHover;
        } else {
            ctx.lineWidth = 1;
            ctx.strokeStyle = palette.iconBg;
        }
        ctx.stroke();
    }

    protected drawBody(ctx: CanvasRenderingContext2D, telemetry?: SignalTelemetry): void {
        const size = BaseNode.visualSize;
        const activity = this.getLiveActivityState(telemetry);
        const shouldDim = Boolean(telemetry?.isPlaying && !activity.isTriggered);
        const palette = deriveMatteNodePalette(this.nodeColor);

        ctx.save();
        if (shouldDim) {
            ctx.globalAlpha = 0.65;
        }
        traceNodeShape(ctx, this.nodeShape, 0, 0, size);
        ctx.fillStyle = palette.iconBg;
        ctx.fill();
        ctx.restore();
    }

    /**
     * Minimal perimeter border accents for closed/far-distance icon nodes.
     * Communicates cache invalidation and persistent node alerts without noisy progress bars.
     */
    protected drawMinimalBorderFeedback(
        ctx: CanvasRenderingContext2D,
        telemetry: SignalTelemetry | undefined,
        _isSelected: boolean,
        _isMainPreview: boolean
    ): void {
        const size = BaseNode.visualSize;

        // 1. Invalidated cache: minimal dashed amber perimeter
        if ((this as any).isInvalidated) {
            ctx.save();
            ctx.setLineDash?.([3, 3]);
            traceNodeShape(ctx, this.nodeShape, -1.5, -1.5, size + 3);
            ctx.strokeStyle = "#f59e0b";
            ctx.lineWidth = 1.75;
            ctx.stroke();
            ctx.setLineDash?.([]);
            ctx.restore();
        }

        // 2. Persistent node alert border (e.g. Master latched clip warning)
        this.drawAlertBorder(ctx, false, telemetry);
    }

    protected drawIcon(ctx: CanvasRenderingContext2D): void {
        const center = BaseNode.visualSize / 2;
        const iconColor = this.isModifier ? (this.nodeColor || '#7e22ce') : '#111111';
        drawNeonIcon(ctx, this.nodeIcon, center, center, this.isModifier ? 24 : 21, iconColor);
    }

    protected drawSlots(ctx: CanvasRenderingContext2D): void {
        const [width, height] = this.size;
        const slotY = height * 0.5;
        const drawSlot = (x: number) => {
            ctx.beginPath();
            ctx.arc(x, slotY, 4, 0, Math.PI * 2);
            ctx.fillStyle = "#07111f";
            ctx.fill();
            ctx.beginPath();
            ctx.arc(x, slotY, 2.25, 0, Math.PI * 2);
            ctx.fillStyle = "#f8fafc";
            ctx.fill();
        };
        const shape = this.nodeShape;
        if (this.inputs?.length && (shape === 'through' || shape === 'sink')) drawSlot(0);
        if (this.outputs?.length && (shape === 'through' || shape === 'source')) drawSlot(width);
    }

    protected drawBadges(ctx: CanvasRenderingContext2D, isMainPreview: boolean): void {
        const badgeX = BaseNode.visualSize - 5;
        const drawBadge = (fill: string, text: string) => {
            ctx.beginPath();
            ctx.arc(badgeX, 5, 5.5, 0, Math.PI * 2);
            ctx.fillStyle = fill;
            ctx.fill();
            ctx.fillStyle = "#fff";
            ctx.font = "bold 8px sans-serif";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillText(text, badgeX, 5.5);
        };
        if (isMainPreview) drawBadge("#f59e0b", "▶");
        if (this.properties?.disabled || this.type === "Audio/Disabled") drawBadge("#dc2626", "×");
    }

    protected drawNameBadge(ctx: CanvasRenderingContext2D, isSelected: boolean, isHovered: boolean, canvas?: any): void {
        const isDistantMode = this._distanceStage === 3;
        if (!isDistantMode && !isSelected && !isHovered) return;
        const width = BaseNode.visualSize;
        const rawName = String(this.properties?.node_name || this.title || "Node");
        const nodeName = (isDistantMode && !isSelected && !isHovered && rawName.length > 18)
            ? rawName.slice(0, 17) + '…'
            : rawName;
        const scale = Number(canvas?.ds?.scale) || 1;
        const clampedScale = Math.max(0.15, scale);
        const fontSize = isDistantMode
            ? Math.min(20, Math.max(10, Math.round(7.5 / clampedScale)))
            : (scale < 0.75
                ? Math.min(13, Math.max(9.5, Math.round(9.5 / Math.sqrt(Math.max(0.25, scale)))))
                : 9.5);
        const fontWeight = (isSelected || isHovered) ? 600 : 500;
        ctx.font = `${fontWeight} ${fontSize}px Inter, system-ui, sans-serif`;
        const gap = isDistantMode ? Math.max(5, Math.round(5 / Math.sqrt(clampedScale))) : 5;
        ctx.fillStyle = (isSelected || isHovered) ? "#334155" : "#64748b";
        ctx.textAlign = "center";
        ctx.textBaseline = "bottom";
        ctx.fillText(nodeName, width / 2, -gap);
    }

    constructor() {
        super();
        this.size = [BaseNode.visualSize, BaseNode.visualSize];
        this.shape = LiteGraph.BOX_SHAPE || 1;

        if (!this.properties) {
            this.properties = {};
        }
        if (this.properties.visualization_enabled === undefined && this.isVisualizationSupported) {
            this.properties.visualization_enabled = true;
        }
        if (this.properties.freeze_refresh === undefined) {
            this.properties.freeze_refresh = true;
        }
        if (this.properties.render_enabled === undefined) {
            this.properties.render_enabled = true;
        }
        if (!this.properties.chain || !Array.isArray(this.properties.chain) || this.properties.chain.length === 0) {
            this.properties.chain = getDefaultFxChain();
        }
        if (this.properties.export_directory === undefined) {
            this.properties.export_directory = "exports";
        }
        if (this.properties.export_root === undefined) {
            this.properties.export_root = "exports";
        }
        if (this.properties.export_subfolder === undefined) {
            this.properties.export_subfolder = "";
        }
        if (this.properties.export_pattern === undefined) {
            this.properties.export_pattern = "{project}_{name}_{idx}";
        }
        if (this.properties.export_overwrite_mode === undefined) {
            this.properties.export_overwrite_mode = "incremental";
        }

        // Action buttons positioned floating on the right side of the node or header
        this.previewBtn = new CanvasButton(
            48, 0, 16, 16, "▶", "#0f3b5f", "#0369a1",
            () => {
                window.dispatchEvent(new CustomEvent('preview-node', { detail: { nodeId: this.id } }));
            },
            "Preview (RAM)"
        );

        this.renderToggleBtn = new CanvasButton(
            48, 18, 16, 16, "R",
            "rgba(30, 41, 59, 0.7)", "#334155",
            () => {
                const current = this.properties?.render_enabled !== false;
                this.updateProperty('render_enabled', !current);
                this.setDirtyCanvas(true, true);
            },
            "Include in Global Render: OFF",
            (node: any) => node.properties?.render_enabled !== false,
            "#059669", "#10b981",
            "Include in Global Render: ON"
        );

        this.freezeToggleBtn = new CanvasButton(
            48, 36, 16, 16, "❄",
            "rgba(30, 41, 59, 0.7)", "#334155",
            () => {
                const current = this.properties?.freeze_refresh !== false;
                this.updateProperty('freeze_refresh', !current);
                this.setDirtyCanvas(true, true);
            },
            "Freeze Refresh: OFF (Refreshes on Global Recalculate)",
            (node: any) => node.properties?.freeze_refresh !== false,
            "#0284c7", "#38bdf8",
            "Freeze Refresh: ON (Protected during Global Freeze)"
        );

        // Keep renderBtn referencing renderToggleBtn for backwards compatibility
        this.renderBtn = this.renderToggleBtn;

        this.eyeBtn = new CanvasButton(
            2, 2, 13, 13, "👁", "rgba(15, 23, 42, 0.75)", "#0284c7",
            () => {
                this.toggleVisualization();
            },
            "Viewer Cook: Toggle Iride Visualization"
        );

        this.poolBtn = new CanvasButton(
            -63, 4, 28, 13, "POOL",
            "rgba(15, 23, 42, 0.72)", "#7e22ce",
            () => {
                this.selectedModifierBadge = 'pool';
                this.setDirtyCanvas(true, true);
                if (typeof window !== 'undefined') {
                    window.dispatchEvent(new CustomEvent('add-asset-filter-to-param', { detail: { nodeId: this.id, forceOpen: true, targetTab: 'POOL' } }));
                }
            },
            "Asset Pool",
            (node: any) => Boolean(node.isPoolDefinitelyCreated?.()),
            "#7e22ce", "#9333ea",
            "Asset Pool: Active"
        );
        this.poolBtn.isPanelOpen = (node: any) => Boolean(node.isPoolPanelOpen);
        this.poolBtn.isSelectedForDeletion = (node: any) => node.selectedModifierBadge === 'pool';

        this.randomBtn = new CanvasButton(
            -32, 4, 26, 13, "RND",
            "rgba(15, 23, 42, 0.72)", "#7e22ce",
            () => {
                this.selectedModifierBadge = 'random';
                this.setDirtyCanvas(true, true);
                if (typeof window !== 'undefined') {
                    window.dispatchEvent(new CustomEvent('add-random-node', { detail: { parentId: this.id, forceOpen: true } }));
                }
            },
            "Random Mod",
            (node: any) => Boolean(node.isRandomModDefinitelyCreated?.()),
            "#7e22ce", "#9333ea",
            "Random Mod: Active"
        );
        this.randomBtn.isPanelOpen = (node: any) => Boolean(node.isRandomPanelOpen);
        this.randomBtn.isSelectedForDeletion = (node: any) => node.selectedModifierBadge === 'random';

        this.removeBtn = new CanvasButton(
            48, 54, 16, 16, "×", "#5f1720", "#b91c1c",
            () => {
                if (this.graph) {
                    this.graph.remove(this);
                } else {
                    window.dispatchEvent(new CustomEvent('node-removed', { detail: { nodeId: this.id } }));
                }
            },
            "Delete Node"
        );

        this.addButton(this.previewBtn);
        this.addButton(this.renderToggleBtn);
        this.addButton(this.freezeToggleBtn);
        this.addButton(this.eyeBtn);
        this.addButton(this.poolBtn);
        this.addButton(this.randomBtn);
        this.addButton(this.removeBtn);
        this.size = this.computeSize();
        this.resizable = this.isVisualizationActive;
        this.updateButtonLayout();
    }

    onConfigure(_info: any): void {
        this.resetPropertySnapshots();
        this._distanceStage = 1;
        this._distanceCollapseOffset = null;
        if (this.properties.visualization_enabled === undefined && this.isVisualizationSupported) {
            this.properties.visualization_enabled = true;
        }
        if (this.properties.freeze_refresh === undefined) {
            this.properties.freeze_refresh = true;
        }
        if (this.properties.render_enabled === undefined) {
            this.properties.render_enabled = true;
        }
        this.size = this.computeSize();
        this.resizable = this.isVisualizationActive;
        this.updateButtonLayout();
    }

    getCanonicalPosition(): [number, number] {
        const rawX = Number(this.pos?.[0] ?? 0);
        const rawY = Number(this.pos?.[1] ?? 0);
        const x = Number.isFinite(rawX) ? rawX : 0;
        const y = Number.isFinite(rawY) ? rawY : 0;
        if (this._distanceCollapseOffset) {
            return [
                Math.round(x - this._distanceCollapseOffset[0]),
                Math.round(y - this._distanceCollapseOffset[1]),
            ];
        }
        return [Math.round(x), Math.round(y)];
    }

    onSerialize(o: any): void {
        if (this._distanceCollapseOffset && this.pos && this.pos.length >= 2) {
            o.pos = [
                this.pos[0] - this._distanceCollapseOffset[0],
                this.pos[1] - this._distanceCollapseOffset[1]
            ];
            o.size = this.getExpandedPanelSize();
        }
    }

    updateButtonLayout(): void {
        const supportsPool = this.isPoolSupported;
        if (this.isVisualizationActive) {
            this.previewBtn.x = -38; this.previewBtn.y = 3; this.previewBtn.width = 16; this.previewBtn.height = 16;
            this.eyeBtn.x = -20; this.eyeBtn.y = 3; this.eyeBtn.width = 16; this.eyeBtn.height = 16;
            this.eyeBtn.color = "#0284c7"; this.eyeBtn.hoverColor = "#38bdf8";
            this.poolBtn.label = "POOL";
            this.poolBtn.x = -63; this.poolBtn.y = 4; this.poolBtn.width = 28; this.poolBtn.height = 13;
            this.randomBtn.label = "RND";
            this.randomBtn.x = -32; this.randomBtn.y = 4; this.randomBtn.width = 26; this.randomBtn.height = 13;
            this.renderToggleBtn.x = -80; this.renderToggleBtn.y = 3; this.renderToggleBtn.width = 16; this.renderToggleBtn.height = 16;
            this.freezeToggleBtn.x = -60; this.freezeToggleBtn.y = 3; this.freezeToggleBtn.width = 16; this.freezeToggleBtn.height = 16;
            this.removeBtn.x = -20; this.removeBtn.y = 3; this.removeBtn.width = 16; this.removeBtn.height = 16;
        } else {
            this.eyeBtn.x = 2; this.eyeBtn.y = 2; this.eyeBtn.width = 13; this.eyeBtn.height = 13;
            this.eyeBtn.color = "rgba(15, 23, 42, 0.75)"; this.eyeBtn.hoverColor = "#0284c7";
            this.poolBtn.label = "P";
            this.poolBtn.x = supportsPool ? -30 : -15; this.poolBtn.y = 2; this.poolBtn.width = 13; this.poolBtn.height = 13;
            this.randomBtn.label = "R";
            this.randomBtn.x = -15; this.randomBtn.y = 2; this.randomBtn.width = 13; this.randomBtn.height = 13;
            this.previewBtn.x = 48; this.previewBtn.y = 0; this.previewBtn.width = 16; this.previewBtn.height = 16;
            this.renderToggleBtn.x = 48; this.renderToggleBtn.y = 18; this.renderToggleBtn.width = 16; this.renderToggleBtn.height = 16;
            this.freezeToggleBtn.x = 48; this.freezeToggleBtn.y = 36; this.freezeToggleBtn.width = 16; this.freezeToggleBtn.height = 16;
            this.removeBtn.x = 48; this.removeBtn.y = 54; this.removeBtn.width = 16; this.removeBtn.height = 16;
        }
    }

    /**
     * Returns only the modifier badges rendered in the top-right corner of the node canvas (Pool / Random Mod).
     * At Stage 3 (maximum distance) or when visualization is unsupported, no canvas buttons are shown.
     * Buttons are visible only when definitely created or when their configuration panel is currently open.
     */
    getVisibleCanvasButtons(_isSelected: boolean = true, _isHovered: boolean = false): CanvasButton[] {
        if (!this.isVisualizationSupported || this._distanceStage === 3) {
            return [];
        }
        const btns: CanvasButton[] = [];
        if (this.isPoolSupported && (this.isPoolDefinitelyCreated() || this.isPoolPanelOpen)) {
            btns.push(this.poolBtn);
        }
        if (this.isRandomModDefinitelyCreated() || this.isRandomPanelOpen) {
            btns.push(this.randomBtn);
        }

        const rightMargin = this.isVisualizationActive ? 6 : 2;
        const gap = this.isVisualizationActive ? 3 : 2;
        const topY = this.isVisualizationActive ? 4 : 2;
        let offsetRight = rightMargin;
        for (let i = btns.length - 1; i >= 0; i--) {
            const btn = btns[i];
            btn.y = topY;
            btn.x = -(offsetRight + btn.width);
            offsetRight += btn.width + gap;
        }
        return btns;
    }

    addButton(btn: CanvasButton) {
        this.buttons.push(btn);
    }

    computeSize(): [number, number] {
        if (this.isVisualizationActive) {
            this.resizable = true;
            const activeCanvas = (LiteGraph as any)?.LGraphCanvas?.active_canvas
                || ((typeof window !== 'undefined') ? (window as any).editorCanvas : null);
            if (activeCanvas?.resizing_node === this) {
                return [BaseNode.minVisualWidth, BaseNode.minVisualHeight];
            }
            return this.getExpandedPanelSize();
        }
        this.resizable = false;
        return [BaseNode.visualSize, BaseNode.visualSize];
    }

    onResize(size: [number, number]): void {
        if (this.isVisualizationActive && size) {
            const w = Math.max(BaseNode.minVisualWidth, Math.round(size[0]));
            const h = Math.max(BaseNode.minVisualHeight, Math.round(size[1]));
            if (Array.isArray(this.size)) {
                this.size[0] = w;
                this.size[1] = h;
            } else {
                this.size = [w, h];
            }
            if (this.properties) {
                this.properties.visual_width = w;
                this.properties.visual_height = h;
            }
            this.updateButtonLayout();
            this.setDirtyCanvas(true, true);
        }
    }

    getTitle(): string {
        return this.properties?.node_name || this.title || "AudioNode";
    }

    canBeMainPreview(): boolean {
        return !this.properties?.disabled;
    }

    isPointInside(x: number, y: number, margin: number = 0): boolean {
        const [width, height] = this.size;
        const isHoveredOrSelected = Boolean(this.is_selected || ((window as any).editorCanvas?.node_over === this));
        const extraRight = 8;
        const extraTop = isHoveredOrSelected && !this.isVisualizationActive ? 32 : 0;
        const extraBottom = 8;

        return (
            x >= this.pos[0] - margin - 8 &&
            x <= this.pos[0] + width + margin + extraRight &&
            y >= this.pos[1] - margin - extraTop &&
            y <= this.pos[1] + height + margin + extraBottom
        );
    }

    onDrawForeground(ctx: CanvasRenderingContext2D, canvas: any) {
        if (this.flags.collapsed || (this.flags as any).hidden || this.isModifier) return;
        const isHovered = Boolean(canvas && canvas.node_over === this);
        const isSelected = canvas?.selected_nodes
            ? Boolean(canvas.selected_nodes[this.id] || canvas.selected_nodes[String(this.id)])
            : Boolean(this.is_selected);

        const visibleBtns = this.getVisibleCanvasButtons(isSelected, isHovered);
        for (const btn of visibleBtns) {
            btn.draw(ctx, this);
        }
    }

    onMouseMove(_e: MouseEvent, local_pos: any, canvas: any) {
        if (this.flags.collapsed || (this.flags as any).hidden || this.isModifier) return;
        const isHovered = Boolean(canvas && canvas.node_over === this);
        const isSelected = canvas?.selected_nodes
            ? Boolean(canvas.selected_nodes[this.id] || canvas.selected_nodes[String(this.id)])
            : Boolean(this.is_selected);
        const visibleBtns = this.getVisibleCanvasButtons(isSelected, isHovered);
        if (visibleBtns.length === 0) return;

        if (!local_pos || local_pos.length < 2) return;
        const x = local_pos[0];
        const y = local_pos[1];
        let dirty = false;
        let hoveredTooltip: string | null = null;
        for (const btn of visibleBtns) {
            const hit = btn.checkHit(x, y, this);
            if (btn.isHovered !== hit) {
                btn.isHovered = hit;
                dirty = true;
            }
            if (hit) {
                const tip = typeof btn.resolveTooltip === 'function' ? btn.resolveTooltip(this) : btn.tooltip;
                if (tip) hoveredTooltip = tip;
            }
        }
        if (canvas?.canvas) {
            if (hoveredTooltip) {
                canvas.canvas.title = hoveredTooltip;
            } else if (canvas.canvas.title) {
                canvas.canvas.title = '';
            }
        }
        if (dirty) {
            this.setDirtyCanvas(true, true);
        }
    }

    onMouseLeave?(_e: MouseEvent, _prev_node: any) {
        for (const btn of this.buttons) {
            btn.isHovered = false;
        }
        if ((window as any).editorCanvas?.canvas?.title) {
            (window as any).editorCanvas.canvas.title = '';
        }
        this.setDirtyCanvas(true, true);
    }

    onMouseDown(_e: MouseEvent, local_pos: any, _canvas: any): boolean {
        if (this.flags.collapsed || (this.flags as any).hidden || this.isModifier) return false;
        const isHovered = Boolean(_canvas && _canvas.node_over === this);
        const isSelected = _canvas?.selected_nodes
            ? Boolean(_canvas.selected_nodes[this.id] || _canvas.selected_nodes[String(this.id)])
            : Boolean(this.is_selected);
        const visibleBtns = this.getVisibleCanvasButtons(isSelected, isHovered);
        if (visibleBtns.length === 0) return false;

        if (local_pos && local_pos.length >= 2) {
            const x = local_pos[0];
            const y = local_pos[1];
            for (const btn of visibleBtns) {
                if (btn.checkHit(x, y, this)) {
                    btn.onClick(_e);
                    return true;
                }
            }
        }

        if (this.selectedModifierBadge != null) {
            this.selectedModifierBadge = null;
            this.setDirtyCanvas(true, true);
        }

        return false;
    }

    onConnectionsChange(type: number, _slotIndex: number, _isConnected: boolean, _link_info: any, _ioSlot: any) {
        if (type === LiteGraph.INPUT && this.inputs) {
            queueMicrotask(() => {
                this.normalizeInputs();
            });
        }
        if (this.graph && typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('graph-connections-changed'));
        }
    }

    normalizeInputs() {
        if (!this.inputs || this.inputs.length === 0) return;

        // Remove trailing excess empty inputs beyond the first empty one
        for (let i = this.inputs.length - 1; i >= 1; i--) {
            if (this.inputs[i].link == null && this.inputs[i - 1].link == null) {
                this.removeInput(i);
            } else {
                break;
            }
        }

        // Ensure at least one trailing empty input slot exists
        const lastInput = this.inputs[this.inputs.length - 1];
        if (lastInput && lastInput.link != null) {
            this.addInput("Input", "audio");
        }

        if (this.graph) {
            this.setDirtyCanvas(true, true);
        }
    }

    getConnectionPos(is_input: boolean, _slot_number: number | string, out?: any): any {
        out = out || new Float32Array(2);
        const [width, height] = this.size;

        if (is_input) {
            // Lateral left connection
            out[0] = this.pos[0];
            out[1] = this.pos[1] + height * 0.5;
        } else {
            // Lateral right connection
            out[0] = this.pos[0] + width;
            out[1] = this.pos[1] + height * 0.5;
        }
        return out;
    }

    onRemoved() {
        // Automatically notify application when node is deleted
        window.dispatchEvent(new CustomEvent('node-removed', { detail: { nodeId: this.id, properties: this.properties } }));
        window.dispatchEvent(new CustomEvent('graph-connections-changed'));
    }
}
