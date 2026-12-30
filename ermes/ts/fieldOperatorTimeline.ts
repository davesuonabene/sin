/**
 * ERMES Field-Operator Timeline Resolver (Pure TypeScript, zero DOM dependencies).
 *
 * Single source of truth for resolving what the audio engine will ACTUALLY use
 * over time for any field-operator expression:
 * - `chain.<module_id>.<param>`: evaluated ONCE at compile/serialize time (`trigger_count=0`).
 * - Sample numeric operators (`crop_start`, `crop_end`, `transpose`, `cents`, `stretch_factor`):
 *   evaluated per active event trigger when driven by a Sequence, or once / per wrapper cycle standalone.
 * - Sequence numeric operators (`step_length`, `release`, `fade_ms`): evaluated once per sequence cycle.
 * - Sequence `sample_slot`: evaluated per step via `resolveStepSlots` (salt `0x5107`).
 *
 * Reuses `slotLanguage.ts` primitives exclusively — no PRNG or AST reimplementation.
 */

import {
    evaluateNumericFieldOperator,
    evaluateSelectFieldOperator,
    hasRegionSelector,
    hashSeed,
    isRandomToken,
    mulberry32,
    normalizeNumericSeed,
    resolveCycleSeeds,
    resolveFieldOperatorLeaf,
    resolveRegionBreakpoints,
    resolveStepSlots,
    validateFieldOperatorExpression,
    wrapSlotIndex,
} from './slotLanguage.ts';

export type FieldOperatorSemantics = 'per_event' | 'per_cycle' | 'once_per_render' | 'time_region';
export type FieldOperatorFamily = 'sample_param' | 'sequence_param' | 'sequence_slot' | 'chain_param';

export interface FieldOperatorEngineSpec {
    salt: number;
    min: number;
    max: number;
    step: number;
    isInteger: boolean;
    unit: string;
    displayScale: number;
    defaultFallback: number;
    label: string;
    semantics: FieldOperatorSemantics;
    family: FieldOperatorFamily;
}

/**
 * Exact engine salts, clamps, and steps mirroring `core/audio_object.py`:
 * - SampleObject._prepare_render_slot_job (L1027-L1042)
 * - SequenceObject.render_slot (L1683-L1690)
 */
export const FIELD_OPERATOR_ENGINE_SPECS: Readonly<Record<string, FieldOperatorEngineSpec>> = {
    crop_start: {
        salt: 11,
        min: 0.0,
        max: 1.0,
        step: 0.01,
        isInteger: false,
        unit: '%',
        displayScale: 100,
        defaultFallback: 0.0,
        label: 'Crop Start',
        semantics: 'per_event',
        family: 'sample_param',
    },
    crop_end: {
        salt: 13,
        min: 0.0,
        max: 1.0,
        step: 0.01,
        isInteger: false,
        unit: '%',
        displayScale: 100,
        defaultFallback: 1.0,
        label: 'Crop End',
        semantics: 'per_event',
        family: 'sample_param',
    },
    transpose: {
        salt: 17,
        min: -24,
        max: 24,
        step: 1,
        isInteger: true,
        unit: 'st',
        displayScale: 1,
        defaultFallback: 0,
        label: 'Transpose',
        semantics: 'per_event',
        family: 'sample_param',
    },
    cents: {
        salt: 19,
        min: -100,
        max: 100,
        step: 1,
        isInteger: true,
        unit: 'ct',
        displayScale: 1,
        defaultFallback: 0,
        label: 'Fine Tune',
        semantics: 'per_event',
        family: 'sample_param',
    },
    stretch_factor: {
        salt: 23,
        min: 0.25,
        max: 4.0,
        step: 0.05,
        isInteger: false,
        unit: '×',
        displayScale: 1,
        defaultFallback: 1.0,
        label: 'Stretch',
        semantics: 'per_event',
        family: 'sample_param',
    },
    step_length: {
        salt: 31,
        min: 0.0625,
        max: 4.0,
        step: 0.0625,
        isInteger: false,
        unit: 'beats',
        displayScale: 1,
        defaultFallback: 0.25,
        label: 'Step Length',
        semantics: 'per_cycle',
        family: 'sequence_param',
    },
    release: {
        salt: 37,
        min: 0.0,
        max: 1.0,
        step: 0.01,
        isInteger: false,
        unit: '%',
        displayScale: 100,
        defaultFallback: 0.0,
        label: 'Release',
        semantics: 'per_cycle',
        family: 'sequence_param',
    },
    fade_ms: {
        salt: 41,
        min: 0.0,
        max: 5.0,
        step: 0.1,
        isInteger: false,
        unit: 'ms',
        displayScale: 1,
        defaultFallback: 0.0,
        label: 'Fade',
        semantics: 'per_cycle',
        family: 'sequence_param',
    },
    sample_slot: {
        salt: 0x5107,
        min: 0,
        max: 1,
        step: 1,
        isInteger: true,
        unit: 'slot',
        displayScale: 1,
        defaultFallback: 0,
        label: 'Sample Slot',
        semantics: 'per_event',
        family: 'sequence_slot',
    },
};

export interface FieldOperatorPoint {
    timeSec: number;
    endTimeSec: number;
    value: number;
    triggerIndex: number;
    cycleIndex: number;
    label?: string;
}

export interface SequenceDriverContext {
    sequence: number[];
    stepParameters?: Array<Record<string, any>>;
    stepLength?: number;
    stepLengthExpr?: string;
    totalBars?: number | null;
    seed?: string | number | null;
    seedMode?: string;
    cycleSeeds?: number[];
    fieldSeed?: number | null;
    nodeId?: number;
    activeSlot?: number;
    upstreamSlotCount?: number;
    upstreamActiveSlot?: number;
    wrapperIdx?: number;
    wrapperBars?: number | null;
    globalBars?: number | null;
    startTimeSec?: number;
}

export interface FieldOperatorTimelineInput {
    expression: string;
    fieldKey: string;
    fieldLabel?: string;
    nodeType?: string;
    nodeId?: number;
    slotIndex?: number;
    seed?: unknown;
    bpm: number;
    totalDurationSec: number;
    totalBars?: number | null;
    wrapperBars?: number | null;
    globalBars?: number | null;
    windowStartSec?: number;
    windowEndSec?: number;
    windowMarginSec?: number;
    cropStart?: number;
    cropEnd?: number;
    clipStartSec?: number;
    clipDurationSec?: number;
    isLooped?: boolean;
    unit?: string;
    displayScale?: number;
    min?: number;
    max?: number;
    step?: number;
    isInteger?: boolean;
    fallback?: number;
    selectOptions?: Array<string | { value: any; label?: string }>;
    chainEvalMode?: 'editor_live' | 'compiler';
    allowRegions?: boolean;
    hasTempo?: boolean;
    sequenceDriver?: SequenceDriverContext | null;
}

export interface FieldOperatorResolutionResult {
    valid: boolean;
    error: string | null;
    family: FieldOperatorFamily;
    semantics: FieldOperatorSemantics;
    semanticsLabel: string;
    expression: string;
    fieldKey: string;
    fieldLabel: string;
    unit: string;
    displayScale: number;
    isInteger: boolean;
    min: number;
    max: number;
    points: FieldOperatorPoint[];
    constantValue?: number;
    windowStartSec: number;
    windowEndSec: number;
}

export function classifyFieldOperatorFamily(fieldKey: string, nodeType?: string): FieldOperatorFamily {
    const k = String(fieldKey || '').trim();
    if (k.startsWith('chain.')) return 'chain_param';
    if (k === 'sample_slot') return 'sequence_slot';
    if (k === 'step_length' || k === 'release' || k === 'fade_ms') return 'sequence_param';
    if (nodeType === 'sequence' && k !== 'sample_slot') return 'sequence_param';
    return 'sample_param';
}

export function getSemanticsLabel(semantics: FieldOperatorSemantics): string {
    switch (semantics) {
        case 'once_per_render':
            return 'Evaluated once per render';
        case 'time_region':
            return 'Time regions';
        case 'per_cycle':
            return 'Per cycle';
        case 'per_event':
            return 'Per event';
    }
}

export function formatFieldOperatorValue(
    value: number,
    unit: string,
    isInteger: boolean = false,
    displayScale: number = 1
): string {
    if (!Number.isFinite(value)) return '—';
    const scaled = value * (Number.isFinite(displayScale) && displayScale > 0 ? displayScale : 1);
    const u = String(unit || '').trim();

    if (u === 'slot') {
        return `slot ${Math.round(scaled)}`;
    }
    if (u === 'dB') {
        if (scaled <= -35.9) return '-inf dB';
        const sign = scaled > 0.05 ? '+' : '';
        return `${sign}${scaled.toFixed(1)} dB`;
    }
    if (u === 'st') {
        const rounded = Math.round(scaled);
        return `${rounded > 0 ? '+' : ''}${rounded} st`;
    }
    if (u === 'ct') {
        const rounded = Math.round(scaled);
        return `${rounded > 0 ? '+' : ''}${rounded} ct`;
    }
    if (u === '×') {
        return `${scaled.toFixed(2)}×`;
    }
    if (u === '%') {
        return `${isInteger ? Math.round(scaled) : Number(scaled.toFixed(1))}%`;
    }
    if (u === 'Hz') {
        if (Math.abs(scaled) >= 1000) return `${(scaled / 1000).toFixed(2)} kHz`;
        return `${Math.round(scaled)} Hz`;
    }
    if (u === 'ms') {
        return `${isInteger ? Math.round(scaled) : Number(scaled.toFixed(1))} ms`;
    }
    if (u === 'beats') {
        return `${Number(scaled.toFixed(3))} beats`;
    }
    const numStr = isInteger ? String(Math.round(scaled)) : String(Number(scaled.toFixed(3)));
    return u ? `${numStr} ${u}` : numStr;
}

function normalizeStepParam(
    stepParams: Array<Record<string, any>> | undefined,
    stepIdx: number
): { velocity: number; offset: number; probability: number; subdivisions: number } {
    const raw = (Array.isArray(stepParams) && stepIdx < stepParams.length && stepParams[stepIdx])
        ? stepParams[stepIdx]
        : {};
    const rawVel = Number(raw.velocity ?? 1.0);
    const velocity = Number.isFinite(rawVel) ? (rawVel > 1.0 ? rawVel / 100.0 : rawVel) : 1.0;
    const rawOffset = Number(raw.offset ?? 0.0);
    const offset = Number.isFinite(rawOffset) ? rawOffset : 0.0;
    const rawProb = Number(raw.probability ?? 1.0);
    const probability = Number.isFinite(rawProb)
        ? Math.max(0.0, Math.min(1.0, rawProb > 1.0 ? rawProb / 100.0 : rawProb))
        : 1.0;
    const rawSub = Math.floor(Number(raw.subdivisions ?? 1));
    const subdivisions = Number.isFinite(rawSub) && rawSub >= 1 ? rawSub : 1;
    return { velocity, offset, probability, subdivisions };
}

function isSequenceSeedMoving(seedMode: string | undefined, cycleSeeds: number[] | undefined, activeSeed: unknown): boolean {
    const hasExplicitCycleSeeds = Array.isArray(cycleSeeds) && cycleSeeds.length > 0;
    return (seedMode ?? 'moving') === 'moving' && !hasExplicitCycleSeeds && typeof activeSeed !== 'string';
}

function computeRepSeed(
    baseRepSeed: number,
    cycleIter: number,
    rep: number,
    moving: boolean
): number {
    return moving ? hashSeed(baseRepSeed, cycleIter, rep + 1) : baseRepSeed;
}

export function resolveFieldOperatorTimeline(input: FieldOperatorTimelineInput): FieldOperatorResolutionResult {
    const rawExpr = String(input.expression ?? '').trim();
    const fieldKey = String(input.fieldKey || '').trim();
    const family = classifyFieldOperatorFamily(fieldKey, input.nodeType);
    const spec = FIELD_OPERATOR_ENGINE_SPECS[fieldKey];

    const bpm = Number.isFinite(input.bpm) && input.bpm > 0 ? input.bpm : 120;
    const secPerBeat = 60.0 / bpm;
    const totalDurationSec = Math.max(0, Number.isFinite(input.totalDurationSec) ? input.totalDurationSec : 0);

    const rawWinStart = input.windowStartSec !== undefined && Number.isFinite(input.windowStartSec)
        ? Math.max(0, input.windowStartSec)
        : 0;
    const rawWinEnd = input.windowEndSec !== undefined && Number.isFinite(input.windowEndSec)
        ? Math.max(rawWinStart, input.windowEndSec)
        : Math.max(totalDurationSec, rawWinStart + 1.0);
    const margin = input.windowMarginSec !== undefined && Number.isFinite(input.windowMarginSec)
        ? Math.max(0, input.windowMarginSec)
        : 0;
    const winStart = Math.max(0, rawWinStart - margin);
    const winEnd = rawWinEnd + margin;

    const unit = input.unit ?? spec?.unit ?? '';
    const displayScale = input.displayScale ?? spec?.displayScale ?? 1;
    const isInteger = input.isInteger ?? spec?.isInteger ?? false;
    const fallback = input.fallback ?? spec?.defaultFallback ?? 0;
    const fieldLabel = input.fieldLabel ?? spec?.label ?? fieldKey;

    const isRegionChain = family === 'chain_param' && hasRegionSelector(rawExpr);
    const isDriverSequence = family === 'sample_param' && Boolean(input.sequenceDriver && Array.isArray(input.sequenceDriver.sequence) && input.sequenceDriver.sequence.length > 0);
    const semantics: FieldOperatorSemantics = isRegionChain
        ? 'time_region'
        : family === 'chain_param'
            ? 'once_per_render'
            : family === 'sequence_param'
                ? 'per_cycle'
                : family === 'sequence_slot'
                    ? 'per_event'
                    : (isDriverSequence ? 'per_event' : 'once_per_render');

    const minVal = input.min ?? spec?.min ?? 0;
    const maxVal = input.max ?? spec?.max ?? (family === 'sequence_slot'
        ? Math.max(1, (input.sequenceDriver?.upstreamSlotCount ?? 1) - 1)
        : 1);

    const baseResult = (valid: boolean, error: string | null): FieldOperatorResolutionResult => ({
        valid,
        error,
        family,
        semantics,
        semanticsLabel: getSemanticsLabel(semantics),
        expression: rawExpr,
        fieldKey,
        fieldLabel,
        unit,
        displayScale,
        isInteger,
        min: minVal,
        max: maxVal > minVal ? maxVal : minVal + 1,
        points: [],
        windowStartSec: winStart,
        windowEndSec: winEnd,
    });

    const validationKind: 'numeric' | 'slot' = family === 'sequence_slot' ? 'slot' : 'numeric';
    const isChainGainKey = family === 'chain_param' && /^chain\.[^.]+\.(gain_db|gain)$/i.test(fieldKey);
    const allowRegions = input.allowRegions !== undefined ? Boolean(input.allowRegions) : isChainGainKey;
    const hasTempo = input.hasTempo !== undefined ? Boolean(input.hasTempo) : (Number.isFinite(input.bpm) && input.bpm > 0);
    const validationError = validateFieldOperatorExpression(rawExpr, validationKind, {
        allowRegions,
        hasTempo,
    });
    if (validationError) {
        return baseResult(false, validationError);
    }

    // 1. Chain params: region selectors resolve to piecewise-linear breakpoints; plain ops evaluate once per render.
    if (family === 'chain_param') {
        if (isRegionChain) {
            const spanStart = input.clipStartSec !== undefined && Number.isFinite(input.clipStartSec)
                ? Math.max(0, input.clipStartSec)
                : 0;
            const naturalEnd = input.clipDurationSec !== undefined && Number.isFinite(input.clipDurationSec) && input.clipDurationSec > 0
                ? spanStart + input.clipDurationSec
                : (totalDurationSec > spanStart ? totalDurationSec : spanStart + Math.max(1, winEnd - spanStart));
            const resolved = resolveRegionBreakpoints(rawExpr, {
                fallback,
                bpm: hasTempo ? bpm : null,
                cutStartSec: spanStart,
                cutEndSec: naturalEnd,
            });
            const res = baseResult(true, null);
            res.constantValue = resolved.base_value;
            if (resolved.base_value < res.min) res.min = resolved.base_value;
            if (resolved.base_value > res.max) res.max = resolved.base_value;
            for (const bp of resolved.breakpoints) {
                if (bp.value < res.min) res.min = bp.value;
                if (bp.value > res.max) res.max = bp.value;
            }
            // Time-region points are polyline VERTICES (timeSec, value) joined linearly by the overlay;
            // endTimeSec is the next vertex time (hold span used for live readout hit-testing).
            const bps = resolved.breakpoints;
            const verts: Array<{ t: number; v: number }> = [];
            if (bps.length === 0) {
                verts.push({ t: spanStart, v: resolved.base_value }, { t: naturalEnd, v: resolved.base_value });
            } else {
                if (bps[0].source_time_sec > spanStart) verts.push({ t: spanStart, v: resolved.base_value });
                for (const bp of bps) verts.push({ t: bp.source_time_sec, v: bp.value });
                const lastBp = bps[bps.length - 1];
                if (naturalEnd > lastBp.source_time_sec) verts.push({ t: naturalEnd, v: lastBp.value });
            }
            for (let i = 0; i < verts.length; i++) {
                const next = verts[i + 1];
                // Keep the first vertex past winEnd so a ramp crossing the window edge stays a ramp.
                if (i > 0 && verts[i - 1].t > winEnd) break;
                if (next && next.t < winStart) continue;
                res.points.push({
                    timeSec: verts[i].t,
                    endTimeSec: next ? next.t : verts[i].t,
                    value: verts[i].v,
                    triggerIndex: i,
                    cycleIndex: 0,
                });
            }
            return res;
        }
        const seed = input.seed !== undefined && input.seed !== null ? input.seed : 42;
        const salt = normalizeNumericSeed(fieldKey, 0xF1E1);
        let constantValue: number;

        if (input.chainEvalMode === 'compiler') {
            // Exact mirror of ermes/py/compiler.py L1281 (no min/max/step passed)
            constantValue = evaluateNumericFieldOperator(rawExpr, {
                triggerCount: 0,
                seed,
                salt,
                fallback,
            });
        } else if (Array.isArray(input.selectOptions) && input.selectOptions.length > 0) {
            // Exact mirror of ermes/ts/serializer.ts L302-310
            const resolvedOpt = evaluateSelectFieldOperator(rawExpr, input.selectOptions, {
                triggerCount: 0,
                seed,
                salt,
                fallback,
            });
            constantValue = Number.isFinite(Number(resolvedOpt)) ? Number(resolvedOpt) : fallback;
        } else {
            // Exact mirror of ermes/ts/serializer.ts L311-321
            constantValue = evaluateNumericFieldOperator(rawExpr, {
                triggerCount: 0,
                seed,
                salt,
                min: input.min,
                max: input.max,
                step: input.step,
                isInteger: input.isInteger,
                fallback,
            });
        }

        const spanStart = input.clipStartSec !== undefined && Number.isFinite(input.clipStartSec)
            ? Math.max(0, input.clipStartSec)
            : 0;
        const naturalEnd = input.clipDurationSec !== undefined && Number.isFinite(input.clipDurationSec) && input.clipDurationSec > 0
            ? spanStart + input.clipDurationSec
            : (totalDurationSec > spanStart ? totalDurationSec : spanStart + Math.max(1, winEnd - spanStart));
        const clipStart = Math.max(spanStart, winStart);
        const clipEnd = Math.min(naturalEnd, winEnd);
        const res = baseResult(true, null);
        res.constantValue = constantValue;
        // Expand Y-range smoothly if compiler-mode value fell outside preset bounds
        if (constantValue < res.min) res.min = constantValue;
        if (constantValue > res.max) res.max = constantValue;
        if (clipEnd > clipStart) {
            res.points.push({
                timeSec: clipStart,
                endTimeSec: clipEnd,
                value: constantValue,
                triggerIndex: 0,
                cycleIndex: 0,
                label: 'Evaluated once per render',
            });
        }
        return res;
    }

    // 2. Sequence numeric params (`step_length`, `release`, `fade_ms`): evaluated ONCE per cycle repetition.
    if (family === 'sequence_param') {
        const driver = input.sequenceDriver;
        const seqArr = driver?.sequence ?? [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0];
        if (seqArr.length === 0) return baseResult(true, null);

        const baseStepLen = Number.isFinite(Number(driver?.stepLength)) && Number(driver!.stepLength) > 0
            ? Number(driver!.stepLength)
            : 0.25;
        const activeSeed = driver?.seed !== undefined && driver?.seed !== null
            ? driver.seed
            : (input.seed !== undefined && input.seed !== null ? input.seed : 42);
        const effSlot = Math.max(0, Math.floor(Number(driver?.activeSlot ?? input.slotIndex ?? 0)));
        const nodeId = Math.max(1, Math.floor(Number(driver?.nodeId ?? input.nodeId ?? 1)));
        const wrapperIdx = Math.max(0, Math.floor(Number(driver?.wrapperIdx ?? 0)));
        const startTimeSec = Math.max(0, Number(driver?.startTimeSec ?? input.clipStartSec ?? 0));

        const patternBeats = Math.max(1e-6, seqArr.length * baseStepLen);
        const effTotalBars = driver?.totalBars ?? input.totalBars ?? null;
        const hasTotalBars = effTotalBars !== null && Number.isFinite(Number(effTotalBars)) && Number(effTotalBars) > 0;
        const totalBeats = hasTotalBars
            ? Number(effTotalBars) * 4.0
            : (totalDurationSec > 0 ? totalDurationSec / secPerBeat : patternBeats);
        const hasStepLengthOp = fieldKey === 'step_length' || Boolean(driver?.stepLengthExpr);
        const stepLengthOpExpr = fieldKey === 'step_length' ? rawExpr : (driver?.stepLengthExpr || '');

        const numCycles = hasTotalBars
            ? Math.max(1, Math.ceil(totalBeats / patternBeats))
            : Math.max(1, Math.ceil(Math.max(patternBeats, totalBeats) / patternBeats));
        const numRepeats = hasStepLengthOp ? Math.max(1, numCycles * 2) : numCycles;

        const hasExplicitCycleSeeds = Array.isArray(driver?.cycleSeeds) && driver!.cycleSeeds.length > 0;
        const activeCycleSeeds = hasExplicitCycleSeeds
            ? driver!.cycleSeeds!
            : resolveCycleSeeds(activeSeed, Math.max(1, numRepeats), nodeId + effSlot);
        const moving = isSequenceSeedMoving(driver?.seedMode, driver?.cycleSeeds, activeSeed);
        const baseCycleIter = wrapperIdx * numCycles;
        const fieldSeedOverride = driver?.fieldSeed !== undefined && driver?.fieldSeed !== null
            ? driver.fieldSeed
            : null;
        const paramSpec = FIELD_OPERATOR_ENGINE_SPECS[fieldKey] ?? {
            salt: normalizeNumericSeed(fieldKey, 0xF1E1),
            min: minVal,
            max: maxVal,
            step: input.step ?? 0.01,
            isInteger,
        };
        const stepLenSpec = FIELD_OPERATOR_ENGINE_SPECS.step_length;
        const res = baseResult(true, null);

        // Safe O(1) fast-skip when cycle duration is strictly constant (no step_length operator)
        let startRep = 0;
        let currentBeatOffset = 0.0;
        const cycleDurationSec = patternBeats * secPerBeat;
        if (!hasStepLengthOp && cycleDurationSec > 0 && winStart > startTimeSec) {
            startRep = Math.max(0, Math.floor((winStart - startTimeSec) / cycleDurationSec));
            currentBeatOffset = startRep * patternBeats;
        }

        for (let rep = startRep; rep < numRepeats; rep++) {
            const repStartSec = startTimeSec + currentBeatOffset * secPerBeat;
            if (repStartSec > winEnd) break;
            if (hasTotalBars && currentBeatOffset >= totalBeats - 1e-9) break;

            const cycleIter = baseCycleIter + rep;
            const cycleWrapperProg = numCycles > 1
                ? Math.min(0.999999, rep / Math.max(1, numCycles))
                : undefined;
            const baseRepSeed = activeCycleSeeds[rep % activeCycleSeeds.length];
            const repSeed = computeRepSeed(baseRepSeed, cycleIter, rep, moving);
            const evalSeed = fieldSeedOverride !== null ? fieldSeedOverride : repSeed;

            let repStepLength = baseStepLen;
            if (hasStepLengthOp && stepLengthOpExpr) {
                repStepLength = evaluateNumericFieldOperator(stepLengthOpExpr, {
                    min: stepLenSpec.min,
                    max: stepLenSpec.max,
                    step: stepLenSpec.step,
                    fallback: baseStepLen,
                    seed: evalSeed,
                    triggerCount: cycleIter,
                    salt: stepLenSpec.salt,
                    wrapperIdx,
                    wrapperProgress: cycleWrapperProg,
                    globalIdx: wrapperIdx,
                    globalProgress: cycleWrapperProg,
                    cycleIdx: cycleIter,
                    cycleProgress: 0.0,
                    eventIdx: cycleIter,
                });
            }

            const value = fieldKey === 'step_length'
                ? repStepLength
                : evaluateNumericFieldOperator(rawExpr, {
                    min: paramSpec.min,
                    max: paramSpec.max,
                    step: paramSpec.step,
                    isInteger: paramSpec.isInteger,
                    fallback,
                    seed: evalSeed,
                    triggerCount: cycleIter,
                    salt: paramSpec.salt,
                    wrapperIdx,
                    wrapperProgress: cycleWrapperProg,
                    globalIdx: wrapperIdx,
                    globalProgress: cycleWrapperProg,
                    cycleIdx: cycleIter,
                    cycleProgress: 0.0,
                    eventIdx: cycleIter,
                });

            const repDurBeats = Math.max(1e-6, seqArr.length * repStepLength);
            const repEndSec = startTimeSec + (currentBeatOffset + repDurBeats) * secPerBeat;
            const clampedEndSec = hasTotalBars
                ? Math.min(repEndSec, startTimeSec + totalBeats * secPerBeat)
                : repEndSec;

            if (clampedEndSec > winStart && repStartSec < winEnd) {
                res.points.push({
                    timeSec: repStartSec,
                    endTimeSec: clampedEndSec,
                    value,
                    triggerIndex: cycleIter,
                    cycleIndex: cycleIter,
                });
            }
            currentBeatOffset += repDurBeats;
        }
        return res;
    }

    // 3. Sequence `sample_slot`: evaluated per step via `resolveStepSlots` (salt 0x5107).
    if (family === 'sequence_slot') {
        const driver = input.sequenceDriver;
        const seqArr = driver?.sequence ?? [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0];
        if (seqArr.length === 0) return baseResult(true, null);

        const baseStepLen = Number.isFinite(Number(driver?.stepLength)) && Number(driver!.stepLength) > 0
            ? Number(driver!.stepLength)
            : 0.25;
        const upstreamSlotCount = Math.max(1, Math.floor(Number(driver?.upstreamSlotCount ?? 1)));
        const upstreamActiveSlot = Math.max(0, Math.floor(Number(driver?.upstreamActiveSlot ?? 0)));
        const activeSeed = driver?.seed !== undefined && driver?.seed !== null
            ? driver.seed
            : (input.seed !== undefined && input.seed !== null ? input.seed : 42);
        const effSlot = Math.max(0, Math.floor(Number(driver?.activeSlot ?? input.slotIndex ?? 0)));
        const nodeId = Math.max(1, Math.floor(Number(driver?.nodeId ?? input.nodeId ?? 1)));
        const wrapperIdx = Math.max(0, Math.floor(Number(driver?.wrapperIdx ?? 0)));
        const startTimeSec = Math.max(0, Number(driver?.startTimeSec ?? input.clipStartSec ?? 0));

        const patternBeats = Math.max(1e-6, seqArr.length * baseStepLen);
        const effTotalBars = driver?.totalBars ?? input.totalBars ?? null;
        const hasTotalBars = effTotalBars !== null && Number.isFinite(Number(effTotalBars)) && Number(effTotalBars) > 0;
        const totalBeats = hasTotalBars
            ? Number(effTotalBars) * 4.0
            : (totalDurationSec > 0 ? totalDurationSec / secPerBeat : patternBeats);
        const hasStepLengthOp = Boolean(driver?.stepLengthExpr);
        const numCycles = Math.max(1, Math.ceil((hasTotalBars ? totalBeats : Math.max(patternBeats, totalBeats)) / patternBeats));
        const numRepeats = hasStepLengthOp ? Math.max(1, numCycles * 2) : numCycles;
        const hasExplicitCycleSeeds = Array.isArray(driver?.cycleSeeds) && driver!.cycleSeeds.length > 0;
        const activeCycleSeeds = hasExplicitCycleSeeds
            ? driver!.cycleSeeds!
            : resolveCycleSeeds(activeSeed, Math.max(1, numRepeats), nodeId + effSlot);
        const moving = isSequenceSeedMoving(driver?.seedMode, driver?.cycleSeeds, activeSeed);
        const hasBracketSlot = /[\[\]<>]/.test(rawExpr);
        const fieldSeedOverride = driver?.fieldSeed !== undefined && driver?.fieldSeed !== null
            ? driver.fieldSeed
            : null;
        const effWrapperCycles = Math.max(numCycles, 1);
        const baseCycleIter = wrapperIdx * numCycles;
        const activeStepsPerCycle = seqArr.reduce((acc, v) => acc + (v === 1 ? 1 : 0), 0);
        const stepLenSpec = FIELD_OPERATOR_ENGINE_SPECS.step_length;

        const res = baseResult(true, null);
        res.min = 0;
        res.max = Math.max(1, upstreamSlotCount - 1);

        let startRep = 0;
        let currentBeatOffset = 0.0;
        let continuousEventIdx = 0;
        const cycleDurationSec = patternBeats * secPerBeat;
        if (!hasStepLengthOp && cycleDurationSec > 0 && winStart > startTimeSec) {
            startRep = Math.max(0, Math.floor((winStart - startTimeSec) / cycleDurationSec));
            currentBeatOffset = startRep * patternBeats;
            continuousEventIdx = startRep * activeStepsPerCycle;
        }

        for (let rep = startRep; rep < numRepeats; rep++) {
            const repStartSec = startTimeSec + currentBeatOffset * secPerBeat;
            if (repStartSec > winEnd) break;
            if (hasTotalBars && currentBeatOffset >= totalBeats - 1e-9) break;

            const cycleIter = baseCycleIter + rep;
            const cycleWrapperProg = numCycles > 1
                ? Math.min(0.999999, rep / Math.max(1, numCycles))
                : undefined;
            const baseRepSeed = activeCycleSeeds[rep % activeCycleSeeds.length];
            const repSeed = computeRepSeed(baseRepSeed, cycleIter, rep, moving);
            const evalSeed = fieldSeedOverride !== null ? fieldSeedOverride : repSeed;

            let repStepLength = baseStepLen;
            if (hasStepLengthOp && driver?.stepLengthExpr) {
                repStepLength = evaluateNumericFieldOperator(driver.stepLengthExpr, {
                    min: stepLenSpec.min,
                    max: stepLenSpec.max,
                    step: stepLenSpec.step,
                    fallback: baseStepLen,
                    seed: evalSeed,
                    triggerCount: cycleIter,
                    salt: stepLenSpec.salt,
                    wrapperIdx,
                    wrapperProgress: cycleWrapperProg,
                    globalIdx: wrapperIdx,
                    globalProgress: cycleWrapperProg,
                    cycleIdx: cycleIter,
                    cycleProgress: 0.0,
                    eventIdx: cycleIter,
                });
            }

            const slotEvalSeed = (fieldSeedOverride !== null || hasBracketSlot)
                ? (fieldSeedOverride ?? activeSeed)
                : activeCycleSeeds[0];
            const repStepSlots = resolveStepSlots(
                rawExpr,
                seqArr.length,
                upstreamSlotCount,
                normalizeNumericSeed(slotEvalSeed, 0),
                upstreamActiveSlot,
                {
                    wrapperIdx,
                    globalIdx: wrapperIdx,
                    cycleIdx: cycleIter,
                    numCycles: effWrapperCycles,
                    activeSequence: seqArr,
                    startEventIdx: continuousEventIdx,
                }
            );
            continuousEventIdx += activeStepsPerCycle;

            const stepDurSec = repStepLength * secPerBeat;
            for (let i = 0; i < seqArr.length; i++) {
                const sSec = repStartSec + i * stepDurSec;
                const eSec = sSec + stepDurSec;
                if (eSec > winStart && sSec < winEnd) {
                    res.points.push({
                        timeSec: sSec,
                        endTimeSec: eSec,
                        value: wrapSlotIndex(repStepSlots[i % repStepSlots.length] ?? 0, upstreamSlotCount),
                        triggerIndex: cycleIter * seqArr.length + i,
                        cycleIndex: cycleIter,
                    });
                }
            }
            currentBeatOffset += seqArr.length * repStepLength;
        }
        return res;
    }

    // 4. Sample numeric params (`crop_start`, `crop_end`, `transpose`, `cents`, `stretch_factor`):
    const sampleSpec = FIELD_OPERATOR_ENGINE_SPECS[fieldKey] ?? {
        salt: normalizeNumericSeed(fieldKey, 0xF1E1),
        min: minVal,
        max: maxVal,
        step: input.step ?? 0.01,
        isInteger,
    };
    const effSampleSeed = input.seed !== undefined && input.seed !== null ? input.seed : 42;
    const res = baseResult(true, null);

    // 4a. Standalone sample (no Sequence driver): evaluated once (or per wrapper cycle if looped)
    if (!isDriverSequence || !input.sequenceDriver) {
        const spanStart = input.clipStartSec !== undefined && Number.isFinite(input.clipStartSec)
            ? Math.max(0, input.clipStartSec)
            : 0;
        const clipDur = input.clipDurationSec !== undefined && Number.isFinite(input.clipDurationSec) && input.clipDurationSec > 0
            ? input.clipDurationSec
            : (totalDurationSec > spanStart ? totalDurationSec - spanStart : 1.0);
        const loopEnd = totalDurationSec > spanStart ? totalDurationSec : spanStart + clipDur;

        if (input.isLooped && clipDur > 0 && loopEnd > spanStart + clipDur + 1e-6) {
            res.semantics = 'per_cycle';
            res.semanticsLabel = getSemanticsLabel('per_cycle');
            const numCycles = Math.max(1, Math.ceil((loopEnd - spanStart) / clipDur));
            const startCycle = Math.max(0, Math.floor((winStart - spanStart) / clipDur));
            for (let c = startCycle; c < numCycles; c++) {
                const cStart = spanStart + c * clipDur;
                if (cStart > winEnd) break;
                const cEnd = Math.min(loopEnd, cStart + clipDur);
                const wProg = numCycles > 1 ? Math.min(0.999999, c / numCycles) : 0;
                const val = evaluateNumericFieldOperator(rawExpr, {
                    min: sampleSpec.min,
                    max: sampleSpec.max,
                    step: sampleSpec.step,
                    isInteger: sampleSpec.isInteger,
                    fallback,
                    seed: effSampleSeed,
                    triggerCount: c,
                    salt: sampleSpec.salt,
                    wrapperIdx: 0,
                    wrapperProgress: wProg,
                    cycleIdx: c,
                    cycleProgress: 0,
                    eventIdx: c,
                });
                if (cEnd > winStart && cStart < winEnd) {
                    res.points.push({ timeSec: cStart, endTimeSec: cEnd, value: val, triggerIndex: c, cycleIndex: c });
                }
            }
            return res;
        }

        const val = evaluateNumericFieldOperator(rawExpr, {
            min: sampleSpec.min,
            max: sampleSpec.max,
            step: sampleSpec.step,
            isInteger: sampleSpec.isInteger,
            fallback,
            seed: effSampleSeed,
            triggerCount: 0,
            salt: sampleSpec.salt,
            wrapperIdx: 0,
            cycleIdx: 0,
            eventIdx: 0,
        });
        res.constantValue = val;
        const naturalEnd = input.clipDurationSec !== undefined && Number.isFinite(input.clipDurationSec) && input.clipDurationSec > 0
            ? spanStart + input.clipDurationSec
            : loopEnd;
        const cStart = Math.max(spanStart, winStart);
        const cEnd = Math.min(naturalEnd, winEnd);
        if (cEnd > cStart) {
            res.points.push({ timeSec: cStart, endTimeSec: cEnd, value: val, triggerIndex: 0, cycleIndex: 0 });
        }
        return res;
    }

    // 4b. Sample driven by SequenceObject: exact mirror of SequenceObject.render_slot + SampleObject._prepare_render_slot_job
    const driver = input.sequenceDriver;
    const seqArr = driver.sequence;
    const baseStepLen = Number.isFinite(Number(driver.stepLength)) && Number(driver.stepLength) > 0
        ? Number(driver.stepLength)
        : 0.25;
    const activeSeed = driver.seed !== undefined && driver.seed !== null ? driver.seed : 42;
    const effSeqSlot = Math.max(0, Math.floor(Number(driver.activeSlot ?? 0)));
    const seqNodeId = Math.max(1, Math.floor(Number(driver.nodeId ?? 1)));
    const wrapperIdx = Math.max(0, Math.floor(Number(driver.wrapperIdx ?? 0)));
    const startTimeSec = Math.max(0, Number(driver.startTimeSec ?? input.clipStartSec ?? 0));

    const patternBeats = Math.max(1e-6, seqArr.length * baseStepLen);
    const effTotalBars = driver.totalBars ?? input.totalBars ?? null;
    const hasTotalBars = effTotalBars !== null && Number.isFinite(Number(effTotalBars)) && Number(effTotalBars) > 0;
    const totalBeats = hasTotalBars
        ? Number(effTotalBars) * 4.0
        : (totalDurationSec > 0 ? totalDurationSec / secPerBeat : patternBeats);
    const hasStepLengthOp = Boolean(driver.stepLengthExpr);
    const numCycles = Math.max(1, Math.ceil((hasTotalBars ? totalBeats : Math.max(patternBeats, totalBeats)) / patternBeats));
    const numRepeats = hasStepLengthOp ? Math.max(1, numCycles * 2) : numCycles;
    const effWrapperCycles = Math.max(numCycles, 1);

    const hasExplicitCycleSeeds = Array.isArray(driver.cycleSeeds) && driver.cycleSeeds.length > 0;
    const activeCycleSeeds = hasExplicitCycleSeeds
        ? driver.cycleSeeds!
        : resolveCycleSeeds(activeSeed, Math.max(1, numRepeats), seqNodeId + effSeqSlot);
    const moving = isSequenceSeedMoving(driver.seedMode, driver.cycleSeeds, activeSeed);
    const seqFieldSeed = driver.fieldSeed !== undefined && driver.fieldSeed !== null ? driver.fieldSeed : null;
    const baseCycleIter = wrapperIdx * numCycles;
    const stepLenSpec = FIELD_OPERATOR_ENGINE_SPECS.step_length;

    const hasWrapperOrGlobalBars = (driver.wrapperBars != null && driver.wrapperBars > 0)
        || (driver.globalBars != null && driver.globalBars > 0)
        || (input.wrapperBars != null && input.wrapperBars > 0)
        || (input.globalBars != null && input.globalBars > 0);
    const useTimeline = /[\[\]<>]/.test(rawExpr)
        || effWrapperCycles > 1
        || hasWrapperOrGlobalBars
        || isRandomToken(rawExpr);

    // Determine whether we can safely fast-skip repetitions to winStart in O(1)
    let allProbOne = true;
    let triggersPerCycle = 0;
    for (let i = 0; i < seqArr.length; i++) {
        if (seqArr[i] === 1) {
            const p = normalizeStepParam(driver.stepParameters, i);
            if (p.probability < 1.0) allProbOne = false;
            triggersPerCycle += p.subdivisions;
        }
    }
    const probeUsesSubdividedWindow = (() => {
        const p0 = resolveFieldOperatorLeaf(rawExpr, {
            wrapperIdx,
            wrapperProgress: 0,
            cycleIdx: 0,
            cycleProgress: 0,
            eventIdx: 0,
            windowEventIdx: 0,
            triggerCount: 0,
        });
        return Boolean(p0?.isSubdividedWindow);
    })();

    const canFastSkip = allProbOne && !hasStepLengthOp && !probeUsesSubdividedWindow;
    let startRep = 0;
    let currentBeatOffset = 0.0;
    let triggerCount = 0;
    const cycleDurationSec = patternBeats * secPerBeat;
    if (canFastSkip && cycleDurationSec > 0 && winStart > startTimeSec) {
        startRep = Math.max(0, Math.floor((winStart - startTimeSec) / cycleDurationSec));
        currentBeatOffset = startRep * patternBeats;
        triggerCount = startRep * triggersPerCycle;
    }

    let lastSliceKey = '';
    let lastWindowIdx = -1;

    for (let rep = startRep; rep < numRepeats; rep++) {
        const repStartSec = startTimeSec + currentBeatOffset * secPerBeat;
        if (repStartSec > winEnd) break;
        if (hasTotalBars && currentBeatOffset >= totalBeats - 1e-9) break;

        const cycleIter = baseCycleIter + rep;
        const cycleWrapperProg = numCycles > 1
            ? Math.min(0.999999, rep / Math.max(1, numCycles))
            : undefined;
        const baseRepSeed = activeCycleSeeds[rep % activeCycleSeeds.length];
        const repSeed = computeRepSeed(baseRepSeed, cycleIter, rep, moving);
        const evalSeed = seqFieldSeed !== null ? seqFieldSeed : repSeed;

        let repStepLength = baseStepLen;
        if (hasStepLengthOp && driver.stepLengthExpr) {
            repStepLength = evaluateNumericFieldOperator(driver.stepLengthExpr, {
                min: stepLenSpec.min,
                max: stepLenSpec.max,
                step: stepLenSpec.step,
                fallback: baseStepLen,
                seed: evalSeed,
                triggerCount: cycleIter,
                salt: stepLenSpec.salt,
                wrapperIdx,
                wrapperProgress: cycleWrapperProg,
                globalIdx: wrapperIdx,
                globalProgress: cycleWrapperProg,
                cycleIdx: cycleIter,
                cycleProgress: 0.0,
                eventIdx: cycleIter,
            });
        }

        const rng = mulberry32(hashSeed(repSeed, rep, 0x1357));

        for (let stepIdx = 0; stepIdx < seqArr.length; stepIdx++) {
            if (seqArr[stepIdx] !== 1) continue;
            const params = normalizeStepParam(driver.stepParameters, stepIdx);
            if (rng() >= params.probability) continue;

            const baseBeat = currentBeatOffset + (stepIdx + params.offset) * repStepLength;
            const stepCycleProgress = stepIdx / Math.max(1, seqArr.length);
            const stepWrapperProgress = numCycles > 1
                ? Math.min(0.999999, (rep + stepCycleProgress) / Math.max(1, numCycles))
                : stepCycleProgress;

            for (let subIdx = 0; subIdx < params.subdivisions; subIdx++) {
                const startBeat = baseBeat + (repStepLength * subIdx) / params.subdivisions;
                const endBeat = baseBeat + (repStepLength * (subIdx + 1)) / params.subdivisions;
                const tStart = startTimeSec + startBeat * secPerBeat;
                const tEnd = startTimeSec + endBeat * secPerBeat;
                const trigIdx = triggerCount++;

                const wProg = useTimeline ? stepWrapperProgress : undefined;
                const cProg = useTimeline ? stepCycleProgress : undefined;
                const probe = resolveFieldOperatorLeaf(rawExpr, {
                    wrapperIdx,
                    wrapperProgress: wProg,
                    cycleIdx: cycleIter,
                    cycleProgress: cProg,
                    eventIdx: trigIdx,
                    windowEventIdx: 0,
                    triggerCount: trigIdx,
                });

                let winEventIdx = trigIdx;
                if (probe && probe.isSubdividedWindow) {
                    const sliceKey = `${wrapperIdx}:${probe.scope === 'cycle' ? cycleIter : 0}:${probe.scope}:${probe.sliceIndex}`;
                    if (sliceKey === lastSliceKey && lastWindowIdx >= 0) {
                        winEventIdx = lastWindowIdx + 1;
                    } else {
                        winEventIdx = 0;
                    }
                    lastSliceKey = sliceKey;
                    lastWindowIdx = winEventIdx;
                }

                // Skip value eval for triggers completely before winStart when only state tracking is needed
                if (tEnd <= winStart) continue;
                if (tStart >= winEnd) break;

                const val = evaluateNumericFieldOperator(rawExpr, {
                    min: sampleSpec.min,
                    max: sampleSpec.max,
                    step: sampleSpec.step,
                    isInteger: sampleSpec.isInteger,
                    fallback,
                    seed: effSampleSeed,
                    triggerCount: trigIdx,
                    salt: sampleSpec.salt,
                    wrapperIdx,
                    wrapperProgress: wProg,
                    cycleIdx: cycleIter,
                    cycleProgress: cProg,
                    eventIdx: trigIdx,
                    windowEventIdx: winEventIdx,
                });

                res.points.push({
                    timeSec: tStart,
                    endTimeSec: tEnd,
                    value: val,
                    triggerIndex: trigIdx,
                    cycleIndex: cycleIter,
                });
            }
        }
        currentBeatOffset += seqArr.length * repStepLength;
    }

    return res;
}

/**
 * Bounded LRU cache keyed by `(expression, seed, snapshot, window, ...)`.
 */
export class FieldOperatorTimelineCache {
    private readonly maxEntries: number;
    private readonly map = new Map<string, FieldOperatorResolutionResult>();

    constructor(maxEntries: number = 64) {
        this.maxEntries = Math.max(8, Math.floor(maxEntries));
    }

    get(key: string): FieldOperatorResolutionResult | undefined {
        const hit = this.map.get(key);
        if (!hit) return undefined;
        // Refresh recency
        this.map.delete(key);
        this.map.set(key, hit);
        return hit;
    }

    getOrResolve(key: string, input: FieldOperatorTimelineInput): FieldOperatorResolutionResult {
        const hit = this.get(key);
        if (hit) return hit;
        const resolved = resolveFieldOperatorTimeline(input);
        if (this.map.size >= this.maxEntries) {
            const oldestKey = this.map.keys().next().value;
            if (oldestKey !== undefined) this.map.delete(oldestKey);
        }
        this.map.set(key, resolved);
        return resolved;
    }

    clear(): void {
        this.map.clear();
    }

    get size(): number {
        return this.map.size;
    }
}
