/**
 * HistoryManager — Lightweight linear in-session Undo/Redo stack + bounded
 * cross-session edit/save log metadata for SIN & GAIA workspaces.
 *
 * Design goals:
 * 1. Linear in-session history (`Ctrl+Z` / `Ctrl+Shift+Z` / `Ctrl+Y`) with
 *    gesture coalescing (slider drags, wheel nudges, node drags) so continuous
 *    adjustments collapse into one clean undo step.
 * 2. Bounded persisted metadata (`recent_edits` <= 50, `save_log` <= 30) so
 *    `project.json` and `.json` workspace saves stay under ~8 KB overhead.
 * 3. Deterministic equality check on serialized state to ignore no-op events.
 */

import { type SinSnapshot } from '../../../ermes/ts/snapshot.ts';

export type HistoryCategory =
    | 'param'
    | 'fx'
    | 'topology'
    | 'layout'
    | 'snapshot'
    | 'global'
    | 'session';

export interface SnapshotHistorySlice {
    baseGraph: Record<string, any>;
    snapshots: SinSnapshot[];
    activeSnapshotId: string | null;
}

export interface HistoryStatePayload {
    liteGraph: Record<string, any>;
    snapshotState: SnapshotHistorySlice;
}

export interface HistoryStep {
    id: string;
    timestamp: string;
    label: string;
    category: HistoryCategory;
    nodeId?: number | string;
    nodeName?: string;
    fieldKey?: string;
    coalesceKey?: string;
    snapshotId?: string | null;
    stateJson: string;
}

export interface EditLogEntry {
    id: string;
    at: string;
    label: string;
    category: HistoryCategory;
    target?: string;
}

export interface SaveLogEntry {
    at: string;
    source: 'sin' | 'gaia_drawer' | 'autosave' | 'checkpoint';
    edits_since_last_save: number;
    summary?: string;
}

export interface PersistedHistoryMeta {
    last_edited_at: string | null;
    last_saved_at: string | null;
    edit_count_total: number;
    recent_edits: EditLogEntry[];
    save_log: SaveLogEntry[];
}

export interface HistoryRecordMeta {
    label: string;
    category: HistoryCategory;
    nodeId?: number | string;
    nodeName?: string;
    fieldKey?: string;
    coalesceKey?: string;
    snapshotId?: string | null;
}

export interface HistoryManagerState {
    canUndo: boolean;
    canRedo: boolean;
    undoLabel: string | null;
    redoLabel: string | null;
    cursor: number;
    stepCount: number;
    steps: ReadonlyArray<Omit<HistoryStep, 'stateJson'>>;
    editsSinceLastSave: number;
    lastEditedAt: string | null;
    lastSavedAt: string | null;
    persisted: PersistedHistoryMeta;
}

export interface HistoryManagerOptions {
    maxSteps?: number;
    maxRecentEdits?: number;
    maxSaveLog?: number;
    coalesceWindowMs?: number;
    now?: () => number;
}

export const DEFAULT_MAX_UNDO_STEPS = 80;
export const DEFAULT_MAX_RECENT_EDITS = 50;
export const DEFAULT_MAX_SAVE_LOG = 30;
export const DEFAULT_COALESCE_WINDOW_MS = 650;
const AUTOSAVE_LOG_MIN_INTERVAL_MS = 120_000;

export function emptyPersistedHistory(): PersistedHistoryMeta {
    return {
        last_edited_at: null,
        last_saved_at: null,
        edit_count_total: 0,
        recent_edits: [],
        save_log: [],
    };
}

function cleanText(raw: unknown, maxLen: number): string {
    return String(raw ?? '').trim().slice(0, maxLen);
}

export function normalizePersistedHistory(
    raw: any,
    maxRecentEdits: number = DEFAULT_MAX_RECENT_EDITS,
    maxSaveLog: number = DEFAULT_MAX_SAVE_LOG
): PersistedHistoryMeta {
    if (!raw || typeof raw !== 'object') {
        return emptyPersistedHistory();
    }

    const recentEdits: EditLogEntry[] = [];
    const seenIds = new Set<string>();
    if (Array.isArray(raw.recent_edits)) {
        for (const item of raw.recent_edits.slice(-maxRecentEdits)) {
            if (!item || typeof item !== 'object') continue;
            const at = cleanText(item.at, 64);
            const label = cleanText(item.label, 140);
            if (!at || !label) continue;
            const id = cleanText(item.id, 64) || `ed-${recentEdits.length}-${at}`;
            if (seenIds.has(id)) continue;
            seenIds.add(id);
            const target = cleanText(item.target, 80);
            recentEdits.push({
                id,
                at,
                label,
                category: (cleanText(item.category, 32) || 'param') as HistoryCategory,
                ...(target ? { target } : {}),
            });
        }
    }

    const saveLog: SaveLogEntry[] = [];
    if (Array.isArray(raw.save_log)) {
        for (const item of raw.save_log.slice(-maxSaveLog)) {
            if (!item || typeof item !== 'object') continue;
            const at = cleanText(item.at, 64);
            if (!at) continue;
            const rawSource = cleanText(item.source, 32) || 'sin';
            const source: SaveLogEntry['source'] = (
                rawSource === 'gaia_drawer' || rawSource === 'autosave' || rawSource === 'checkpoint'
                    ? rawSource
                    : 'sin'
            );
            const editsSince = Number(item.edits_since_last_save);
            const summary = cleanText(item.summary, 160);
            saveLog.push({
                at,
                source,
                edits_since_last_save: Number.isFinite(editsSince) && editsSince >= 0 ? Math.floor(editsSince) : 0,
                ...(summary ? { summary } : {}),
            });
        }
    }

    const rawTotal = Number(raw.edit_count_total);
    return {
        last_edited_at: cleanText(raw.last_edited_at, 64) || null,
        last_saved_at: cleanText(raw.last_saved_at, 64) || null,
        edit_count_total: Math.max(
            Number.isFinite(rawTotal) && rawTotal >= 0 ? Math.floor(rawTotal) : 0,
            recentEdits.length
        ),
        recent_edits: recentEdits.slice(-maxRecentEdits),
        save_log: saveLog.slice(-maxSaveLog),
    };
}

export class HistoryManager {
    private readonly maxSteps: number;
    private readonly maxRecentEdits: number;
    private readonly maxSaveLog: number;
    private readonly coalesceWindowMs: number;
    private readonly now: () => number;

    private steps: HistoryStep[] = [];
    private cursor: number = -1;
    private persisted: PersistedHistoryMeta = emptyPersistedHistory();
    private editsSinceLastSave: number = 0;
    private recentIdsSinceSave: string[] = [];
    private seq: number = 0;
    private applyingDepth: number = 0;
    private lastCoalesceKey: string | null = null;
    private lastCoalesceAtMs: number = 0;
    private listeners = new Set<(state: HistoryManagerState) => void>();

    constructor(opts: HistoryManagerOptions = {}) {
        this.maxSteps = Math.max(5, opts.maxSteps ?? DEFAULT_MAX_UNDO_STEPS);
        this.maxRecentEdits = Math.max(5, opts.maxRecentEdits ?? DEFAULT_MAX_RECENT_EDITS);
        this.maxSaveLog = Math.max(5, opts.maxSaveLog ?? DEFAULT_MAX_SAVE_LOG);
        this.coalesceWindowMs = Math.max(0, opts.coalesceWindowMs ?? DEFAULT_COALESCE_WINDOW_MS);
        this.now = opts.now ?? (() => Date.now());
    }

    public subscribe(listener: (state: HistoryManagerState) => void): () => void {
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
            window.dispatchEvent(new CustomEvent('sin-history-changed', { detail: state }));
        }
    }

    public isApplying(): boolean {
        return this.applyingDepth > 0;
    }

    public withApplying<T>(fn: () => T): T {
        this.applyingDepth += 1;
        try {
            return fn();
        } finally {
            this.applyingDepth = Math.max(0, this.applyingDepth - 1);
        }
    }

    public breakCoalesce(): void {
        this.lastCoalesceKey = null;
        this.lastCoalesceAtMs = 0;
    }

    public reset(
        initialState: HistoryStatePayload,
        persisted?: Partial<PersistedHistoryMeta> | null,
        baselineLabel: string = 'Session opened'
    ): void {
        const nowIso = new Date(this.now()).toISOString();
        this.persisted = normalizePersistedHistory(persisted, this.maxRecentEdits, this.maxSaveLog);
        this.editsSinceLastSave = 0;
        this.recentIdsSinceSave = [];
        this.breakCoalesce();

        const baseline: HistoryStep = {
            id: `base-${(++this.seq).toString(36)}`,
            timestamp: this.persisted.last_edited_at || this.persisted.last_saved_at || nowIso,
            label: baselineLabel,
            category: 'session',
            stateJson: JSON.stringify(initialState),
        };
        this.steps = [baseline];
        this.cursor = 0;
        this.emit();
    }

    public recordEdit(meta: HistoryRecordMeta, nextState: HistoryStatePayload): boolean {
        if (this.applyingDepth > 0) return false;
        if (this.cursor < 0 || this.steps.length === 0) {
            this.reset(nextState);
            return false;
        }

        const nextJson = JSON.stringify(nextState);
        const currentStep = this.steps[this.cursor];
        if (currentStep && currentStep.stateJson === nextJson) {
            return false;
        }

        const nowMs = this.now();
        const nowIso = new Date(nowMs).toISOString();
        const label = cleanText(meta.label, 140) || 'Edit';
        const target = cleanText(meta.nodeName, 80);

        const canCoalesce = Boolean(
            meta.coalesceKey
            && this.cursor === this.steps.length - 1
            && this.cursor > 0
            && currentStep
            && currentStep.coalesceKey === meta.coalesceKey
            && this.lastCoalesceKey === meta.coalesceKey
            && (nowMs - this.lastCoalesceAtMs) <= this.coalesceWindowMs
        );

        if (canCoalesce && currentStep) {
            currentStep.timestamp = nowIso;
            currentStep.label = label;
            currentStep.stateJson = nextJson;
            if (meta.nodeName !== undefined) currentStep.nodeName = target || undefined;

            const logIdx = this.persisted.recent_edits.findIndex(e => e.id === currentStep.id);
            if (logIdx >= 0) {
                this.persisted.recent_edits[logIdx] = {
                    id: currentStep.id,
                    at: nowIso,
                    label,
                    category: meta.category,
                    ...(target ? { target } : {}),
                };
            }
            this.persisted.last_edited_at = nowIso;
            this.lastCoalesceAtMs = nowMs;
            this.emit();
            return true;
        }

        // Discard any redo tail when recording a fresh edit
        if (this.cursor < this.steps.length - 1) {
            this.steps.splice(this.cursor + 1);
        }

        const id = `ed-${(++this.seq).toString(36)}-${nowMs.toString(36)}`;
        const step: HistoryStep = {
            id,
            timestamp: nowIso,
            label,
            category: meta.category,
            ...(meta.nodeId !== undefined ? { nodeId: meta.nodeId } : {}),
            ...(target ? { nodeName: target } : {}),
            ...(meta.fieldKey ? { fieldKey: meta.fieldKey } : {}),
            ...(meta.coalesceKey ? { coalesceKey: meta.coalesceKey } : {}),
            ...(meta.snapshotId !== undefined ? { snapshotId: meta.snapshotId } : {}),
            stateJson: nextJson,
        };

        this.steps.push(step);
        while (this.steps.length > this.maxSteps + 1) {
            this.steps.shift();
        }
        this.cursor = this.steps.length - 1;

        this.lastCoalesceKey = meta.coalesceKey || null;
        this.lastCoalesceAtMs = meta.coalesceKey ? nowMs : 0;

        this.persisted.recent_edits.push({
            id,
            at: nowIso,
            label,
            category: meta.category,
            ...(target ? { target } : {}),
        });
        if (this.persisted.recent_edits.length > this.maxRecentEdits) {
            this.persisted.recent_edits.splice(0, this.persisted.recent_edits.length - this.maxRecentEdits);
        }
        this.persisted.edit_count_total += 1;
        this.persisted.last_edited_at = nowIso;
        this.editsSinceLastSave += 1;
        this.recentIdsSinceSave.push(id);
        if (this.recentIdsSinceSave.length > this.maxRecentEdits) {
            this.recentIdsSinceSave.shift();
        }

        this.emit();
        return true;
    }

    public canUndo(): boolean {
        return this.cursor > 0;
    }

    public canRedo(): boolean {
        return this.cursor >= 0 && this.cursor < this.steps.length - 1;
    }

    public undo(): { undoneLabel: string; category: HistoryCategory; state: HistoryStatePayload } | null {
        if (!this.canUndo()) return null;
        const undone = this.steps[this.cursor];
        this.cursor -= 1;
        this.breakCoalesce();
        const target = this.steps[this.cursor];
        this.emit();
        return {
            undoneLabel: undone.label,
            category: undone.category,
            state: JSON.parse(target.stateJson) as HistoryStatePayload,
        };
    }

    public redo(): { redoneLabel: string; category: HistoryCategory; state: HistoryStatePayload } | null {
        if (!this.canRedo()) return null;
        this.cursor += 1;
        this.breakCoalesce();
        const target = this.steps[this.cursor];
        this.emit();
        return {
            redoneLabel: target.label,
            category: target.category,
            state: JSON.parse(target.stateJson) as HistoryStatePayload,
        };
    }

    public jumpToStep(index: number): { step: Omit<HistoryStep, 'stateJson'>; state: HistoryStatePayload } | null {
        if (index < 0 || index >= this.steps.length || index === this.cursor) return null;
        this.cursor = index;
        this.breakCoalesce();
        const target = this.steps[this.cursor];
        this.emit();
        const { stateJson, ...meta } = target;
        return {
            step: meta,
            state: JSON.parse(stateJson) as HistoryStatePayload,
        };
    }

    public exportPayloadForSave(source: SaveLogEntry['source'] = 'sin'): Record<string, any> {
        const editsCount = this.editsSinceLastSave;
        const unsavedIds = new Set(this.recentIdsSinceSave);
        const unsavedEdits = this.persisted.recent_edits.filter(e => unsavedIds.has(e.id));
        const tailEdits = unsavedEdits.length > 0
            ? unsavedEdits.slice(-3)
            : (editsCount > 0 ? this.persisted.recent_edits.slice(-Math.min(3, editsCount)) : []);
        const summary = tailEdits.length > 0
            ? tailEdits.map(e => e.label).join(' · ').slice(0, 160)
            : undefined;

        return {
            last_edited_at: this.persisted.last_edited_at,
            last_saved_at: this.persisted.last_saved_at,
            edit_count_total: this.persisted.edit_count_total,
            edits_since_last_save: editsCount,
            ...(summary ? { save_summary: summary } : {}),
            recent_edits: this.persisted.recent_edits.slice(-this.maxRecentEdits),
            save_log: this.persisted.save_log.slice(-this.maxSaveLog),
            source,
        };
    }

    public markSaved(source: SaveLogEntry['source'] = 'sin', serverHistory?: Partial<PersistedHistoryMeta> | null): void {
        const nowMs = this.now();
        const nowIso = new Date(nowMs).toISOString();

        if (serverHistory && typeof serverHistory === 'object') {
            this.persisted = normalizePersistedHistory(serverHistory, this.maxRecentEdits, this.maxSaveLog);
        } else {
            const payload = this.exportPayloadForSave(source);
            const lastLog = this.persisted.save_log[this.persisted.save_log.length - 1];
            const lastLogMs = lastLog ? Date.parse(lastLog.at) : NaN;
            const shouldAppendAutosave = source === 'autosave'
                ? (this.editsSinceLastSave > 0 && (!Number.isFinite(lastLogMs) || (nowMs - lastLogMs) >= AUTOSAVE_LOG_MIN_INTERVAL_MS))
                : true;

            this.persisted.last_saved_at = nowIso;
            if (shouldAppendAutosave) {
                this.persisted.save_log.push({
                    at: nowIso,
                    source,
                    edits_since_last_save: this.editsSinceLastSave,
                    ...(payload.save_summary ? { summary: String(payload.save_summary) } : {}),
                });
                if (this.persisted.save_log.length > this.maxSaveLog) {
                    this.persisted.save_log.splice(0, this.persisted.save_log.length - this.maxSaveLog);
                }
            }
        }

        this.editsSinceLastSave = 0;
        this.recentIdsSinceSave = [];
        this.emit();
    }

    public getState(): HistoryManagerState {
        const undoStep = this.cursor > 0 ? this.steps[this.cursor] : null;
        const redoStep = this.cursor >= 0 && this.cursor < this.steps.length - 1 ? this.steps[this.cursor + 1] : null;
        return {
            canUndo: this.canUndo(),
            canRedo: this.canRedo(),
            undoLabel: undoStep ? undoStep.label : null,
            redoLabel: redoStep ? redoStep.label : null,
            cursor: this.cursor,
            stepCount: this.steps.length,
            steps: this.steps.map(({ stateJson: _omit, ...meta }) => meta),
            editsSinceLastSave: this.editsSinceLastSave,
            lastEditedAt: this.persisted.last_edited_at,
            lastSavedAt: this.persisted.last_saved_at,
            persisted: {
                ...this.persisted,
                recent_edits: this.persisted.recent_edits.map(e => ({ ...e })),
                save_log: this.persisted.save_log.map(s => ({ ...s })),
            },
        };
    }
}
