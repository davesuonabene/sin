/**
 * Demand-driven live audio probe registry for IRIDE visualizers.
 *
 * Tracks which `(nodeId, stageIndex)` taps are currently visible or mounted in the UI:
 * - `acquire(nodeId, stageIndex)`: ref-counted subscription for mounted DOM visualizers (e.g. Param EQ RTA).
 * - `touch(nodeId, stageIndex)`: passive lease (1.2s TTL) for canvas node cards painting live spectrums.
 *
 * Emits deduplicated, capped (<= 16) probe lists only when the active probe set actually changes,
 * so closed/offscreen nodes incur zero C++ ring writes and zero FFT/WebSocket overhead.
 */

export interface IrideProbeDescriptor {
    node_id: string;
    stage_index: number;
}

type ProbeSetListener = (probes: IrideProbeDescriptor[]) => void;

const MAX_ACTIVE_PROBES = 16;
const TOUCH_TTL_MS = 1200;

export class IrideProbeRegistry {
    private readonly refCounts = new Map<string, number>();
    private readonly touchDeadlines = new Map<string, number>();
    private readonly listeners = new Set<ProbeSetListener>();
    private lastSignature = '';
    private pruneTimer: ReturnType<typeof setTimeout> | null = null;

    private static makeKey(nodeId: string, stageIndex: number): string {
        return `${String(nodeId)}::${Math.trunc(stageIndex)}`;
    }

    private static parseKey(key: string): IrideProbeDescriptor | null {
        const sep = key.lastIndexOf('::');
        if (sep <= 0) return null;
        const nodeId = key.slice(0, sep);
        const stageIndex = Number(key.slice(sep + 2));
        if (!nodeId || !Number.isFinite(stageIndex)) return null;
        return { node_id: nodeId, stage_index: Math.trunc(stageIndex) };
    }

    public acquire(nodeId: string, stageIndex = -1): () => void {
        const nid = String(nodeId || '').trim();
        if (!nid) return () => {};
        const key = IrideProbeRegistry.makeKey(nid, stageIndex);
        this.refCounts.set(key, (this.refCounts.get(key) ?? 0) + 1);
        this.syncIfChanged();

        let released = false;
        return () => {
            if (released) return;
            released = true;
            const cur = this.refCounts.get(key) ?? 0;
            if (cur <= 1) {
                this.refCounts.delete(key);
            } else {
                this.refCounts.set(key, cur - 1);
            }
            this.syncIfChanged();
        };
    }

    public touch(nodeId: string, stageIndex = -1): void {
        const nid = String(nodeId || '').trim();
        if (!nid) return;
        const key = IrideProbeRegistry.makeKey(nid, stageIndex);
        const now = Date.now();
        const had = this.touchDeadlines.has(key);
        this.touchDeadlines.set(key, now + TOUCH_TTL_MS);
        this.schedulePrune();
        if (!had && !(this.refCounts.has(key))) {
            this.syncIfChanged();
        }
    }

    public getActiveProbes(): IrideProbeDescriptor[] {
        const now = Date.now();
        const keys = new Set<string>();
        for (const [k, count] of this.refCounts.entries()) {
            if (count > 0) keys.add(k);
        }
        for (const [k, deadline] of this.touchDeadlines.entries()) {
            if (deadline > now) {
                keys.add(k);
            } else {
                this.touchDeadlines.delete(k);
            }
        }
        const sorted = Array.from(keys).sort().slice(0, MAX_ACTIVE_PROBES);
        const out: IrideProbeDescriptor[] = [];
        for (const k of sorted) {
            const parsed = IrideProbeRegistry.parseKey(k);
            if (parsed) out.push(parsed);
        }
        return out;
    }

    public subscribe(listener: ProbeSetListener): () => void {
        this.listeners.add(listener);
        listener(this.getActiveProbes());
        return () => {
            this.listeners.delete(listener);
        };
    }

    public clear(): void {
        this.refCounts.clear();
        this.touchDeadlines.clear();
        if (this.pruneTimer !== null) {
            clearTimeout(this.pruneTimer);
            this.pruneTimer = null;
        }
        this.syncIfChanged();
    }

    private schedulePrune(): void {
        if (this.pruneTimer !== null) return;
        this.pruneTimer = setTimeout(() => {
            this.pruneTimer = null;
            this.syncIfChanged();
            if (this.touchDeadlines.size > 0) {
                this.schedulePrune();
            }
        }, 450);
    }

    private syncIfChanged(): void {
        const probes = this.getActiveProbes();
        const sig = probes.map(p => `${p.node_id}:${p.stage_index}`).join('|');
        if (sig === this.lastSignature) return;
        this.lastSignature = sig;
        for (const listener of this.listeners) {
            try {
                listener(probes);
            } catch {
                // ignore listener errors
            }
        }
    }
}

export const irideProbeRegistry = new IrideProbeRegistry();
