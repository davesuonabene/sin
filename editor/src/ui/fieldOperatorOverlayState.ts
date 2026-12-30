/**
 * Read-only selection & resolution store for the Iride field-operator overlay.
 *
 * Hard invariant: this module NEVER mutates `node.properties`, `graph`,
 * `SnapshotController`, sessions, or locks. It only reads the current graph/node/
 * snapshot context and resolves values through `ermes/ts/fieldOperatorTimeline.ts`.
 */

import {
    FIELD_OPERATOR_ENGINE_SPECS,
    FieldOperatorTimelineCache,
    formatFieldOperatorValue,
    type FieldOperatorResolutionResult,
    type SequenceDriverContext,
} from '../../../ermes/ts/fieldOperatorTimeline.ts';
import { getEffectiveFieldSeed } from '../../../ermes/ts/randomResolver.ts';
import { isFieldOperatorExpression } from '../../../ermes/ts/slotLanguage.ts';
import { findChainModuleParam, parseChainParamFieldKey } from '../dsp/processorRegistry.ts';
import type { FieldOperatorOverlaySignal } from '../../../packages/iride/src/types.ts';

export interface OverlaySchemaHint {
    label?: string;
    unit?: string;
    displayScale?: number;
    min?: number;
    max?: number;
    step?: number;
    isInteger?: boolean;
    fallback?: number;
    selectOptions?: Array<string | { value: any; label?: string }>;
}

export interface ActiveFieldOverlayTarget {
    nodeId: number;
    fieldKey: string;
    slotIndex?: number;
    fieldLabel?: string;
    schemaHint?: OverlaySchemaHint;
}

export interface OverlayResolveContext {
    viewStartSec: number;
    viewEndSec: number;
    bpm?: number;
    totalDurationSec?: number;
    clipStartSec?: number;
    clipDurationSec?: number;
    cropStart?: number;
    cropEnd?: number;
    isLooped?: boolean;
    snapshotId?: string | null;
    playheadSec?: number | null;
    compact?: boolean;
    accentColor?: string;
}

type OverlayListener = () => void;

const LIVE_DRAFT_DEBOUNCE_MS = 50;

function getNodeTypeSimple(node: any): string {
    if (!node) return '';
    if (typeof node.getNodeType === 'function') return String(node.getNodeType() || '').toLowerCase();
    if (typeof node.properties?.node_type === 'string') return node.properties.node_type.toLowerCase();
    const raw = String(node.type || '');
    if (raw === 'Audio/Sample') return 'sample';
    if (raw === 'Audio/Sequence') return 'sequence';
    if (raw === 'Audio/Arrangement') return 'arrangement';
    if (raw === 'Audio/Track') return 'track';
    return '';
}

function readActiveExpression(node: any, fieldKey: string, slotIndex?: number): string | null {
    if (!node || !fieldKey) return null;
    const props = node.properties || {};

    // Check slot-scoped field_operators first for Sample/Sequence
    const sIdx = slotIndex ?? (typeof node.activeSlotIndex === 'number' ? node.activeSlotIndex : props.active_slot);
    if (Array.isArray(props.slots) && typeof sIdx === 'number' && sIdx >= 0 && sIdx < props.slots.length) {
        const slotOps = props.slots[sIdx]?.field_operators;
        if (slotOps && typeof slotOps === 'object' && typeof slotOps[fieldKey] === 'string' && slotOps[fieldKey].trim()) {
            return slotOps[fieldKey].trim();
        }
    }

    const nodeOps = props.field_operators;
    if (nodeOps && typeof nodeOps === 'object' && typeof nodeOps[fieldKey] === 'string' && nodeOps[fieldKey].trim()) {
        return nodeOps[fieldKey].trim();
    }

    // Legacy direct `sample_slot` operator string on SequenceNode
    if (fieldKey === 'sample_slot' && typeof props.sample_slot === 'string' && isFieldOperatorExpression(props.sample_slot)) {
        return props.sample_slot.trim();
    }

    return null;
}

function buildSequenceDriver(node: any, seqNode: any, graph: any, bpm: number): SequenceDriverContext | null {
    if (!seqNode) return null;
    const props = seqNode.properties || {};
    const activeSlot = Math.max(0, Number(seqNode.activeSlotIndex ?? props.active_slot ?? 0) || 0);
    const slots = Array.isArray(props.slots) ? props.slots : [];
    const slotCfg = activeSlot < slots.length && slots[activeSlot] && typeof slots[activeSlot] === 'object'
        ? slots[activeSlot]
        : {};
    const rawSeq = Array.isArray(slotCfg.sequence) ? slotCfg.sequence : (Array.isArray(props.sequence) ? props.sequence : []);
    if (rawSeq.length === 0) return null;

    const seqOps = (slotCfg.field_operators && typeof slotCfg.field_operators === 'object')
        ? slotCfg.field_operators
        : ((props.field_operators && typeof props.field_operators === 'object') ? props.field_operators : {});

    const stepLength = Number(slotCfg.step_length ?? props.step_length ?? 0.25) || 0.25;
    const stepLengthExpr = typeof seqOps.step_length === 'string' && seqOps.step_length.trim()
        ? seqOps.step_length.trim()
        : undefined;
    const rawBars = props.total_bars;
    const totalBars = (rawBars !== undefined && rawBars !== null && String(rawBars).toLowerCase() !== 'global' && String(rawBars).toLowerCase() !== 'auto' && Number(rawBars) > 0)
        ? Number(rawBars)
        : null;
    const gBarsRaw = graph?.extra?.global_parameters?.total_bars;
    const globalBars = (gBarsRaw !== undefined && Number(gBarsRaw) > 0) ? Number(gBarsRaw) : null;
    const fieldSeed = graph?.extra && (graph.extra.global_seed !== undefined || graph.extra.field_refresh_epoch !== undefined)
        ? getEffectiveFieldSeed(graph, seqNode)
        : null;

    const upstreamNode = node && getNodeTypeSimple(node) === 'sample' ? node : (
        typeof seqNode.getInputNodes === 'function' ? seqNode.getInputNodes()[0] : null
    );
    const upstreamSlots = Array.isArray(upstreamNode?.properties?.slots) ? upstreamNode.properties.slots.length : 1;
    const upstreamActive = Math.max(0, Number(upstreamNode?.activeSlotIndex ?? upstreamNode?.properties?.active_slot ?? 0) || 0);
    const startBeat = Number(props.start_beat ?? 0) || 0;

    return {
        sequence: rawSeq.map((v: any) => (v ? 1 : 0)),
        stepParameters: Array.isArray(slotCfg.step_parameters) ? slotCfg.step_parameters : (Array.isArray(props.step_parameters) ? props.step_parameters : undefined),
        stepLength,
        stepLengthExpr,
        totalBars,
        seed: slotCfg.seed ?? props.seed ?? 42,
        seedMode: typeof props.seed_mode === 'string' ? props.seed_mode : 'moving',
        cycleSeeds: Array.isArray(slotCfg.cycle_seeds) ? slotCfg.cycle_seeds : (Array.isArray(props.cycle_seeds) ? props.cycle_seeds : undefined),
        fieldSeed,
        nodeId: Number(seqNode.id ?? 1),
        activeSlot,
        upstreamSlotCount: Math.max(1, upstreamSlots),
        upstreamActiveSlot: upstreamActive,
        wrapperIdx: 0,
        wrapperBars: totalBars ?? globalBars,
        globalBars,
        startTimeSec: startBeat * (60 / (bpm || 120)),
    };
}

function findDrivingSequenceNode(sampleNode: any, graph: any): any | null {
    if (!sampleNode || !graph) return null;
    const links = graph.links;
    if (!links) return null;
    const linkList: any[] = Array.isArray(links) ? links : Object.values(links);
    for (const link of linkList) {
        if (!link) continue;
        const originId = Number(Array.isArray(link) ? link[1] : link.origin_id);
        const targetId = Number(Array.isArray(link) ? link[3] : link.target_id);
        if (originId !== Number(sampleNode.id)) continue;
        const targetNode = typeof graph.getNodeById === 'function' ? graph.getNodeById(targetId) : null;
        if (targetNode && getNodeTypeSimple(targetNode) === 'sequence') {
            return targetNode;
        }
    }
    return null;
}

class FieldOperatorOverlayState {
    private activeTarget: ActiveFieldOverlayTarget | null = null;
    private liveDraft: { nodeId: number; fieldKey: string; expr: string } | null = null;
    private liveDraftTimer: ReturnType<typeof setTimeout> | null = null;
    private pendingDraft: { nodeId: number; fieldKey: string; expr: string } | null = null;
    private revision = 0;
    private readonly listeners = new Set<OverlayListener>();
    private readonly cache = new FieldOperatorTimelineCache(64);
    private snapshotTag = '';

    getTarget(): ActiveFieldOverlayTarget | null {
        return this.activeTarget;
    }

    getRevision(): number {
        return this.revision;
    }

    subscribe(listener: OverlayListener): () => void {
        this.listeners.add(listener);
        return () => {
            this.listeners.delete(listener);
        };
    }

    private emit(): void {
        this.revision++;
        for (const listener of this.listeners) {
            try {
                listener();
            } catch {
                // Keep overlay listeners isolated
            }
        }
    }

    setTarget(target: ActiveFieldOverlayTarget | null): void {
        const prev = this.activeTarget;
        if (
            prev?.nodeId === target?.nodeId
            && prev?.fieldKey === target?.fieldKey
            && prev?.slotIndex === target?.slotIndex
            && prev?.fieldLabel === target?.fieldLabel
        ) {
            return;
        }
        this.activeTarget = target ? { ...target } : null;
        if (!target || prev?.nodeId !== target.nodeId || prev?.fieldKey !== target.fieldKey) {
            this.liveDraft = null;
            this.pendingDraft = null;
            if (this.liveDraftTimer !== null) {
                clearTimeout(this.liveDraftTimer);
                this.liveDraftTimer = null;
            }
        }
        this.emit();
    }

    clearTarget(): void {
        this.setTarget(null);
    }

    updateLiveDraft(nodeId: number, fieldKey: string, expr: string, schemaHint?: OverlaySchemaHint): void {
        // Ensure the edited field is the active target without mutating the graph
        if (!this.activeTarget || this.activeTarget.nodeId !== nodeId || this.activeTarget.fieldKey !== fieldKey) {
            this.activeTarget = {
                nodeId,
                fieldKey,
                fieldLabel: schemaHint?.label,
                schemaHint,
            };
        }
        this.pendingDraft = { nodeId, fieldKey, expr };
        if (this.liveDraftTimer !== null) {
            clearTimeout(this.liveDraftTimer);
        }
        this.liveDraftTimer = setTimeout(() => {
            this.liveDraftTimer = null;
            if (this.pendingDraft) {
                this.liveDraft = this.pendingDraft;
                this.pendingDraft = null;
                this.emit();
            }
        }, LIVE_DRAFT_DEBOUNCE_MS);
    }

    clearLiveDraft(nodeId?: number, fieldKey?: string): void {
        if (this.liveDraftTimer !== null) {
            clearTimeout(this.liveDraftTimer);
            this.liveDraftTimer = null;
        }
        this.pendingDraft = null;
        if (!this.liveDraft) return;
        if (nodeId !== undefined && this.liveDraft.nodeId !== nodeId) return;
        if (fieldKey !== undefined && this.liveDraft.fieldKey !== fieldKey) return;
        this.liveDraft = null;
        this.emit();
    }

    notifyContextChanged(snapshotId?: string | null): void {
        if (snapshotId !== undefined) {
            this.snapshotTag = String(snapshotId ?? '');
        }
        this.cache.clear();
        this.emit();
    }

    /**
     * Resolve the active field-operator overlay for a specific target node and visible viewport.
     * Returns `null` when there is no active expression for the requested node.
     */
    resolveForContext(
        graph: any,
        node: any,
        ctx: OverlayResolveContext
    ): FieldOperatorOverlaySignal | null {
        const target = this.activeTarget;
        if (!target || !node || Number(node.id) !== target.nodeId) return null;

        const fieldKey = target.fieldKey;
        const draftMatch = this.liveDraft && this.liveDraft.nodeId === target.nodeId && this.liveDraft.fieldKey === fieldKey
            ? this.liveDraft.expr
            : null;
        const expr = draftMatch !== null ? draftMatch.trim() : readActiveExpression(node, fieldKey, target.slotIndex);
        if (!expr) return null;

        const nodeType = getNodeTypeSimple(node);
        const bpm = Number.isFinite(ctx.bpm) && Number(ctx.bpm) > 0
            ? Number(ctx.bpm)
            : (Number(graph?.extra?.global_parameters?.bpm) || 120);
        const totalDurationSec = Number.isFinite(ctx.totalDurationSec) && Number(ctx.totalDurationSec) > 0
            ? Number(ctx.totalDurationSec)
            : Math.max(1, ctx.viewEndSec);
        const viewStart = Math.max(0, Number.isFinite(ctx.viewStartSec) ? ctx.viewStartSec : 0);
        const viewEnd = Math.max(viewStart + 0.05, Number.isFinite(ctx.viewEndSec) ? ctx.viewEndSec : totalDurationSec);
        const margin = (viewEnd - viewStart) * 0.1;

        const hasGlobalSeed = Boolean(graph?.extra && (graph.extra.global_seed !== undefined || graph.extra.field_refresh_epoch !== undefined));
        const effSeed = hasGlobalSeed
            ? getEffectiveFieldSeed(graph, node)
            : (node.properties?.seed ?? 42);

        // Derive parameter bounds/units from processorRegistry (chain.*), field schema hint, or engine spec
        let hint: OverlaySchemaHint = target.schemaHint ? { ...target.schemaHint } : {};
        const parsedChain = parseChainParamFieldKey(fieldKey);
        let fallbackVal: number | undefined = hint.fallback;

        if (parsedChain) {
            const found = findChainModuleParam(node, fieldKey);
            if (found) {
                const rawP = found.module.params?.[parsedChain.paramKey];
                fallbackVal = Number.isFinite(Number(rawP)) ? Number(rawP) : Number(found.param.defaultValue ?? 0);
                hint = {
                    label: target.fieldLabel || `${found.module.name || parsedChain.moduleId} · ${found.param.label}`,
                    unit: found.param.unit || (found.param.kind === 'db' ? 'dB' : ''),
                    min: found.param.min,
                    max: found.param.max,
                    step: found.param.step,
                    isInteger: found.param.kind === 'bool' || found.param.kind === 'enum',
                    fallback: fallbackVal,
                    selectOptions: found.schema.type === 'select' ? (found.schema.options as any) : undefined,
                };
            }
        } else {
            const engSpec = FIELD_OPERATOR_ENGINE_SPECS[fieldKey];
            if (engSpec) {
                hint = {
                    label: target.fieldLabel || hint.label || engSpec.label,
                    unit: hint.unit ?? engSpec.unit,
                    displayScale: hint.displayScale ?? engSpec.displayScale,
                    min: hint.min ?? engSpec.min,
                    max: hint.max ?? engSpec.max,
                    step: hint.step ?? engSpec.step,
                    isInteger: hint.isInteger ?? engSpec.isInteger,
                    fallback: Number.isFinite(Number(node.properties?.[fieldKey]))
                        ? Number(node.properties[fieldKey])
                        : engSpec.defaultFallback,
                };
            }
        }

        const seqDriver = nodeType === 'sequence'
            ? buildSequenceDriver(null, node, graph, bpm)
            : (nodeType === 'sample' ? buildSequenceDriver(node, findDrivingSequenceNode(node, graph), graph, bpm) : null);

        const snapId = ctx.snapshotId ?? this.snapshotTag;
        // Bucket window bounds slightly to maximize cache hits across sub-pixel jitter
        const span = viewEnd - viewStart;
        const bucket = Math.max(0.01, span * 0.05);
        const wStartKey = (Math.floor(viewStart / bucket) * bucket).toFixed(3);
        const wEndKey = (Math.ceil(viewEnd / bucket) * bucket).toFixed(3);
        const cacheKey = [
            target.nodeId,
            fieldKey,
            target.slotIndex ?? '',
            expr,
            String(effSeed),
            snapId,
            bpm.toFixed(2),
            wStartKey,
            wEndKey,
            String(ctx.clipStartSec ?? 0),
            String(ctx.clipDurationSec ?? ''),
            String(ctx.cropStart ?? ''),
            String(ctx.cropEnd ?? ''),
            String(ctx.isLooped ?? ''),
            seqDriver ? `${seqDriver.nodeId}:${seqDriver.stepLength}:${seqDriver.stepLengthExpr ?? ''}:${seqDriver.sequence.join('')}` : 'nodrv',
        ].join('|');

        const data: FieldOperatorResolutionResult = this.cache.getOrResolve(cacheKey, {
            expression: expr,
            fieldKey,
            fieldLabel: hint.label || target.fieldLabel || fieldKey,
            nodeType,
            nodeId: target.nodeId,
            slotIndex: target.slotIndex,
            seed: effSeed,
            bpm,
            totalDurationSec,
            windowStartSec: viewStart,
            windowEndSec: viewEnd,
            windowMarginSec: margin,
            clipStartSec: ctx.clipStartSec,
            clipDurationSec: ctx.clipDurationSec,
            cropStart: ctx.cropStart,
            cropEnd: ctx.cropEnd,
            isLooped: ctx.isLooped,
            unit: hint.unit,
            displayScale: hint.displayScale,
            min: hint.min,
            max: hint.max,
            step: hint.step,
            isInteger: hint.isInteger,
            fallback: fallbackVal,
            selectOptions: hint.selectOptions,
            chainEvalMode: 'editor_live',
            sequenceDriver: seqDriver,
        });

        const cropStartSec = (ctx.clipStartSec !== undefined && ctx.clipDurationSec !== undefined && ctx.clipDurationSec > 0)
            ? ctx.clipStartSec
            : undefined;
        const cropEndSec = cropStartSec !== undefined && ctx.clipDurationSec !== undefined
            ? cropStartSec + ctx.clipDurationSec
            : undefined;

        return {
            data,
            viewStartSec: viewStart,
            viewEndSec: viewEnd,
            cropStartSec,
            cropEndSec,
            accentColor: ctx.accentColor || '#d97706',
            compact: ctx.compact,
            playheadSec: ctx.playheadSec,
            formatValue: formatFieldOperatorValue,
        };
    }

    /** Convenience: check whether `target.nodeId` belongs to a given set of node IDs (e.g. a Timeline lane). */
    matchesLane(trackNodeId: number, upstreamNodeIds: ReadonlySet<string>): boolean {
        const target = this.activeTarget;
        if (!target) return false;
        return trackNodeId === target.nodeId || upstreamNodeIds.has(String(target.nodeId));
    }

    clearCache(): void {
        this.cache.clear();
    }
}

export const fieldOperatorOverlayState = new FieldOperatorOverlayState();
