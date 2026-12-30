import './style.css';
import { DockviewComponent, type IDockviewPanel } from 'dockview-core';
import { LGraph, LGraphCanvas, LiteGraph } from 'litegraph.js';
import './nodes/TrackNode';
import { SampleNode } from './nodes/SampleNode';
import './nodes/SequenceNode';
import './nodes/ArrangementNode';
import './nodes/NullNode';
import './nodes/PreampDenoiseNode';
import './nodes/VoiceIsolatorNode';
import './nodes/ModulatorNode';
import './nodes/AssetFilterNode';
import './nodes/RandomNode';
import './nodes/DisabledNode';
import { BaseNode, isModifierNode } from './nodes/BaseNode';
import { PropertiesWindow } from './ui/PropertiesWindow';
import { TrackPropertiesWindow } from './ui/TrackPropertiesWindow';
import { NodePopupMenu, type SupportedNodeType } from './ui/NodePopupMenu';
import { NodeContextMenu } from './ui/NodeContextMenu';
import { NodeContextToolbar } from './ui/NodeContextToolbar';
import { isLibraryPreviewEnabled, LibraryPanel, setLibraryPreviewEnabled } from './ui/LibraryPanel';
import { MasterWaveform } from './ui/MasterWaveform';
import { RuntimeLogPanel } from './ui/RuntimeLogPanel';
import { EngineSyncManager } from './ui/EngineSyncManager';
import { FileExplorerModal } from './ui/FileExplorerModal';
import {
    createAppShell,
    HEADER_LOCK_CLOSED_ICON_SVG,
    HEADER_LOCK_OPEN_ICON_SVG,
    HEADER_REFRESH_ICON_SVG,
    mutedIcon,
    pauseIcon,
    playIcon,
    volumeIcon
} from './ui/AppShell';
import {
    collectNodesInSelectionRect,
    computeResizedNodeRect,
    detectNodeResizeEdge,
    frameCanvasSelectionOrGraph,
    getDistanceToCubicBezier,
    getLinkControlPoints,
    getLinkEndpoints,
    getResizeCursor,
    LEFT_PORT_BRANCH_INPUT,
    markLeftPortBranch,
    type ResizeEdge,
    syncAllModifierPositions,
    syncNodesDistanceStage,
    updateModifiersForParent
} from './canvas/canvasGeometry';
import { readProgressivePreviewStream } from './network/previewStreamReader';
import { appendServerRuntimeLog, installFetchLogging, loggedTask, runtimeLog, updateEngineTelemetry } from './runtimeLog';
import { attachGhostProperties, createGhostNode, detachGhostDependents, getGhostSource, isGhostNode, syncGhostTrackData } from './ghosts';
import { installSeparatedNodeClipboard } from './nodeClipboard';
import { clearLibraryCache, fetchGaiaPlaylistDetail, fetchLibrary, findLibraryFile, findLibraryFileById, findLibraryFileForPoolLocator, refreshLibraryAssetSnapshot, resolveLibraryAssets, type LibraryFile } from './api';
import { resolveDroppedAnyItems } from './ui/dragPayload';
import { deduplicatePoolItemName, getPoolItemCallName, getPoolItemIdentityKey, isExternalPoolItem, isInlinePoolItem } from '../../ermes/ts/slotLanguage';
import { serializeNodeSubtree } from '../../ermes/ts/serializer';
import { advanceAssetPoolSeed, hydratePlaylistPoolSource, normalizeAssetRefreshMode, populateOwnerSlotsFromPool, resolveAssetFilterNode, resolveAssignedAssetFilters } from '../../ermes/ts/assetResolver';
import {
    getGlobalSeed,
    setGlobalSeed,
    isGlobalSeedLocked,
    setGlobalSeedLocked,
    resolveAssignedRandomModifiers,
    refreshArmedSeeds
} from '../../ermes/ts/randomResolver';
import { defaultTransportClock } from '../../packages/iride/src/index.ts';
import { RealtimeAudioClient } from '../../packages/media-client/src/realtime-client.js';
import { clearAudioBufferCache, fetchAudioBuffer, getSharedAudioContext } from './audioBufferCache';
import { globalAudioScheduler } from './audioScheduler';
import { getNodeGainMultiplier } from './audioCompositor';
import {
    getChainStructureSignature,
    getPrePostGainDb,
    getUserFxStages,
    readChainParamValue,
} from './dsp/processorRegistry';
import { applySignalFlowColors } from './graphColorEngine';
import { TimelineView } from './timeline/TimelineView';
import { computeScopedAncestorPath } from './timeline/timelineModel';
import { irideProbeRegistry } from './irideProbeRegistry';
import { fieldOperatorOverlayState } from './ui/fieldOperatorOverlayState';
import { SnapshotController } from './state/SnapshotController';
import { HistoryManager, type HistoryCategory, type HistoryRecordMeta, type HistoryStatePayload } from './state/HistoryManager';
import { SnapshotFooterManager } from './ui/SnapshotFooterManager';
import { HistoryBadgeManager } from './ui/HistoryBadgeManager';
import { promptUnsavedChanges, setActiveSnapshotController } from './ui/snapshotDeltaUi';
import { renderIcon } from '../../packages/ui/src/icons.js';

const sinRealtime = new RealtimeAudioClient('/api/realtime/ws', { ownerId: 'sin-node-editor' });
let sinRealtimeLoaded = false;
let sinRealtimeBusIds = new Set<string>();
let sinRealtimeChainSignatures = new Map<string, string>();
const sinRealtimeLastSentParams = new Map<string, number>();

irideProbeRegistry.subscribe((probes) => {
    if (sinRealtime.available && sinRealtimeLoaded) {
        sinRealtime.setProbes(probes);
    }
});

fieldOperatorOverlayState.subscribe(() => {
    const canvas = (window as any).editorCanvas as LGraphCanvas | undefined;
    canvas?.setDirty(true, false);
});
let sinRealtimePlaying = false;
let sinRealtimeDurationSec = 0;
let sinRealtimeBpm = 120;
let sinRealtimeTargetMode: 'graph' | 'file' = 'graph';
let sinRealtimeSeekHoldSec = 0;
let sinRealtimeSeekHoldUntil = 0;
let sinRealtimeLastSeekSentAt = 0;
let sinRealtimePendingSeekSec: number | null = null;
let sinRealtimeSeekBreathTimer: number | null = null;
const sinRealtimeScopeBuf = new Float32Array(128);
type EditorViewMode = 'graph' | 'timeline';
let editorViewMode: EditorViewMode = (typeof localStorage !== 'undefined' && localStorage.getItem('sin-editor-view-mode') === 'timeline')
    ? 'timeline'
    : 'graph';
let timelineViewInstance: TimelineView | null = null;
let graphViewPaneEl: HTMLDivElement | null = null;
let timelineViewPaneEl: HTMLDivElement | null = null;
let mainStageElementRef: HTMLDivElement | null = null;
let syncGlobalBottomDrawer: (() => void) | null = null;
let renderGlobalPathBar: ((preferredNodeId?: number | null) => void) | null = null;

function setEditorViewMode(mode: EditorViewMode) {
    editorViewMode = mode === 'timeline' ? 'timeline' : 'graph';
    if (typeof localStorage !== 'undefined') {
        try { localStorage.setItem('sin-editor-view-mode', editorViewMode); } catch { }
    }
    const isTimeline = editorViewMode === 'timeline';
    if (viewModeToggleBtn) {
        viewModeToggleBtn.dataset.mode = isTimeline ? 'timeline' : 'graph';
        viewModeToggleBtn.classList.toggle('is-timeline', isTimeline);
        viewModeToggleBtn.setAttribute('aria-pressed', String(isTimeline));
        const nextLabel = isTimeline ? 'Switch to Graph View (Tab)' : 'Switch to Timeline View (Tab)';
        viewModeToggleBtn.title = nextLabel;
        viewModeToggleBtn.setAttribute('aria-label', nextLabel);
    }
    graphViewPaneEl?.classList.toggle('is-hidden', isTimeline);
    timelineViewPaneEl?.classList.toggle('is-hidden', !isTimeline);
    timelineViewInstance?.setActive(isTimeline);
    syncGlobalBottomDrawer?.();
    renderGlobalPathBar?.();
    if (!isTimeline) {
        const gc = (window as any).editorCanvas as LGraphCanvas | undefined;
        if (gc && mainStageElementRef && mainStageElementRef.clientWidth > 0 && mainStageElementRef.clientHeight > 0) {
            gc.resize(mainStageElementRef.clientWidth, mainStageElementRef.clientHeight);
            gc.draw(true, true);
        }
        nodeContextToolbar?.updatePosition();
    }
    window.dispatchEvent(new CustomEvent('editor-view-mode-changed', { detail: { mode: editorViewMode } }));
}
(window as any).setEditorViewMode = setEditorViewMode;
(window as any).getEditorViewMode = () => editorViewMode;

function getRealtimeMonitorBusId(): string | null {
    if (!sinRealtime.available || !sinRealtimeLoaded) return null;
    return sinRealtimeTargetMode === 'file' ? 'preview' : '__monitor__';
}
void sinRealtime.connect();
window.addEventListener('pagehide', () => {
    sinRealtime.disconnect();
});

export { syncAllModifierPositions, syncNodesDistanceStage, updateModifiersForParent };

const appElement = document.getElementById('app');
if (!appElement) throw new Error('Could not find #app element');

appElement.className = 'dockview-theme-light';
installFetchLogging();

// Instantiate Node Type Popup Menu & Node Context Menu
const popupMenu = new NodePopupMenu();
const nodeContextMenu = new NodeContextMenu();

const {
    topHeader,
    dockviewContainer,
    playbackFooter,
    globalFooterLeft,
    globalPathBar,
    footerSnapshotSlot,
    timelineToggleRowsBtn,
    masterPlayer,
    masterPlayBtn,
    masterStopBtn,
    masterLoopBtn,
    masterMuteBtn,
    masterVolume,
    exportBtn,
    previewRecalculateBtn,
    globalSeedInput,
    globalSeedLockBtn,
    globalFreezeBtn,
    viewModeToggleBtn,
    toggleLibraryBtn,
    refreshLibraryBtn,
    toggleLibraryPreviewBtn,
    headerToggleLibrary,
    headerToggleProperties,
    fileMenu,
    libraryMenu,
    renderMenu,
    renderFlaggedBtn,
    renderSelectedBtn,
    renderMostParentBtn,
    renderAllBtn,
    newStageBtn,
    masterWaveformElement,
    workspacePresetSelect,
    saveWorkspaceAsBtn,
    saveWorkspaceBtn,
    closeGaiaProjectBtn,
    headerHistorySlot,
    workspaceContextEl,
    workspaceContextBadge,
    workspaceContextTitle,
    workspaceContextDirty,
    workspaceContextCloseBtn,
    loadWorkspaceBtn,
    openWorkspaceBtn,
    openRecentTriggerBtn,
    openRecentPopover,
    deleteWorkspaceBtn,
} = createAppShell(appElement);

const WORKSPACE_PRESET_VERSION = 2;
type GlobalParameters = { bpm: number; total_bars: number; key: string };
const DEFAULT_GLOBAL_PARAMETERS: GlobalParameters = { bpm: 120, total_bars: 4, key: 'C' };
let globalParameters: GlobalParameters = { ...DEFAULT_GLOBAL_PARAMETERS };

function clampGlobalParameter(key: 'bpm' | 'total_bars', rawValue: unknown): number {
    if (key === 'total_bars' && typeof rawValue === 'string') {
        const normalized = rawValue.trim().toLowerCase();
        if (normalized === 'auto' || normalized === 'free') {
            return -1;
        }
    }
    const value = Number(rawValue);
    const fallback = DEFAULT_GLOBAL_PARAMETERS[key];
    if (!Number.isFinite(value)) return fallback;
    if (key === 'bpm') {
        return Math.max(20, Math.min(300, value));
    }
    if (value <= 0) return -1;
    return Math.max(0.25, Math.min(128, value));
}

function writeGlobalParametersToGraph(graph?: LGraph) {
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    if (!targetGraph) return;
    const graphWithExtra = targetGraph as any;
    if (!graphWithExtra.extra) graphWithExtra.extra = {};
    graphWithExtra.extra.global_parameters = { ...globalParameters };
}

function setGlobalParameters(values: Partial<GlobalParameters>, graph?: LGraph, opts?: { silent?: boolean }) {
    const requestedKey = String(values.key ?? globalParameters.key).trim();
    globalParameters = {
        bpm: clampGlobalParameter('bpm', values.bpm ?? globalParameters.bpm),
        total_bars: clampGlobalParameter('total_bars', values.total_bars ?? globalParameters.total_bars),
        key: requestedKey || DEFAULT_GLOBAL_PARAMETERS.key
    };
    defaultTransportClock.setBpm(globalParameters.bpm);
    writeGlobalParametersToGraph(graph);
    syncGraphHierarchy(graph);
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    for (const node of (((targetGraph as any)?._nodes || []) as any[])) {
        node?.onGlobalParametersChanged?.({ ...globalParameters });
        if (node) {
            (node as any).isInvalidated = true;
            node.setDirtyCanvas?.(true, true);
        }
    }
    window.dispatchEvent(new CustomEvent('global-parameters-changed', { detail: { ...globalParameters } }));
    if (!opts?.silent && !stageHydrating) {
        fetch('/api/preview/invalidate', { method: 'POST' }).catch(() => { });
        if (globalAudioScheduler.getIsPlaying() || isRealtimeAudioPlaying()) {
            const targetId = (activeRamPreviewNodeId != null && targetGraph?.getNodeById(activeRamPreviewNodeId))
                ? activeRamPreviewNodeId
                : resolveMainPreviewNode(targetGraph)?.id;
            if (targetId != null) {
                void previewNode(targetId, false, false, false);
            }
        }
    }
    (window as any).editorCanvas?.setDirty?.(true, true);
}

function loadGlobalParametersFromGraph(graph: LGraph) {
    const saved = (graph as any).extra?.global_parameters || DEFAULT_GLOBAL_PARAMETERS;
    setGlobalParameters(saved, graph, { silent: true });
}

(window as any).getGlobalParameter = (key: keyof GlobalParameters) => globalParameters[key];
(window as any).setGlobalParameters = (values: Partial<GlobalParameters>, graph?: LGraph) => setGlobalParameters(values, graph);

let isGlobalFreezeActive = false;

function updateGlobalFreezeButtonState() {
    if (!globalFreezeBtn) return;
    globalFreezeBtn.setAttribute('aria-pressed', String(isGlobalFreezeActive));
    if (isGlobalFreezeActive) {
        globalFreezeBtn.classList.add('active');
        globalFreezeBtn.title = "Global Freeze: ON (Flagged nodes are frozen)";
    } else {
        globalFreezeBtn.classList.remove('active');
        globalFreezeBtn.title = "Global Freeze: OFF (Flagged nodes refresh on recalculate)";
    }
}

function writeGlobalFreezeToGraph(graph?: LGraph) {
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    if (!targetGraph) return;
    const graphWithExtra = targetGraph as any;
    if (!graphWithExtra.extra) graphWithExtra.extra = {};
    graphWithExtra.extra.global_freeze = Boolean(isGlobalFreezeActive);
}

function setGlobalFreeze(active: boolean, graph?: LGraph, triggerSave: boolean = true) {
    isGlobalFreezeActive = Boolean(active);
    updateGlobalFreezeButtonState();
    writeGlobalFreezeToGraph(graph);
    window.dispatchEvent(new CustomEvent('global-freeze-changed', { detail: { frozen: isGlobalFreezeActive } }));
    if (triggerSave) {
        scheduleStageSave();
    }
}

function loadGlobalFreezeFromGraph(graphOrPreset: any, targetGraph?: LGraph) {
    const extra = graphOrPreset?.extra || graphOrPreset?.graph?.extra;
    const isFrozen = Boolean(graphOrPreset?.frozen || extra?.global_freeze || extra?.freeze);
    setGlobalFreeze(isFrozen, targetGraph, false);
    if (targetGraph) {
        if (!(targetGraph as any).extra) (targetGraph as any).extra = {};
        if (extra?.global_seed !== undefined) {
            setGlobalSeed(targetGraph, Number(extra.global_seed));
        } else if ((targetGraph as any).extra.global_seed === undefined) {
            setGlobalSeed(targetGraph, 0);
        }
        setGlobalSeedLocked(targetGraph, Boolean(extra?.global_seed_locked));
        syncGlobalSeedControlsUI(targetGraph);
    }
}

function syncGlobalSeedControlsUI(graph?: LGraph) {
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    const seedVal = getGlobalSeed(targetGraph);
    const locked = isGlobalSeedLocked(targetGraph);
    if (globalSeedInput && document.activeElement !== globalSeedInput) {
        globalSeedInput.value = String(seedVal);
    }
    if (globalSeedLockBtn) {
        globalSeedLockBtn.setAttribute('aria-pressed', String(locked));
        globalSeedLockBtn.classList.toggle('active', locked);
        globalSeedLockBtn.innerHTML = locked ? HEADER_LOCK_CLOSED_ICON_SVG : HEADER_LOCK_OPEN_ICON_SVG;
        globalSeedLockBtn.title = locked
            ? 'Global Seed Locked: Refresh only re-rolls field expressions (pools and random mods stay fixed)'
            : 'Lock Global Seed (keep pool order and random mod values on refresh)';
    }
}

(window as any).getGlobalFreeze = () => isGlobalFreezeActive;
(window as any).setGlobalFreeze = (val: boolean, graph?: LGraph) => setGlobalFreeze(val, graph);
(window as any).loadGlobalFreezeFromGraph = (data: any, graph?: LGraph) => loadGlobalFreezeFromGraph(data, graph);
(window as any).syncGlobalSeedControlsUI = (graph?: LGraph) => syncGlobalSeedControlsUI(graph);

function isRealtimeAudioPlaying(): boolean {
    return Boolean(sinRealtime.available && sinRealtimePlaying);
}

function updatePlaybackControls() {
    const isPlaying = isRealtimeAudioPlaying()
        || globalAudioScheduler.getIsPlaying()
        || (!masterPlayer.paused && !masterPlayer.ended);
    masterPlayBtn.innerHTML = isPlaying ? pauseIcon : playIcon;
    masterPlayBtn.classList.toggle('is-playing', isPlaying);
    masterPlayBtn.setAttribute('aria-pressed', String(isPlaying));
    masterPlayBtn.setAttribute('aria-label', isPlaying ? 'Pause (Space)' : 'Play (Space)');
    masterPlayBtn.title = isPlaying ? 'Pause (Space)' : 'Play (Space)';

    const hasMedia = !masterPlayBtn.disabled || isPlaying || masterWaveform.duration > 0;
    masterStopBtn.disabled = !hasMedia;

    const isLooping = loopEnabled;
    masterLoopBtn.disabled = masterPlayBtn.disabled;
    masterLoopBtn.classList.toggle('is-active', isLooping);
    masterLoopBtn.setAttribute('aria-pressed', String(isLooping));
    masterLoopBtn.setAttribute('aria-label', isLooping ? 'Loop on' : 'Loop off');
    masterLoopBtn.title = isLooping ? 'Loop on' : 'Loop off';

    const isMuted = masterPlayer.muted || masterPlayer.volume === 0;
    masterMuteBtn.classList.toggle('is-muted', isMuted);
    masterMuteBtn.innerHTML = isMuted ? mutedIcon : volumeIcon;
    masterMuteBtn.setAttribute('aria-label', isMuted ? 'Unmute' : 'Mute');
    masterMuteBtn.title = isMuted ? 'Unmute' : 'Mute';
}

let latestRealtimeTelemetry: any = null;
let realtimeTelemetryRaf: number | null = null;
let lastRealtimeUiPlayhead = -1;
let lastRealtimeUiPlaying = false;

function flushRealtimeTelemetryFrame() {
    realtimeTelemetryRaf = null;
    const tel = latestRealtimeTelemetry;
    if (!tel) return;
    latestRealtimeTelemetry = null;

    const wasPlaying = sinRealtimePlaying;
    sinRealtimePlaying = Boolean(tel.is_playing);
    if (!tel.audition_active && !sinRealtimePlaying && (window as any).__sinActiveAuditionNodeId != null) {
        (window as any).__sinActiveAuditionNodeId = null;
        renderGlobalPathBar?.();
    }
    if (Number.isFinite(tel.duration_sec) && tel.duration_sec > 0) {
        sinRealtimeDurationSec = Number(tel.duration_sec);
    }
    if (Number.isFinite(tel.bpm) && tel.bpm > 0) {
        sinRealtimeBpm = Number(tel.bpm);
    }
    const rawTime = Number(tel.playhead_sec) || 0;
    const dur = sinRealtimeDurationSec || masterWaveform.duration;
    const now = performance.now();
    const holdingSeek = now < sinRealtimeSeekHoldUntil && Math.abs(rawTime - sinRealtimeSeekHoldSec) > 0.12;
    const curTime = holdingSeek ? (dur > 0 ? Math.min(dur, sinRealtimeSeekHoldSec) : sinRealtimeSeekHoldSec) : rawTime;
    const stateChanged = wasPlaying !== sinRealtimePlaying || lastRealtimeUiPlaying !== sinRealtimePlaying;
    const timeChanged = Math.abs(curTime - lastRealtimeUiPlayhead) > 1e-4;

    if (!sinRealtimePlaying && !stateChanged && !timeChanged) {
        return;
    }
    lastRealtimeUiPlayhead = curTime;
    lastRealtimeUiPlaying = sinRealtimePlaying;

    if (dur > 0) {
        masterWaveform.setPlayback(curTime, dur);
    }
    if (sinRealtimePlaying && Array.isArray(tel.scope) && tel.scope.length > 0) {
        const len = Math.min(sinRealtimeScopeBuf.length, tel.scope.length);
        for (let i = 0; i < len; i++) {
            sinRealtimeScopeBuf[i] = Number(tel.scope[i]) || 0;
        }
        defaultTransportClock.setRealtimeScopeData(sinRealtimeScopeBuf);
    } else if (!sinRealtimePlaying) {
        defaultTransportClock.setRealtimeScopeData(null);
    }
    if (sinRealtimePlaying) {
        defaultTransportClock.setBusLevels(tel.bus_rms, tel.bus_peaks);
        defaultTransportClock.setNodeSpectra(tel.node_spectra, tel.node_peak_freqs);
        window.dispatchEvent(new CustomEvent('sin-stage-meters', {
            detail: {
                meters: tel.stage_meters || {},
                inPeaks: tel.stage_in_peaks || {},
            },
        }));
        const masterKey = activeRamPreviewNodeId != null ? String(activeRamPreviewNodeId) : '';
        const masterBusRms = masterKey && tel.bus_rms ? Number(tel.bus_rms[masterKey]) : NaN;
        const masterBusPeak = masterKey && tel.bus_peaks ? Number(tel.bus_peaks[masterKey]) : NaN;
        const rmsL = Number(tel.master_rms_l) || 0;
        const rmsR = Number(tel.master_rms_r) || 0;
        const peakL = Number(tel.master_peak_l) || 0;
        const peakR = Number(tel.master_peak_r) || 0;
        defaultTransportClock.setMasterLevels(
            Number.isFinite(masterBusRms) && masterBusRms > 0 ? masterBusRms : Math.sqrt(0.5 * (rmsL * rmsL + rmsR * rmsR)),
            Number.isFinite(masterBusPeak) && masterBusPeak > 0 ? masterBusPeak : Math.max(peakL, peakR)
        );
    } else {
        defaultTransportClock.setBusLevels(null, null);
        defaultTransportClock.setNodeSpectra(null, null);
        defaultTransportClock.setMasterLevels(0, 0);
        window.dispatchEvent(new CustomEvent('sin-stage-meters', {
            detail: { meters: {}, inPeaks: {} },
        }));
    }
    defaultTransportClock.setBpm(sinRealtimeBpm || globalParameters.bpm);
    defaultTransportClock.update(curTime, dur, sinRealtimePlaying);
    timelineViewInstance?.onTelemetryFrame(curTime, dur, sinRealtimePlaying, tel.bus_rms, tel.bus_peaks);
    (window as any).editorCanvas?.setDirty?.(true, false);
    if (wasPlaying !== sinRealtimePlaying) {
        updatePlaybackControls();
    }
}

sinRealtime.onTelemetry((tel) => {
    latestRealtimeTelemetry = tel;
    if (realtimeTelemetryRaf === null) {
        realtimeTelemetryRaf = requestAnimationFrame(flushRealtimeTelemetryFrame);
    }
});

let sinRealtimeHasPyramid = false;
let sinRealtimeViewportReqId = 0;
let loadingSpinnerTimer: number | null = null;

function hasAnyActiveLoadingNode(): boolean {
    if ((window as any).__sinRealtimePeaksPending) return true;
    const graph = (window as any).editorGraph as LGraph | undefined;
    if (!graph) return false;
    for (const node of (((graph as any)._nodes || []) as any[])) {
        if (!node) continue;
        if (node._isLoadingPreview) return true;
        if (node.isAudioProcessor && !node.properties?.bypass) {
            const st = node.processorStatus?.state;
            const pct = Number(node.processorStatus?.progress ?? 0);
            if (st === 'cooking_bypassed' || st === 'downloading' || (st === 'partial_ready' && pct < 0.999)) {
                return true;
            }
        }
    }
    return false;
}

function ensureLoadingSpinnerTick(): void {
    if (loadingSpinnerTimer !== null) return;
    if (!hasAnyActiveLoadingNode()) return;
    loadingSpinnerTimer = window.setInterval(() => {
        if (!hasAnyActiveLoadingNode()) {
            if (loadingSpinnerTimer !== null) {
                window.clearInterval(loadingSpinnerTimer);
                loadingSpinnerTimer = null;
            }
            return;
        }
        // Only repaint foreground at ~15 fps when transport isn't already driving frames
        if (!sinRealtimePlaying) {
            (window as any).editorCanvas?.setDirty?.(true, false);
        }
    }, 66);
}

function applyRealtimePeaksToGraph(
    masterPeaks: number[] | null,
    busPeaks: Record<string, number[]> | null,
    dur: number,
    options?: { tiers?: number[] | null; viewStartSec?: number; viewEndSec?: number; postFx?: boolean }
) {
    const graph = (window as any).editorGraph as LGraph | undefined;
    if (Array.isArray(masterPeaks) && masterPeaks.length > 0) {
        (window as any).activeRealtimeMasterPeaks = new Float32Array(masterPeaks);
        (window as any).activeRealtimeMasterDuration = dur;
        if (sinRealtimeLoaded) {
            (window as any).activeRamPreviewBuffer = undefined;
        }
        masterWaveform.setPeaks(masterPeaks, dur, options);
        if (graph && activeRamPreviewNodeId != null) {
            const target = graph.getNodeById(activeRamPreviewNodeId) as any;
            if (target) {
                target._lastRenderedBuffer = null;
                delete target.manifestStemBuffer;
                target._cachedMixedInput = null;
                target.setDirtyCanvas?.(true, true);
            }
        }
    }
    if (graph && busPeaks && typeof busPeaks === 'object') {
        const isPostFx = Boolean(options?.postFx);
        const nodes = (((graph as any)._nodes || []) as any[]);
        for (const node of nodes) {
            if (!node) continue;
            const raw = busPeaks[String(node.id)];
            if (Array.isArray(raw) && raw.length >= 2) {
                node.realtimePeaks = new Float32Array(raw);
                node.realtimePeaksDuration = dur;
                node.realtimePeaksPostFx = isPostFx;
                node._lastRenderedBuffer = null;
                delete node.manifestStemBuffer;
                node._cachedMixedInput = null;
                node.setDirtyCanvas?.(true, true);
            }
        }
    }
    (window as any).editorCanvas?.setDirty?.(true, true);
    window.dispatchEvent(new CustomEvent('sin-peaks-updated'));
}

sinRealtime.onMasterPeaks((res) => {
    (window as any).__sinRealtimePeaksPending = false;
    const dur = Number(res?.duration_sec) || sinRealtimeDurationSec;
    if (dur > 0) sinRealtimeDurationSec = dur;
    if (res?.has_peak_pyramid) {
        sinRealtimeHasPyramid = true;
    }
    const graph = (window as any).editorGraph as LGraph | undefined;
    if (graph) {
        for (const n of (((graph as any)._nodes || []) as any[])) {
            if (n && n._isLoadingPreview) n._isLoadingPreview = false;
        }
    }
    const mPeaks = Array.isArray(res?.master_peaks) && res.master_peaks.length > 0 ? res.master_peaks : null;
    const bPeaks = (res?.bus_peaks && typeof res.bus_peaks === 'object') ? res.bus_peaks : null;
    const tiers = Array.isArray(res?.peak_tiers) ? res.peak_tiers : null;
    if (mPeaks || bPeaks) {
        applyRealtimePeaksToGraph(mPeaks, bPeaks, dur, {
            tiers: tiers ?? undefined,
            postFx: Boolean(res?.post_fx),
        });
    }
    timelineViewInstance?.onMasterPeaks(res);
});

sinRealtime.onPeaksViewport((vp) => {
    timelineViewInstance?.onPeaksViewport(vp);
});

function patchInterleavedPeaksRange(
    target: Float32Array,
    dur: number,
    startSec: number,
    endSec: number,
    tilePeaks: number[]
): boolean {
    const pairCount = Math.floor(target.length / 2);
    const tilePairs = Math.floor(tilePeaks.length / 2);
    if (pairCount <= 0 || tilePairs <= 0 || dur <= 0 || endSec <= startSec) return false;
    const c0 = Math.max(0, Math.floor((startSec / dur) * pairCount));
    const c1 = Math.min(pairCount, Math.ceil((endSec / dur) * pairCount));
    if (c1 <= c0) return false;
    const tileSpan = Math.max(1e-4, endSec - startSec);
    for (let c = c0; c < c1; c++) {
        const colT0 = (c / pairCount) * dur;
        const colT1 = ((c + 1) / pairCount) * dur;
        if (colT1 <= startSec || colT0 >= endSec) continue;
        const u0 = Math.max(0, Math.min(1, (colT0 - startSec) / tileSpan));
        const u1 = Math.max(u0, Math.min(1, (colT1 - startSec) / tileSpan));
        const tp0 = Math.max(0, Math.min(tilePairs - 1, Math.floor(u0 * tilePairs)));
        const tp1 = Math.max(tp0 + 1, Math.min(tilePairs, Math.ceil(u1 * tilePairs)));
        let mn = 1;
        let mx = -1;
        for (let k = tp0; k < tp1; k++) {
            const lo = Number(tilePeaks[k * 2]) || 0;
            const hi = Number(tilePeaks[k * 2 + 1]) || 0;
            if (lo < mn) mn = lo;
            if (hi > mx) mx = hi;
        }
        if (mn <= mx) {
            target[c * 2] = mn;
            target[c * 2 + 1] = mx;
        }
    }
    return true;
}

sinRealtime.onTileUpdate((msg) => {
    timelineViewInstance?.onTileUpdate(msg);
    if (msg?.clear_all) {
        masterWaveform.clearTileTiers();
        if (sinRealtime.available && sinRealtimeLoaded && sinRealtimeHasPyramid && sinRealtimeDurationSec > 0) {
            const vp = masterWaveform.getViewport();
            void sinRealtime.queryPeaks({ startSec: vp.startSec, endSec: vp.endSec, columns: vp.columns }).then((res) => {
                if (!res?.ok || !Array.isArray(res.peaks) || res.peaks.length === 0) return;
                const d = Number(res.duration_sec) || sinRealtimeDurationSec;
                masterWaveform.setPeaks(res.peaks, d, {
                    tiers: Array.isArray(res.tiers) ? res.tiers : null,
                    viewStartSec: res.start_sec ?? vp.startSec,
                    viewEndSec: res.end_sec ?? vp.endSec,
                    preserveTiers: false,
                });
            });
        }
        return;
    }
    if (msg?.stale_all) {
        masterWaveform.markAllTiersStale();
        return;
    }
    const dur = (typeof msg?.duration_sec === 'number' && msg.duration_sec > 0)
        ? msg.duration_sec
        : sinRealtimeDurationSec;
    if (dur > 0 && sinRealtimeDurationSec <= 0) {
        sinRealtimeDurationSec = dur;
    }
    if (typeof msg?.start_sec === 'number' && typeof msg?.end_sec === 'number') {
        const peaks = Array.isArray(msg.peaks) && msg.peaks.length >= 2 ? msg.peaks : null;
        masterWaveform.applyTileDelta({
            startSec: msg.start_sec,
            endSec: msg.end_sec,
            durationSec: dur,
            tier: msg.tier,
            stale: Boolean(msg.stale),
            peaks,
        });
        // Live-update IRIDE node waveforms on processor & master nodes (preserving raw input peaks on Sample nodes!)
        if (peaks && dur > 0) {
            let dirty = false;
            const masterArr = (window as any).activeRealtimeMasterPeaks as Float32Array | undefined;
            if (masterArr instanceof Float32Array) {
                if (patchInterleavedPeaksRange(masterArr, dur, msg.start_sec, msg.end_sec, peaks)) {
                    dirty = true;
                }
            }
            const graph = (window as any).editorGraph as LGraph | undefined;
            const scopedBusIds = Array.isArray(msg.bus_node_ids) && msg.bus_node_ids.length > 0
                ? new Set<string>(msg.bus_node_ids.map(String))
                : null;
            if (graph) {
                for (const node of (((graph as any)._nodes || []) as any[])) {
                    if (!node || !(node.realtimePeaks instanceof Float32Array)) continue;
                    const ntype = String(node.nodeType || node.properties?.node_type || '').toLowerCase();
                    if (ntype === 'sample') continue;
                    if (scopedBusIds && !scopedBusIds.has(String(node.id))) continue;
                    if (patchInterleavedPeaksRange(node.realtimePeaks, dur, msg.start_sec, msg.end_sec, peaks)) {
                        node.setDirtyCanvas?.(true, false);
                        dirty = true;
                    }
                }
            }
            if (dirty) {
                (window as any).editorCanvas?.setDirty?.(true, false);
            }
        }
    }
});

sinRealtime.onEngineSettings((settings) => {
    window.dispatchEvent(new CustomEvent('sin-engine-settings-updated', { detail: settings }));
});

function applyProcessorStatusesToGraph(statuses: Record<string, any> | null | undefined) {
    if (!statuses || typeof statuses !== 'object') return;
    const graph = (window as any).editorGraph as LGraph | undefined;
    if (!graph) return;
    for (const [nid, st] of Object.entries(statuses)) {
        const gNode = graph.getNodeById(Number(nid)) as any;
        if (gNode && typeof gNode.applyProcessorStatus === 'function' && st && typeof st === 'object') {
            gNode.applyProcessorStatus(st);
        }
    }
}

sinRealtime.onProcessorStatus((msg) => {
    const graph = (window as any).editorGraph as LGraph | undefined;
    const nid = Number(msg?.node_id);
    if (graph && Number.isFinite(nid)) {
        const gNode = graph.getNodeById(nid) as any;
        if (gNode && typeof gNode.applyProcessorStatus === 'function') {
            gNode.applyProcessorStatus(msg);
        }
    }
    if (msg?.state === 'cooking_bypassed' || msg?.state === 'downloading') {
        EngineSyncManager.getInstance().setState('dsp_rendering', {
            nodeId: Number.isFinite(nid) ? nid : undefined,
            nodeName: msg?.node_name || 'Processor',
        });
        ensureLoadingSpinnerTick();
    } else if (msg?.state === 'partial_ready') {
        EngineSyncManager.getInstance().setState('idle_synced', {
            lastRenderDurationMs: typeof msg?.cook_ms === 'number' ? Math.round(msg.cook_ms) : undefined,
        });
        if (Number(msg?.progress ?? 0) < 0.999) {
            ensureLoadingSpinnerTick();
        }
    } else if (msg?.state === 'ready') {
        EngineSyncManager.getInstance().setState('idle_synced', {
            lastRenderDurationMs: typeof msg?.cook_ms === 'number' ? Math.round(msg.cook_ms) : undefined,
        });
    }
    timelineViewInstance?.onProcessorStatusUpdated();
});

sinRealtime.onPlanHotSwapped((msg) => {
    const dur = Number(msg?.duration_sec) || sinRealtimeDurationSec;
    if (dur > 0) sinRealtimeDurationSec = dur;
    if (msg?.processor_statuses) {
        applyProcessorStatusesToGraph(msg.processor_statuses);
    }
    const mPeaks = Array.isArray(msg?.master_peaks) && msg.master_peaks.length > 0 ? msg.master_peaks : null;
    const bPeaks = (msg?.bus_peaks && typeof msg.bus_peaks === 'object') ? msg.bus_peaks : null;
    if (mPeaks || bPeaks) {
        applyRealtimePeaksToGraph(mPeaks, bPeaks, dur, { postFx: Boolean(msg?.post_fx) });
    }
    timelineViewInstance?.onMasterPeaks(msg);
    timelineViewInstance?.onProcessorStatusUpdated();
    EngineSyncManager.getInstance().setState('idle_synced');
});

sinRealtime.onModelDownload((msg) => {
    window.dispatchEvent(new CustomEvent('sin-model-download', { detail: msg }));
});

window.addEventListener('sin-cook-processor-node', (ev: Event) => {
    const detail = (ev as CustomEvent).detail;
    const targetId = detail?.nodeId;
    const graph = (window as any).editorGraph as LGraph | undefined;
    if (!graph || targetId == null) return;
    const rootId = activeRamPreviewNodeId ?? targetId;
    const payload = serializeNodeSubtree(graph, rootId);
    if (payload && sinRealtime.available) {
        void sinRealtime.cookNode(String(targetId), payload);
    }
});

window.addEventListener('sin-cook-full-track', (ev: Event) => {
    const detail = (ev as CustomEvent).detail;
    if (detail?.nodeId != null && sinRealtime.available) {
        void sinRealtime.cookFullTrack(String(detail.nodeId), detail.enable !== false);
    }
});

window.addEventListener('sin-processor-live-param', (ev: Event) => {
    const detail = (ev as CustomEvent).detail;
    if (detail?.nodeId != null && detail?.key && sinRealtime.available) {
        sinRealtime.updateProcessorParam({
            nodeId: String(detail.nodeId),
            key: String(detail.key),
            value: detail.value,
            commit: detail.commit !== false,
        });
    }
});

window.addEventListener('sin-request-engine-settings', () => {
    if (!sinRealtime.available) return;
    void sinRealtime.getEngineSettings().then((res) => {
        if (res?.ok) {
            window.dispatchEvent(new CustomEvent('sin-engine-settings-updated', { detail: res }));
        }
    });
});

window.addEventListener('sin-set-engine-settings', (ev: Event) => {
    const detail = (ev as CustomEvent).detail;
    if (!detail || !sinRealtime.available) return;
    void sinRealtime.setEngineSettings(detail).then((res) => {
        if (res?.ok) {
            window.dispatchEvent(new CustomEvent('sin-engine-settings-updated', { detail: res }));
        }
    });
});

window.addEventListener('sin-node-preview-refresh', () => {
    if (activeRamPreviewNodeId != null) {
        void previewNode(activeRamPreviewNodeId, false);
    }
});

let pendingMasterSeek: number | null = null;
let loopEnabled = false;

function dispatchRealtimeSeek(sec: number) {
    sinRealtimeLastSeekSentAt = performance.now();
    sinRealtimePendingSeekSec = null;
    if (sinRealtimeSeekBreathTimer !== null) {
        window.clearTimeout(sinRealtimeSeekBreathTimer);
        sinRealtimeSeekBreathTimer = null;
    }
    sinRealtimeSeekHoldSec = sec;
    sinRealtimeSeekHoldUntil = performance.now() + 130;
    sinRealtime.setTransport({
        playing: sinRealtimePlaying,
        seekSec: sec,
        bpm: sinRealtimeBpm || globalParameters.bpm,
        loop: loopEnabled,
    });
}

function seekTransportToSeconds(targetSecRaw: number) {
    if (sinRealtime.available && sinRealtimeLoaded) {
        const dur = sinRealtimeDurationSec || masterWaveform.duration;
        if (dur <= 0) return;
        const maxSeek = (sinRealtimePlaying && dur > 0.05) ? Math.max(0, dur - 0.02) : dur;
        const targetTime = Math.max(0, Math.min(maxSeek, targetSecRaw));
        masterWaveform.setPlayback(targetTime, dur);
        timelineViewInstance?.onTelemetryFrame(targetTime, dur, sinRealtimePlaying);
        const elapsed = performance.now() - sinRealtimeLastSeekSentAt;
        if (elapsed >= 42) {
            dispatchRealtimeSeek(targetTime);
        } else {
            sinRealtimePendingSeekSec = targetTime;
            if (sinRealtimeSeekBreathTimer === null) {
                sinRealtimeSeekBreathTimer = window.setTimeout(() => {
                    sinRealtimeSeekBreathTimer = null;
                    if (sinRealtimePendingSeekSec !== null) {
                        const next = sinRealtimePendingSeekSec;
                        sinRealtimePendingSeekSec = null;
                        dispatchRealtimeSeek(next);
                    }
                }, Math.max(8, 42 - elapsed));
            }
        }
        return;
    }
    const isSchedPlaying = globalAudioScheduler.getIsPlaying();
    const duration = isSchedPlaying
        ? globalAudioScheduler.getTotalDuration()
        : (Number.isFinite(masterPlayer.duration) && masterPlayer.duration > 0
            ? masterPlayer.duration
            : masterWaveform.duration);
    if (duration <= 0) return;
    const maxSeek = (isSchedPlaying && duration > 0.05) ? Math.max(0, duration - 0.02) : duration;
    const targetTime = Math.max(0, Math.min(maxSeek, targetSecRaw));
    pendingMasterSeek = targetTime;
    masterWaveform.setPlayback(targetTime, duration);
    timelineViewInstance?.onTelemetryFrame(targetTime, duration, isSchedPlaying || (!masterPlayer.paused && !masterPlayer.ended));
    if (activeRamPreviewNodeId != null && globalAudioScheduler.getTotalDuration() > 0) {
        globalAudioScheduler.seek(targetTime);
        if (isSchedPlaying) return;
    }
    try {
        masterPlayer.currentTime = targetTime;
    } catch (error) {
        pendingMasterSeek = null;
        console.error('Seek failed', error);
    }
}

const masterWaveform = new MasterWaveform(masterWaveformElement, (progress) => {
    const dur = (sinRealtime.available && sinRealtimeLoaded)
        ? (sinRealtimeDurationSec || masterWaveform.duration)
        : (globalAudioScheduler.getIsPlaying()
            ? globalAudioScheduler.getTotalDuration()
            : (Number.isFinite(masterPlayer.duration) && masterPlayer.duration > 0
                ? masterPlayer.duration
                : masterWaveform.duration));
    if (dur <= 0) return;
    seekTransportToSeconds(progress * dur);
}, (startSec, endSec, columns) => {
    if (!sinRealtime.available || !sinRealtimeLoaded || !sinRealtimeHasPyramid) return;
    const reqToken = ++sinRealtimeViewportReqId;
    void sinRealtime.queryPeaks({ startSec, endSec, columns }).then((vp) => {
        if (reqToken !== sinRealtimeViewportReqId || !vp?.ok || !Array.isArray(vp.peaks) || vp.peaks.length === 0) return;
        const dur = Number(vp.duration_sec) || sinRealtimeDurationSec;
        masterWaveform.setPeaks(vp.peaks, dur, {
            tiers: Array.isArray(vp.tiers) ? vp.tiers : null,
            viewStartSec: vp.start_sec ?? startSec,
            viewEndSec: vp.end_sec ?? endSec,
        });
    });
});

function stopMasterFallbackAudio() {
    globalAudioScheduler.stop();
    stopPlaybackTelemetry();
}

function setPreviewCalculatingState(isHotSwap: boolean = false) {
    if (isHotSwap) return;
    EngineSyncManager.getInstance().setState('dsp_rendering');
    stopMasterFallbackAudio();
    masterPlayer.loop = false;
    if (!masterPlayer.paused) {
        masterPlayer.pause();
    }
    masterPlayer.setAttribute('aria-disabled', 'true');
    masterPlayBtn.disabled = true;
    masterStopBtn.disabled = true;
    masterLoopBtn.disabled = true;
    masterWaveform.clear('Calculating preview...');
    updatePlaybackControls();
}

function setPreviewFailedState() {
    EngineSyncManager.getInstance().setState('error', { errorMessage: 'Preview calculation failed' });
    masterPlayer.setAttribute('aria-disabled', 'true');
    masterPlayBtn.disabled = true;
    masterLoopBtn.disabled = true;
    masterWaveform.clear('Preview failed');
    updatePlaybackControls();
}

masterPlayer.addEventListener('timeupdate', () => {
    if (!globalAudioScheduler.getIsPlaying() && pendingMasterSeek === null && Number.isFinite(masterPlayer.duration) && masterPlayer.duration > 0) {
        masterWaveform.setPlayback(masterPlayer.currentTime, masterPlayer.duration);
    }
});
masterPlayer.addEventListener('loadedmetadata', () => {
    runtimeLog(`Audio stream metadata loaded (${masterPlayer.duration.toFixed(3)} s)`, 'debug');
    if (pendingMasterSeek !== null) {
        const targetTime = Math.min(pendingMasterSeek, masterPlayer.duration);
        masterPlayer.currentTime = targetTime;
        masterWaveform.setPlayback(targetTime, masterPlayer.duration);
    } else {
        masterWaveform.setPlayback(masterPlayer.currentTime, masterPlayer.duration);
    }
});
masterPlayer.addEventListener('error', () => {
    const code = masterPlayer.error?.code;
    runtimeLog(`Audio stream failed${code ? ` (media error ${code})` : ''}`, 'error');
});
let telemetryAnimationFrame: number | null = null;
let masterAudioAnalyser: AnalyserNode | null = null;
let mediaElementSourceAttached = false;
const scopeDataBuffer = new Float32Array(128);
const spectrumDataBuffer = new Uint8Array(128);

function getOrCreateMasterAnalyser(ctx?: AudioContext | null): AnalyserNode | null {
    if (masterAudioAnalyser) return masterAudioAnalyser;
    const targetCtx = ctx || masterWaveform.playbackContext;
    if (!targetCtx) return null;
    try {
        const analyser = targetCtx.createAnalyser();
        analyser.fftSize = 256;
        analyser.smoothingTimeConstant = 0.5;
        masterAudioAnalyser = analyser;
        return analyser;
    } catch {
        return null;
    }
}

function attachMasterMediaElementSource(): void {
    if (mediaElementSourceAttached) return;
    const ctx = masterWaveform.playbackContext || getSharedAudioContext();
    if (!ctx) return;
    if (ctx.state === 'suspended') {
        ctx.resume().catch(() => { });
    }
    try {
        const sourceNode = ctx.createMediaElementSource(masterPlayer);
        const analyser = getOrCreateMasterAnalyser(ctx);
        if (analyser) {
            sourceNode.connect(analyser);
            analyser.connect(ctx.destination);
        } else {
            sourceNode.connect(ctx.destination);
        }
        mediaElementSourceAttached = true;
    } catch {
        // Ignored if already attached
    }
}

let playbackAnchorAudioTime = 0;
let playbackAnchorWallTime = 0;

function syncPlaybackAnchor(audioTime?: number) {
    playbackAnchorAudioTime = audioTime !== undefined ? audioTime : (Number.isFinite(masterPlayer.currentTime) ? masterPlayer.currentTime : 0);
    playbackAnchorWallTime = performance.now() / 1000;
}

function getSmoothPlaybackTime(dur: number): number {
    if (masterPlayer.paused || masterPlayer.ended) {
        return Number.isFinite(masterPlayer.currentTime) ? masterPlayer.currentTime : 0;
    }
    const elapsed = (performance.now() / 1000) - playbackAnchorWallTime;
    const estimated = playbackAnchorAudioTime + elapsed;
    if (dur > 0) {
        return Math.max(0, Math.min(dur, estimated));
    }
    return Math.max(0, estimated);
}

function publishScopeMasterLevels(buf: Float32Array) {
    let sumSq = 0;
    let peak = 0;
    let count = 0;
    for (let i = 0; i < buf.length; i += 2) {
        const v = buf[i];
        const av = v < 0 ? -v : v;
        if (av > peak) peak = av;
        sumSq += v * v;
        count++;
    }
    defaultTransportClock.setMasterLevels(count > 0 ? Math.sqrt(sumSq / count) : 0, peak);
}

function tickPlaybackTelemetry() {
    const isSchedulerPlaying = globalAudioScheduler.getIsPlaying();
    const isPlaying = isSchedulerPlaying || (!masterPlayer.paused && !masterPlayer.ended);
    let dur = 0;
    let curTime = 0;

    if (isSchedulerPlaying) {
        globalAudioScheduler.tick();
        curTime = globalAudioScheduler.getCurrentTime();
        dur = globalAudioScheduler.getTotalDuration();
        globalAudioScheduler.getFloatTimeDomainData(scopeDataBuffer);
        globalAudioScheduler.getByteFrequencyData(spectrumDataBuffer);
        defaultTransportClock.setRealtimeScopeData(scopeDataBuffer);
        defaultTransportClock.setRealtimeSpectrumData(spectrumDataBuffer);
        publishScopeMasterLevels(scopeDataBuffer);
    } else {
        dur = Number.isFinite(masterPlayer.duration) ? masterPlayer.duration : 0;
        curTime = getSmoothPlaybackTime(dur);

        if (isPlaying && !masterAudioAnalyser) {
            attachMasterMediaElementSource();
        }

        if (isPlaying && masterAudioAnalyser) {
            masterAudioAnalyser.getFloatTimeDomainData(scopeDataBuffer);
            masterAudioAnalyser.getByteFrequencyData(spectrumDataBuffer);
            defaultTransportClock.setRealtimeScopeData(scopeDataBuffer);
            defaultTransportClock.setRealtimeSpectrumData(spectrumDataBuffer);
            publishScopeMasterLevels(scopeDataBuffer);
        } else {
            defaultTransportClock.setRealtimeScopeData(null);
            defaultTransportClock.setRealtimeSpectrumData(null);
            defaultTransportClock.setMasterLevels(0, 0);
        }
    }

    if (dur > 0 && isPlaying) {
        masterWaveform.setPlayback(curTime, dur);
    }

    defaultTransportClock.setBpm(
        globalAudioScheduler.getIsPlaying()
            ? (globalAudioScheduler.getBpm() || globalParameters.bpm)
            : globalParameters.bpm
    );
    defaultTransportClock.update(curTime, dur, isPlaying);
    timelineViewInstance?.onTelemetryFrame(curTime, dur, isPlaying);
    (window as any).editorCanvas?.setDirty?.(true, false);

    if (isPlaying) {
        telemetryAnimationFrame = requestAnimationFrame(tickPlaybackTelemetry);
    } else {
        telemetryAnimationFrame = null;
    }
}

function startPlaybackTelemetry() {
    attachMasterMediaElementSource();
    syncPlaybackAnchor(masterPlayer.currentTime);
    if (telemetryAnimationFrame === null) {
        telemetryAnimationFrame = requestAnimationFrame(tickPlaybackTelemetry);
    }
}

function stopPlaybackTelemetry() {
    if (telemetryAnimationFrame !== null) {
        cancelAnimationFrame(telemetryAnimationFrame);
        telemetryAnimationFrame = null;
    }
    const dur = Number.isFinite(masterPlayer.duration) ? masterPlayer.duration : 0;
    const curTime = Number.isFinite(masterPlayer.currentTime) ? masterPlayer.currentTime : 0;
    defaultTransportClock.setRealtimeScopeData(null);
    defaultTransportClock.setMasterLevels(0, 0);
    defaultTransportClock.update(curTime, dur, false);
    timelineViewInstance?.onTelemetryFrame(curTime, dur, false);
    (window as any).editorCanvas?.setDirty?.(true, true);
}

masterPlayer.addEventListener('seeked', () => {
    pendingMasterSeek = null;
    syncPlaybackAnchor(masterPlayer.currentTime);
    if (Number.isFinite(masterPlayer.duration) && masterPlayer.duration > 0) {
        masterWaveform.setPlayback(masterPlayer.currentTime, masterPlayer.duration);
    }
});
masterPlayer.addEventListener('play', () => {
    updatePlaybackControls();
    syncPlaybackAnchor(masterPlayer.currentTime);
    startPlaybackTelemetry();
});
masterPlayer.addEventListener('playing', () => {
    syncPlaybackAnchor(masterPlayer.currentTime);
});
masterPlayer.addEventListener('pause', () => {
    updatePlaybackControls();
    stopPlaybackTelemetry();
});
masterPlayer.addEventListener('ended', () => {
    if (loopEnabled) return;
    masterWaveform.setPlayback(masterPlayer.duration, masterPlayer.duration);
    updatePlaybackControls();
    stopPlaybackTelemetry();
});

function stopTransportPlayback(): void {
    const dur = sinRealtimeDurationSec || globalAudioScheduler.getTotalDuration() || masterWaveform.duration || 0;
    if ((window as any).__sinActiveAuditionNodeId != null) {
        (window as any).__sinActiveAuditionNodeId = null;
        if (sinRealtime.available) {
            sinRealtime.setAudition({ active: false });
        }
    }
    if (previewWorker && activePreviewAutoplay) {
        activePreviewAutoplay = false;
        if (pendingPreviewRequest) {
            pendingPreviewRequest.autoplay = false;
        }
    }
    if (sinRealtime.available && sinRealtimeLoaded) {
        sinRealtimePlaying = false;
        sinRealtimeSeekHoldSec = 0;
        sinRealtimeSeekHoldUntil = performance.now() + 260;
        sinRealtime.setTransport({
            playing: false,
            seekSec: 0,
            bpm: sinRealtimeBpm || globalParameters.bpm,
            loop: loopEnabled,
        });
    }
    if (globalAudioScheduler.getIsPlaying() || globalAudioScheduler.getCurrentTime() > 0) {
        globalAudioScheduler.stop();
    }
    if (!masterPlayer.paused || masterPlayer.currentTime > 0) {
        masterPlayer.pause();
        try { masterPlayer.currentTime = 0; } catch { }
    }
    stopPlaybackTelemetry();
    lastRealtimeUiPlayhead = 0;
    lastRealtimeUiPlaying = false;
    masterWaveform.setPlayback(0, dur);
    timelineViewInstance?.onTelemetryFrame(0, dur, false);
    (window as any).editorCanvas?.setDirty?.(true, true);
    updatePlaybackControls();
    renderGlobalPathBar?.();
}

async function toggleTransportPlayback(): Promise<void> {
    const isPlaying = isRealtimeAudioPlaying()
        || globalAudioScheduler.getIsPlaying()
        || (!masterPlayer.paused && !masterPlayer.ended);

    if (isPlaying) {
        if (isRealtimeAudioPlaying()) {
            sinRealtimePlaying = false;
            sinRealtime.setTransport({ playing: false });
        }
        if (globalAudioScheduler.getIsPlaying()) {
            globalAudioScheduler.pause();
        }
        if (!masterPlayer.paused) {
            masterPlayer.pause();
        }
        updatePlaybackControls();
        stopPlaybackTelemetry();
        return;
    }

    // If a preview is currently buffering to auto-play and user toggles transport again, cancel auto-play
    if (previewWorker && activePreviewAutoplay) {
        activePreviewAutoplay = false;
        if (pendingPreviewRequest) {
            pendingPreviewRequest.autoplay = false;
        }
        updatePlaybackControls();
        return;
    }

    // Currently stopped / paused: keep playing the currently previewed ancestor (or fall back to main preview node)
    const graph = (window as any).editorGraph as LGraph;
    const activeNode = activeRamPreviewNodeId != null ? graph?.getNodeById?.(activeRamPreviewNodeId) : null;
    const target = (activeNode && canBeMainPreview(activeNode)) ? activeNode : resolveMainPreviewNode(graph);

    if (target) {
        const hasPendingInvalidation = pendingGlobalParamInvalidation
            || pendingInvalidatedNodes.size > 0
            || Boolean(dspInvalidateTimer);
        const isInvalidated = isGraphPreviewInvalidated(graph, target.id);
        const isPreviewInFlight = previewWorker != null || pendingPreviewRequest != null;

        // 0. If native libsin_dsp already holds the synced plan for this target, resume device audio instantly!
        if (
            sinRealtime.available &&
            sinRealtimeLoaded &&
            sinRealtimeTargetMode === 'graph' &&
            activeRamPreviewNodeId === target.id &&
            sinRealtimeDurationSec > 0 &&
            !isInvalidated &&
            !hasPendingInvalidation &&
            !isPreviewInFlight
        ) {
            const cur = Number(sinRealtime.lastTelemetry.playhead_sec || 0);
            const restart = cur >= sinRealtimeDurationSec - 0.02;
            sinRealtimePlaying = true;
            sinRealtime.setTransport({
                playing: true,
                seekSec: restart ? 0 : cur,
                bpm: sinRealtimeBpm || globalParameters.bpm,
                loop: loopEnabled,
            });
            updatePlaybackControls();
            return;
        }

        // 1. If the complete buffer for the target node is already rendered, valid, and synced,
        // start/resume playback immediately in lockstep with visuals.
        if (
            activeRamPreviewNodeId === target.id &&
            globalAudioScheduler.getTotalDuration() > 0 &&
            !isInvalidated &&
            !hasPendingInvalidation &&
            !isPreviewInFlight
        ) {
            await globalAudioScheduler.playAsync();
            updatePlaybackControls();
            startPlaybackTelemetry();
            return;
        }

        // 2. If a background preview is already in-flight for this target node with no newer pending edits,
        // promote it to autoplay so we don't abort in-flight work, and wait for it to finish before starting transport.
        if (
            isPreviewInFlight &&
            !hasPendingInvalidation &&
            (activePreviewNodeIdInFlight === target.id || pendingPreviewRequest?.nodeId === target.id)
        ) {
            activePreviewAutoplay = true;
            if (pendingPreviewRequest && pendingPreviewRequest.nodeId === target.id) {
                pendingPreviewRequest.autoplay = true;
            }
            setPreviewCalculatingState(false);
            try {
                masterPlayBtn.disabled = true;
                await previewWorker;
            } catch (e) {
                console.error('Playback generation error:', e);
            } finally {
                updateMainPreviewTarget(graph);
                updatePlaybackControls();
            }
            return;
        }

        // 3. Otherwise (first play or graph was edited while stopped), wait for audio calculation
        // to complete before starting transport so visuals and audio begin together without silence or mid-play refresh.
        try {
            masterPlayBtn.disabled = true;
            await previewNode(target.id, true, false, false);
        } catch (e) {
            console.error('Playback generation error:', e);
        } finally {
            updateMainPreviewTarget(graph);
            updatePlaybackControls();
        }
        return;
    }

    if (masterPlayer.src && masterPlayer.src !== window.location.href) {
        masterPlayer.loop = loopEnabled;
        masterPlayer.play().catch(error => console.error('Play failed', error));
    }
}

masterPlayBtn.addEventListener('click', () => {
    void toggleTransportPlayback();
});

masterStopBtn.addEventListener('click', () => {
    stopTransportPlayback();
});

masterLoopBtn.addEventListener('click', () => {
    loopEnabled = !loopEnabled;
    globalAudioScheduler.setLoop(loopEnabled);
    masterPlayer.loop = loopEnabled;
    if (sinRealtime.available && sinRealtimeLoaded) {
        sinRealtime.setTransport({
            playing: sinRealtimePlaying,
            seekSec: -1,
            bpm: sinRealtimeBpm || globalParameters.bpm,
            loop: loopEnabled,
        });
    }
    updatePlaybackControls();
});

masterVolume.addEventListener('input', () => {
    masterPlayer.volume = Number(masterVolume.value);
    masterPlayer.muted = false;
    const monBus = getRealtimeMonitorBusId();
    if (monBus) {
        sinRealtime.setParam(monBus, 'volume', masterPlayer.volume, 5);
        sinRealtime.setParam(monBus, 'mute', 0, 5);
    }
    updatePlaybackControls();
});

masterMuteBtn.addEventListener('click', () => {
    if (masterPlayer.volume === 0) {
        masterPlayer.volume = 0.75;
        masterVolume.value = '0.75';
        masterPlayer.muted = false;
    } else {
        masterPlayer.muted = !masterPlayer.muted;
    }
    const monBus = getRealtimeMonitorBusId();
    if (monBus) {
        sinRealtime.setParam(monBus, 'volume', masterPlayer.volume, 5);
        sinRealtime.setParam(monBus, 'mute', masterPlayer.muted ? 1 : 0, 5);
    }
    updatePlaybackControls();
});

function setWorkspaceButtonMessage(button: HTMLButtonElement, message: string, reset: string) {
    button.textContent = message;
    window.setTimeout(() => { button.textContent = reset; }, 1400);
}

function makeDisabledNodeInfo(nodeInfo: any, reason: string) {
    const originalType = typeof nodeInfo?.type === 'string' ? nodeInfo.type : 'Unknown';
    return {
        ...(nodeInfo || {}),
        type: 'Audio/Disabled',
        title: `Disabled: ${nodeInfo?.title || originalType}`,
        properties: {
            ...(nodeInfo?.properties || {}),
            node_name: `⚠ ${nodeInfo?.properties?.node_name || nodeInfo?.title || originalType}`,
            node_type: 'disabled',
            disabled: true,
            disabled_original_type: originalType,
            disabled_reason: reason
        },
        flags: { ...(nodeInfo?.flags || {}), hidden: false, collapsed: false }
    };
}

function poolAssetLocator(item: any) {
    if (item?.id != null && String(item.id).trim()) return { id: item.id };
    throw new Error('Asset Pool item is missing its GAIA id');
}

function stripResolvedPoolState(graphInfo: any, isFrozen: boolean = false) {
    if (!graphInfo || !Array.isArray(graphInfo.nodes)) return graphInfo;
    const poolsById = new Map<number, any>();

    for (const nodeInfo of graphInfo.nodes) {
        const properties = nodeInfo?.properties || (nodeInfo.properties = {});
        const isPool = nodeInfo?.type === 'Audio/AssetFilter'
            || properties.node_type === 'asset_filter'
            || properties.output_type === 'asset_path';
        if (isPool) poolsById.set(nodeInfo.id, nodeInfo);
    }

    // Migrate the former owner-side Fixed toggle into the pool's Off mode.
    for (const nodeInfo of graphInfo.nodes) {
        const properties = nodeInfo?.properties || {};
        const pool = poolsById.get(properties.asset_modifier_id);
        if (pool && properties.asset_fixed) {
            pool.properties.refresh_mode = 'off';
            if (!pool.properties.fixed_item) {
                pool.properties.fixed_item = poolAssetLocator(properties.locked_asset || {
                    id: properties.library_item_id,
                    absolute_path: properties.filepath,
                    name: properties.node_name,
                    type: properties.sample_type
                });
            }
        }
        delete properties.asset_fixed;
        delete properties.locked_asset;
    }

    for (const nodeInfo of graphInfo.nodes) {
        const properties = nodeInfo?.properties || (nodeInfo.properties = {});
        if (!poolsById.has(nodeInfo.id)) continue;
        properties.refresh_mode = normalizeAssetRefreshMode(properties.refresh_mode);
        const selectedItems = Array.isArray(properties.selected_items) ? properties.selected_items : [];
        if (properties.refresh_mode === 'off') {
            const current = selectedItems.find((item: any) =>
                (item.absolute_path || item.filepath) === properties.output_value
            );
            if (current) properties.fixed_item = poolAssetLocator(current);
            else if (properties.fixed_item) properties.fixed_item = poolAssetLocator(properties.fixed_item);
        } else {
            properties.fixed_item = null;
        }
        properties.selected_items = Array.isArray(properties.selected_items)
            ? properties.selected_items.map(poolAssetLocator)
            : [];
        delete properties.filters;

        // When not frozen, strip runtime outputs so pools re-resolve from GAIA recipes.
        // When frozen, keep resolved outputs in the JSON so the patch stays immutable from pool refresh.
        if (!isFrozen) {
            delete properties.output_value;
            delete properties.output_item_id;
            delete properties.output_bpm;
            delete properties.output_key;
            delete properties.sequence_index;
        }
    }

    if (!isFrozen) {
        for (const nodeInfo of graphInfo.nodes) {
            const properties = nodeInfo?.properties || {};
            if (!poolsById.has(properties.asset_modifier_id)) continue;
            // A pooled owner does not author a concrete asset when unfrozen.
            delete properties.filepath;
            delete properties.library_item_id;
            delete properties.duration_seconds;
            delete properties.original_bpm;
            delete properties.key;
        }
    }
    return graphInfo;
}

function prepareWorkspaceGraph(rawGraph: any) {
    if (!rawGraph || typeof rawGraph !== 'object' || !Array.isArray(rawGraph.nodes)) {
        throw new Error('Preset does not contain a valid graph.');
    }

    const isFrozen = Boolean(
        rawGraph.extra?.global_freeze ||
        rawGraph.extra?.freeze ||
        rawGraph.frozen
    );
    const graphInfo = stripResolvedPoolState(JSON.parse(JSON.stringify(rawGraph)), isFrozen);
    graphInfo.nodes = graphInfo.nodes.map((nodeInfo: any) => {
        const type = nodeInfo?.type;
        try {
            if (typeof type !== 'string') throw new Error('Node type is missing');
            if (type === 'Audio/Disabled') return nodeInfo;
            const probe = LiteGraph.createNode(type);
            if (!probe) throw new Error(`Node type ${type} is not registered`);
            if (typeof probe.configure === 'function') probe.configure(nodeInfo);
            return nodeInfo;
        } catch (error) {
            const reason = error instanceof Error ? error.message : String(error);
            console.warn(`Disabling workspace node ${nodeInfo?.id ?? '?'}`, error);
            return makeDisabledNodeInfo(nodeInfo, reason);
        }
    });
    applySignalFlowColors(graphInfo);
    return graphInfo;
}

function rebuildTrackNodesFromGraph(graph: LGraph) {
    trackNodes.clear();
    for (const node of ((graph as any)._nodes || [])) {
        if (!node) continue;
        attachGhostProperties(node, graph);
        const p = node.properties || {};
        const type = p.disabled
            ? 'disabled'
            : ((typeof (node as any).getNodeType === 'function' ? (node as any).getNodeType() : null) || p.node_type || 'track');
        if (type === 'asset_filter') p.refresh_mode = normalizeAssetRefreshMode(p.refresh_mode);
        trackNodes.set(node.id, {
            id: node.id,
            type,
            name: p.node_name || node.title || 'AudioNode',
            filepath: p.filepath || '',
            repeat: p.repeat,
            warp: p.warp,
            sample_type: p.sample_type,
            original_bpm: p.original_bpm ?? null,
            target_bpm: (type === 'sequence' || type === 'arrangement') ? 'global' : (p.target_bpm ?? p.bpm ?? 'global'),
            bpm: (type === 'sequence' || type === 'arrangement') ? 'global' : (p.bpm ?? p.target_bpm ?? 'global'),
            key: p.key || '',
            start_beat: p.start_beat || 0,
            mix_mode: p.mix_mode || 'sum',
            crop_start: p.crop_start,
            crop_end: p.crop_end,
            sequence: p.sequence,
            step_parameters: p.step_parameters,
            step_length: p.step_length,
            play_mode: p.play_mode,
            release: p.release,
            fade_ms: p.fade_ms,
            total_bars: p.total_bars ?? (type === 'track' || type === 'arrangement' ? 4 : (type === 'sequence' ? 'global' : undefined)),
            section_points: p.section_points,
            section_probability: p.section_probability,
            section_quant: p.section_quant,
            section_quant_anchor: p.section_quant_anchor,
            duration_seconds: p.duration_seconds,
            selected_items: p.selected_items,
            playbackMode: p.playbackMode,
            seed: p.seed,
            seed_mode: p.seed_mode,
            refresh_mode: type === 'asset_filter' ? normalizeAssetRefreshMode(p.refresh_mode) : p.refresh_mode,
            chain: p.chain,
            modulators: p.modulators,
            asset_modifier_id: p.asset_modifier_id,
            parentId: p.parentId ?? null,
            children: []
        } as TrackNodeData);
    }
    syncGraphHierarchy(graph);
}

function graphResolutionNodes(graph: LGraph, rootNodeId?: number): any[] {
    const allNodes = ((graph as any)._nodes || []) as any[];
    if (rootNodeId == null) return allNodes;

    const nodes: any[] = [];
    const visited = new Set<number>();
    const pending = [rootNodeId];
    while (pending.length > 0) {
        const nodeId = pending.pop();
        if (nodeId == null || visited.has(nodeId)) continue;
        visited.add(nodeId);
        const node = graph.getNodeById(nodeId) as any;
        if (!node) continue;
        nodes.push(node);

        const modifierId = node.properties?.asset_modifier_id;
        if (modifierId != null) pending.push(modifierId);
        const data = trackNodes.get(nodeId);
        for (const childId of data?.children || []) pending.push(childId);
        for (const input of node.inputs || []) {
            const link = input.link != null ? (graph as any).links?.[input.link] : null;
            if (link?.origin_id != null) pending.push(link.origin_id);
        }
    }
    return nodes;
}

function markNodeAndAncestorsInvalidated(graph: LGraph, nodeId: number, clearVisualBuffers: boolean = false) {
    const visited = new Set<number>();
    const pending = [nodeId];
    const allNodes = (((graph as any)._nodes || []) as any[]);
    while (pending.length > 0) {
        const currId = pending.pop();
        if (currId == null || visited.has(currId)) continue;
        visited.add(currId);
        const node = graph.getNodeById(currId);
        if (node) {
            (node as any).isInvalidated = true;
            if (clearVisualBuffers) {
                (node as any)._cachedMixedInput = null;
                (node as any)._cachedCompositedBuffer = null;
                (node as any)._lastRenderedBuffer = null;
                delete (node as any).manifestStemBuffer;
                (node as any).setDirtyCanvas?.(true, true);
            }
        }
        // Invalidate any ghost nodes linked to this source node
        for (const candidate of allNodes) {
            if (candidate && candidate.id != null && !visited.has(candidate.id)) {
                const ghostSrc = getGhostSource(candidate, graph);
                if (ghostSrc && ghostSrc.id === currId) {
                    pending.push(candidate.id);
                }
            }
        }
        // In LiteGraph, audio links flow from child (origin) to parent/mixer (target).
        // Downstream ancestors that depend on this node are connected to its outputs.
        if (node && node.outputs) {
            for (const out of node.outputs) {
                for (const linkId of out.links || []) {
                    const link = (graph as any).links?.[linkId];
                    if (link && link.target_id != null) {
                        pending.push(link.target_id);
                    }
                }
            }
        }
        const data = trackNodes.get(currId);
        if (data?.parentId != null) {
            pending.push(data.parentId);
        }
    }
}

function isGraphPreviewInvalidated(graph: LGraph, targetId: number): boolean {
    const target = graph.getNodeById(targetId);
    if (!target) return true;
    if (Boolean((target as any).isInvalidated)) return true;
    const subtree = graphResolutionNodes(graph, targetId);
    return subtree.some(n => Boolean((n as any).isInvalidated));
}

let graphEvaluationDepth = 0;

function isGraphEvaluating(): boolean {
    return graphEvaluationDepth > 0;
}

async function withGraphEvaluationWindow<T>(fn: () => Promise<T>): Promise<T> {
    graphEvaluationDepth++;
    try {
        return await fn();
    } finally {
        graphEvaluationDepth = Math.max(0, graphEvaluationDepth - 1);
        if (graphEvaluationDepth === 0) {
            scheduleStageSave();
        }
    }
}

function clearSubtreeInvalidated(graph: LGraph, targetId: number) {
    const subtree = graphResolutionNodes(graph, targetId);
    for (const n of subtree) {
        if (n) {
            (n as any).isInvalidated = false;
            (n as any).setDirtyCanvas?.(true, true);
        }
    }
}

async function syncGraphSampleMetadataFromLibrary(
    graph: LGraph,
    includeDynamicAssets = true,
    rootNodeId?: number
) {
    // Preview/render only needs the serialized subtree. Resolving every pool
    // and sample in the open workspace made a small preview scale with the
    // size of unrelated work elsewhere on the canvas.
    const nodes = graphResolutionNodes(graph, rootNodeId);
    const references: any[] = [];
    for (const node of nodes) {
        const isAssetPool = node?.type === 'Audio/AssetFilter'
            || node?.properties?.node_type === 'asset_filter'
            || node?.properties?.output_type === 'asset_path';
        if (isAssetPool) {
            if (node.properties?.source?.type === 'playlist') {
                try {
                    await hydratePlaylistPoolSource(node);
                } catch (err) {
                    const msg = err instanceof Error ? err.message : String(err);
                    runtimeLog(`Playlist pool hydration failed for node ${node.id}: ${msg}`, 'warning');
                }
            }
            const items = Array.isArray(node.properties?.selected_items) ? node.properties.selected_items : [];
            const needsHydration = items.some((item: any) => !item?.filepath && !item?.absolute_path);
            if (includeDynamicAssets || needsHydration) references.push(...items);
            continue;
        }
        const activeIdx = Math.max(0, Number(node?.activeSlotIndex ?? node?.properties?.active_slot ?? 0));
        const activeSlotFp = Array.isArray(node?.properties?.slots) ? node.properties.slots[activeIdx]?.filepath : '';
        if (!includeDynamicAssets && node?.properties?.asset_modifier_id != null && !node?.properties?.filepath && !activeSlotFp) continue;
        const filepath = String(node?.properties?.filepath || activeSlotFp || '');
        const id = node?.properties?.library_item_id;
        if (id != null || filepath) references.push({ id, absolute_path: filepath });
        if (Array.isArray(node?.properties?.slots)) {
            for (const s of node.properties.slots) {
                const sPath = String(s?.filepath || '');
                const sId = s?.library_item_id;
                if (sId != null || sPath) references.push({ id: sId, absolute_path: sPath });
            }
        }
    }
    const files: LibraryFile[] = await resolveLibraryAssets(references);

    // Pool entries are serialized snapshots. Refresh every entry first so the
    // next selection (and moved assets located by stable ID) uses current GAIA data.
    for (const node of nodes) {
        const isAssetPool = node?.type === 'Audio/AssetFilter'
            || node?.properties?.node_type === 'asset_filter'
            || node?.properties?.output_type === 'asset_path';
        const items = Array.isArray(node?.properties?.selected_items)
            ? node.properties.selected_items
            : [];
        const needsHydration = items.some((item: any) => !item?.filepath && !item?.absolute_path);
        if (!includeDynamicAssets && isAssetPool && !needsHydration) continue;
        const outputId = node?.properties?.output_item_id;
        const outputPath = String(node?.properties?.output_value || '');
        // Collection contents may share a parent ID. Preserve the exact saved
        // output by matching its path before falling back to a stable item ID.
        const outputItem = items.find((item: any) =>
            outputPath && (item.absolute_path || item.filepath) === outputPath
        ) || items.find((item: any) =>
            outputId != null && String(item.id) === String(outputId)
        );
        for (const item of items) refreshLibraryAssetSnapshot(item, files);
        if (outputItem && node?.properties) {
            node.properties.output_value = outputItem.absolute_path || outputItem.filepath || outputPath;
            node.properties.output_item_id = outputItem.id ?? outputId;
            node.properties.output_bpm = outputItem.bpm ?? null;
            node.properties.output_key = String(outputItem.key ?? '');
        }
    }

    await Promise.all(nodes.map(node => {
        const activeIdx = Math.max(0, Number(node?.activeSlotIndex ?? node?.properties?.active_slot ?? 0));
        const activeSlotFp = Array.isArray(node?.properties?.slots) ? node.properties.slots[activeIdx]?.filepath : '';
        if (!includeDynamicAssets && node?.properties?.asset_modifier_id != null && !node?.properties?.filepath && !activeSlotFp) {
            return Promise.resolve(false);
        }
        const sync = node?.syncMetadataFromLibrary;
        if (typeof sync !== 'function') return Promise.resolve(false);
        const modifierId = node.properties?.asset_modifier_id;
        const modifier = modifierId != null ? graph.getNodeById(modifierId) : null;
        const hasSlots = Array.isArray(node.properties?.slots) && node.properties.slots.length >= 1;
        const assetPath = hasSlots
            ? (node.properties?.filepath || activeSlotFp || modifier?.properties?.output_value || '')
            : (modifier?.properties?.output_value || node.properties?.filepath || '');
        const selectedItem = (modifier?.properties?.selected_items || []).find((item: any) =>
            (item.absolute_path || item.filepath) === assetPath
        );
        const preferredId = hasSlots
            ? (node.properties?.library_item_id ?? selectedItem?.id ?? modifier?.properties?.output_item_id)
            : (modifier?.properties?.output_item_id ?? selectedItem?.id ?? node.properties?.library_item_id);
        if (assetPath && node.properties?.filepath !== assetPath) node.updateProperty('filepath', assetPath);
        if (preferredId != null && node.properties?.library_item_id !== preferredId) node.updateProperty('library_item_id', preferredId);
        return sync.call(node, files, preferredId).then((item: LibraryFile | null) => {
            if (!item) return false;
            const bpm = Number(node.properties?.original_bpm);
            const key = String(node.properties?.key || '');
            const data = trackNodes.get(node.id);
            if (data) {
                data.filepath = node.properties?.filepath || data.filepath;
                if (Number.isFinite(bpm)) data.original_bpm = bpm;
                data.key = key;
                data.duration_seconds = node.properties?.duration_seconds;
            }
            if (modifier?.properties) {
                if (Number.isFinite(bpm)) modifier.properties.output_bpm = bpm;
                modifier.properties.output_key = key;
                if (item?.id != null) modifier.properties.output_item_id = item.id;
            }
            if (selectedItem) {
                if (Number.isFinite(bpm)) {
                    selectedItem.bpm = bpm;
                    selectedItem.original_bpm = bpm;
                }
                selectedItem.key = key;
            }
            return true;
        });
    }));
    return files;
}

async function preloadSubtreeAssets(graph: LGraph, rootNodeId?: number): Promise<void> {
    const nodes = graphResolutionNodes(graph, rootNodeId);
    const loadPromises: Promise<any>[] = [];

    for (const node of nodes) {
        if (!node) continue;

        const nodeKind = (typeof (node as any).getNodeType === 'function' ? (node as any).getNodeType() : null) || node.properties?.node_type;

        // 1. SampleNode: preload audio buffer(s) into memory
        if (nodeKind === 'sample' || typeof (node as any).ensureAudioLoaded === 'function') {
            const filepath = String(node.properties?.filepath || '');
            const hasMultiSlots = Array.isArray(node.properties?.slots) && node.properties.slots.length > 1;
            if (hasMultiSlots && typeof (node as any).preloadAllSlotBuffers === 'function') {
                loadPromises.push((node as any).preloadAllSlotBuffers());
            }
            if (filepath) {
                const knownDur = Number(node.properties?.duration_seconds ?? 0);
                if (typeof (node as any).ensureAudioLoaded === 'function') {
                    loadPromises.push((node as any).ensureAudioLoaded());
                } else if (
                    !(Number.isFinite(knownDur) && knownDur > 45)
                    && (!node.audioBuffer || node.loadedFilepath !== filepath)
                ) {
                    loadPromises.push(
                        fetchAudioBuffer(filepath).then(buf => {
                            if (buf) {
                                node.audioBuffer = buf;
                                node.loadedFilepath = filepath;
                                if (buf.duration) {
                                    node.properties.duration_seconds = buf.duration;
                                }
                                node.setDirtyCanvas?.(true, true);
                            }
                        }).catch(err => {
                            console.warn(`Failed to preload audio for SampleNode #${node.id}:`, err);
                        })
                    );
                }
            }
        }

        // 2. SequenceNode: ensure sequence pattern is parsed/loaded if filepath is set
        if (nodeKind === 'sequence') {
            const filepath = String(node.properties?.filepath || '');
            const hasSequence = Array.isArray(node.properties?.sequence) && node.properties.sequence.length > 0;
            if (filepath && !hasSequence) {
                const item = {
                    id: node.properties?.library_item_id,
                    filepath: filepath,
                    itemType: filepath.toLowerCase().endsWith('.seq') ? 'sequence' : 'midi',
                    name: filepath.split(/[\\/]/).pop()
                };
                loadPromises.push(
                    applyLibraryItemToSequence(node, item as any).catch(err => {
                        console.warn(`Failed to preload sequence for SequenceNode #${node.id}:`, err);
                    })
                );
            }
        }
    }

    if (loadPromises.length > 0) {
        await Promise.all(loadPromises);
    }

    for (const node of nodes) {
        node.setDirtyCanvas?.(true, true);
    }
    (window as any).editorCanvas?.setDirty?.(true, true);
}

let currentWorkspaceName: string | null = null;

function setWorkspaceControlsEnabled() {
    const hasSelection = Boolean(workspacePresetSelect.value);
    saveWorkspaceBtn.disabled = false;
    if (loadWorkspaceBtn) loadWorkspaceBtn.disabled = false;
    if (deleteWorkspaceBtn) deleteWorkspaceBtn.disabled = !hasSelection;
}

async function refreshWorkspacePresets(selectedName?: string) {
    try {
        const response = await fetch('/api/workspaces');
        if (!response.ok) throw new Error(`Could not list workspaces (${response.status})`);
        const data = await response.json();
        const workspaces: Array<{ name: string; filename?: string; updated_at?: number; size?: number }> =
            Array.isArray(data.workspaces) ? data.workspaces : [];
        workspacePresetSelect.innerHTML = '';
        if (openRecentPopover) openRecentPopover.innerHTML = '';

        if (workspaces.length === 0) {
            workspacePresetSelect.append(new Option('No saved workspaces', ''));
            if (openRecentPopover) {
                const hint = document.createElement('div');
                hint.className = 'header-menu-hint';
                hint.textContent = 'No recent workspaces';
                openRecentPopover.appendChild(hint);
            }
        } else {
            for (const workspace of workspaces) {
                workspacePresetSelect.append(new Option(workspace.name, workspace.name));
            }
            const nextValue = selectedName && workspaces.some((workspace: any) => workspace.name === selectedName)
                ? selectedName : (currentWorkspaceName && workspaces.some(w => w.name === currentWorkspaceName) ? currentWorkspaceName : workspaces[0].name);
            workspacePresetSelect.value = nextValue;

            if (openRecentPopover) {
                const recentList = workspaces.slice(0, 10);
                for (const w of recentList) {
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'header-menu-action sin-menu-item open-recent-item';
                    btn.textContent = w.name;
                    btn.title = w.name;
                    btn.addEventListener('click', async (e) => {
                        e.stopPropagation();
                        fileMenu.open = false;
                        await loadWorkspacePreset(w.name);
                    });
                    openRecentPopover.appendChild(btn);
                }

                const sep = document.createElement('div');
                sep.className = 'header-menu-separator sin-menu-divider';
                openRecentPopover.appendChild(sep);

                const moreBtn = document.createElement('button');
                moreBtn.type = 'button';
                moreBtn.className = 'header-menu-action sin-menu-item';
                moreBtn.style.color = '#64748b';
                moreBtn.textContent = 'More workspaces…';
                moreBtn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    fileMenu.open = false;
                    openWorkspaceExplorer();
                });
                openRecentPopover.appendChild(moreBtn);
            }
        }
    } catch (error) {
        console.error('Could not list workspace presets', error);
        workspacePresetSelect.innerHTML = '';
        workspacePresetSelect.append(new Option('Workspace saves unavailable', ''));
        if (openRecentPopover) {
            openRecentPopover.innerHTML = '<div class="header-menu-hint">Workspace saves unavailable</div>';
        }
    }
    setWorkspaceControlsEnabled();
}

function serializeWorkspaceGraph(graph: LGraph) {
    for (const node of (((graph as any)._nodes || []) as any[])) {
        node?.syncActiveSlotFromProperties?.();
    }
    writeGlobalParametersToGraph(graph);
    writeGlobalFreezeToGraph(graph);
    return stripResolvedPoolState(JSON.parse(JSON.stringify(graph.serialize())), isGlobalFreezeActive);
}

function formatHistoryPropertyEditLabel(node: any, key: string, value: any): { label: string; category: HistoryCategory; coalesceKey?: string } {
    const nodeName = String(node?.properties?.node_name || node?.title || `Node ${node?.id ?? ''}`).trim();
    if (key === 'chain') {
        return {
            label: `${nodeName} · FX chain`,
            category: 'fx',
            coalesceKey: `prop:${node?.id}:chain`,
        };
    }
    if (key === 'crop_start' || key === 'crop_end') {
        const pct = Number.isFinite(Number(value)) ? `${(Number(value) * 100).toFixed(1)}%` : String(value);
        return {
            label: `${nodeName} · ${key === 'crop_start' ? 'Crop Start' : 'Crop End'} → ${pct}`,
            category: 'param',
            coalesceKey: `prop:${node?.id}:${key}`,
        };
    }
    if (key === 'color' || key === 'visualization_enabled' || key === 'visual_width' || key === 'visual_height') {
        return {
            label: `${nodeName} · ${key.replace(/_/g, ' ')}`,
            category: 'layout',
            coalesceKey: `prop:${node?.id}:${key}`,
        };
    }
    let valStr = '';
    if (typeof value === 'boolean') valStr = value ? 'On' : 'Off';
    else if (typeof value === 'number') valStr = Number.isInteger(value) ? String(value) : value.toFixed(2);
    else if (typeof value === 'string' && value.length <= 28) valStr = value;
    const prettyKey = key.replace(/_/g, ' ');
    return {
        label: valStr ? `${nodeName} · ${prettyKey} → ${valStr}` : `${nodeName} · ${prettyKey}`,
        category: 'param',
        coalesceKey: `prop:${node?.id}:${key}`,
    };
}

function createWorkspacePreset(graph: LGraph) {
    writeGlobalFreezeToGraph(graph);
    if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot()) {
        snapshotController.syncLayoutFromLiteGraph(graph, { silent: true });
    }
    const snapState = snapshotController.exportStandaloneSnapshotState();
    const historyMeta = historyManager.exportPayloadForSave('sin');
    return {
        version: WORKSPACE_PRESET_VERSION,
        savedAt: new Date().toISOString(),
        frozen: Boolean(isGlobalFreezeActive),
        ...(snapState ? { snapshots_state: snapState } : {}),
        history: historyMeta,
        graph: serializeWorkspaceGraph(graph)
    };
}

async function saveWorkspacePreset(name: string) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) throw new Error('Graph is unavailable.');
    try {
        historyManager.markSaved('sin');
        const response = await fetch('/api/workspaces', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, preset: createWorkspacePreset(graph) })
        });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.detail || `Could not save workspace (${response.status})`);
        }
        currentWorkspaceName = name;
        await refreshWorkspacePresets(name);
        fileMenu.open = false;
        setWorkspaceButtonMessage(saveWorkspaceBtn, 'Saved', 'Save');
        updateWorkspaceContextIndicator();
        window.dispatchEvent(new CustomEvent('project-name-changed', {
            detail: { projectName: name }
        }));
    } catch (error) {
        console.error('Could not save workspace preset', error);
        setWorkspaceButtonMessage(saveWorkspaceBtn, 'Save failed', 'Save');
    }
}

export function getCurrentProjectName(): string {
    if (snapshotController.isGaiaProject()) return snapshotController.getProjectTitle();
    if (currentWorkspaceName?.trim()) return currentWorkspaceName.trim();
    const selected = workspacePresetSelect?.value?.trim();
    if (selected) return selected;
    const graph = (window as any).editorGraph as LGraph;
    if ((graph as any)?.extra?.project_name) return String((graph as any).extra.project_name);
    return 'project';
}

(window as any).getProjectName = getCurrentProjectName;

async function loadWorkspacePreset(name: string) {
    const graph = (window as any).editorGraph as LGraph;
    const canvas = (window as any).editorCanvas as LGraphCanvas;
    if (!graph || !name) return;
    if (!(await guardUnsavedChanges(`open "${name}"`))) return;
    try {
        cancelScheduledStageSave();
        if (stageSaveInFlight && stageSaveCompletion) await stageSaveCompletion;
        stageHydrating = true;
        setStageSaveState('loading', `Loading workspace ${name}`);
        const response = await fetch(`/api/workspaces/${encodeURIComponent(name)}`);
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.detail || `Could not load workspace (${response.status})`);
        }
        const data = await response.json();
        const preset = data.preset;
        if (preset.version !== WORKSPACE_PRESET_VERSION) {
            console.warn(`Migrating workspace preset version ${preset.version} to ${WORKSPACE_PRESET_VERSION}.`);
        }

        closeAllParamWindows();
        activeParamNodeId = null;
        clearActiveWorkspaceManifest();
        releaseGaiaProjectLock();
        linkedGaiaProjectId = null;
        linkedGaiaProjectTitle = null;
        if (window.location.search.includes('gaia_project=')) {
            window.history.replaceState(null, '', window.location.pathname);
        }
        graph.configure(prepareWorkspaceGraph(preset.graph));

        // Restore project-dependent freeze state
        loadGlobalFreezeFromGraph(preset, graph);
        const isFrozen = isGlobalFreezeActive;

        // Apply saved transport settings immediately.
        if (preset.graph?.extra?.global_parameters) {
            setGlobalParameters(preset.graph.extra.global_parameters, graph);
        }

        rebuildTrackNodesFromGraph(graph);
        loadGlobalParametersFromGraph(graph);
        updateGraphNodeCollapsing();
        snapshotController.loadStandaloneStage(graph, name, preset.snapshots_state ?? null);
        resetEditorHistoryBaseline(graph, preset.history ?? null, `Loaded "${name}"`);

        const hasActiveSnapshot = Boolean(snapshotController.getActiveSnapshotId());
        await withGraphEvaluationWindow(async () => {
            if (isFrozen) {
                // When frozen, resolved assets are already in the JSON!
                // Sync metadata without rolling new samples from pools
                await syncGraphSampleMetadataFromLibrary(graph, true);
            } else if (hasActiveSnapshot) {
                // Keep snapshot-pinned assets intact and avoid advancing seeds on load
                const libraryFiles = await syncGraphSampleMetadataFromLibrary(graph, true);
                await resolveAssignedAssetFilters(graph, undefined as any, {
                    kind: 'preview',
                    globalPreview: false,
                    globalFreeze: true,
                    libraryFiles
                });
            } else {
                // When not frozen, resolve dynamic pools and random modifiers
                const libraryFiles = await syncGraphSampleMetadataFromLibrary(graph, true);
                await resolveAssignedAssetFilters(graph, undefined as any, {
                    kind: 'preview',
                    globalPreview: true,
                    globalFreeze: false,
                    libraryFiles
                });
                await resolveAssignedRandomModifiers(graph, undefined as any, {
                    kind: 'preview',
                    globalPreview: true,
                    globalFreeze: false
                });
            }
        });

        canvas?.setDirty(true, true);
        void preloadSubtreeAssets(graph);

        stageHydrating = false;
        cancelScheduledStageSave();
        if (stageSaveInFlight && stageSaveCompletion) await stageSaveCompletion;
        await saveCurrentStage();
        currentWorkspaceName = name;
        await refreshWorkspacePresets(name);
        fileMenu.open = false;
        setWorkspaceButtonMessage(saveWorkspaceBtn, 'Saved', 'Save');
        updateWorkspaceContextIndicator();
        window.dispatchEvent(new CustomEvent('project-name-changed', {
            detail: { projectName: getCurrentProjectName() }
        }));
    } catch (error) {
        stageHydrating = false;
        console.error('Could not load workspace preset', error);
        setWorkspaceButtonMessage(saveWorkspaceBtn, 'Load failed', 'Save');
    }
}

workspacePresetSelect.addEventListener('change', async () => {
    setWorkspaceControlsEnabled();
    window.dispatchEvent(new CustomEvent('project-name-changed', {
        detail: { projectName: getCurrentProjectName() }
    }));
    const selected = workspacePresetSelect.value?.trim();
    if (selected) {
        await loadWorkspacePreset(selected);
    }
});

newStageBtn.addEventListener('click', async () => {
    const graph = (window as any).editorGraph as LGraph;
    const canvas = (window as any).editorCanvas as LGraphCanvas;
    if (!graph) return;
    fileMenu.open = false;
    if (!(await guardUnsavedChanges('start a new graph'))) return;

    closeAllParamWindows();
    activeParamNodeId = null;
    clearActiveWorkspaceManifest();
    releaseGaiaProjectLock();
    linkedGaiaProjectId = null;
    linkedGaiaProjectTitle = null;
    if (window.location.search.includes('gaia_project=')) {
        window.history.replaceState(null, '', window.location.pathname);
    }
    graph.clear();
    trackNodes.clear();
    setGlobalParameters(DEFAULT_GLOBAL_PARAMETERS, graph);
    setGlobalFreeze(false, graph, false);
    setGlobalSeed(graph, 0);
    setGlobalSeedLocked(graph, false);
    syncGlobalSeedControlsUI(graph);
    updateGraphNodeCollapsing();
    snapshotController.loadStandaloneStage(graph, 'Workspace', null);
    resetEditorHistoryBaseline(graph, null, 'New workspace');
    timelineViewInstance?.resetZoomToFit();
    renderGlobalPathBar?.();
    canvas?.setDirty(true, true);
    currentWorkspaceName = null;
    updateWorkspaceContextIndicator();
    window.dispatchEvent(new CustomEvent('project-name-changed', {
        detail: { projectName: 'project' }
    }));
    // A blank stage is a deliberate new document, even if no previous stage
    // exists (or it was already blank), so force a fresh persisted snapshot.
    lastSavedStageFingerprint = null;
    scheduleStageSave(0);
});

async function handleSaveWorkspace() {
    if (snapshotController.isGaiaProject()) {
        fileMenu.open = false;
        const ok = await snapshotController.save();
        setWorkspaceButtonMessage(saveWorkspaceBtn, ok ? 'Saved' : 'Save failed', 'Save GAIA Project');
        return;
    }
    const targetName = currentWorkspaceName?.trim() || workspacePresetSelect?.value?.trim();
    if (targetName) {
        await saveWorkspacePreset(targetName);
    } else {
        await handleSaveWorkspaceAs();
    }
}

async function handleSaveWorkspaceAs() {
    const current = currentWorkspaceName || '';
    const name = window.prompt('Save workspace as:', current);
    if (!name?.trim()) return;
    await saveWorkspacePreset(name.trim());
}

function openWorkspaceExplorer() {
    FileExplorerModal.show({
        onSelect: async (name: string) => {
            await loadWorkspacePreset(name);
        },
        onDelete: async (name: string) => {
            await fetch(`/api/workspaces/${encodeURIComponent(name)}`, { method: 'DELETE' });
            if (currentWorkspaceName === name) {
                currentWorkspaceName = null;
            }
            await refreshWorkspacePresets();
        },
        onImportJson: async (presetData: any, filename: string) => {
            await importWorkspacePresetObject(presetData, filename);
        }
    });
}

async function importWorkspacePresetObject(presetData: any, filename: string) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph || !presetData) return;
    const cleanName = filename.replace(/\.json$/i, '').trim() || 'imported_workspace';
    try {
        const payload = presetData.preset ? presetData.preset : presetData;
        if (!payload.graph) {
            alert('File does not contain a valid graph structure.');
            return;
        }
        await fetch('/api/workspaces', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: cleanName, preset: payload })
        });
        await loadWorkspacePreset(cleanName);
    } catch (err) {
        console.error('Failed to import workspace preset', err);
        alert('Could not import workspace: ' + err);
    }
}

saveWorkspaceAsBtn.addEventListener('click', () => {
    void handleSaveWorkspaceAs();
});

saveWorkspaceBtn.addEventListener('click', () => {
    void handleSaveWorkspace();
});

loadWorkspaceBtn.addEventListener('click', () => {
    fileMenu.open = false;
    openWorkspaceExplorer();
});

openWorkspaceBtn?.addEventListener('click', () => {
    fileMenu.open = false;
    openWorkspaceExplorer();
});

openRecentTriggerBtn?.addEventListener('click', (e) => {
    e.stopPropagation();
    const menuItem = topHeader.querySelector('#open-recent-menu-item');
    menuItem?.classList.toggle('is-open');
});

deleteWorkspaceBtn.addEventListener('click', async () => {
    const name = currentWorkspaceName || workspacePresetSelect.value;
    if (!name || !window.confirm(`Delete workspace "${name}"?`)) return;
    try {
        const response = await fetch(`/api/workspaces/${encodeURIComponent(name)}`, { method: 'DELETE' });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.detail || `Could not delete workspace (${response.status})`);
        }
        if (currentWorkspaceName === name) {
            currentWorkspaceName = null;
        }
        await refreshWorkspacePresets();
        fileMenu.open = false;
        setWorkspaceButtonMessage(deleteWorkspaceBtn, 'Deleted', 'Delete');
    } catch (error) {
        console.error('Could not delete workspace', error);
        setWorkspaceButtonMessage(deleteWorkspaceBtn, 'Delete failed', 'Delete');
    }
});

void refreshWorkspacePresets();

headerToggleLibrary?.addEventListener('click', () => {
    toggleLibraryPanel('toggle');
});

headerToggleProperties?.addEventListener('click', () => {
    togglePropertiesPanel();
});

toggleLibraryBtn.addEventListener('click', () => {
    toggleLibraryPanel('toggle');
    libraryMenu.open = false;
});

refreshLibraryBtn?.addEventListener('click', async () => {
    libraryMenu.open = false;
    toggleLibraryPanel('open');
    clearLibraryCache();
    window.dispatchEvent(new CustomEvent('request-library-refresh'));
    const graph = (window as any).editorGraph as LGraph | undefined;
    const canvas = (window as any).editorCanvas as LGraphCanvas | undefined;
    if (graph) {
        await syncGraphSampleMetadataFromLibrary(graph, false).catch(() => { });
        canvas?.setDirty(true, true);
    }
});

function updateLibraryPreviewMenuItem() {
    const enabled = isLibraryPreviewEnabled();
    toggleLibraryPreviewBtn.textContent = `Auto-preview: ${enabled ? 'On' : 'Off'}`;
    toggleLibraryPreviewBtn.setAttribute('aria-pressed', String(enabled));
}

toggleLibraryPreviewBtn.addEventListener('click', () => {
    setLibraryPreviewEnabled(!isLibraryPreviewEnabled());
    updateLibraryPreviewMenuItem();
    libraryMenu.open = false;
});

updateLibraryPreviewMenuItem();

async function ensurePoolsResolvedIfFreezing(graph: LGraph) {
    if (!isGlobalFreezeActive) return;
    const allNodes = (((graph as any)._nodes || []) as any[]);
    const unresolvedPool = allNodes.some((n: any) => {
        const isPool = n?.type === 'Audio/AssetFilter' || n?.properties?.node_type === 'asset_filter';
        return isPool && !n.properties?.output_value && Array.isArray(n.properties?.selected_items) && n.properties.selected_items.length > 0;
    });
    if (unresolvedPool) {
        await withGraphEvaluationWindow(async () => {
            const libraryFiles = await syncGraphSampleMetadataFromLibrary(graph, true);
            await resolveAssignedAssetFilters(graph, undefined as any, {
                kind: 'preview',
                globalPreview: true,
                globalFreeze: false,
                libraryFiles
            });
        });
        void preloadSubtreeAssets(graph);
        (window as any).editorCanvas?.setDirty?.(true, true);
    }
}

globalFreezeBtn?.addEventListener('click', async () => {
    const next = !isGlobalFreezeActive;
    setGlobalFreeze(next);
    if (next) {
        const graph = (window as any).editorGraph as LGraph;
        if (graph) {
            await ensurePoolsResolvedIfFreezing(graph);
        }
    }
});

updateGlobalFreezeButtonState();

function isNodeRenderable(node: any): boolean {
    if (!node) return false;
    if (typeof node.isRenderable === 'boolean') return node.isRenderable;
    return !node.isModifier && node.type !== 'Audio/Disabled';
}

function getFlaggedRenderNodes(graph: LGraph): any[] {
    const allNodes = (((graph as any)._nodes || []) as any[]);
    return allNodes.filter(n => isNodeRenderable(n) && n.properties?.render_enabled !== false);
}

function getSelectedRenderNodes(graph: LGraph): any[] {
    const canvas = (window as any).editorCanvas as LGraphCanvas | undefined;
    const allNodes = (((graph as any)._nodes || []) as any[]);
    const selectedMap = (canvas?.selected_nodes || {}) as Record<string | number, any>;
    return allNodes.filter(n => (selectedMap[n.id] || selectedMap[String(n.id)] || n.is_selected) && isNodeRenderable(n));
}

function getMostParentRenderNodes(graph: LGraph): any[] {
    const allNodes = (((graph as any)._nodes || []) as any[]);
    return allNodes.filter(n => {
        if (!isNodeRenderable(n)) return false;
        const parentId = trackNodes.get(n.id)?.parentId;
        return parentId == null;
    });
}

function getAllRenderNodes(graph: LGraph): any[] {
    const allNodes = (((graph as any)._nodes || []) as any[]);
    return allNodes.filter(n => isNodeRenderable(n));
}

async function batchRenderNodes(targetNodes: any[], label: string) {
    if (renderMenu) renderMenu.open = false;
    if (!targetNodes || targetNodes.length === 0) {
        alert(`No renderable nodes found for: ${label}`);
        return;
    }
    runtimeLog(`Starting batch render (${label}): ${targetNodes.length} node(s)`, 'common');
    let completed = 0;
    for (const node of targetNodes) {
        completed++;
        const nodeName = node.properties?.node_name || node.title || `Node #${node.id}`;
        masterWaveform.clear(`Rendering (${completed}/${targetNodes.length}): ${nodeName}...`);
        try {
            await renderNode(node.id, completed === targetNodes.length);
        } catch (err) {
            console.error(`Batch render error for node ${node.id}:`, err);
        }
    }
    runtimeLog(`Batch render finished: ${completed} node(s) processed`, 'common');
}

renderFlaggedBtn?.addEventListener('click', () => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    void batchRenderNodes(getFlaggedRenderNodes(graph), 'Flagged Nodes');
});

renderSelectedBtn?.addEventListener('click', () => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    void batchRenderNodes(getSelectedRenderNodes(graph), 'Selected Nodes');
});

renderMostParentBtn?.addEventListener('click', () => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    void batchRenderNodes(getMostParentRenderNodes(graph), 'Most Parent Nodes');
});

renderAllBtn?.addEventListener('click', () => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    void batchRenderNodes(getAllRenderNodes(graph), 'All Nodes');
});

window.addEventListener('toggle-properties-dock', (e: Event) => {
    const nodeId = (e as CustomEvent).detail?.nodeId;
    togglePropertiesDockMode(nodeId);
});

window.addEventListener('open-node-properties', (e: Event) => {
    const detail = (e as CustomEvent).detail;
    const nodeId = detail?.nodeId;
    if (nodeId == null) return;
    const graph = (window as any).editorGraph;
    const targetNode = graph?.getNodeById(nodeId);
    if (!targetNode) return;
    const canvas = (window as any).editorCanvas as LGraphCanvas;
    canvas?.selectNode?.(targetNode);
    openParamWindow(targetNode, { forceOpen: true });
    if (detail.startRandomMapping) {
        setTimeout(() => {
            window.dispatchEvent(new CustomEvent('start-random-mapping', { detail: { nodeId } }));
        }, 50);
    }
});

// Exclusive global Spacebar transport toggle (capture phase so sliders/buttons/selects/canvases never misfire).
function isSinTextEntryElement(el: Element | null): boolean {
    if (!el) return false;
    const htmlEl = el as HTMLElement;
    if (htmlEl.isContentEditable || htmlEl.classList?.contains('node-title-editor')) return true;
    const tag = htmlEl.tagName;
    if (tag === 'TEXTAREA') return true;
    if (tag === 'INPUT') {
        const type = String((htmlEl as HTMLInputElement).type || 'text').toLowerCase();
        return !['range', 'checkbox', 'radio', 'button', 'submit', 'reset', 'color', 'file'].includes(type);
    }
    return false;
}

function hasOpenSinModal(el: Element | null): boolean {
    return Boolean(document.querySelector('dialog[open]') || el?.closest?.('.dialog-modal, .sin-modal'));
}

window.addEventListener('keydown', (e: KeyboardEvent) => {
    if (e.code !== 'Space' && e.key !== ' ') return;
    if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    if (isSinTextEntryElement(document.activeElement) || hasOpenSinModal(document.activeElement)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    if (e.repeat) return;
    void toggleTransportPlayback();
}, { capture: true });

window.addEventListener('keyup', (e: KeyboardEvent) => {
    if (e.code !== 'Space' && e.key !== ' ') return;
    if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    if (isSinTextEntryElement(document.activeElement) || hasOpenSinModal(document.activeElement)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
}, { capture: true });

window.addEventListener('keydown', (e: KeyboardEvent) => {
    const activeEl = document.activeElement as HTMLElement | null;
    const isTyping = Boolean(activeEl && (
        activeEl.tagName === 'INPUT' ||
        activeEl.tagName === 'TEXTAREA' ||
        activeEl.isContentEditable ||
        activeEl.classList?.contains('node-title-editor')
    ));
    if (isTyping) {
        return;
    }
    if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        const keyLower = e.key.toLowerCase();
        if (keyLower === 'c' || keyLower === 'v') {
            const focusedSlot = (window as any).__sinFocusedSlot as { nodeId: number | null; slotIndex: number } | undefined;
            const inInspector = Boolean(activeEl?.closest?.('.td-param-container') || activeEl?.closest?.('.td-slot-strip'));
            if (focusedSlot || inInspector) {
                const graph = (window as any).editorGraph as LGraph | undefined;
                const targetNodeId = focusedSlot?.nodeId ?? activeParamNodeId;
                const targetNode = targetNodeId != null ? (graph?.getNodeById?.(targetNodeId) as any) : null;
                if (targetNode && typeof targetNode.copySlot === 'function' && typeof targetNode.pasteSlot === 'function') {
                    e.preventDefault();
                    e.stopPropagation();
                    if (keyLower === 'c') {
                        targetNode.copySlot(targetNode.activeSlotIndex);
                    } else {
                        targetNode.pasteSlot(targetNode.activeSlotIndex);
                    }
                    return;
                }
            }
        }
    }
    if (e.key === 'Escape' || e.code === 'Escape' || e.keyCode === 27) {
        const graphCanvas = (window as any).editorCanvas as LGraphCanvas | undefined;
        let changed = false;
        if (graphCanvas?.selected_nodes && Object.keys(graphCanvas.selected_nodes).length > 0) {
            graphCanvas.deselectAllNodes?.();
            changed = true;
        }
        if (selectedLinkIds.size > 0) {
            selectedLinkIds.clear();
            changed = true;
        }
        if (changed) {
            graphCanvas?.setDirty?.(true, true);
            e.preventDefault();
            e.stopPropagation();
            return;
        }
    }
    if ((e.code === 'Delete' || e.code === 'Backspace' || e.key === 'Delete' || e.key === 'Backspace' || e.keyCode === 46 || e.keyCode === 8) && !isTyping) {
        const graph = (window as any).editorGraph as LGraph | undefined;
        const nodes = ((graph as any)?._nodes || []) as any[];
        const nodeWithSelectedMod = nodes.find(n => n && n.selectedModifierBadge);
        if (nodeWithSelectedMod && typeof nodeWithSelectedMod.resetModifier === 'function') {
            e.preventDefault();
            e.stopPropagation();
            nodeWithSelectedMod.resetModifier(nodeWithSelectedMod.selectedModifierBadge);
            return;
        }
        const focusedSlot = (window as any).__sinFocusedSlot as { nodeId: number | null; slotIndex: number } | undefined;
        if (focusedSlot || activeEl?.closest?.('.td-slot-strip')) {
            const graph = (window as any).editorGraph as LGraph | undefined;
            const targetNodeId = focusedSlot?.nodeId ?? activeParamNodeId;
            const targetNode = targetNodeId != null ? (graph?.getNodeById?.(targetNodeId) as any) : null;
            if (targetNode && typeof targetNode.removeSlot === 'function' && typeof targetNode.getSlots === 'function' && targetNode.getSlots().length > 1) {
                e.preventDefault();
                e.stopPropagation();
                targetNode.removeSlot(targetNode.activeSlotIndex);
                window.dispatchEvent(new CustomEvent('node-properties-refreshed', { detail: { nodeId: targetNode.id } }));
                return;
            }
        }
        if (deleteSelectedCables()) {
            e.preventDefault();
            e.stopPropagation();
            return;
        }
    }
    if ((e.key === 's' || e.key === 'S') && (e.ctrlKey || e.metaKey) && !e.altKey) {
        e.preventDefault();
        void handleSaveWorkspace();
        return;
    }
    if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        const keyLower = e.key.toLowerCase();
        if (keyLower === 'z' && !e.shiftKey) {
            e.preventDefault();
            e.stopPropagation();
            performUndo();
            return;
        }
        if ((keyLower === 'z' && e.shiftKey) || (keyLower === 'y' && !e.shiftKey && e.ctrlKey)) {
            e.preventDefault();
            e.stopPropagation();
            performRedo();
            return;
        }
    }
    if ((e.key === 'o' || e.key === 'O') && (e.ctrlKey || e.metaKey) && !e.altKey) {
        e.preventDefault();
        openWorkspaceExplorer();
        return;
    }
    if ((e.key === 'l' || e.key === 'L') && !e.ctrlKey && !e.altKey && !e.metaKey) {
        e.preventDefault();
        toggleLibraryPanel('toggle');
    } else if ((e.key === 'p' || e.key === 'P') && !e.ctrlKey && !e.altKey && !e.metaKey) {
        e.preventDefault();
        togglePropertiesPanel();
    } else if (e.key === 'Tab' && !e.ctrlKey && !e.altKey && !e.metaKey && !e.shiftKey && !isTyping && !hasOpenSinModal(activeEl)) {
        e.preventDefault();
        setEditorViewMode(editorViewMode === 'graph' ? 'timeline' : 'graph');
    } else if ((e.key === 'f' || e.key === 'F') && !e.ctrlKey && !e.altKey && !e.metaKey && !isTyping && editorViewMode === 'timeline') {
        e.preventDefault();
        timelineViewInstance?.fitTimeline();
    }
}, true);

viewModeToggleBtn?.addEventListener('click', () => {
    setEditorViewMode(editorViewMode === 'timeline' ? 'graph' : 'timeline');
});

async function applyGlobalSeedChange(graph: LGraph) {
    if (!graph) return;
    syncGlobalSeedControlsUI(graph);
    const nodeId = activeRamPreviewNodeId ?? resolveMainPreviewNode(graph)?.id;

    if (dspInvalidateTimer) {
        clearTimeout(dspInvalidateTimer);
        dspInvalidateTimer = null;
    }
    pendingInvalidatedNodes.clear();
    pendingGlobalParamInvalidation = false;

    try {
        await fetch('/api/preview/invalidate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ node_ids: [] })
        }).catch(() => { });

        await withGraphEvaluationWindow(async () => {
            const libraryFiles = await syncGraphSampleMetadataFromLibrary(graph, true, nodeId ?? undefined);
            await resolveAssignedAssetFilters(graph, undefined as any, {
                kind: 'preview',
                globalPreview: false,
                globalFreeze: isGlobalFreezeActive,
                libraryFiles
            });
            await resolveAssignedRandomModifiers(graph, undefined as any, {
                kind: 'preview',
                globalPreview: false,
                globalFreeze: isGlobalFreezeActive
            });
            for (const node of (((graph as any)._nodes || []) as any[])) {
                if (!node?.properties) continue;
                const isPoolNode = node.type === 'Audio/AssetFilter' || node.properties.node_type === 'asset_filter';
                if (isPoolNode && node.properties.parentId != null) {
                    const ownerNode = graph.getNodeById(node.properties.parentId);
                    if (ownerNode) {
                        populateOwnerSlotsFromPool(node, ownerNode);
                    }
                }
            }
            for (const node of (((graph as any)._nodes || []) as any[])) {
                if (!node?.properties) continue;
                if (typeof node.evaluateAllFieldOperators === 'function') {
                    node.evaluateAllFieldOperators(0);
                }
                if (node.id != null) {
                    window.dispatchEvent(new CustomEvent('node-properties-refreshed', { detail: { nodeId: node.id } }));
                    const nodeKind = node.getNodeType?.() || node.properties?.node_type;
                    if (nodeKind === 'sample' || nodeKind === 'sequence') {
                        window.dispatchEvent(new CustomEvent('arrangement-source-changed', { detail: { nodeId: node.id } }));
                    }
                }
            }
        });
        for (const node of ((graph as any)._nodes || [])) {
            if (node) {
                (node as any).isInvalidated = true;
                (node as any).setDirtyCanvas?.(true, true);
            }
        }
        (window as any).editorCanvas?.setDirty?.(true, true);
        scheduleStageSave();

        if (nodeId != null) {
            await previewNode(nodeId, false, false, false);
        }
    } catch (err) {
        const isAbort = (err as any)?.name === 'AbortError' || String(err).toLowerCase().includes('abort');
        if (!isAbort) {
            console.error('Global seed change preview error:', err);
        }
    }
}

globalSeedInput?.addEventListener('change', () => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    setGlobalSeed(graph, Number(globalSeedInput.value));
    fieldOperatorOverlayState.notifyContextChanged();
    void applyGlobalSeedChange(graph).then(() => {
        recordEditorHistoryEdit({ label: `Global Seed → ${Number(globalSeedInput.value) || 0}`, category: 'global', coalesceKey: 'global:seed' }, graph);
    });
});

globalSeedLockBtn?.addEventListener('click', () => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    const nextLocked = !isGlobalSeedLocked(graph);
    setGlobalSeedLocked(graph, nextLocked);
    syncGlobalSeedControlsUI(graph);
    recordEditorHistoryEdit({ label: nextLocked ? 'Lock Global Seed' : 'Unlock Global Seed', category: 'global' }, graph);
    scheduleStageSave();
});

previewRecalculateBtn.addEventListener('click', async () => {
    if (previewRecalculateBtn.disabled) return;
    const graph = (window as any).editorGraph as LGraph;
    const nodeId = activeRamPreviewNodeId ?? resolveMainPreviewNode(graph)?.id;
    if (nodeId == null) return;

    // Evaluation can happen at any transport moment without stopping active playback.
    // It evaluates pools, patterns, and random modifiers in Stage 1, renders Stage 2 in
    // the background, and atomically swaps the new audio and manifest when ready.
    EngineSyncManager.getInstance().setState('global_refreshing');

    previewRecalculateBtn.disabled = true;
    previewRecalculateBtn.innerHTML = HEADER_REFRESH_ICON_SVG;

    if (dspInvalidateTimer) {
        clearTimeout(dspInvalidateTimer);
        dspInvalidateTimer = null;
    }
    pendingInvalidatedNodes.clear();
    pendingGlobalParamInvalidation = false;

    try {
        await fetch('/api/preview/invalidate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ node_ids: [] })
        }).catch(() => { });

        if (graph) {
            if (!(graph as any).extra) (graph as any).extra = {};
            if ((graph as any).extra.global_seed === undefined) {
                (graph as any).extra.global_seed = 0;
            }
            await withGraphEvaluationWindow(async () => {
                await syncGraphSampleMetadataFromLibrary(graph, true, nodeId);
                refreshArmedSeeds(graph, isGlobalFreezeActive, trackNodes);
            });
            syncGlobalSeedControlsUI(graph);
            for (const node of ((graph as any)._nodes || [])) {
                if (node) {
                    (node as any).isInvalidated = true;
                    (node as any).setDirtyCanvas?.(true, true);
                }
            }
            recordEditorHistoryEdit({ label: 'Refresh armed seeds & pools', category: 'global' }, graph);
            scheduleStageSave();
        }

        // Release refresh button immediately and run backend re-pack asynchronously so GUI never blocks!
        previewRecalculateBtn.disabled = false;
        void previewNode(nodeId, false, false, false).catch((err) => {
            const isAbort = (err as any)?.name === 'AbortError' || String(err).toLowerCase().includes('abort');
            if (!isAbort) console.error('Recalculate preview error:', err);
        });
    } catch (err) {
        const isAbort = (err as any)?.name === 'AbortError' || String(err).toLowerCase().includes('abort');
        if (!isAbort) {
            console.error('Recalculate preview error:', err);
        }
    } finally {
        previewRecalculateBtn.innerHTML = HEADER_REFRESH_ICON_SVG;
        previewRecalculateBtn.disabled = activeRamPreviewNodeId == null && resolveMainPreviewNode(graph) == null;
    }
});

let activeRamPreviewNodeId: number | null = null;
(window as any).activeRamPreviewNodeId = null;
let activeRamPreviewPayload: any = null;
let activeWorkspaceManifest: any = null;
(window as any).activeWorkspaceManifest = null;

export function getActiveWorkspaceManifest(): any {
    return activeWorkspaceManifest;
}

function clearActiveWorkspaceManifest(opts?: { keepPeaks?: boolean }) {
    if (sinRealtime.available && (sinRealtimeLoaded || sinRealtimePlaying)) {
        sinRealtime.setTransport({ playing: false, seekSec: 0 });
        sinRealtime.release();
    }
    if (sinRealtimeSeekBreathTimer !== null) {
        window.clearTimeout(sinRealtimeSeekBreathTimer);
        sinRealtimeSeekBreathTimer = null;
    }
    sinRealtimePendingSeekSec = null;
    sinRealtimeSeekHoldUntil = 0;
    sinRealtimeLoaded = false;
    (window as any).__sinRealtimeLoaded = false;
    sinRealtimeBusIds.clear();
    sinRealtimeChainSignatures.clear();
    sinRealtimeLastSentParams.clear();
    sinRealtimePlaying = false;
    sinRealtimeDurationSec = 0;
    sinRealtimeTargetMode = 'graph';
    activeWorkspaceManifest = null;
    (window as any).activeWorkspaceManifest = null;
    activeRamPreviewNodeId = null;
    (window as any).activeRamPreviewNodeId = null;
    activeRamPreviewPayload = null;
    (window as any).activeRamPreviewBuffer = null;
    (window as any).activeRealtimeMasterPeaks = undefined;
    (window as any).activeRealtimeMasterDuration = 0;
    globalAudioScheduler.reset();
    clearAudioBufferCache({ keepPeaks: opts?.keepPeaks ?? true });
    fetch('/api/preview/clear', { method: 'POST' }).catch(() => { });
    const graph = (window as any).editorGraph as LGraph;
    if (graph) {
        const nodes = (((graph as any)._nodes || []) as any[]);
        for (const node of nodes) {
            if (!node) continue;
            delete node.manifestStemUrl;
            delete node.manifestEvents;
            delete node.manifestStemBuffer;
            delete node.realtimePeaks;
            delete node.realtimePeaksDuration;
            delete node.realtimePeaksPostFx;
            node.setDirtyCanvas?.(true, true);
        }
        updateMainPreviewTarget(graph);
    }
    masterWaveform.clear('Ready to render');
    updatePlaybackControls();
    renderGlobalPathBar?.();
}

exportBtn.addEventListener('click', async () => {
    fileMenu.open = false;
    const graph = (window as any).editorGraph as LGraph | undefined;
    const exportNodeId = activeRamPreviewNodeId ?? resolveMainPreviewNode(graph)?.id ?? null;
    if (exportNodeId != null) {
        const keyName = `export_${exportNodeId}`;
        const payload = activeRamPreviewNodeId === exportNodeId && activeRamPreviewPayload
            ? activeRamPreviewPayload
            : (graph ? serializeNodeSubtree(graph, exportNodeId) : null);
        if (!payload) return;
        try {
            const res = await fetch(`/api/preview/export/${encodeURIComponent(keyName)}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await res.json();
            if (data.status === 'success' && data.file_url) {
                const downloadName = data.filename || `${keyName}.wav`;
                const a = document.createElement('a');
                a.href = data.file_url;
                a.download = downloadName;
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
            } else {
                alert("Export failed: " + (data.detail || 'Unknown error'));
            }
        } catch (err) {
            console.error(err);
            alert("Export failed");
        }
        return;
    }

    try {
        const listRes = await fetch('/api/renders/temp');
        const listData = await listRes.json();
        const latest = listData?.files?.[0];
        if (!latest?.filename) return;
        const res = await fetch('/api/renders/export', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filename: latest.filename })
        });
        const data = await res.json();
        if (data.status === 'success' && data.file_url) {
            const a = document.createElement('a');
            a.href = data.file_url;
            a.download = latest.filename;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
        } else {
            alert("Export failed: " + (data.detail || 'Unknown error'));
        }
    } catch (err) {
        console.error(err);
        alert("Export failed");
    }
});

// ------------------

LiteGraph.NODE_TITLE_HEIGHT = 44;
LiteGraph.NODE_TITLE_TEXT_Y = 27;
LiteGraph.NODE_SLOT_HEIGHT = 0;
LiteGraph.NODE_WIDGET_HEIGHT = 0;
LiteGraph.NODE_WIDTH = 200;
LiteGraph.NODE_MIN_WIDTH = 200;
LiteGraph.NODE_COLLAPSED_RADIUS = 0;
LiteGraph.NODE_COLLAPSED_WIDTH = 80;
LiteGraph.NODE_TEXT_SIZE = 13;
LiteGraph.NODE_SUBTEXT_SIZE = 0;
LiteGraph.NODE_DEFAULT_SHAPE = "box" as any;

let hoveredLink: any = null;
const selectedLinkIds: Set<number> = new Set();
(window as any).selectedLinkIds = selectedLinkIds;

export function deleteSelectedCables(graph?: LGraph): boolean {
    if (selectedLinkIds.size === 0) return false;
    const targetGraph = graph || ((window as any).editorGraph as LGraph) || ((window as any).editorCanvas?.graph as LGraph);
    if (!targetGraph) return false;

    const idsToDelete = Array.from(selectedLinkIds);
    selectedLinkIds.clear();
    hoveredLink = null;

    let removed = false;
    for (const linkId of idsToDelete) {
        const linksMap = targetGraph.links as Record<string | number, any> | undefined;
        const link = linksMap ? (linksMap[linkId] || linksMap[String(linkId)]) : null;
        if (link) {
            const branchOwner = targetGraph.getNodeById(link.__sinLeftPortBranchOwnerId);
            if (branchOwner?.properties?.left_port_branch_links) {
                delete branchOwner.properties.left_port_branch_links[String(linkId)];
            }
            const targetNode = targetGraph.getNodeById(link.target_id);
            if (targetNode) {
                targetNode.disconnectInput(link.target_slot);
            }
            const originNode = targetGraph.getNodeById(link.origin_id);
            if (originNode) {
                originNode.disconnectOutput(link.origin_slot);
            }
            targetGraph.removeLink(linkId);
            removed = true;
        } else {
            targetGraph.removeLink(linkId);
            removed = true;
        }
        if (linksMap) {
            delete linksMap[linkId];
            delete linksMap[String(linkId)];
        }
    }

    if (removed) {
        syncGraphHierarchy(targetGraph);
        updateGraphNodeCollapsing();
        window.dispatchEvent(new CustomEvent('graph-connections-changed'));
        (window as any).editorCanvas?.setDirty?.(true, true);
        recordEditorHistoryEdit({ label: 'Delete cables', category: 'topology' }, targetGraph);
        scheduleStageSave();
    }
    return true;
}
(window as any).deleteSelectedCables = deleteSelectedCables;

// Monkey-patch LGraphNode.prototype.connect to redirect connections to free slots
// Or dynamically allocate a new input slot if all existing slots are occupied.
const originalConnect = (LiteGraph as any).LGraphNode.prototype.connect;
(LiteGraph as any).LGraphNode.prototype.connect = function (slot: any, target_node: any, target_slot: any) {
    const sourceOutput = this.outputs?.[slot];
    const leftPortBranchInput = sourceOutput?.[LEFT_PORT_BRANCH_INPUT];
    let t_node = target_node;
    if (t_node && t_node.constructor === Number) {
        t_node = this.graph.getNodeById(t_node);
    }
    if (t_node && t_node.inputs) {
        let freeSlotIndex = -1;
        for (let i = 0; i < t_node.inputs.length; i++) {
            if (t_node.inputs[i].link == null) {
                freeSlotIndex = i;
                break;
            }
        }
        if (freeSlotIndex !== -1) {
            target_slot = freeSlotIndex;
        } else {
            // Allocate a new slot on the fly if all are occupied
            if (typeof t_node.addInput === 'function') {
                t_node.addInput("Input", "audio");
                target_slot = t_node.inputs.length - 1;
            }
        }
    }
    const link = originalConnect.call(this, slot, target_node, target_slot);
    if (Number.isInteger(leftPortBranchInput)) {
        delete sourceOutput[LEFT_PORT_BRANCH_INPUT];
        markLeftPortBranch(link, this, leftPortBranchInput);
    }
    return link;
};

(window as any).updateModifiersForParent = updateModifiersForParent;
(window as any).syncAllModifierPositions = syncAllModifierPositions;

// Keep canvas navigation and selection on desktop controls:
// left-drag on empty canvas pans, middle-drag pans anywhere (universal pan fallback),
// Shift+left-drag box-selects, Ctrl+click toggles/adds nodes, and all node borders/corners resize expanded panels.
// Spacebar is reserved exclusively for transport toggle, not canvas dragging.
const originalProcessKey = (LiteGraph as any).LGraphCanvas.prototype.processKey;
(LiteGraph as any).LGraphCanvas.prototype.processKey = function (e: KeyboardEvent) {
    if (e.keyCode === 32 || e.code === 'Space') {
        return;
    }
    if (e.key === 'Escape' || e.code === 'Escape' || e.keyCode === 27) {
        let changed = false;
        if (this.selected_nodes && Object.keys(this.selected_nodes).length > 0) {
            this.deselectAllNodes?.();
            changed = true;
        }
        if (selectedLinkIds.size > 0) {
            selectedLinkIds.clear();
            changed = true;
        }
        if (changed) {
            this.setDirty(true, true);
        }
        e.preventDefault();
        e.stopPropagation();
        return false;
    }
    if (e.keyCode === 46 || e.keyCode === 8 || e.code === 'Delete' || e.code === 'Backspace' || e.key === 'Delete' || e.key === 'Backspace') {
        const nodes = ((this.graph as any)?._nodes || []) as any[];
        const nodeWithSelectedMod = nodes.find(n => n && n.selectedModifierBadge);
        if (nodeWithSelectedMod && typeof nodeWithSelectedMod.resetModifier === 'function') {
            nodeWithSelectedMod.resetModifier(nodeWithSelectedMod.selectedModifierBadge);
            this.setDirty(true, true);
            e.preventDefault();
            e.stopPropagation();
            return false;
        }
        if (selectedLinkIds.size > 0) {
            deleteSelectedCables(this.graph);
            e.preventDefault();
            e.stopPropagation();
            return false;
        }
    }
    if ((e.key === 'f' || e.key === 'F') && !e.ctrlKey && !e.altKey && !e.metaKey) {
        const activeTag = (document.activeElement as HTMLElement)?.tagName;
        if (activeTag !== 'INPUT' && activeTag !== 'TEXTAREA' && activeTag !== 'SELECT') {
            frameCanvasSelectionOrGraph(this);
            e.preventDefault();
            e.stopPropagation();
            return false;
        }
    }
    return originalProcessKey ? originalProcessKey.apply(this, arguments) : undefined;
};

const originalDeleteSelectedNodes = (LiteGraph as any).LGraphCanvas.prototype.deleteSelectedNodes;
if (typeof originalDeleteSelectedNodes === 'function') {
    (LiteGraph as any).LGraphCanvas.prototype.deleteSelectedNodes = function () {
        const selectedCount = this.selected_nodes ? Object.keys(this.selected_nodes).length : 0;
        const graph = this.graph as LGraph | undefined;
        if (!graph || selectedCount === 0 || !stageReady || stageHydrating || snapshotController.isApplyingSnapshot() || historyManager.isApplying()) {
            return originalDeleteSelectedNodes.apply(this, arguments);
        }
        const selectedNames = Object.values(this.selected_nodes || {}).map((n: any) =>
            String(n?.properties?.node_name || n?.title || n?.type || 'Node')
        );
        const label = selectedNames.length === 1
            ? `Remove ${selectedNames[0]}`
            : `Remove ${selectedNames.length} nodes`;
        return withHistoryTransactionSync(
            { label, category: 'topology' },
            () => originalDeleteSelectedNodes.apply(this, arguments),
            graph
        );
    };
}

let lastMouseDownPos: [number, number] | null = null;
let lastMouseDownHitNode: any = null;
let lastMouseDownWasEmptyBackground = false;
let lastMouseDownMoved = false;
let dragSelectAdditive = false;

function clearLastMouseDownTracking() {
    lastMouseDownPos = null;
    lastMouseDownHitNode = null;
    lastMouseDownWasEmptyBackground = false;
    lastMouseDownMoved = false;
}

interface ActiveNodeResize {
    canvas: any;
    node: any;
    edge: ResizeEdge;
    startCanvasX: number;
    startCanvasY: number;
    startPosX: number;
    startPosY: number;
    startWidth: number;
    startHeight: number;
}

let activeNodeResize: ActiveNodeResize | null = null;

function handleWindowResizeMove(e: MouseEvent) {
    if (!activeNodeResize) return;
    applyActiveNodeResize(e);
}

function handleWindowResizeUp() {
    if (!activeNodeResize) return;
    finishActiveNodeResize();
}

function attachWindowResizeListeners() {
    window.addEventListener('pointermove', handleWindowResizeMove, true);
    window.addEventListener('mousemove', handleWindowResizeMove, true);
    window.addEventListener('pointerup', handleWindowResizeUp, true);
    window.addEventListener('mouseup', handleWindowResizeUp, true);
}

function detachWindowResizeListeners() {
    window.removeEventListener('pointermove', handleWindowResizeMove, true);
    window.removeEventListener('mousemove', handleWindowResizeMove, true);
    window.removeEventListener('pointerup', handleWindowResizeUp, true);
    window.removeEventListener('mouseup', handleWindowResizeUp, true);
}

function applyActiveNodeResize(e: MouseEvent) {
    if (!activeNodeResize) return;
    const { canvas, node, edge, startCanvasX, startCanvasY, startPosX, startPosY, startWidth, startHeight } = activeNodeResize;
    const pos = canvas.convertEventToCanvasOffset ? canvas.convertEventToCanvasOffset(e) : [e.clientX, e.clientY];
    const next = computeResizedNodeRect(
        { x: startPosX, y: startPosY, width: startWidth, height: startHeight },
        edge,
        pos[0] - startCanvasX,
        pos[1] - startCanvasY
    );

    node.pos[0] = next.x;
    node.pos[1] = next.y;
    if (typeof node.onResize === 'function') {
        node.onResize([next.width, next.height]);
    } else if (typeof node.setSize === 'function') {
        node.setSize([next.width, next.height]);
    }
    syncAllModifierPositions(canvas.graph);
    if (canvas.canvas) {
        canvas.canvas.style.cursor = getResizeCursor(edge);
    }
    canvas.dirty_canvas = true;
    canvas.dirty_bgcanvas = true;
    canvas.setDirty?.(true, true);
}

function finishActiveNodeResize() {
    if (!activeNodeResize) return;
    const { canvas, node } = activeNodeResize;
    activeNodeResize = null;
    detachWindowResizeListeners();

    canvas.resizing_node = null;
    canvas.graph?.afterChange?.(node);
    if (canvas.graph && canvas.ds?.scale != null) {
        if (syncNodesDistanceStage(canvas.graph, Number(canvas.ds.scale))) {
            syncNodeContextToolbar();
        }
    }
    if (canvas.canvas) {
        canvas.canvas.style.cursor = '';
    }
    canvas.setDirty?.(true, true);
}

let activeMiddlePan: { canvas: any; lastClientX: number; lastClientY: number } | null = null;

function handleWindowMiddlePanMove(e: MouseEvent) {
    if (!activeMiddlePan) return;
    applyActiveMiddlePan(e);
}

function handleWindowMiddlePanUp() {
    if (!activeMiddlePan) return;
    finishActiveMiddlePan();
}

function attachWindowMiddlePanListeners() {
    window.addEventListener('pointermove', handleWindowMiddlePanMove, true);
    window.addEventListener('mousemove', handleWindowMiddlePanMove, true);
    window.addEventListener('pointerup', handleWindowMiddlePanUp, true);
    window.addEventListener('mouseup', handleWindowMiddlePanUp, true);
    window.addEventListener('blur', handleWindowMiddlePanUp, true);
}

function detachWindowMiddlePanListeners() {
    window.removeEventListener('pointermove', handleWindowMiddlePanMove, true);
    window.removeEventListener('mousemove', handleWindowMiddlePanMove, true);
    window.removeEventListener('pointerup', handleWindowMiddlePanUp, true);
    window.removeEventListener('mouseup', handleWindowMiddlePanUp, true);
    window.removeEventListener('blur', handleWindowMiddlePanUp, true);
}

function startActiveMiddlePan(canvas: any, e: MouseEvent) {
    finishActiveMiddlePan();
    activeMiddlePan = {
        canvas,
        lastClientX: e.clientX,
        lastClientY: e.clientY
    };
    attachWindowMiddlePanListeners();
    if (canvas.canvas) {
        canvas.canvas.style.cursor = 'grabbing';
    }
}

function applyActiveMiddlePan(e: MouseEvent) {
    if (!activeMiddlePan) return;
    const { canvas, lastClientX, lastClientY } = activeMiddlePan;
    const dx = e.clientX - lastClientX;
    const dy = e.clientY - lastClientY;
    activeMiddlePan.lastClientX = e.clientX;
    activeMiddlePan.lastClientY = e.clientY;
    if (dx === 0 && dy === 0) return;
    if (canvas.ds?.offset) {
        const scale = canvas.ds.scale || 1;
        canvas.ds.offset[0] += dx / scale;
        canvas.ds.offset[1] += dy / scale;
    }
    if (canvas.canvas) {
        canvas.canvas.style.cursor = 'grabbing';
    }
    canvas.setDirty?.(true, true);
}

function finishActiveMiddlePan() {
    if (!activeMiddlePan) return;
    const { canvas } = activeMiddlePan;
    activeMiddlePan = null;
    detachWindowMiddlePanListeners();
    if (canvas.canvas) {
        canvas.canvas.style.cursor = '';
    }
    canvas.setDirty?.(true, true);
}

const originalProcessMouseDown = (LiteGraph as any).LGraphCanvas.prototype.processMouseDown;
(LiteGraph as any).LGraphCanvas.prototype.processMouseDown = function (e: MouseEvent) {
    if (e.button === 1) {
        clearLastMouseDownTracking();
        startActiveMiddlePan(this, e);
        e.preventDefault();
        e.stopPropagation();
        return false;
    }

    const previousAllowDragCanvas = this.allow_dragcanvas;
    const offset = this.convertEventToCanvasOffset ? this.convertEventToCanvasOffset(e) : [0, 0];
    const hitNode = this.getNodeOnPos ? this.getNodeOnPos(offset[0], offset[1], (this.graph as any)?._nodes, 0) : null;
    const boxSelect = e.button === 0 && e.shiftKey && !e.ctrlKey;
    const additiveSelect = e.button === 0 && e.ctrlKey && !e.shiftKey;
    const emptyCanvasDrag = e.button === 0 && !e.shiftKey && !e.ctrlKey && !hitNode && !this.connecting_node && !hoveredLink;

    lastMouseDownPos = [e.clientX, e.clientY];
    lastMouseDownHitNode = hitNode;
    lastMouseDownWasEmptyBackground = Boolean(emptyCanvasDrag);
    lastMouseDownMoved = false;
    (window as any).__sinFocusedSlot = null;

    // If clicking a node or background without shift/ctrl, deselect cables
    if (e.button === 0 && !e.shiftKey && !e.ctrlKey && !hoveredLink) {
        if (selectedLinkIds.size > 0) {
            selectedLinkIds.clear();
            this.setDirty(true, true);
        }
    }

    // Priority 1: Check action buttons and 8-way resize borders/corners on nodes.
    // Must be handled BEFORE LiteGraph's output slot hitbox detection
    // which otherwise intercepts clicks near (x=48, y=18) as cable connection gestures.
    if (e.button === 0 && !e.shiftKey && !e.ctrlKey && this.graph) {
        const zoomScale = this.ds?.scale || 1;
        const candidateNodes = (this.graph as any)._nodes || [];
        for (let i = candidateNodes.length - 1; i >= 0; i--) {
            const n = candidateNodes[i];
            if (!n || n.flags?.collapsed || (n.flags as any)?.hidden || isModifierNode(n)) continue;
            const isSelected = this.selected_nodes
                ? Boolean(this.selected_nodes[n.id] || this.selected_nodes[String(n.id)])
                : Boolean(n.is_selected);
            const isHovered = this.node_over === n;

            const localX = offset[0] - n.pos[0];
            const localY = offset[1] - n.pos[1];

            if (Array.isArray(n.buttons) && n.buttons.length > 0) {
                const activeButtons = typeof n.getVisibleCanvasButtons === 'function'
                    ? n.getVisibleCanvasButtons(isSelected, isHovered)
                    : (isSelected || !n.isVisualizationActive ? n.buttons : []);
                for (const btn of activeButtons) {
                    if (btn.checkHit(localX, localY, n)) {
                        clearLastMouseDownTracking();
                        console.log(`[CanvasButton] Clicked '${btn.label}' (${btn.tooltip || 'button'}) on node #${n.id}`);
                        btn.onClick(e);
                        this.dirty_canvas = true;
                        this.setDirty(true, true);
                        e.preventDefault();
                        e.stopPropagation();
                        return true;
                    }
                }
            }

            // Priority 1a: 8-way border & corner resize on resizable panel nodes
            const resizeEdge = detectNodeResizeEdge(n, localX, localY, zoomScale);
            if (resizeEdge) {
                clearLastMouseDownTracking();
                this.graph.beforeChange?.();
                this.resizing_node = n;
                activeNodeResize = {
                    canvas: this,
                    node: n,
                    edge: resizeEdge,
                    startCanvasX: offset[0],
                    startCanvasY: offset[1],
                    startPosX: Number(n.pos[0]) || 0,
                    startPosY: Number(n.pos[1]) || 0,
                    startWidth: Number(n.size?.[0]) || n.getExpandedPanelSize?.()[0] || BaseNode.visualPanelWidth,
                    startHeight: Number(n.size?.[1]) || n.getExpandedPanelSize?.()[1] || BaseNode.visualPanelHeight
                };
                attachWindowResizeListeners();
                if (this.canvas) this.canvas.style.cursor = getResizeCursor(resizeEdge);
                if (!isSelected) this.selectNode?.(n);
                this.dirty_canvas = true;
                this.setDirty(true, true);
                e.preventDefault();
                e.stopPropagation();
                return true;
            }
        }

        // Dragging an occupied input fans out from the node that owns the input.
        // LiteGraph normally disconnects that input before reconnecting it;
        // preserve the incoming link and start a fresh connection from the
        // parent's right-side output instead.
        const scale = this.ds?.scale || 1;
        const threshold = 10 / scale;
        const node = this.getNodeOnPos(offset[0], offset[1], (this.graph as any)._nodes, 0);
        if (node?.inputs) {
            for (let index = 0; index < node.inputs.length; index++) {
                const input = node.inputs[index];
                if (input?.link == null) continue;

                const port = node.getConnectionPos(true, index);
                if (Math.hypot(offset[0] - port[0], offset[1] - port[1]) > threshold) continue;

                const parentOutputSlot = 0;
                const parentOutput = node.outputs?.[parentOutputSlot];
                if (!parentOutput) {
                    // This port cannot fan out, but it must never unpatch by
                    // beginning LiteGraph's input-reconnect gesture.
                    clearLastMouseDownTracking();
                    e.preventDefault();
                    return true;
                }

                clearLastMouseDownTracking();
                this.connecting_node = node;
                this.connecting_output = parentOutput;
                this.connecting_output.slot_index = parentOutputSlot;
                this.connecting_input = null;
                this.connecting_slot = parentOutputSlot;
                parentOutput[LEFT_PORT_BRANCH_INPUT] = index;
                this.connecting_pos = node.getConnectionPos(true, index);
                this.dirty_bgcanvas = true;
                e.preventDefault();
                return true;
            }
        }
    }

    this.allow_dragcanvas = e.button === 0 && !boxSelect;
    if (boxSelect) {
        dragSelectAdditive = Boolean(e.ctrlKey);
        Object.defineProperty(e, "ctrlKey", { configurable: true, value: true });
    } else if (additiveSelect) {
        Object.defineProperty(e, "ctrlKey", { configurable: true, value: false });
        Object.defineProperty(e, "shiftKey", { configurable: true, value: true });
    }

    try {
        const res = originalProcessMouseDown.call(this, e);
        if (this.node_dragged && isModifierNode(this.node_dragged)) {
            this.node_dragged = null;
        }
        if (this.dragging_canvas && this.canvas) {
            this.canvas.style.cursor = 'grabbing';
        }
        return res;
    } finally {
        this.allow_dragcanvas = previousAllowDragCanvas;
        if (boxSelect || additiveSelect) delete (e as any).ctrlKey;
        if (additiveSelect) delete (e as any).shiftKey;
    }
};

const originalProcessMouseMove = (LiteGraph as any).LGraphCanvas.prototype.processMouseMove;
(LiteGraph as any).LGraphCanvas.prototype.processMouseMove = function (e: MouseEvent) {
    if (lastMouseDownPos && !lastMouseDownMoved) {
        if (Math.hypot(e.clientX - lastMouseDownPos[0], e.clientY - lastMouseDownPos[1]) >= 6) {
            lastMouseDownMoved = true;
        }
    }
    if (activeNodeResize && activeNodeResize.canvas === this) {
        applyActiveNodeResize(e);
        e.preventDefault();
        return false;
    }
    if (activeMiddlePan && activeMiddlePan.canvas === this) {
        applyActiveMiddlePan(e);
        e.preventDefault();
        return false;
    }
    if (this.node_dragged && isModifierNode(this.node_dragged)) {
        this.node_dragged = null;
    }
    const res = originalProcessMouseMove.call(this, e);
    if (this.node_dragged) {
        syncAllModifierPositions(this.graph);
    }
    if (this.dragging_canvas && this.canvas) {
        this.canvas.style.cursor = 'grabbing';
    } else if (!this.node_dragged && !this.connecting_node && !this.dragging_rectangle && this.graph && this.canvas) {
        const offset = this.convertEventToCanvasOffset ? this.convertEventToCanvasOffset(e) : null;
        if (offset) {
            const zoomScale = this.ds?.scale || 1;
            const candidateNodes = (this.graph as any)._nodes || [];
            for (let i = candidateNodes.length - 1; i >= 0; i--) {
                const n = candidateNodes[i];
                if (!n || n.flags?.collapsed || (n.flags as any)?.hidden || isModifierNode(n)) continue;
                const localX = offset[0] - n.pos[0];
                const localY = offset[1] - n.pos[1];
                const isSelected = this.selected_nodes
                    ? Boolean(this.selected_nodes[n.id] || this.selected_nodes[String(n.id)])
                    : Boolean(n.is_selected);
                const isHovered = this.node_over === n;
                const activeButtons = typeof n.getVisibleCanvasButtons === 'function'
                    ? n.getVisibleCanvasButtons(isSelected, isHovered)
                    : (isSelected || !n.isVisualizationActive ? n.buttons : []);
                if (Array.isArray(activeButtons) && activeButtons.some((btn: any) => btn.checkHit(localX, localY, n))) {
                    break;
                }
                const resizeEdge = detectNodeResizeEdge(n, localX, localY, zoomScale);
                if (resizeEdge) {
                    this.canvas.style.cursor = getResizeCursor(resizeEdge);
                    break;
                }
            }
        }
    }
    return res;
};

// Sync distance stages BEFORE drawBackCanvas/drawFrontCanvas so cables and nodes update in lockstep
const originalDraw = (LiteGraph as any).LGraphCanvas.prototype.draw;
(LiteGraph as any).LGraphCanvas.prototype.draw = function () {
    if (this.graph && this.ds?.scale != null) {
        if (syncNodesDistanceStage(this.graph, Number(this.ds.scale), this.resizing_node)) {
            this.dirty_bgcanvas = true;
            this.dirty_canvas = true;
            syncNodeContextToolbar();
        }
    }
    return originalDraw ? originalDraw.apply(this, arguments) : undefined;
};

// Render monochrome slim selection rectangle and highlight nodes inside it while dragging
const originalDrawFrontCanvas = (LiteGraph as any).LGraphCanvas.prototype.drawFrontCanvas;
(LiteGraph as any).LGraphCanvas.prototype.drawFrontCanvas = function () {
    if (this.graph && this.ds?.scale != null) {
        if (syncNodesDistanceStage(this.graph, Number(this.ds.scale), this.resizing_node)) {
            this.dirty_bgcanvas = true;
            if (this.bgcanvas && this.bgcanvas !== this.canvas && typeof this.drawBackCanvas === 'function') {
                this.drawBackCanvas();
            }
            syncNodeContextToolbar();
        }
    }
    if (this.node_dragged) {
        this.dirty_bgcanvas = true;
    }
    const rect = this.dragging_rectangle;
    let normRx = 0;
    let normRy = 0;
    let normRw = 0;
    let normRh = 0;
    if (rect) {
        normRx = rect[2] < 0 ? rect[0] + rect[2] : rect[0];
        normRy = rect[3] < 0 ? rect[1] + rect[3] : rect[1];
        normRw = Math.abs(rect[2]);
        normRh = Math.abs(rect[3]);
        const previewIds = collectNodesInSelectionRect(((this.graph as any)?._nodes || []) as any[], normRx, normRy, normRw, normRh);
        (this as any).__sinDragSelectPreview = { ids: previewIds, additive: dragSelectAdditive };
        this.dragging_rectangle = null;
    } else {
        (this as any).__sinDragSelectPreview = null;
    }
    let res: any;
    try {
        res = originalDrawFrontCanvas ? originalDrawFrontCanvas.apply(this, arguments) : undefined;
    } finally {
        (this as any).__sinDragSelectPreview = null;
    }
    if (rect) {
        this.dragging_rectangle = rect;
        const ctx = this.ctx || this.canvas?.getContext?.('2d');
        if (ctx && this.ds) {
            ctx.save();
            this.ds.toCanvasContext(ctx);

            ctx.fillStyle = 'rgba(0, 0, 0, 0.04)';
            ctx.fillRect(normRx, normRy, normRw, normRh);
            ctx.strokeStyle = 'rgba(0, 0, 0, 0.42)';
            ctx.lineWidth = 1 / this.ds.scale;
            ctx.setLineDash([]);
            ctx.strokeRect(normRx, normRy, normRw, normRh);
            ctx.restore();
        }
    }
    return res;
};

const originalProcessNodeSelected = (LiteGraph as any).LGraphCanvas.prototype.processNodeSelected;
(LiteGraph as any).LGraphCanvas.prototype.processNodeSelected = function (node: any, e: MouseEvent) {
    const keepGroup = node?.is_selected
        && Object.keys(this.selected_nodes || {}).length > 1
        && !e.shiftKey
        && !e.ctrlKey;
    if (!keepGroup) return originalProcessNodeSelected.call(this, node, e);
    this.onNodeSelected?.(node);
};

// Monkey-patch LGraphCanvas.prototype.processMouseUp for Cable to Nothing node selector
const originalProcessMouseUp = (LiteGraph as any).LGraphCanvas.prototype.processMouseUp;
(LiteGraph as any).LGraphCanvas.prototype.processMouseUp = function (e: MouseEvent) {
    if (e.button === 1 || (activeMiddlePan && activeMiddlePan.canvas === this)) {
        finishActiveMiddlePan();
        e.preventDefault();
        e.stopPropagation();
        return false;
    }
    if (activeNodeResize && activeNodeResize.canvas === this) {
        finishActiveNodeResize();
        e.preventDefault();
        e.stopPropagation();
        return false;
    }

    const connectingNode = this.connecting_node;
    const connectingOutput = (this as any).connecting_output;
    const connectingInput = (this as any).connecting_input;
    const connectingSlotObj = (this as any).connecting_slot;
    const nodeOver = this.node_over;
    const leftPortBranchInput = connectingOutput?.[LEFT_PORT_BRANCH_INPUT];

    const mouseDownPos = lastMouseDownPos;
    const mouseDownHitNode = lastMouseDownHitNode;
    const wasEmptyBg = lastMouseDownWasEmptyBackground;
    const wasMouseMoved = lastMouseDownMoved;
    clearLastMouseDownTracking();
    const isLeftButton = e.button === 0;
    const isSimpleClick = Boolean(mouseDownPos && !wasMouseMoved && Math.hypot(e.clientX - mouseDownPos[0], e.clientY - mouseDownPos[1]) < 6);

    const draggingRectW = this.dragging_rectangle ? Math.abs(this.dragging_rectangle[2]) : 0;
    const draggingRectH = this.dragging_rectangle ? Math.abs(this.dragging_rectangle[3]) : 0;
    const wasResizingNode = this.resizing_node;
    const wasDraggingCanvas = Boolean(this.dragging_canvas);
    const isBoxSelectRelease = Boolean(this.dragging_rectangle);

    const suppressPanDeselect = isLeftButton && !isSimpleClick && !isBoxSelectRelease;
    const originalDeselectAll = this.deselectAllNodes;
    if (suppressPanDeselect && typeof originalDeselectAll === 'function') {
        this.deselectAllNodes = () => { };
    }
    const replaceBoxSelect = isBoxSelectRelease && !e.ctrlKey;
    if (replaceBoxSelect) {
        Object.defineProperty(e, "shiftKey", { configurable: true, value: false });
    }

    let res: any;
    try {
        res = originalProcessMouseUp.call(this, e);
    } finally {
        dragSelectAdditive = false;
        if (suppressPanDeselect) {
            this.deselectAllNodes = originalDeselectAll;
        }
        if (replaceBoxSelect) {
            delete (e as any).shiftKey;
        }
    }

    if (wasDraggingCanvas && this.canvas) {
        this.canvas.style.cursor = '';
    }

    if (wasResizingNode && this.graph && this.ds?.scale != null) {
        if (syncNodesDistanceStage(this.graph, Number(this.ds.scale))) {
            syncNodeContextToolbar();
        }
        this.setDirty(true, true);
    }

    if (isLeftButton && isBoxSelectRelease) {
        if (draggingRectW > 6 || draggingRectH > 6) {
            const visibleSelected: any[] = [];
            for (const n of Object.values(this.selected_nodes || {}) as any[]) {
                if (n && !(n.flags as any)?.hidden && !isModifierNode(n)) {
                    visibleSelected.push(n);
                }
            }
            if (visibleSelected.length === 0) {
                this.deselectAllNodes?.();
            } else if (visibleSelected.length !== Object.keys(this.selected_nodes || {}).length) {
                this.selectNodes?.(visibleSelected, false);
            }
            if (selectedLinkIds.size > 0) {
                selectedLinkIds.clear();
            }
            syncNodeContextToolbar();
            this.setDirty(true, true);
        }
    } else if (isLeftButton && !e.shiftKey && !e.ctrlKey && !connectingNode) {
        if (wasEmptyBg && isSimpleClick) {
            // Clicked on empty canvas background without panning -> deselect everything
            this.deselectAllNodes?.();
            if (selectedLinkIds.size > 0) {
                selectedLinkIds.clear();
            }
            const allNodes = ((this.graph as any)?._nodes || []) as any[];
            for (const n of allNodes) {
                if (n && n.selectedModifierBadge) {
                    n.selectedModifierBadge = null;
                    n.setDirtyCanvas?.(true, true);
                }
            }
            if (dockedPropertyPanels().length > 0) {
                (window as any)._currentlySelectedNode = null;
                openTrackParamWindow();
            }
            this.setDirty(true, true);
        } else if (isSimpleClick && mouseDownHitNode) {
            // Clicked on a node without drag -> ensure ONLY this node is selected
            if (Object.keys(this.selected_nodes || {}).length > 1 || !this.selected_nodes?.[mouseDownHitNode.id]) {
                this.selectNodes([mouseDownHitNode], false);
                this.setDirty(true, true);
                this.onNodeSelected?.(mouseDownHitNode);
            }
            if (selectedLinkIds.size > 0) {
                selectedLinkIds.clear();
                this.setDirty(true, true);
            }
        }
    }

    // A normal connection consumes the temporary marker in `connect`. For the
    // empty-canvas node picker, retain the intent locally until its callback.
    if (Number.isInteger(leftPortBranchInput)) {
        delete connectingOutput[LEFT_PORT_BRANCH_INPUT];
    }

    // If dragging a connection wire and released over empty space (no node_over)
    if (connectingNode && !nodeOver) {
        const offset = this.convertEventToCanvasOffset(e);
        const canvasPos: [number, number] = [offset[0], offset[1]];
        const clientX = e.clientX;
        const clientY = e.clientY;

        let isOutput = true;
        let slotIndex = 0;

        if (connectingInput != null) {
            isOutput = false;
            if (connectingNode.inputs) {
                const idx = connectingNode.inputs.indexOf(connectingInput);
                if (idx !== -1) slotIndex = idx;
            }
        } else if (connectingOutput != null) {
            isOutput = true;
            if (connectingNode.outputs) {
                const idx = connectingNode.outputs.indexOf(connectingOutput);
                if (idx !== -1) slotIndex = idx;
            }
        } else if (typeof connectingSlotObj === 'number') {
            slotIndex = connectingSlotObj;
            if (connectingNode.inputs && connectingNode.inputs[slotIndex] === connectingSlotObj) {
                isOutput = false;
            }
        }

        popupMenu.show(clientX, clientY, (nodeType) => {
            const newNode = addRootNode(nodeType, canvasPos);
            if (newNode && connectingNode) {
                if (isOutput && Number.isInteger(leftPortBranchInput)) {
                    // A left-port branch creates a child of the clicked node:
                    // child right output -> original node input. The custom
                    // cable renderer keeps the visual cable left-to-right.
                    const link = newNode.connect(0, connectingNode, 0);
                    markLeftPortBranch(link, connectingNode, leftPortBranchInput);
                } else if (isOutput) {
                    const link = connectingNode.connect(slotIndex, newNode, 0);
                    if (Number.isInteger(leftPortBranchInput)) {
                        markLeftPortBranch(link, connectingNode, leftPortBranchInput);
                    }
                } else {
                    newNode.connect(0, connectingNode, slotIndex);
                }
                if (this.graph) {
                    syncGraphHierarchy(this.graph);
                    updateGraphNodeCollapsing();
                }
                this.setDirty(true, true);
            }
        });
    }

    return res;
};

// Monkey-patch LGraphCanvas.prototype.drawNode to delegate to node's drawCanvas method
(LiteGraph as any).LGraphCanvas.prototype.drawNode = function (node: any, ctx: CanvasRenderingContext2D) {
    if (!node || node.flags?.hidden || (node as any).collapsedDotMode) {
        return;
    }

    if (typeof node.drawCanvas === 'function') {
        node.drawCanvas(ctx, this);
    }
};

// Monkey-patch LGraphCanvas.prototype.getNodeOnPos for square node & action button hit testing
(LiteGraph as any).LGraphCanvas.prototype.getNodeOnPos = function (x: number, y: number, nodes_list: any[], margin: number) {
    const targetList = nodes_list || (this.graph ? (this.graph as any)._nodes : null);
    if (!targetList) return null;

    margin = margin || 0;

    for (let i = targetList.length - 1; i >= 0; i--) {
        const n = targetList[i];
        if (!n || n.flags?.hidden || isModifierNode(n)) continue;

        if ((n as any).collapsedDotMode) {
            const dotX = n.pos[0] + (n.size?.[0] || 44) * 0.5;
            const dotY = n.pos[1] + 10;
            const dist = Math.hypot(x - dotX, y - dotY);
            if (dist <= 16) {
                return n;
            }
            continue;
        }

        if (typeof n.isPointInside === 'function' && n.isPointInside(x, y, margin)) {
            return n;
        }
    }

    return null;
};

// Custom renderLink override:
// 1. Keeps route signal color and shows selection halo when selected
// 2. Removes center anchor dots
// 3. Renders full unbroken straight lines from Point A to Point B without input/output stub breaks
// 4. Highlights cable smoothly when hovered without automatic cutting
(LiteGraph as any).LGraphCanvas.prototype.renderLink = function (
    ctx: CanvasRenderingContext2D,
    a: [number, number],
    b: [number, number],
    link: any,
    _skip_border?: boolean,
    _flow?: boolean,
    color?: string
) {
    if (link) {
        this.visible_links.push(link);
    }

    const isHovered = hoveredLink && link && link.id === hoveredLink.id;
    const isSelected = link && selectedLinkIds.has(link.id);
    const baseColor = color || (link && link.color) || "#94a3b8";

    ctx.save();
    const baseWidth = this.connections_width || 2;
    const endpoints = getLinkEndpoints(this.graph, link, a, b);
    const { cp1, cp2 } = getLinkControlPoints(endpoints.origin, endpoints.target);

    if (isSelected) {
        // High-visibility selection halo
        ctx.lineWidth = baseWidth + 3.5;
        ctx.strokeStyle = "rgba(2, 132, 199, 0.45)";
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.beginPath();
        ctx.moveTo(endpoints.origin[0], endpoints.origin[1]);
        ctx.bezierCurveTo(cp1[0], cp1[1], cp2[0], cp2[1], endpoints.target[0], endpoints.target[1]);
        ctx.stroke();

        ctx.lineWidth = baseWidth + 1;
        ctx.strokeStyle = "#0284c7";
    } else if (isHovered) {
        ctx.lineWidth = baseWidth + 1.5;
        ctx.strokeStyle = baseColor;
    } else {
        ctx.lineWidth = baseWidth;
        ctx.strokeStyle = baseColor;
    }

    ctx.fillStyle = ctx.strokeStyle;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";

    // Smooth horizontal S-curve Bezier cable
    ctx.beginPath();
    ctx.moveTo(endpoints.origin[0], endpoints.origin[1]);
    ctx.bezierCurveTo(cp1[0], cp1[1], cp2[0], cp2[1], endpoints.target[0], endpoints.target[1]);
    ctx.stroke();

    ctx.restore();
};

// Direct linear connections (Single straight line A -> B without turns)
LiteGraph.LINEAR_LINK = 1;
LiteGraph.LINK_COLOR = "#94a3b8"; // Light slate
LiteGraph.CONNECTING_LINK_COLOR = "#94a3b8";
LiteGraph.EVENT_LINK_COLOR = "#94a3b8";
LiteGraph.NODE_TEXT_COLOR = "#ffffff";
LiteGraph.NODE_TITLE_COLOR = "#ffffff";
LiteGraph.NODE_TITLE_HEIGHT = 0;

export interface TrackNodeData {
    id: number;
    type: "track" | "sample" | "sequence" | "item_pool" | "sample_pool" | "arrangement" | "null" | "preamp_denoise" | "voice_isolator" | "modulator" | "asset_filter" | "random" | "disabled";
    name: string;
    filepath: string;
    repeat?: boolean;
    warp?: boolean;
    sample_type?: string;
    original_bpm: number | null;
    target_bpm?: number | 'global';
    key?: string;
    start_beat: number;
    bpm?: number | 'global';
    mix_mode: string;
    crop_start?: number;
    crop_end?: number;
    transpose?: number;
    cents?: number;
    stretch_mode?: string;
    stretch_factor?: number;
    stretch_algorithm?: string;
    sequence?: number[];
    step_parameters?: Array<{
        offset: number;
        velocity: number;
        probability: number;
        subdivision_enabled: boolean;
        subdivisions: number;
    }>;
    step_length?: number;
    play_mode?: string;
    release?: number;
    fade_ms?: number;
    total_bars?: number | 'global';
    section_points?: number[];
    section_probability?: number[];
    section_quant?: string[];
    section_quant_anchor?: string[];
    duration_seconds?: number;
    selected_items?: any[];
    playbackMode?: string;
    seed?: number;
    seed_mode?: string;
    refresh_mode?: string;
    chain?: any[];
    modulators?: number[];
    asset_modifier_id?: number;
    parentId: number | null;
    children: number[];
}

interface LibraryDragItem {
    id?: number | string;
    itemType?: string;
    filepath: string;
    name?: string;
    key?: string | null;
    bpm?: number | null;
    duration_seconds?: number | null;
    stems?: any[];
    is_valid_length?: boolean;
    length_variance?: number;
    is_external?: boolean;
    is_inline?: boolean;
    source?: 'gaia' | 'external' | 'inline';
    sequence?: number[];
    step_parameters?: Array<Record<string, any>>;
}

function isMidiLibraryItem(item: LibraryDragItem): boolean {
    const filepath = (item.filepath || "").toLowerCase();
    return item.itemType === "midi" || filepath.endsWith(".mid") || filepath.endsWith(".midi");
}

function isSavedSequenceLibraryItem(item: LibraryDragItem): boolean {
    const filepath = (item.filepath || "").toLowerCase();
    return item.itemType === "sequence" || filepath.endsWith(".seq");
}

function isSequenceSourceLibraryItem(item: LibraryDragItem): boolean {
    return isInlinePoolItem(item) || isMidiLibraryItem(item) || isSavedSequenceLibraryItem(item);
}

function getLibraryDragItems(payload: any): LibraryDragItem[] {
    const rawItems = payload?.type === "library-items" && Array.isArray(payload.items)
        ? payload.items
        : payload?.type === "library-item" ? [payload] : [];

    return rawItems.filter((item: any) =>
        item && ((typeof item.filepath === "string" && item.filepath.length > 0) || isInlinePoolItem(item))
    );
}

export function extractMetadataFromPath(filepath: string): { bpm: number | null; key: string | null } {
    if (!filepath) return { bpm: null, key: null };
    const cleanText = filepath.replace(/[/_\\-]/g, ' ');

    const bpmMatch = cleanText.match(/(?<!\d)(\d{2,3})\s*bpm\b/i);
    const bpm = bpmMatch ? parseInt(bpmMatch[1], 10) : null;

    let key: string | null = null;
    const camelotMatch = cleanText.match(/\b(1[0-2]|[1-9])[ab]\b/i);
    if (camelotMatch) {
        key = camelotMatch[0].toUpperCase();
    } else {
        const standardMatch = cleanText.match(/\b([a-g][#b]?\s*(?:min|maj|minor|major|m(?![ix])))\b/i);
        if (standardMatch) {
            const raw = standardMatch[0].trim();
            key = raw.charAt(0).toUpperCase() + raw.slice(1).toLowerCase();
        }
    }
    return { bpm, key };
}

const trackNodes = new Map<number, TrackNodeData>();
(window as any).trackNodes = trackNodes;
(window as any).fetchLibrary = fetchLibrary;
(window as any).resolveLibraryAssets = resolveLibraryAssets;
(window as any).fetchGaiaPlaylistDetail = fetchGaiaPlaylistDetail;
(window as any).runtimeLog = runtimeLog;
(window as any).findLibraryFile = findLibraryFile;
(window as any).findLibraryFileById = findLibraryFileById;
(window as any).findLibraryFileForPoolLocator = findLibraryFileForPoolLocator;

type MainPreviewState = { node_id: number | null; mode: 'auto' | 'manual' };

function getMainPreviewState(graph: LGraph): MainPreviewState {
    const graphWithExtra = graph as any;
    if (!graphWithExtra.extra) graphWithExtra.extra = {};
    const saved = graphWithExtra.extra.main_preview;
    if (!saved || (saved.mode !== 'auto' && saved.mode !== 'manual')) {
        graphWithExtra.extra.main_preview = { node_id: null, mode: 'auto' } satisfies MainPreviewState;
    }
    return graphWithExtra.extra.main_preview;
}

function canBeMainPreview(node: any): boolean {
    return Boolean(node)
        && !isGhostNode(node)
        && (typeof node.canBeMainPreview !== 'function' || node.canBeMainPreview());
}

function resolveMainPreviewNode(graph?: LGraph): any | null {
    if (!graph) return null;
    const state = getMainPreviewState(graph);
    let current = state.node_id != null ? graph.getNodeById(state.node_id) : null;

    if (state.mode === 'manual') {
        if (canBeMainPreview(current)) return current;
        state.mode = 'auto';
        state.node_id = null;
        current = null;
    }

    // Keep the first automatic root stable. When it is connected upward, follow
    // that new parent chain to the graph output before considering another root.
    if (canBeMainPreview(current)) {
        const visited = new Set<number>();
        while (current && !visited.has(current.id)) {
            visited.add(current.id);
            const parentId = trackNodes.get(current.id)?.parentId;
            if (parentId == null) break;
            const parent = graph.getNodeById(parentId);
            if (!canBeMainPreview(parent)) break;
            current = parent;
        }
        if (current && trackNodes.get(current.id)?.parentId == null) {
            state.node_id = current.id;
            return current;
        }
    }

    const nodes = (((graph as any)._nodes || []) as any[]);
    const masterRoleNode = nodes.find(node =>
        canBeMainPreview(node) && (node.properties?.role === 'master' || node.properties?.is_main_preview)
    );
    if (masterRoleNode) {
        state.node_id = masterRoleNode.id;
        return masterRoleNode;
    }

    const trackRoot = nodes.find(node =>
        canBeMainPreview(node)
        && ((node as any).getNodeType?.() === 'track' || node.properties?.node_type === 'track')
        && trackNodes.get(node.id)?.parentId == null
    );
    if (trackRoot) {
        state.node_id = trackRoot.id;
        return trackRoot;
    }

    const firstRoot = nodes.find(node =>
        canBeMainPreview(node) && trackNodes.get(node.id)?.parentId == null
    ) || null;
    state.node_id = firstRoot?.id ?? null;
    return firstRoot;
}

function updateMainPreviewTarget(graph?: LGraph): any | null {
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    if (!targetGraph) return null;
    const target = resolveMainPreviewNode(targetGraph);
    for (const node of (((targetGraph as any)._nodes || []) as any[])) {
        if (!node?.properties) continue;
        node.properties.is_main_preview = node.id === target?.id;
        node.setDirtyCanvas?.(true, true);
    }
    const hasPreviewTarget = Boolean(target || activeRamPreviewNodeId != null);
    previewRecalculateBtn.disabled = !hasPreviewTarget;
    masterPlayBtn.disabled = !hasPreviewTarget;
    masterStopBtn.disabled = !hasPreviewTarget;
    masterLoopBtn.disabled = !hasPreviewTarget;
    updatePlaybackControls();
    renderGlobalPathBar?.();
    return target;
}

(window as any).isMainPreviewNode = (nodeId: number) => {
    const graph = (window as any).editorGraph as LGraph;
    return resolveMainPreviewNode(graph)?.id === nodeId;
};
(window as any).isManualMainPreviewNode = (nodeId: number) => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return false;
    const state = getMainPreviewState(graph);
    return state.mode === 'manual' && state.node_id === nodeId;
};

window.addEventListener('set-main-preview-node', (event: Event) => {
    const nodeId = (event as CustomEvent).detail?.nodeId;
    const graph = (window as any).editorGraph as LGraph;
    const node = nodeId != null ? graph?.getNodeById(nodeId) : null;
    if (!graph || !canBeMainPreview(node)) return;
    const state = getMainPreviewState(graph);
    if (state.mode === 'manual' && state.node_id === nodeId) {
        state.mode = 'auto';
        state.node_id = null;
    } else {
        state.mode = 'manual';
        state.node_id = nodeId;
    }
    updateMainPreviewTarget(graph);
    (window as any).editorCanvas?.setDirty?.(true, true);
});

window.addEventListener('node-property-changed', (event: Event) => {
    const { nodeId, key, value } = (event as CustomEvent).detail || {};
    const data = trackNodes.get(nodeId);
    if (!data || typeof key !== 'string') return;
    if (key === 'node_name' || key === 'name') data.name = String(value);
    else (data as any)[key] = value;

    // BPM is inherited through the graph hierarchy, so a property edit must
    // re-run the same propagation pass used after connection changes.
    if (key === 'bpm' || key === 'target_bpm' || key === 'total_bars') {
        syncGraphHierarchy();
    }
    if (key === 'total_bars') {
        window.dispatchEvent(new CustomEvent('arrangement-length-changed', {
            detail: { nodeId }
        }));
    }
});

let activeParamNodeId: number | null = null;
function setActiveParamNodeId(id: number | null) {
    activeParamNodeId = id;
    (window as any).activeParamNodeId = id;
    if ((window as any).editorCanvas) {
        (window as any).editorCanvas.setDirty(true, true);
    }
}
(window as any).setActiveParamNodeId = setActiveParamNodeId;

function closeAllParamWindows(exceptNodeId?: number) {
    const dv = (window as any).dockview;
    if (!dv) return;
    const panels = dv.panels || [];
    for (const p of panels) {
        if (p.id && p.id.startsWith('properties_')) {
            const idNum = parseInt(p.id.replace('properties_', ''), 10);
            if (exceptNodeId == null || idNum !== exceptNodeId) {
                p.api.close();
            }
        }
    }
}

function syncBpmInheritance(graph?: LGraph) {
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    if (!targetGraph) return;

    // Tracks own a scope setting. Resolve it first without replacing the
    // persisted "global" choice in `properties.bpm`.
    for (const [nodeId, data] of trackNodes.entries()) {
        if (data.type !== 'track') continue;
        const node = targetGraph.getNodeById(nodeId);
        const configured = node?.properties?.bpm ?? data.bpm ?? 'global';
        const numeric = configured === 'global' ? globalParameters.bpm : Number(configured);
        const resolved = Number.isFinite(numeric) ? Number(numeric) : globalParameters.bpm;
        data.bpm = configured;
        data.target_bpm = resolved;
        if (node?.properties) node.properties.target_bpm = resolved;
    }

    let changed = true;
    let iterations = 0;
    while (changed && iterations < 10) {
        changed = false;
        iterations++;
        for (const [nodeId, data] of trackNodes.entries()) {
            if (data.type === 'track') continue;
            const nodeObj = targetGraph.getNodeById(nodeId);

            let parentTargetBpm = globalParameters.bpm;
            if (data.parentId != null) {
                const parentData = trackNodes.get(data.parentId);
                const parentNodeObj = targetGraph.getNodeById(data.parentId);
                parentTargetBpm = parentData?.target_bpm ?? parentData?.bpm ?? parentNodeObj?.properties?.target_bpm ?? parentNodeObj?.properties?.bpm ?? globalParameters.bpm;
            }

            const configuredTarget = nodeObj?.properties?.target_bpm ?? data.target_bpm;
            const configuredBpm = nodeObj?.properties?.bpm ?? data.bpm;
            const alwaysInheritsBpm = data.type === 'sequence' || data.type === 'arrangement';
            const isGlobal = alwaysInheritsBpm
                || configuredTarget === 'global'
                || (configuredTarget == null && (configuredBpm === 'global' || configuredBpm == null));

            const resolvedBpm = isGlobal
                ? parentTargetBpm
                : (Number(configuredTarget) || Number(configuredBpm) || parentTargetBpm);

            if (data.target_bpm !== resolvedBpm) {
                data.target_bpm = resolvedBpm;
                changed = true;
            }
            if (isGlobal) {
                if (data.bpm !== 'global') {
                    data.bpm = 'global';
                    changed = true;
                }
                if (nodeObj?.properties && (alwaysInheritsBpm || nodeObj.properties.target_bpm === undefined || nodeObj.properties.target_bpm === null)) {
                    nodeObj.properties.target_bpm = 'global';
                    if (alwaysInheritsBpm) nodeObj.properties.bpm = 'global';
                }
            } else {
                if (data.bpm !== resolvedBpm) {
                    data.bpm = resolvedBpm;
                    changed = true;
                }
                if (nodeObj?.properties && nodeObj.properties.target_bpm !== resolvedBpm) {
                    nodeObj.properties.target_bpm = resolvedBpm;
                }
            }
        }
    }
}

(window as any).syncBpmInheritance = () => syncBpmInheritance();

function syncLengthInheritance(graph?: LGraph) {
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    if (!targetGraph) return;

    for (const [nodeId, data] of trackNodes.entries()) {
        if (data.parentId == null) continue;
        const isSampleRepeat = data.type === 'sample' && (data.repeat !== undefined ? Boolean(data.repeat) : data.sample_type === 'loop');
        if (data.type !== 'arrangement' && data.type !== 'sequence' && !isSampleRepeat) {
            continue;
        }

        const parentData = trackNodes.get(data.parentId);
        const parentNode = targetGraph.getNodeById(data.parentId);
        const parentSetting = parentNode?.properties?.total_bars ?? parentData?.total_bars;
        if (parentSetting === 'auto' || parentSetting === 'free') continue;
        const parentBars = (parentSetting === 'global' || parentSetting == null)
            ? globalParameters.total_bars
            : Number(parentSetting);
        if (!Number.isFinite(parentBars) || Number(parentBars) <= 0) continue;

        const inheritedBars = Number(parentBars);
        const node = targetGraph.getNodeById(nodeId);
        const currentSetting = node?.properties?.total_bars ?? data.total_bars;

        const isInherited = currentSetting === 'global'
            || currentSetting == null
            || Boolean(node?.properties?.length_inherited)
            || (data.type === 'sequence' && !node?.properties?.length_explicit);

        if (isInherited) {
            data.total_bars = inheritedBars;
            if (node?.properties) {
                if (data.type === 'arrangement' || node.properties.total_bars !== 'global') {
                    if (data.type === 'arrangement') {
                        if (typeof (node as any).updateProperty === 'function') {
                            (node as any).updateProperty('total_bars', inheritedBars);
                        } else {
                            node.properties.total_bars = inheritedBars;
                        }
                    }
                }
                node.properties.length_inherited = true;
                node.properties.length_source_id = data.parentId;
            }
        }
    }
}

function syncArrangementLengthInheritance(graph?: LGraph) {
    syncLengthInheritance(graph);
}

(window as any).syncLengthInheritance = () => syncLengthInheritance();
(window as any).syncArrangementLengthInheritance = () => syncLengthInheritance();

function syncGraphHierarchy(graph?: LGraph) {
    const targetGraph = graph || ((window as any).editorGraph as LGraph);
    if (!targetGraph) return;
    for (const data of trackNodes.values()) {
        const node = targetGraph.getNodeById(data.id);
        data.parentId = ((node as any)?.isModifier || data.type === 'modulator' || data.type === 'asset_filter' || data.type === 'random')
            ? (node?.properties?.parentId ?? data.parentId ?? null)
            : null;
        data.children = [];
    }

    if ((targetGraph as any).links) {
        const links = (targetGraph as any).links;
        for (const linkId in links) {
            const link = links[linkId];
            if (!link) continue;

            const childData = trackNodes.get(link.origin_id);
            const parentId = link.target_id;
            if (childData && parentId != null) {
                const parentData = trackNodes.get(parentId);
                if (parentData && !parentData.children.includes(link.origin_id)) {
                    parentData.children.push(link.origin_id);
                }
                childData.parentId = parentId;
            }
        }
    }

    syncBpmInheritance(targetGraph);
    syncArrangementLengthInheritance(targetGraph);
    timelineViewInstance?.scheduleModelRefresh();
    updateMainPreviewTarget(targetGraph);
    syncAllModifierPositions(targetGraph);
    applySignalFlowColors(targetGraph);
}

let connectionsChangeTimer: any = null;

window.addEventListener('graph-connections-changed', () => {
    const graph = (window as any).editorGraph as LGraph;
    if (graph) {
        syncGraphHierarchy(graph);
        updateGraphNodeCollapsing();

        // Mark all nodes in graph as invalidated because connectivity/topology has changed
        for (const node of (graph as any)._nodes || []) {
            if (node) {
                (node as any).isInvalidated = true;
                (node as any).setDirtyCanvas?.(true, true);
            }
        }
    } else {
        syncGraphHierarchy();
        updateGraphNodeCollapsing();
    }

    if (stageHydrating) return;

    if (connectionsChangeTimer) {
        clearTimeout(connectionsChangeTimer);
    }

    connectionsChangeTimer = setTimeout(() => {
        // Fully clear DAG cache and RAM preview store in backend
        fetch('/api/preview/invalidate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ node_ids: [] })
        }).catch(() => { });

        // If active playback is ongoing, trigger seamless in-place hot-swap preview
        if (globalAudioScheduler.getIsPlaying()) {
            const currentGraph = (window as any).editorGraph as LGraph;
            const targetId = (activeRamPreviewNodeId != null && currentGraph?.getNodeById(activeRamPreviewNodeId))
                ? activeRamPreviewNodeId
                : resolveMainPreviewNode(currentGraph)?.id;
            if (targetId != null) {
                void previewNode(targetId, false, false, false);
            }
        }
    }, 150);
});

let nodeContextToolbar: NodeContextToolbar | null = null;

function syncNodeContextToolbar() {
    nodeContextToolbar?.syncFromCanvas((window as any).editorCanvas);
}

function updateGraphNodeCollapsing() {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;

    syncGraphHierarchy(graph);

    const allNodes: any[] = (graph as any)._nodes || [];
    for (const lgraphNode of allNodes) {
        if (!lgraphNode) continue;
        lgraphNode.flags = lgraphNode.flags || {};
        lgraphNode.flags.collapsed = false;
        (lgraphNode.flags as any).hidden = isModifierNode(lgraphNode);
        (lgraphNode as any).collapsedDotMode = false;
    }

    syncAllModifierPositions(graph);

    if ((window as any).editorCanvas) {
        (window as any).editorCanvas.setDirty(true, true);
    }
    syncNodeContextToolbar();
}

function isFloatingPanel(panel: IDockviewPanel | undefined): boolean {
    return panel?.group?.api?.location?.type === 'floating';
}

function propertyPanels(): IDockviewPanel[] {
    const dv = (window as any).dockview;
    return Array.from(dv?.panels || []).filter((panel: any) =>
        panel.id?.startsWith('properties_') || panel.id === 'track_properties'
    ) as IDockviewPanel[];
}

function dockedPropertyPanels(exceptPanelId?: string): IDockviewPanel[] {
    return propertyPanels().filter(panel =>
        panel.id !== exceptPanelId && !isFloatingPanel(panel)
    );
}

function updatePanelToggleButtons() {
    const dv = (window as any).dockview;
    const floatingLibBtn = topHeader.querySelector('#floating-toggle-library') as HTMLButtonElement | null;
    const propBtn = topHeader.querySelector('#header-toggle-properties') as HTMLButtonElement | null;

    if (dv && floatingLibBtn) {
        const p = dv.getGroupPanel('library_panel');
        const isOpen = Boolean(p);
        floatingLibBtn.classList.toggle('active', isOpen);
        floatingLibBtn.setAttribute('aria-expanded', String(isOpen));
        if (toggleLibraryBtn) toggleLibraryBtn.textContent = isOpen ? 'Close Library' : 'Open Library';
    }

    if (dv && propBtn) {
        const hasProp = dockedPropertyPanels().length > 0;
        propBtn.classList.toggle('active', hasProp);
        propBtn.setAttribute('aria-expanded', String(hasProp));
    }
}

function toggleLibraryPanel(action: 'toggle' | 'open' | 'close' = 'toggle') {
    const dv = (window as any).dockview;
    if (!dv) return;

    const p = dv.getGroupPanel('library_panel');
    if (p) {
        if (action === 'toggle' || action === 'close') {
            p.api.close();
            updatePanelToggleButtons();
            return;
        }
        p.api.setActive();
        updatePanelToggleButtons();
        return;
    }

    if (action === 'close') return;

    const graphPanel = dv.getGroupPanel('graph_panel');
    if (!graphPanel) return;
    dv.addPanel({
        id: 'library_panel',
        component: 'library-panel',
        title: 'Library',
        position: {
            referencePanel: 'graph_panel',
            direction: 'left'
        },
        initialWidth: 210,
        minimumWidth: 150,
        maximumWidth: 315
    });
    updatePanelToggleButtons();
}

function openParamWindow(node: any, options?: { forceOpen?: boolean; toggle?: boolean; location?: 'right' | 'floating'; initialTab?: string }) {
    if (!node || node.id == null) return;
    if (!(node instanceof BaseNode) && !(node as any).isModifier) return;

    const dv = (window as any).dockview;
    if (!dv) return;

    const panelId = `properties_${node.id}`;
    let panel = dv.getGroupPanel(panelId) as IDockviewPanel | undefined;
    const previousDockedPanels = dockedPropertyPanels(panelId);
    const previousDockedPanel = previousDockedPanels[0];

    if (options?.toggle && panel) {
        panel.api.close();
        updatePanelToggleButtons();
        return;
    }

    (window as any)._currentlySelectedNode = node;
    if (node.manifestStemUrl && !node.manifestStemBuffer && node.type !== 'Audio/Sample' && node.id !== activeRamPreviewNodeId) {
        fetchAudioBuffer(node.manifestStemUrl).then(buf => {
            if (buf && node.id !== activeRamPreviewNodeId) {
                node.manifestStemBuffer = buf;
                node.setDirtyCanvas?.(true, true);
            }
        }).catch(() => { });
    }
    if (panel) {
        if (!isFloatingPanel(panel)) {
            previousDockedPanels.forEach(previous => previous.api.close());
            setActiveParamNodeId(node.id);
        }
        panel.api.setActive();
        if (options?.initialTab) {
            window.dispatchEvent(new CustomEvent('select-properties-tab', {
                detail: { nodeId: node.id, tab: options.initialTab }
            }));
        }
        node.onParametersOpened?.();
        updateGraphNodeCollapsing();
        updatePanelToggleButtons();
        return;
    }

    if (!options?.forceOpen && dockedPropertyPanels().length === 0) {
        return;
    }

    node.onParametersOpened?.();

    const width = 380;
    const graphPanel = dv.getGroupPanel('graph_panel');

    const location = options?.location || 'right';
    if (location === 'floating' || !graphPanel) {
        panel = dv.addPanel({
            id: panelId,
            component: 'properties-panel',
            title: `Node Properties`,
            params: {
                nodeId: node.id,
                initialTab: options?.initialTab
            }
        });
        const rightX = Math.max(20, window.innerWidth - width - 40);
        dv.addFloatingGroup(panel as any, {
            x: rightX,
            y: 50,
            width: width,
            height: 480
        });
    } else {
        setActiveParamNodeId(node.id);
        panel = dv.addPanel({
            id: panelId,
            component: 'properties-panel',
            title: `Node Properties`,
            params: {
                nodeId: node.id,
                initialTab: options?.initialTab
            },
            position: {
                referencePanel: previousDockedPanel?.id || 'graph_panel',
                direction: previousDockedPanel ? 'within' : 'right'
            },
            initialWidth: width,
            minimumWidth: 260,
            maximumWidth: Math.max(width + 80, 580)
        });
    }
    // Close the old properties panel only after its replacement exists. This
    // keeps the dock group dimensions stable and avoids a full-canvas flash.
    if (location === 'right') previousDockedPanels.forEach(previous => previous.api.close());
    panel?.api.setActive();
    updateGraphNodeCollapsing();
    updatePanelToggleButtons();
}

function togglePropertiesDockMode(nodeId?: number) {
    const dv = (window as any).dockview;
    if (!dv) return;

    const targetId = nodeId ?? activeParamNodeId;
    if (targetId == null) return;

    const graph = (window as any).editorGraph;
    const node = graph?.getNodeById(targetId);
    if (!node) return;

    const panelId = `properties_${targetId}`;
    const p = dv.getGroupPanel(panelId);
    const isFloating = isFloatingPanel(p);

    if (!p) return;
    if (isFloating) dockedPropertyPanels(panelId).forEach(panel => panel.api.close());
    p.api.close();
    openParamWindow(node, { forceOpen: true, location: isFloating ? 'right' : 'floating' });
}

function openTrackParamWindow() {
    const dv = (window as any).dockview;
    if (!dv) return;

    const panelId = 'track_properties';
    let panel = dv.getGroupPanel(panelId) as IDockviewPanel | undefined;
    const previousDockedPanels = dockedPropertyPanels(panelId);
    const previousDockedPanel = previousDockedPanels[0];

    (window as any)._currentlySelectedNode = null;
    setActiveParamNodeId(null);

    if (panel) {
        if (!isFloatingPanel(panel)) {
            previousDockedPanels.forEach(previous => previous.api.close());
        }
        panel.api.setActive();
        updateGraphNodeCollapsing();
        updatePanelToggleButtons();
        return;
    }

    const width = 380;
    const graphPanel = dv.getGroupPanel('graph_panel');
    if (!graphPanel) return;

    panel = dv.addPanel({
        id: panelId,
        component: 'track-properties-panel',
        title: 'Track Parameters',
        position: {
            referencePanel: previousDockedPanel?.id || 'graph_panel',
            direction: previousDockedPanel ? 'within' : 'right'
        },
        initialWidth: width,
        minimumWidth: 260,
        maximumWidth: Math.max(width + 80, 580)
    });

    previousDockedPanels.forEach(previous => previous.api.close());
    panel?.api.setActive();
    updateGraphNodeCollapsing();
    updatePanelToggleButtons();
}

(window as any).openTrackParamWindow = openTrackParamWindow;

function togglePropertiesPanel() {
    const dv = (window as any).dockview;
    if (!dv) return;

    const dockedPanel = dockedPropertyPanels()[0];
    if (dockedPanel) {
        dockedPanel.api.close();
        updatePanelToggleButtons();
        return;
    }

    const graph = (window as any).editorGraph;
    let node = (window as any)._currentlySelectedNode;
    if (!node && graph) {
        const selected = graph._selected_nodes ? Object.values(graph._selected_nodes)[0] : null;
        if (selected) node = selected;
    }
    if (node) {
        openParamWindow(node, { forceOpen: true });
    } else {
        openTrackParamWindow();
    }
}

(window as any).openParamWindow = openParamWindow;

window.addEventListener('open-add-menu', (e: any) => {
    const parentId = e.detail?.parentId;
    const x = e.detail?.x || 100;
    const y = e.detail?.y || 100;
    popupMenu.show(x, y, (nodeType) => {
        if (parentId != null) {
            addChildNode(parentId, nodeType);
        } else {
            addRootNode(nodeType);
        }
    });
});

window.addEventListener('add-child-node', (e: any) => {
    const parentId = e.detail?.parentId;
    const nodeType = e.detail?.nodeType || "sample";
    if (parentId != null) {
        addChildNode(parentId, nodeType);
    }
});

window.addEventListener('add-modulator-node', (e: any) => {
    const parentId = e.detail?.parentId;
    if (parentId != null) {
        addModulatorNode(parentId);
    }
});

window.addEventListener('open-node-properties', (e: any) => {
    const nodeId = e.detail?.nodeId;
    const graph = (window as any).editorGraph as LGraph;
    const targetNode = nodeId != null ? graph?.getNodeById(nodeId) : null;
    if (targetNode) {
        openParamWindow(targetNode, { forceOpen: true });
    }
});

window.addEventListener('add-asset-filter-to-param', (e: any) => {
    const nodeId = e.detail?.nodeId;
    const silent = Boolean(e.detail?.silent);
    const graph = (window as any).editorGraph as LGraph;
    const ownerNode = nodeId != null ? (graph?.getNodeById(nodeId) as any) : null;
    const ownerType = ownerNode?.getNodeType?.() || ownerNode?.properties?.node_type;
    if (!ownerNode || (ownerType !== 'sample' && ownerType !== 'sequence')) return;

    const assignedId = ownerNode.properties?.asset_modifier_id;
    let modifierNode = assignedId != null ? graph.getNodeById(assignedId) : null;
    if (!modifierNode) {
        modifierNode = (((graph as any)._nodes || []) as any[]).find(candidate =>
            (candidate?.getNodeType?.() === 'asset_filter' || candidate?.type === 'Audio/AssetFilter')
            && candidate?.properties?.parentId === nodeId
        ) || null;
    }
    if (!modifierNode) modifierNode = addAssetFilterNode(nodeId, false);
    if (!modifierNode) return;

    const acceptedType = ownerNode.acceptedPoolAssetType || (ownerType === 'sequence' ? 'sequence_source' : 'audio');
    modifierNode.properties.accepted_asset_type = acceptedType;
    if (acceptedType === 'sequence_source') {
        (modifierNode as any).updateProperty('node_name', 'MIDI / Sequence Pool');
    }
    const hadAssignedModifier = ownerNode.properties.asset_modifier_id === modifierNode.id;
    ownerNode.properties.asset_modifier_id = modifierNode.id;
    const ownerData = trackNodes.get(nodeId);
    if (ownerData) ownerData.asset_modifier_id = modifierNode.id;
    if (silent) {
        if (!hadAssignedModifier) {
            window.dispatchEvent(new CustomEvent('modifier-assignment-changed', { detail: { nodeId } }));
        }
        return;
    }

    const forceOpen = Boolean(e.detail?.forceOpen);
    const requestedTab = typeof e.detail?.targetTab === 'string' && e.detail.targetTab
        ? e.detail.targetTab
        : 'POOL';
    const isOwnerAlreadyOpen = activeParamNodeId === ownerNode.id && dockedPropertyPanels().length > 0;
    const activeTabMap: Map<number, string> | undefined = (window as any).__sinActiveParamTabByNode;
    const currentTab = activeTabMap?.get(ownerNode.id);
    const defaultTab = ownerNode.getDefaultPropertiesTab?.() || ownerNode.defaultPropertiesTab || 'SAMPLE';
    const nextTab = (isOwnerAlreadyOpen && !forceOpen && currentTab === requestedTab)
        ? defaultTab
        : requestedTab;

    if (isOwnerAlreadyOpen) {
        window.dispatchEvent(new CustomEvent('select-properties-tab', {
            detail: { nodeId: ownerNode.id, tab: nextTab }
        }));
    } else {
        openParamWindow(ownerNode, { forceOpen: true, initialTab: nextTab });
    }
});

window.addEventListener('item-pool-preview-refresh', async (e: any) => {
    const poolNodeId = e.detail?.nodeId;
    const graph = (window as any).editorGraph as LGraph;
    if (!graph || poolNodeId == null) return;
    const poolNode = graph.getNodeById(poolNodeId);
    if (!poolNode) return;

    const selectedItems = Array.isArray(poolNode.properties?.selected_items)
        ? poolNode.properties.selected_items
        : [];

    const gaiaItems = selectedItems.filter((it: any) => !isExternalPoolItem(it) && !isInlinePoolItem(it));
    if (gaiaItems.length > 0) {
        const files = await resolveLibraryAssets(gaiaItems);
        for (const item of gaiaItems) {
            refreshLibraryAssetSnapshot(item, files);
        }
    }

    const nodes = (((graph as any)._nodes || []) as any[]);
    for (const node of nodes) {
        if (!node) continue;
        const isAssociated = node.properties?.asset_modifier_id === poolNodeId ||
            poolNode.properties?.parentId === node.id;
        if (!isAssociated) continue;

        if (node.properties) {
            node.properties.selected_items = selectedItems.map((it: any) => ({ ...it }));
        }
        const nodeKind = node.getNodeType?.() || node.properties?.node_type;
        if (nodeKind === 'sample') {
            if (selectedItems.length > 0) {
                populateOwnerSlotsFromPool(poolNode, node, selectedItems);
            }
            const data = trackNodes.get(node.id);
            if (data) {
                data.filepath = node.properties?.filepath || data.filepath;
                data.original_bpm = node.properties?.original_bpm ?? data.original_bpm;
                data.key = node.properties?.key ?? data.key;
                data.duration_seconds = node.properties?.duration_seconds ?? data.duration_seconds;
                data.selected_items = selectedItems.map((it: any) => ({ ...it }));
            }
            node.setDirtyCanvas?.(true, true);
            window.dispatchEvent(new CustomEvent('node-properties-refreshed', {
                detail: { nodeId: node.id }
            }));
            window.dispatchEvent(new CustomEvent('arrangement-source-changed', {
                detail: { nodeId: node.id }
            }));
        } else if (nodeKind === 'sequence') {
            if (selectedItems.length > 0) {
                populateOwnerSlotsFromPool(poolNode, node, selectedItems);
                const activeIdx = Math.max(0, Number(node.activeSlotIndex ?? node.properties?.active_slot ?? 0));
                const activeSlot = Array.isArray(node.properties?.slots) ? node.properties.slots[activeIdx] : null;
                const activeFp = String(activeSlot?.filepath || node.properties?.filepath || '');
                const activeId = activeSlot?.library_item_id ?? node.properties?.library_item_id;
                const activeItem = selectedItems.find((it: any) =>
                    (activeId != null && String(it.id) === String(activeId))
                    || (activeFp && String(it.filepath || it.absolute_path || '') === activeFp)
                ) || selectedItems[0];

                if (activeItem && !isInlinePoolItem(activeItem)) {
                    const hasCachedSteps = Array.isArray(activeItem.sequence) && activeItem.sequence.length > 0;
                    const itemFp = String(activeItem.filepath || activeItem.absolute_path || '');
                    if (!hasCachedSteps && itemFp) {
                        const prevQuery = node.properties?.pool_query;
                        const dragItem: LibraryDragItem = {
                            id: activeItem.id,
                            name: activeItem.name,
                            filepath: itemFp,
                            itemType: activeItem.type || 'sequence',
                            key: activeItem.key || undefined,
                            bpm: activeItem.bpm || undefined,
                            duration_seconds: activeItem.duration_seconds || undefined,
                            is_external: isExternalPoolItem(activeItem),
                            source: isExternalPoolItem(activeItem) ? 'external' : 'gaia',
                        };
                        await applyLibraryItemToSequence(node, dragItem);
                        if (prevQuery !== undefined && String(prevQuery).trim() !== '') {
                            node.updateProperty?.('pool_query', prevQuery);
                        }
                    }
                }
            }
            const data = trackNodes.get(node.id);
            if (data) {
                data.selected_items = selectedItems.map((it: any) => ({ ...it }));
            }
            node.setDirtyCanvas?.(true, true);
            window.dispatchEvent(new CustomEvent('node-properties-refreshed', {
                detail: { nodeId: node.id }
            }));
            window.dispatchEvent(new CustomEvent('arrangement-source-changed', {
                detail: { nodeId: node.id }
            }));
        }
    }
});

function addAssetFilterNode(parentId: number, openProperties: boolean = true) {
    return addModulatorNode(parentId, "asset_filter", openProperties);
}

function addRandomNode(parentId: number, openProperties: boolean = true, forceOpen: boolean = false) {
    const graph = (window as any).editorGraph as LGraph;
    const parentNode = graph?.getNodeById(parentId);
    const existing = (((graph as any)?._nodes || []) as any[]).find(candidate =>
        candidate &&
        (candidate.type === 'Audio/Random' || candidate.properties?.node_type === 'random' || candidate.properties?.modifier_kind === 'random') &&
        candidate.properties?.parentId === parentId
    );
    if (existing) {
        if (openProperties) {
            if (!forceOpen && activeParamNodeId === existing.id && dockedPropertyPanels().length > 0 && parentNode) {
                openParamWindow(parentNode, { forceOpen: true });
            } else {
                openParamWindow(existing, { forceOpen: true });
            }
        }
        return existing;
    }
    return addModulatorNode(parentId, "random", openProperties);
}

window.addEventListener('add-random-node', (e: any) => {
    const parentId = e.detail?.parentId;
    if (parentId != null) {
        addRandomNode(parentId, true, Boolean(e.detail?.forceOpen));
    }
});

function addModulatorNode(
    parentId: number,
    modifierKind: "modulator" | "asset_filter" | "random" = "modulator",
    openProperties: boolean = true
) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;

    const parentNode = graph.getNodeById(parentId);
    if (!parentNode) return;

    const parentData = trackNodes.get(parentId);

    let modCount = 0;
    for (const data of trackNodes.values()) {
        if ((data.type === "modulator" || data.type === "asset_filter" || data.type === "random") && data.parentId === parentId) {
            modCount++;
        }
    }

    let nodeType = "Audio/Modulator";
    let modName = `Modulator ${modCount + 1}`;
    if (modifierKind === "asset_filter") {
        nodeType = "Audio/AssetFilter";
        modName = `Asset Pool ${modCount + 1}`;
    } else if (modifierKind === "random") {
        nodeType = "Audio/Random";
        modName = `Random ${modCount + 1}`;
    }

    const modNode = LiteGraph.createNode(nodeType);
    modNode.properties.node_name = modName;
    modNode.properties.node_type = modifierKind;
    modNode.properties.parentId = parentId;
    modNode.title = modName;
    modNode.flags = modNode.flags || {};
    (modNode.flags as any).hidden = true;

    if (typeof (modNode as any).computeSize === 'function') {
        modNode.size = (modNode as any).computeSize();
    }

    graph.add(modNode);

    trackNodes.set(modNode.id, {
        id: modNode.id,
        type: modifierKind,
        name: modName,
        filepath: "",
        original_bpm: 120,
        start_beat: 0,
        mix_mode: "sum",
        chain: modNode.properties.chain || [],
        parentId: parentId,
        children: []
    });

    if (parentData) {
        if (!parentData.modulators) parentData.modulators = [];
        parentData.modulators.push(modNode.id);
    }

    updateModifiersForParent(parentNode);
    updateGraphNodeCollapsing();
    window.dispatchEvent(new CustomEvent('graph-connections-changed'));
    if ((window as any).editorCanvas) {
        (window as any).editorCanvas.setDirty(true, true);
    }
    if (openProperties) openParamWindow(modNode);
    return modNode;
}

(window as any).addRandomNode = addRandomNode;
(window as any).addModulatorNode = addModulatorNode;

window.addEventListener('render-node', (e: any) => {
    const nodeId = e.detail?.nodeId;
    if (nodeId != null) {
        renderNode(nodeId);
    }
});

window.addEventListener('preview-node', (e: any) => {
    const changedNodeId = e.detail?.nodeId;
    // Legacy/custom controls may still emit parameter-change requests. Ignore
    // them so only an explicit node/context preview action performs calculation.
    if (changedNodeId != null && e.detail?.reason !== 'parameter-change') {
        void previewNode(changedNodeId, true, false, false);
    }
});


window.addEventListener('delete-node', (e: any) => {
    const nodeId = e.detail?.nodeId;
    if (nodeId != null) {
        deleteNode(nodeId);
    }
});

window.addEventListener('node-removed', (e: any) => {
    const nodeId = e.detail?.nodeId;
    if (nodeId != null) {
        detachGhostDependents((window as any).editorGraph as LGraph, nodeId, e.detail?.properties);
        handleNodeRemoved(nodeId);
    }
});

window.addEventListener('create-ghost-node', (e: any) => {
    const graph = (window as any).editorGraph as LGraph;
    const source = graph?.getNodeById(e.detail?.nodeId);
    if (!graph || !source) return;
    const ghost: any = createGhostNode(source, graph);
    if (!ghost) return;
    const sourceData = trackNodes.get(source.id);
    if (sourceData) {
        trackNodes.set(ghost.id, {
            ...sourceData,
            id: ghost.id,
            parentId: null,
            children: [],
            chain: ghost.properties.chain
        });
    }
    syncGhostTrackData(ghost, trackNodes.get(ghost.id));
    const canvas = (window as any).editorCanvas as LGraphCanvas;
    canvas?.selectNode?.(ghost);
    canvas?.setDirty?.(true, true);
    openParamWindow(ghost, { forceOpen: true });
});

window.addEventListener('add-library-node', async (e: any) => {
    const filepath = e.detail?.filepath;
    const name = e.detail?.name;
    const itemType = e.detail?.itemType;

    if (filepath) {
        try {
            await addLibraryItemsToCanvas([{
                id: e.detail?.id,
                filepath,
                name,
                itemType,
                key: e.detail?.key,
                bpm: e.detail?.bpm,
                duration_seconds: e.detail?.duration_seconds
            }]);
        } catch (err) {
            console.error("Failed adding GAIA item to the graph", err);
        }
    }
});

type SpawnableNodeType = SupportedNodeType | "item_pool";

const NODE_SPAWN_SPECS: Record<string, { liteType: string; childName: string; rootName: string }> = {
    sample: { liteType: "Audio/Sample", childName: "New Sample", rootName: "Sample" },
    track: { liteType: "Audio/Track", childName: "Sub Track", rootName: "Master Track" },
    sequence: { liteType: "Audio/Sequence", childName: "Sequence", rootName: "Sequence" },
    arrangement: { liteType: "Audio/Arrangement", childName: "Arrangement", rootName: "Arrangement" },
    null: { liteType: "Audio/Null", childName: "Null", rootName: "Null" },
    preamp_denoise: { liteType: "Audio/PreampDenoise", childName: "Preamp De-Noise", rootName: "Preamp De-Noise" },
    voice_isolator: { liteType: "Audio/VoiceIsolator", childName: "Voice Isolator", rootName: "Voice Isolator" },
};

function addChildNode(
    parentId: number,
    nodeType: SpawnableNodeType = "sample",
    openProperties: boolean = true
) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;

    const parentNode = graph.getNodeById(parentId);
    if (!parentNode) return;

    const parentData = trackNodes.get(parentId);
    if (!parentData) return;

    return withHistoryTransactionSync(
        { label: `Add ${nodeType} to ${parentData.name || 'node'}`, category: 'topology' },
        () => {
            if ((nodeType as string) === "random") {
                return addRandomNode(parentId, openProperties);
            }

            const spec = NODE_SPAWN_SPECS[nodeType] || NODE_SPAWN_SPECS.sample;
            const typeStr = spec.liteType;
            const defaultName = spec.childName;

            const childNode = LiteGraph.createNode(typeStr);
            childNode.properties.node_name = defaultName;
            childNode.properties.node_type = nodeType;
            childNode.properties.filepath = "";
            childNode.properties.original_bpm = 120;
            childNode.properties.start_beat = 0;
            childNode.properties.mix_mode = nodeType === "null" ? "first" : "sum";
            if (nodeType === "sequence") {
                childNode.properties.sequence = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0];
                childNode.properties.step_length = 0.25;
                childNode.properties.release = 0;
                childNode.properties.fade_ms = 0;
                childNode.properties.total_bars = 'global';
                childNode.properties.length_inherited = true;
            } else if (nodeType === "arrangement") {
                childNode.properties.total_bars = 4.0;
                childNode.properties.section_points = [];
                childNode.properties.section_probability = [1.0];
                childNode.properties.section_quant = ["none"];
                childNode.properties.section_quant_anchor = ["start"];
            } else if (nodeType === "track") {
                childNode.properties.bpm = 'global';
                childNode.properties.total_bars = 'global';
            }
            childNode.title = defaultName;
            if (typeof (childNode as any).computeSize === 'function') {
                childNode.size = (childNode as any).computeSize();
            }

            // Visual themes
            if (nodeType === "sample") {
                const sampleColors = [
                    { color: "#10b981", bgcolor: "#10b981", boxcolor: "#059669" },
                    { color: "#f59e0b", bgcolor: "#f59e0b", boxcolor: "#d97706" },
                    { color: "#8b5cf6", bgcolor: "#8b5cf6", boxcolor: "#7c3aed" }
                ];
                const theme = sampleColors[parentData.children.length % sampleColors.length];
                childNode.color = theme.color;
                childNode.bgcolor = theme.bgcolor;
                childNode.boxcolor = theme.boxcolor;
            } else if (nodeType === "sequence") {
                childNode.color = "#ec4899";
                childNode.bgcolor = "#ec4899";
                childNode.boxcolor = "#db2777";
            } else if (nodeType === "item_pool") {
                childNode.color = "#8b5cf6";
                childNode.bgcolor = "#8b5cf6";
                childNode.boxcolor = "#7c3aed";
            } else if (nodeType === "arrangement") {
                childNode.color = "#f59e0b";
                childNode.bgcolor = "#f59e0b";
                childNode.boxcolor = "#d97706";
            } else {
                childNode.color = "#3b82f6";
                childNode.bgcolor = "#3b82f6";
                childNode.boxcolor = "#2563eb";
            }

            graph.add(childNode);

            // Position node neatly relative to parent (above parent so signal flows down into parent input)
            const childCount = parentData.children.length + 1;
            const spacing = 260;
            const startX = parentNode.pos[0] - ((childCount - 1) * spacing) / 2;

            childNode.pos = [startX + (childCount - 1) * spacing, parentNode.pos[1] - 120];

            // Find first free input slot on parent
            let targetSlot = 0;
            if (parentNode.inputs) {
                for (let i = 0; i < parentNode.inputs.length; i++) {
                    if (parentNode.inputs[i].link == null) {
                        targetSlot = i;
                        break;
                    }
                }
            }

            // Connect link in LiteGraph: Child output (0) -> Parent free input
            childNode.connect(0, parentNode, targetSlot);

            // Update parent's children record
            parentData.children.push(childNode.id);

            // Register node data
            trackNodes.set(childNode.id, {
                id: childNode.id,
                type: nodeType,
                name: defaultName,
                filepath: "",
                original_bpm: 120,
                start_beat: 0,
                mix_mode: "sum",
                sequence: nodeType === "sequence" ? [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0] : undefined,
                step_length: nodeType === "sequence" ? 0.25 : undefined,
                play_mode: nodeType === "sequence" ? "gate" : undefined,
                release: nodeType === "sequence" ? 0 : undefined,
                fade_ms: nodeType === "sequence" ? 0 : undefined,
                bpm: nodeType === 'track' ? 'global' : undefined,
                target_bpm: nodeType === 'track' ? globalParameters.bpm : undefined,
                total_bars: nodeType === "arrangement" ? 4.0 : nodeType === 'track' ? 'global' : undefined,
                section_points: nodeType === "arrangement" ? [] : undefined,
                section_probability: nodeType === "arrangement" ? [1.0] : undefined,
                section_quant: nodeType === "arrangement" ? ["auto"] : undefined,
                section_quant_anchor: nodeType === "arrangement" ? ["start"] : undefined,
                parentId: parentId,
                children: []
            });

            // The connection is created before the data record exists, so run one
            // explicit hierarchy pass now to inherit BPM and master length immediately.
            syncGraphHierarchy(graph);

            // Re-align all siblings above parent for horizontal symmetry
            parentData.children.forEach((cid, i) => {
                const sibling = graph.getNodeById(cid);
                if (sibling) {
                    sibling.pos = [startX + i * spacing, parentNode.pos[1] - 120];
                }
            });

            if (openProperties) {
                openParamWindow(childNode);
            }
            return childNode;
        },
        graph
    );
}

function deleteNode(nodeId: number) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;

    const lgraphNode = graph.getNodeById(nodeId);
    if (lgraphNode) {
        graph.remove(lgraphNode); // Triggers onRemoved lifecycle hook & 'node-removed' event
    } else {
        handleNodeRemoved(nodeId);
    }
}

function handleNodeRemoved(nodeId: number) {
    const graph = (window as any).editorGraph as LGraph;
    const nodeData = trackNodes.get(nodeId);

    // Removing an Asset Pool modifier disconnects every Sample that references it.
    for (const [candidateId, candidateData] of trackNodes.entries()) {
        const candidateNode = graph?.getNodeById(candidateId);
        const assignedId = candidateNode?.properties?.asset_modifier_id ?? candidateData.asset_modifier_id;
        if (assignedId === nodeId) {
            if (candidateNode?.properties) delete candidateNode.properties.asset_modifier_id;
            delete candidateData.asset_modifier_id;
            window.dispatchEvent(new CustomEvent('modifier-assignment-changed', { detail: { nodeId: candidateId } }));
        }
        if (candidateData.modulators?.includes(nodeId)) {
            candidateData.modulators = candidateData.modulators.filter(id => id !== nodeId);
        }
    }

    if (nodeData) {
        // Unlink from parent data structure
        if (nodeData.parentId != null) {
            const parentData = trackNodes.get(nodeData.parentId);
            if (parentData) {
                parentData.children = parentData.children.filter(id => id !== nodeId);
            }
        }

        // Recursively remove children
        const childrenToDelete = [...nodeData.children];
        for (const childId of childrenToDelete) {
            if (graph) {
                const childNode = graph.getNodeById(childId);
                if (childNode) {
                    graph.remove(childNode);
                } else {
                    handleNodeRemoved(childId);
                }
            }
        }

        trackNodes.delete(nodeId);
    }

    // Close associated properties panel if open
    const dv = (window as any).dockview;
    if (dv) {
        const panelId = `properties_${nodeId}`;
        const panel = dv.getGroupPanel(panelId);
        if (panel) panel.api.close();
    }

    if ((window as any)._currentlySelectedNode?.id === nodeId) {
        (window as any)._currentlySelectedNode = null;
    }

    if (activeParamNodeId === nodeId) {
        setActiveParamNodeId(null);
    }

    if (activeRamPreviewNodeId === nodeId) {
        activeRamPreviewNodeId = null;
        (window as any).activeRamPreviewNodeId = null;
    }
    updateGraphNodeCollapsing();
}

installSeparatedNodeClipboard(() => {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    rebuildTrackNodesFromGraph(graph);
    syncGraphHierarchy(graph);
    updateGraphNodeCollapsing();
    window.dispatchEvent(new CustomEvent('graph-connections-changed'));
});

function addRootNode(
    nodeType: SpawnableNodeType = "track",
    pos?: [number, number],
    filepath?: string,
    customName?: string,
    metaKey?: string,
    metaBpm?: number
) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;

    const spec = NODE_SPAWN_SPECS[nodeType] || NODE_SPAWN_SPECS.track;
    const typeStr = spec.liteType;
    const defaultName = spec.rootName;

    const rootNode = LiteGraph.createNode(typeStr);
    rootNode.pos = pos ? [pos[0], pos[1]] : [350 + Math.random() * 40, 100 + Math.random() * 40];
    rootNode.properties.node_name = customName || defaultName;
    rootNode.properties.filepath = filepath || "";
    rootNode.properties.mix_mode = nodeType === "null" ? "first" : "sum";

    let extractedBpm = metaBpm;
    let extractedKey = metaKey;
    if (filepath && (!extractedBpm || !extractedKey)) {
        const meta = extractMetadataFromPath(filepath);
        if (!extractedBpm && meta.bpm) extractedBpm = meta.bpm;
        if (!extractedKey && meta.key) extractedKey = meta.key;
    }

    const origBpm = extractedBpm || 120;
    const keyStr = extractedKey || "";
    const targetBpm = (nodeType === 'sample' && extractedBpm) ? origBpm : 'global';

    rootNode.properties.original_bpm = origBpm;
    rootNode.properties.target_bpm = nodeType === 'track' ? globalParameters.bpm : targetBpm;
    rootNode.properties.bpm = nodeType === 'track' ? 'global' : targetBpm;
    rootNode.properties.key = keyStr;

    if (nodeType === "sequence") {
        rootNode.properties.sequence = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0];
        rootNode.properties.step_length = 0.25;
        rootNode.properties.release = 0;
        rootNode.properties.fade_ms = 0;
    } else if (nodeType === "arrangement") {
        rootNode.properties.total_bars = 4.0;
        rootNode.properties.section_points = [];
        rootNode.properties.section_probability = [1.0];
        rootNode.properties.section_quant = ["none"];
        rootNode.properties.section_quant_anchor = ["start"];
    } else if (nodeType === "track") {
        rootNode.properties.total_bars = 'global';
    }
    rootNode.title = customName || defaultName;
    if (typeof (rootNode as any).computeSize === 'function') {
        rootNode.size = (rootNode as any).computeSize();
    }

    if (nodeType === "sample") {
        rootNode.color = "#10b981";
        rootNode.bgcolor = "#10b981";
        rootNode.boxcolor = "#059669";
    } else if (nodeType === "sequence") {
        rootNode.color = "#ec4899";
        rootNode.bgcolor = "#ec4899";
        rootNode.boxcolor = "#db2777";
    } else if (nodeType === "item_pool") {
        rootNode.color = "#8b5cf6";
        rootNode.bgcolor = "#8b5cf6";
        rootNode.boxcolor = "#7c3aed";
    } else if (nodeType === "arrangement") {
        rootNode.color = "#f59e0b";
        rootNode.bgcolor = "#f59e0b";
        rootNode.boxcolor = "#d97706";
    } else {
        rootNode.color = "#4f46e5";
        rootNode.bgcolor = "#4f46e5";
        rootNode.boxcolor = "#4338ca";
    }

    graph.add(rootNode);

    trackNodes.set(rootNode.id, {
        id: rootNode.id,
        type: nodeType,
        name: customName || defaultName,
        filepath: filepath || "",
        original_bpm: origBpm,
        target_bpm: nodeType === 'track' ? globalParameters.bpm : targetBpm,
        bpm: nodeType === 'track' ? 'global' : targetBpm,
        key: keyStr,
        start_beat: 0,
        mix_mode: "sum",
        sequence: nodeType === "sequence" ? [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0] : undefined,
        step_length: nodeType === "sequence" ? 0.25 : undefined,
        play_mode: nodeType === "sequence" ? "gate" : undefined,
        release: nodeType === "sequence" ? 0 : undefined,
        fade_ms: nodeType === "sequence" ? 0 : undefined,
        total_bars: nodeType === "arrangement" ? 4.0 : nodeType === 'track' ? 'global' : undefined,
        section_points: nodeType === "arrangement" ? [] : undefined,
        section_probability: nodeType === "arrangement" ? [1.0] : undefined,
        section_quant: nodeType === "arrangement" ? ["none"] : undefined,
        section_quant_anchor: nodeType === "arrangement" ? ["start"] : undefined,
        parentId: null,
        children: []
    });

    updateMainPreviewTarget(graph);

    if ((window as any).editorCanvas) {
        (window as any).editorCanvas.setDirty(true, true);
    }
    return rootNode;
}

function insertNodeIntoLink(
    targetLink: any,
    nodeType: SpawnableNodeType,
    canvasPos: [number, number]
): any | null {
    const graph = (window as any).editorGraph as LGraph;
    const canvas = (window as any).editorCanvas as LGraphCanvas;
    if (!graph || !targetLink) return null;

    const originNode = graph.getNodeById(targetLink.origin_id);
    const targetNode = graph.getNodeById(targetLink.target_id);
    if (!originNode || !targetNode) return null;

    const originSlot = targetLink.origin_slot;
    const targetSlot = targetLink.target_slot;
    const linkId = targetLink.id;
    const leftPortBranchInput = targetLink[LEFT_PORT_BRANCH_INPUT];

    return withHistoryTransactionSync(
        { label: `Insert ${nodeType} into cable`, category: 'topology' },
        () => {
            // 1. Create the new node centered at the insertion position
            const newNode = addRootNode(nodeType, canvasPos);
            if (!newNode) return null;

            const width = newNode.size?.[0] || 140;
            const height = newNode.size?.[1] || 80;
            newNode.pos = [canvasPos[0] - width / 2, canvasPos[1] - height / 2];

            // 2. Remove the original link to free the destination slot
            graph.removeLink(linkId);

            // 3. Connect originNode -> newNode (input 0)
            if (newNode.inputs && newNode.inputs.length > 0) {
                originNode.connect(originSlot, newNode, 0);
            }

            // 4. Connect newNode (output 0) -> targetNode (targetSlot)
            if (newNode.outputs && newNode.outputs.length > 0) {
                const newLink = newNode.connect(0, targetNode, targetSlot);
                if (Number.isInteger(leftPortBranchInput)) {
                    markLeftPortBranch(newLink, targetNode, leftPortBranchInput);
                }
            }

            // 5. Select the newly inserted node and focus it
            if (canvas && typeof (canvas as any).selectNode === 'function') {
                (canvas as any).selectNode(newNode);
            }

            // 6. Synchronize hierarchy, audio inheritance, collapsing, and engine
            syncGraphHierarchy(graph);
            updateGraphNodeCollapsing();
            window.dispatchEvent(new CustomEvent('graph-connections-changed'));
            if (canvas) {
                canvas.setDirty(true, true);
            }

            return newNode;
        },
        graph
    );
}
(window as any).insertNodeIntoLink = insertNodeIntoLink;

async function applyLibraryItemToSample(node: any, item: LibraryDragItem) {
    if (!node?.properties || isSequenceSourceLibraryItem(item)) return false;

    const isExternal = isExternalPoolItem(item);
    let latest: LibraryFile | undefined;
    if (!isExternal) {
        const files = await resolveLibraryAssets([item]);
        latest = refreshLibraryAssetSnapshot(item, files);
    }

    const metadata = extractMetadataFromPath(item.filepath);
    const rawOriginalBpm = item.bpm ?? latest?.bpm ?? metadata.bpm;
    const originalBpm = (rawOriginalBpm != null && Number.isFinite(Number(rawOriginalBpm)) && Number(rawOriginalBpm) > 0)
        ? Number(rawOriginalBpm)
        : null;
    const targetBpm = node.properties.target_bpm ?? 'global';
    const nodeName = item.name || item.filepath.split(/[\\/]/).pop() || "Sample";
    const resolvedDurationSec = Number(latest?.duration_seconds ?? item.duration_seconds ?? 0);
    const inferred = SampleNode.inferLoadDefaults({
        is_loop: (latest as any)?.is_loop ?? (item as any)?.is_loop,
        itemType: item.itemType,
        tags: latest?.tags ?? (item as any)?.tags,
        bpm: originalBpm,
        duration_seconds: Number.isFinite(resolvedDurationSec) && resolvedDurationSec > 0 ? resolvedDurationSec : null,
        filepath: item.filepath,
    });
    const sampleType = inferred.sample_type;

    const resolvedKey = latest ? String(latest.key ?? '') : (item.key || metadata.key || "");
    const resolvedItemId = isExternal
        ? (item.id || `ext:${item.filepath}`)
        : (latest?.id ?? item.id);

    const registered = typeof node.ensureItemsInPool === 'function'
        ? node.ensureItemsInPool([{
            ...item,
            id: resolvedItemId,
            name: nodeName,
            key: resolvedKey || null,
            bpm: originalBpm,
            is_external: isExternal,
            source: isExternal ? 'external' : 'gaia',
        }])[0]
        : null;
    const callName = getPoolItemCallName(registered || { ...item, name: nodeName }, false);

    if (typeof node.updateProperty === 'function') {
        node.updateProperty('node_name', nodeName);
        node.updateProperty('repeat', inferred.repeat);
        node.updateProperty('warp', inferred.warp);
        node.updateProperty('sample_type', inferred.sample_type);
        node.updateProperty('stretch_mode', inferred.stretch_mode);
        node.updateProperty('original_bpm', originalBpm);
        node.updateProperty('target_bpm', targetBpm);
        node.updateProperty('bpm', targetBpm);
        node.updateProperty('key', resolvedKey);
        node.updateProperty('is_external', isExternal);
        if (resolvedItemId !== undefined) {
            node.updateProperty('library_item_id', resolvedItemId);
        }
        if (Number.isFinite(resolvedDurationSec) && resolvedDurationSec > 0) {
            node.updateProperty('duration_seconds', resolvedDurationSec);
        } else if (item.duration_seconds !== undefined) {
            node.updateProperty('duration_seconds', item.duration_seconds);
        }
        node.updateProperty('filepath', item.filepath);
        if (callName) {
            node.updateProperty('pool_query', callName);
        }
    } else {
        Object.assign(node.properties, {
            node_name: nodeName,
            node_type: "sample",
            filepath: item.filepath,
            library_item_id: resolvedItemId,
            is_external: isExternal,
            pool_query: callName,
            repeat: inferred.repeat,
            warp: inferred.warp,
            sample_type: sampleType,
            stretch_mode: inferred.stretch_mode,
            original_bpm: originalBpm,
            target_bpm: targetBpm,
            bpm: targetBpm,
            key: resolvedKey,
            duration_seconds: (Number.isFinite(resolvedDurationSec) && resolvedDurationSec > 0) ? resolvedDurationSec : (item.duration_seconds ?? undefined)
        });
    }
    node.title = nodeName;

    const data = trackNodes.get(node.id);
    if (data) {
        Object.assign(data, {
            type: "sample",
            name: nodeName,
            filepath: item.filepath,
            repeat: inferred.repeat,
            warp: inferred.warp,
            sample_type: sampleType,
            stretch_mode: inferred.stretch_mode,
            original_bpm: originalBpm,
            target_bpm: targetBpm,
            bpm: targetBpm,
            key: resolvedKey,
            duration_seconds: (Number.isFinite(resolvedDurationSec) && resolvedDurationSec > 0) ? resolvedDurationSec : (item.duration_seconds ?? undefined),
            selected_items: typeof node.getPoolItems === 'function' ? node.getPoolItems() : data.selected_items,
        });
    }

    const graph = (window as any).editorGraph as LGraph;
    if (graph && !isGraphEvaluating()) {
        markNodeAndAncestorsInvalidated(graph, node.id);
    }
    node.setDirtyCanvas?.(true, true);
    window.dispatchEvent(new CustomEvent('arrangement-source-changed', {
        detail: { nodeId: node.id },
    }));
    window.dispatchEvent(new CustomEvent('node-properties-refreshed', {
        detail: { nodeId: node.id },
    }));
    return true;
}

const parsedMidiCache = new Map<string, any>();

async function applyLibraryItemToSequence(node: any, item: LibraryDragItem) {
    if (!node?.properties || !isSequenceSourceLibraryItem(item)) return false;

    const syncCachedPoolSteps = (seq: number[], params: any[], targetFp: string, targetId: any) => {
        const poolItems = typeof node.getPoolItems === 'function' ? node.getPoolItems() : [];
        for (const pItem of poolItems) {
            const pFp = String(pItem?.filepath || pItem?.absolute_path || '');
            if ((targetId != null && String(pItem?.id) === String(targetId)) || (targetFp && pFp === targetFp)) {
                pItem.sequence = [...seq];
                if (Array.isArray(params)) {
                    pItem.step_parameters = params.map((s: any) => ({ ...(s || {}) }));
                }
            }
        }
    };

    if (isInlinePoolItem(item)) {
        const seqName = item.name || 'Sequence';
        const seqSteps = Array.isArray(item.sequence) ? [...item.sequence] : [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0];
        const stepParams = Array.isArray(item.step_parameters) ? item.step_parameters.map((s: any) => ({ ...(s || {}) })) : undefined;
        if (typeof node.updateProperty === 'function') {
            node.updateProperty('is_inline', true);
            node.updateProperty('is_external', false);
            node.updateProperty('filepath', '');
            if (item.id != null) node.updateProperty('library_item_id', item.id);
            node.updateProperty('sequence_name', seqName);
            node.updateProperty('node_name', seqName);
            node.updateProperty('sequence', seqSteps);
            if (stepParams) node.updateProperty('step_parameters', stepParams);
        }
        const data = trackNodes.get(node.id);
        if (data) {
            data.name = seqName;
            data.filepath = '';
            data.sequence = [...seqSteps];
            if (stepParams) data.step_parameters = stepParams.map((s: any) => ({ ...(s || {}) }));
        }
        const graph = (window as any).editorGraph as LGraph;
        if (graph && !isGraphEvaluating()) markNodeAndAncestorsInvalidated(graph, node.id);
        node.setDirtyCanvas?.(true, true);
        window.dispatchEvent(new CustomEvent('arrangement-source-changed', { detail: { nodeId: node.id } }));
        window.dispatchEvent(new CustomEvent('node-properties-refreshed', { detail: { nodeId: node.id } }));
        return true;
    }

    const isExternal = isExternalPoolItem(item);
    if (isSavedSequenceLibraryItem(item)) {
        const response = await fetch('/api/sequence/parse', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filepath: item.filepath, file_id: isExternal ? undefined : item.id })
        });
        const document = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(document.detail || `Sequence loading failed (${response.status})`);
        if (typeof node.applySequenceDocument !== 'function') {
            throw new Error('Node cannot load saved sequence files');
        }
        node.applySequenceDocument(document);
        node.updateProperty('is_inline', false);
        node.updateProperty('is_external', isExternal);
        node.updateProperty('filepath', item.filepath);
        if (item.id != null) node.updateProperty('library_item_id', item.id);
        syncCachedPoolSteps(node.properties?.sequence || [], node.properties?.step_parameters || [], item.filepath, item.id);
        const graph = (window as any).editorGraph as LGraph;
        if (graph && !isGraphEvaluating()) markNodeAndAncestorsInvalidated(graph, node.id);
        node.setDirtyCanvas?.(true, true);
        window.dispatchEvent(new CustomEvent('arrangement-source-changed', {
            detail: { nodeId: node.id },
        }));
        window.dispatchEvent(new CustomEvent('node-properties-refreshed', {
            detail: { nodeId: node.id }
        }));
        return true;
    }

    let parsed = parsedMidiCache.get(item.filepath);
    if (!parsed) {
        const response = await fetch('/api/midi/parse', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filepath: item.filepath })
        });
        if (!response.ok) {
            throw new Error(`MIDI parsing failed (${response.status})`);
        }
        parsed = await response.json();
        if (Array.isArray(parsed?.sequence) && parsed.sequence.length > 0) {
            parsedMidiCache.set(item.filepath, parsed);
        }
    }
    if (!Array.isArray(parsed.sequence) || parsed.sequence.length === 0) {
        throw new Error("MIDI file did not contain a playable sequence");
    }

    const sourceName = item.name || item.filepath.split(/[\\/]/).pop() || "Sequence";
    const nodeName = sourceName.replace(/\.(?:mid|midi)$/i, '') || "Sequence";

    if (typeof node.updateProperty === 'function') {
        node.updateProperty('is_inline', false);
        node.updateProperty('is_external', isExternal);
        node.updateProperty('node_name', nodeName);
        node.updateProperty('sequence_name', nodeName);
        node.updateProperty('filepath', item.filepath);
        if (item.id != null) node.updateProperty('library_item_id', item.id);
        node.updateProperty('sequence', [...parsed.sequence]);
        if (Array.isArray(parsed.step_parameters)) {
            node.updateProperty('step_parameters', parsed.step_parameters.map((step: any) => ({ ...step })));
        }
        if (parsed.bpm || item.bpm) {
            node.updateProperty('original_bpm', parsed.bpm || item.bpm || 120);
        }
    } else {
        Object.assign(node.properties, {
            node_name: nodeName,
            sequence_name: nodeName,
            node_type: "sequence",
            filepath: item.filepath,
            library_item_id: item.id ?? node.properties.library_item_id,
            is_external: isExternal,
            is_inline: false,
            sequence: [...parsed.sequence],
            step_parameters: Array.isArray(parsed.step_parameters)
                ? parsed.step_parameters.map((step: any) => ({ ...step }))
                : node.properties.step_parameters,
            original_bpm: parsed.bpm || item.bpm || node.properties.original_bpm || 120
        });
        node.title = nodeName;
    }
    syncCachedPoolSteps(parsed.sequence, parsed.step_parameters || node.properties.step_parameters, item.filepath, item.id);

    const data = trackNodes.get(node.id);
    if (data) {
        data.name = nodeName;
        data.filepath = item.filepath;
        data.sequence = [...parsed.sequence];
        data.step_parameters = Array.isArray(parsed.step_parameters)
            ? parsed.step_parameters.map((step: any) => ({ ...step }))
            : node.properties.step_parameters;
        data.original_bpm = parsed.bpm || item.bpm || data.original_bpm || 120;
    }

    const graph = (window as any).editorGraph as LGraph;
    if (graph && !isGraphEvaluating()) {
        markNodeAndAncestorsInvalidated(graph, node.id);
    }
    node.setDirtyCanvas?.(true, true);
    window.dispatchEvent(new CustomEvent('arrangement-source-changed', {
        detail: { nodeId: node.id },
    }));
    window.dispatchEvent(new CustomEvent('node-properties-refreshed', {
        detail: { nodeId: node.id }
    }));
    return true;
}
(window as any).applyLibraryItemToSequence = applyLibraryItemToSequence;

function addLibraryItemsToPool(node: any, items: LibraryDragItem[]) {
    if (!node?.properties || items.length === 0) return false;

    const existing = Array.isArray(node.properties.selected_items) ? node.properties.selected_items : [];
    const byKey = new Map<string, any>();
    for (const item of existing) {
        const key = getPoolItemIdentityKey(item);
        if (key) byKey.set(key, item);
    }
    for (const item of items) {
        const isExt = isExternalPoolItem(item);
        const isInline = isInlinePoolItem(item);
        if (!isExt && !isInline && (item.id == null || !String(item.id).trim())) {
            throw new Error('Cannot add a library item without its GAIA id to an Asset Pool');
        }
        const key = getPoolItemIdentityKey(item);
        const already = key ? byKey.get(key) : null;
        const baseName = item.name || (item.filepath ? item.filepath.split(/[\\/]/).pop() : 'Sequence') || 'Item';
        const dedupedName = already?.name || deduplicatePoolItemName(baseName, [...byKey.values()], key);
        const poolItem: Record<string, any> = {
            id: item.id ?? (isExt ? `ext:${item.filepath}` : `inline:${Date.now()}`),
            absolute_path: isInline ? '' : item.filepath,
            filepath: isInline ? '' : item.filepath,
            name: dedupedName,
            type: item.itemType || (isInline || isSavedSequenceLibraryItem(item) ? "sequence" : isMidiLibraryItem(item) ? "midi" : "audio"),
            key: item.key || null,
            bpm: item.bpm || null,
            duration_seconds: item.duration_seconds || null,
            is_external: isExt,
            is_inline: isInline,
            source: isInline ? 'inline' : isExt ? 'external' : 'gaia',
        };
        if (isInline || Array.isArray(item.sequence)) {
            poolItem.sequence = Array.isArray(item.sequence) ? [...item.sequence] : undefined;
        }
        if (isInline || Array.isArray(item.step_parameters)) {
            poolItem.step_parameters = Array.isArray(item.step_parameters)
                ? item.step_parameters.map((s: any) => ({ ...(s || {}) }))
                : undefined;
        }
        if (key) byKey.set(key, poolItem);
    }

    const selectedItems = [...byKey.values()];
    const nextSeed = node.properties.seed ?? 42;
    if (typeof node.updateProperty === 'function') {
        node.updateProperty('selected_items', selectedItems);
        node.updateProperty('seed', nextSeed);
    } else {
        node.properties.selected_items = selectedItems;
        node.properties.seed = nextSeed;
    }
    const data = trackNodes.get(node.id);
    if (data) {
        data.selected_items = selectedItems;
        data.seed = node.properties.seed;
    }
    node.setDirtyCanvas?.(true, true);
    window.dispatchEvent(new CustomEvent('item-pool-preview-refresh', { detail: { nodeId: node.id } }));
    return true;
}

function findDirectSampleChild(parentId: number) {
    const graph = (window as any).editorGraph as LGraph;
    const parentData = trackNodes.get(parentId);
    if (!graph || !parentData) return null;

    for (const childId of parentData.children) {
        const child = graph.getNodeById(childId);
        if (child?.type === "Audio/Sample") return child;
    }
    return null;
}

async function attachLibrarySampleToSequence(sequenceNode: any, item: LibraryDragItem) {
    let sampleNode: any = findDirectSampleChild(sequenceNode.id);
    if (!sampleNode) {
        sampleNode = addChildNode(sequenceNode.id, "sample", false);
    }
    if (!sampleNode) return false;

    const applied = await applyLibraryItemToSample(sampleNode, item);
    if (applied) {
        syncGraphHierarchy();
        updateGraphNodeCollapsing();
    }
    return applied;
}

async function applyLibraryDropToNode(node: any, items: LibraryDragItem[]) {
    if (!node || items.length === 0) return false;
    const nodeName = String(node.properties?.node_name || node.title || 'node');
    return await withHistoryTransactionAsync(
        { label: `Drop ${items[0]?.name || 'asset'} onto ${nodeName}`, category: 'topology', nodeId: node.id, nodeName },
        async () => {
            const nodeKind = node.getNodeType?.() || node.properties?.node_type;

            if (nodeKind === "sample") {
                const audioItems = items.filter(item => !isSequenceSourceLibraryItem(item));
                if (audioItems.length === 0) return false;
                if (typeof node.loadDroppedItemsIntoSlots === 'function') {
                    await node.loadDroppedItemsIntoSlots(audioItems);
                    const graph = (window as any).editorGraph as LGraph;
                    if (graph && !isGraphEvaluating()) markNodeAndAncestorsInvalidated(graph, node.id);
                    node.setDirtyCanvas?.(true, true);
                    window.dispatchEvent(new CustomEvent('arrangement-source-changed', { detail: { nodeId: node.id } }));
                    window.dispatchEvent(new CustomEvent('node-properties-refreshed', { detail: { nodeId: node.id } }));
                    return true;
                }
                return await applyLibraryItemToSample(node, audioItems[0]);
            }

            if (nodeKind === "sequence") {
                let applied = false;
                const seqItems = items.filter(isSequenceSourceLibraryItem);
                const audioItems = items.filter(item => !isSequenceSourceLibraryItem(item));
                if (seqItems.length > 0) {
                    if (typeof node.loadDroppedItemsIntoSlots === 'function') {
                        await node.loadDroppedItemsIntoSlots(seqItems);
                        applied = true;
                    } else {
                        applied = await applyLibraryItemToSequence(node, seqItems[0]) || applied;
                    }
                }
                if (audioItems.length > 0) {
                    applied = await attachLibrarySampleToSequence(node, audioItems[0]) || applied;
                }
                return applied;
            }

            if (nodeKind === "asset_filter") {
                return addLibraryItemsToPool(node, items);
            }

            // Track and arrangement nodes are containers: dropped assets become connected children.
            let applied = false;
            for (const item of items) {
                if (isSequenceSourceLibraryItem(item)) {
                    const sequence = addChildNode(node.id, "sequence", false);
                    if (sequence) {
                        if (typeof (sequence as any).loadDroppedItemsIntoSlots === 'function') {
                            await (sequence as any).loadDroppedItemsIntoSlots([item]);
                        } else {
                            await applyLibraryItemToSequence(sequence, item);
                        }
                        applied = true;
                    }
                } else {
                    const sample = addChildNode(node.id, "sample", false);
                    if (sample) applied = await applyLibraryItemToSample(sample, item) || applied;
                }
            }
            if (applied) {
                syncGraphHierarchy();
                updateGraphNodeCollapsing();
            }
            return applied;
        }
    );
}

async function addLibraryItemsToCanvas(items: LibraryDragItem[], canvasPos?: [number, number]) {
    if (items.length === 0) return;
    const summaryLabel = items.length === 1 ? `Add ${items[0].name}` : `Add ${items.length} items`;
    await withHistoryTransactionAsync({ label: summaryLabel, category: 'topology' }, async () => {
        for (let index = 0; index < items.length; index++) {
            const item = items[index];
            const pos: [number, number] | undefined = canvasPos
                ? [canvasPos[0] + index * 90, canvasPos[1]]
                : undefined;
            if (isSequenceSourceLibraryItem(item)) {
                const sequence = addRootNode("sequence", pos, item.filepath, item.name, item.key || undefined, item.bpm || undefined);
                if (sequence) {
                    if (typeof (sequence as any).loadDroppedItemsIntoSlots === 'function') {
                        await (sequence as any).loadDroppedItemsIntoSlots([item]);
                    } else {
                        await applyLibraryItemToSequence(sequence, item);
                    }
                }
            } else {
                const sample = addRootNode("sample", pos, item.filepath, item.name, item.key || undefined, item.bpm || undefined);
                if (sample) await applyLibraryItemToSample(sample, item);
            }
        }
    });
}

type StageSaveState = 'loading' | 'saved' | 'saving' | 'unsaved' | 'error';

let stageSaveStatus: HTMLElement | null = null;
let stageSaveTimer: number | null = null;
let stageSaveInFlight = false;
let stageSaveCompletion: Promise<void> | null = null;
let resolveStageSaveCompletion: (() => void) | null = null;
let stageSaveQueued = false;
let stageHydrating = false;
let stageReady = false;
let lastSavedStageFingerprint: string | null = null;
const DEFAULT_STAGE_SAVE_DELAY_MS = 2500;
const STAGE_SAVE_ERROR_COOLDOWN_MS = 8000;
let lastStageSaveErrorAt = 0;
let lastStageSaveErrorMessage: string | null = null;

const GAIA_API_BASE = (() => {
    try {
        if (typeof window !== 'undefined') {
            const raw = new URLSearchParams(window.location.search).get('gaia_url')?.trim();
            if (raw && /^https?:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/i.test(raw)) {
                return raw.replace(/\/+$/, '');
            }
        }
    } catch {
        // fallback to default
    }
    return 'http://127.0.0.1:8001';
})();
let linkedGaiaProjectId: number | null = null;
let linkedGaiaProjectTitle: string | null = null;
const sinLockClientId = (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function')
    ? crypto.randomUUID()
    : `sin-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
let lockedGaiaProjectId: number | null = null;
let gaiaLockHeartbeatTimer: number | null = null;

function sendGaiaLockAcquire(projectId: number) {
    void fetch(`${GAIA_API_BASE}/editor/locks/${encodeURIComponent(String(projectId))}/acquire`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ client_id: sinLockClientId, owner: 'sin' }),
    }).catch(() => { });
}

function acquireGaiaProjectLock(projectId: number) {
    if (lockedGaiaProjectId !== null && lockedGaiaProjectId !== projectId) {
        releaseGaiaProjectLock(lockedGaiaProjectId);
    }
    lockedGaiaProjectId = projectId;
    sendGaiaLockAcquire(projectId);
    if (gaiaLockHeartbeatTimer !== null) {
        window.clearInterval(gaiaLockHeartbeatTimer);
    }
    gaiaLockHeartbeatTimer = window.setInterval(() => {
        if (lockedGaiaProjectId !== null) {
            sendGaiaLockAcquire(lockedGaiaProjectId);
        }
    }, 5000);
}

function releaseGaiaProjectLock(projectId?: number | null, { useBeacon = false }: { useBeacon?: boolean } = {}) {
    const pid = projectId ?? lockedGaiaProjectId;
    if (pid == null) return;
    if (lockedGaiaProjectId === pid) {
        lockedGaiaProjectId = null;
        if (gaiaLockHeartbeatTimer !== null) {
            window.clearInterval(gaiaLockHeartbeatTimer);
            gaiaLockHeartbeatTimer = null;
        }
    }
    const url = `${GAIA_API_BASE}/editor/locks/${encodeURIComponent(String(pid))}/release?client_id=${encodeURIComponent(sinLockClientId)}`;
    if (useBeacon && typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
        const sent = navigator.sendBeacon(url, new Blob([sinLockClientId], { type: 'text/plain' }));
        if (sent) return;
    }
    void fetch(url, { method: 'POST', keepalive: true }).catch(() => { });
}

document.addEventListener('visibilitychange', () => {
    if (!document.hidden && lockedGaiaProjectId !== null) {
        sendGaiaLockAcquire(lockedGaiaProjectId);
    }
});

const historyManager = new HistoryManager();
(window as any).historyManager = historyManager;
let historyTransactionDepth = 0;

function captureEditorHistoryState(graph?: LGraph | null): HistoryStatePayload | null {
    const targetGraph = graph || ((window as any).editorGraph as LGraph | undefined);
    if (!targetGraph) return null;
    return {
        liteGraph: serializeWorkspaceGraph(targetGraph),
        snapshotState: snapshotController.exportHistoryState(),
    };
}

function resetEditorHistoryBaseline(
    graph: LGraph,
    persisted?: any,
    baselineLabel: string = 'Session opened'
): void {
    const initialState = captureEditorHistoryState(graph);
    if (!initialState) return;
    historyManager.reset(initialState, persisted ?? null, baselineLabel);
}

function recordEditorHistoryEdit(meta: HistoryRecordMeta, graph?: LGraph | null): boolean {
    if (!stageReady || stageHydrating || isGraphEvaluating() || snapshotController.isApplyingSnapshot() || historyManager.isApplying()) {
        return false;
    }
    if (historyTransactionDepth > 0) {
        return false;
    }
    const nextState = captureEditorHistoryState(graph);
    if (!nextState) return false;
    return historyManager.recordEdit(meta, nextState);
}

function withHistoryTransactionSync<T>(meta: HistoryRecordMeta, fn: () => T, graph?: LGraph | null): T {
    historyTransactionDepth += 1;
    try {
        return fn();
    } finally {
        historyTransactionDepth = Math.max(0, historyTransactionDepth - 1);
        if (historyTransactionDepth === 0) {
            recordEditorHistoryEdit(meta, graph);
        }
    }
}

async function withHistoryTransactionAsync<T>(meta: HistoryRecordMeta, fn: () => Promise<T>, graph?: LGraph | null): Promise<T> {
    historyTransactionDepth += 1;
    try {
        return await fn();
    } finally {
        historyTransactionDepth = Math.max(0, historyTransactionDepth - 1);
        if (historyTransactionDepth === 0) {
            recordEditorHistoryEdit(meta, graph);
        }
    }
}

function computeTopologySignature(graphLike: any): string {
    if (!graphLike) return '';
    const nodesArr: any[] = Array.isArray(graphLike._nodes)
        ? graphLike._nodes
        : (Array.isArray(graphLike.nodes) ? graphLike.nodes : []);
    const nodeSig = nodesArr
        .filter(Boolean)
        .map((n: any) => `${n.id}:${n.type || ''}`)
        .sort()
        .join(',');

    const linksRaw = graphLike.links;
    const linksArr: any[] = Array.isArray(linksRaw)
        ? linksRaw
        : (linksRaw && typeof linksRaw === 'object' ? Object.values(linksRaw) : []);
    const linkSig = linksArr
        .filter(Boolean)
        .map((l: any) => Array.isArray(l)
            ? `${l[1]}:${l[2]}->${l[3]}:${l[4]}`
            : `${l.origin_id}:${l.origin_slot}->${l.target_id}:${l.target_slot}`)
        .sort()
        .join(',');

    return `${nodeSig}#${linkSig}`;
}

function applyHistoryStateToEditor(state: HistoryStatePayload): void {
    const graph = (window as any).editorGraph as LGraph | undefined;
    const canvas = (window as any).editorCanvas as LGraphCanvas | undefined;
    if (!graph || !state?.liteGraph) return;

    const prevHydrating = stageHydrating;
    stageHydrating = true;
    historyManager.withApplying(() => {
        try {
            const currentSig = computeTopologySignature(graph);
            const targetSig = computeTopologySignature(state.liteGraph);
            const sameTopology = currentSig === targetSig;

            if (sameTopology) {
                const targetNodesById = new Map<number, any>();
                for (const sn of (state.liteGraph.nodes || [])) {
                    if (sn && sn.id != null) targetNodesById.set(Number(sn.id), sn);
                }

                if (state.liteGraph.extra) {
                    (graph as any).extra = JSON.parse(JSON.stringify(state.liteGraph.extra));
                }

                for (const ln of (((graph as any)._nodes || []) as any[])) {
                    if (!ln) continue;
                    const sn = targetNodesById.get(Number(ln.id));
                    if (!sn) continue;
                    if (Array.isArray(sn.pos) && sn.pos.length >= 2 && ln.pos) {
                        ln.pos[0] = Number(sn.pos[0]);
                        ln.pos[1] = Number(sn.pos[1]);
                    }
                    if (Array.isArray(sn.size) && sn.size.length >= 2 && ln.size) {
                        ln.size[0] = Number(sn.size[0]);
                        ln.size[1] = Number(sn.size[1]);
                    }
                    if (sn.title !== undefined) {
                        ln.title = sn.title;
                    }
                    ln.properties = JSON.parse(JSON.stringify(sn.properties || {}));
                    if (typeof ln.properties?.active_slot === 'number') {
                        ln.activeSlotIndex = ln.properties.active_slot;
                    }
                    ln._cachedCompositedBuffer = null;
                    ln._cachedMixedInput = null;
                    ln._cachedGainedBuffer = null;
                    ln._cachedSlotBuffersMap = null;
                    ln._lastRenderedBuffer = null;
                    delete ln.manifestStemBuffer;
                    delete ln.realtimePeaks;
                    ln.invalidateDownstreamVisualCaches?.();
                    ln.isInvalidated = true;
                    if (typeof ln.computeSize === 'function') {
                        ln.size = ln.computeSize();
                    }
                    if ('isVisualizationActive' in ln) {
                        ln.resizable = Boolean(ln.isVisualizationActive);
                    }
                    ln.updateButtonLayout?.();
                    ln.setDirtyCanvas?.(true, true);
                }

                loadGlobalFreezeFromGraph(state.liteGraph, graph);
                rebuildTrackNodesFromGraph(graph);
                loadGlobalParametersFromGraph(graph);
                updateGraphNodeCollapsing();
                snapshotController.restoreHistoryState(state.snapshotState, graph, {
                    applyToGraph: false,
                    restoreLayout: false,
                });
                syncGraphHierarchy(graph);

                for (const ln of (((graph as any)._nodes || []) as any[])) {
                    if (ln?.id != null) {
                        window.dispatchEvent(new CustomEvent('node-properties-refreshed', {
                            detail: { nodeId: ln.id, fromHistory: true },
                        }));
                    }
                }
            } else {
                const prevActiveId = activeParamNodeId;
                closeAllParamWindows();
                activeParamNodeId = null;
                graph.configure(prepareWorkspaceGraph(state.liteGraph));
                loadGlobalFreezeFromGraph(state.liteGraph, graph);
                rebuildTrackNodesFromGraph(graph);
                loadGlobalParametersFromGraph(graph);
                updateGraphNodeCollapsing();
                snapshotController.restoreHistoryState(state.snapshotState, graph, {
                    applyToGraph: false,
                    restoreLayout: false,
                });
                syncGraphHierarchy(graph);

                if (prevActiveId != null) {
                    const restoredNode = graph.getNodeById(prevActiveId);
                    if (restoredNode) {
                        openParamWindow(restoredNode);
                    }
                }
            }

            renderGlobalPathBar?.();
            timelineViewInstance?.scheduleModelRefresh();
            canvas?.setDirty(true, true);
            updateWorkspaceContextIndicator();

            fetch('/api/preview/invalidate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ node_ids: [] }),
            }).catch(() => { });
            pendingGlobalParamInvalidation = true;
            scheduleSettledParameterUpdate(80);
        } finally {
            stageHydrating = prevHydrating;
        }
    });
    scheduleStageSave();
}

function performUndo(): boolean {
    const result = historyManager.undo();
    if (!result) return false;
    applyHistoryStateToEditor(result.state);
    runtimeLog(`Undo: ${result.undoneLabel}`, 'common');
    return true;
}

function performRedo(): boolean {
    const result = historyManager.redo();
    if (!result) return false;
    applyHistoryStateToEditor(result.state);
    runtimeLog(`Redo: ${result.redoneLabel}`, 'common');
    return true;
}

function jumpToHistoryStep(index: number): boolean {
    const result = historyManager.jumpToStep(index);
    if (!result) return false;
    applyHistoryStateToEditor(result.state);
    runtimeLog(`History jump: ${result.step.label}`, 'common');
    return true;
}

const historyBadgeManager = headerHistorySlot
    ? new HistoryBadgeManager(headerHistorySlot, historyManager, {
        onUndo: () => { performUndo(); },
        onRedo: () => { performRedo(); },
        onJumpToStep: (idx) => { jumpToHistoryStep(idx); },
    })
    : null;
(window as any).historyBadgeManager = historyBadgeManager;

window.addEventListener('pointerup', () => {
    historyManager.breakCoalesce();
}, true);
window.addEventListener('change', () => {
    historyManager.breakCoalesce();
}, true);

const snapshotController = new SnapshotController({
    getGraph: () => (window as any).editorGraph ?? null,
    gaiaApiBase: GAIA_API_BASE,
    getHistoryPayloadForSave: () => historyManager.exportPayloadForSave('sin'),
    onSaveSuccess: (serverHistory) => {
        historyManager.markSaved('sin', serverHistory ?? null);
    },
    onSnapshotMutated: ({ label, snapshotId }) => {
        recordEditorHistoryEdit({ label, category: 'snapshot', snapshotId });
    },
    onApplyEffectiveComplete: ({ resetTimelineZoom, snapshotChanged, hydrating }) => {
        const graph = (window as any).editorGraph as LGraph | undefined;
        const canvas = (window as any).editorCanvas as LGraphCanvas | undefined;
        if (hydrating || stageHydrating) {
            if (graph && snapshotChanged) {
                rebuildTrackNodesFromGraph(graph);
            }
            renderGlobalPathBar?.();
            canvas?.setDirty(true, true);
            return;
        }
        if (snapshotChanged) {
            clearActiveWorkspaceManifest({ keepPeaks: true });
            fieldOperatorOverlayState.notifyContextChanged(snapshotController.getActiveSnapshotId());
        } else {
            fieldOperatorOverlayState.notifyContextChanged();
        }
        if (resetTimelineZoom) {
            timelineViewInstance?.resetZoomToFit();
        } else {
            timelineViewInstance?.scheduleModelRefresh();
        }
        renderGlobalPathBar?.();
        canvas?.setDirty(true, true);
        if (graph) {
            rebuildTrackNodesFromGraph(graph);
            SampleNode.propagateKeyMatch(graph);
            void preloadSubtreeAssets(graph);
            // Re-sync settled realtime audio plan so playback & master waveform immediately reflect the active snapshot
            pendingGlobalParamInvalidation = true;
            scheduleSettledParameterUpdate(80);
        }
    },
    onSaveStandalone: async () => {
        const targetName = currentWorkspaceName?.trim() || workspacePresetSelect?.value?.trim();
        if (targetName) {
            await saveWorkspacePreset(targetName);
        } else {
            await saveCurrentStage();
        }
    },
    onNotifyStatus: (message, isError) => {
        runtimeLog(message, isError ? 'error' : 'common');
    },
});
setActiveSnapshotController(snapshotController);
(window as any).snapshotController = snapshotController;
const snapshotFooterManager = footerSnapshotSlot
    ? new SnapshotFooterManager(footerSnapshotSlot, snapshotController)
    : null;
(window as any).snapshotFooterManager = snapshotFooterManager;

function updateWorkspaceContextIndicator() {
    const snapState = snapshotController.getState();
    const isGaia = snapState.mode === 'gaia' && snapState.projectId !== null;
    topHeader.classList.toggle('is-gaia-project', isGaia);

    if (isGaia) {
        workspaceContextEl.className = 'sin-workspace-context is-gaia';
        workspaceContextBadge.textContent = 'GAIA PROJECT';
        workspaceContextTitle.textContent = snapState.projectTitle;
        workspaceContextTitle.title = `Linked GAIA Project #${snapState.projectId}: ${snapState.projectTitle} (not a standalone SIN save)`;
        workspaceContextDirty.hidden = !snapState.dirty;
        workspaceContextCloseBtn.hidden = false;
        closeGaiaProjectBtn.hidden = false;
        saveWorkspaceBtn.textContent = 'Save GAIA Project';
        document.title = `${snapState.dirty ? '● ' : ''}GAIA: ${snapState.projectTitle} — SIN`;
    } else if (currentWorkspaceName?.trim()) {
        const saveName = currentWorkspaceName.trim();
        workspaceContextEl.className = 'sin-workspace-context is-save';
        workspaceContextBadge.textContent = 'SAVE';
        workspaceContextTitle.textContent = saveName;
        workspaceContextTitle.title = `Standalone SIN save: ${saveName}`;
        workspaceContextDirty.hidden = !snapState.dirty;
        workspaceContextCloseBtn.hidden = true;
        closeGaiaProjectBtn.hidden = true;
        saveWorkspaceBtn.textContent = 'Save';
        document.title = `${saveName} — SIN`;
    } else {
        workspaceContextEl.className = 'sin-workspace-context is-stage';
        workspaceContextBadge.textContent = 'STAGE';
        workspaceContextTitle.textContent = 'Standalone';
        workspaceContextTitle.title = 'Unsaved standalone SIN stage';
        workspaceContextDirty.hidden = !snapState.dirty;
        workspaceContextCloseBtn.hidden = true;
        closeGaiaProjectBtn.hidden = true;
        saveWorkspaceBtn.textContent = 'Save';
        document.title = 'SIN Node Canvas';
    }
}

snapshotController.subscribe(() => {
    updateWorkspaceContextIndicator();
});
updateWorkspaceContextIndicator();

async function closeGaiaProject() {
    if (!snapshotController.isGaiaProject()) return;
    if (!(await guardUnsavedChanges('close GAIA project'))) return;
    const graph = (window as any).editorGraph as LGraph | undefined;
    const canvas = (window as any).editorCanvas as LGraphCanvas | undefined;
    fileMenu.open = false;
    releaseGaiaProjectLock();
    linkedGaiaProjectId = null;
    linkedGaiaProjectTitle = null;
    currentWorkspaceName = null;
    if (window.location.search.includes('gaia_project=')) {
        window.history.replaceState(null, '', window.location.pathname);
    }
    if (graph && canvas) {
        closeAllParamWindows();
        activeParamNodeId = null;
        clearActiveWorkspaceManifest();
        graph.clear();
        trackNodes.clear();
        await restoreCurrentStage(graph, canvas);
        renderGlobalPathBar?.();
        timelineViewInstance?.resetZoomToFit();
        canvas.setDirty(true, true);
    } else {
        updateWorkspaceContextIndicator();
    }
    updateWorkspaceContextIndicator();
    window.dispatchEvent(new CustomEvent('project-name-changed', {
        detail: { projectName: getCurrentProjectName() }
    }));
}

workspaceContextCloseBtn.addEventListener('click', () => {
    void closeGaiaProject();
});
closeGaiaProjectBtn.addEventListener('click', () => {
    void closeGaiaProject();
});

async function guardUnsavedChanges(nextActionLabel: string): Promise<boolean> {
    if (!snapshotController.isDirty()) return true;
    const choice = await promptUnsavedChanges(snapshotController.getProjectTitle(), nextActionLabel);
    if (choice === 'cancel') return false;
    if (choice === 'save') {
        return await snapshotController.save();
    }
    return true;
}

window.addEventListener('keydown', (e: KeyboardEvent) => {
    if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 's') {
        e.preventDefault();
        if (snapshotController.isGaiaProject() || snapshotController.getSnapshots().length > 0) {
            void snapshotController.save();
        } else {
            void handleSaveWorkspace();
        }
    }
});

window.addEventListener('beforeunload', (e: BeforeUnloadEvent) => {
    if (snapshotController.isDirty()) {
        e.preventDefault();
        e.returnValue = '';
    }
});

function setStageSaveState(state: StageSaveState, title?: string) {
    if (!stageSaveStatus) return;
    const labels: Record<StageSaveState, string> = {
        loading: 'Loading last stage',
        saved: 'All changes saved',
        saving: 'Saving current stage',
        unsaved: 'Changes waiting to be saved',
        error: 'Could not save current stage'
    };
    const label = title || labels[state];
    stageSaveStatus.dataset.state = state;
    stageSaveStatus.title = label;
    stageSaveStatus.setAttribute('aria-label', label);
}

function createCurrentStage(graph: LGraph) {
    writeGlobalFreezeToGraph(graph);
    const graphData = serializeWorkspaceGraph(graph);
    if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot() && !snapshotController.isGaiaProject()) {
        snapshotController.syncLayoutFromLiteGraph(graph, { silent: true });
    }
    const snapState = !snapshotController.isGaiaProject()
        ? snapshotController.exportStandaloneSnapshotState()
        : null;
    const historyMeta = historyManager.exportPayloadForSave('autosave');
    return {
        fingerprint: JSON.stringify(graphData),
        stage: {
            version: WORKSPACE_PRESET_VERSION,
            savedAt: new Date().toISOString(),
            frozen: Boolean(isGlobalFreezeActive),
            ...(snapState ? { snapshots_state: snapState } : {}),
            history: historyMeta,
            graph: graphData
        }
    };
}

function cancelScheduledStageSave() {
    if (stageSaveTimer !== null) {
        window.clearTimeout(stageSaveTimer);
        stageSaveTimer = null;
    }
    stageSaveQueued = false;
}

function scheduleStageSave(delay = DEFAULT_STAGE_SAVE_DELAY_MS) {
    if (!stageReady || stageHydrating || isGraphEvaluating() || snapshotController.isApplyingSnapshot()) return;
    // Linked GAIA projects use explicit Save / Revert (footer Save button or Cmd+S) to protect project.json
    if (snapshotController.isGaiaProject()) {
        setStageSaveState(snapshotController.isDirty() ? 'unsaved' : 'saved', `GAIA: ${snapshotController.getProjectTitle()}`);
        return;
    }
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;

    const current = createCurrentStage(graph);
    if (current.fingerprint === lastSavedStageFingerprint) {
        if (!stageSaveInFlight) setStageSaveState('saved');
        return;
    }

    setStageSaveState('unsaved');
    if (stageSaveTimer !== null) window.clearTimeout(stageSaveTimer);

    let effectiveDelay = delay;
    // For non-immediate auto-saves, back off if an error occurred recently to avoid hammering the network
    if (delay > 0 && lastStageSaveErrorAt > 0) {
        const elapsedSinceError = performance.now() - lastStageSaveErrorAt;
        if (elapsedSinceError < STAGE_SAVE_ERROR_COOLDOWN_MS) {
            effectiveDelay = Math.max(delay, STAGE_SAVE_ERROR_COOLDOWN_MS - elapsedSinceError);
        }
    }

    stageSaveTimer = window.setTimeout(() => {
        stageSaveTimer = null;
        void saveCurrentStage();
    }, effectiveDelay);
}

async function saveCurrentStage() {
    if (!stageReady || stageHydrating) return;
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    if (stageSaveInFlight) {
        stageSaveQueued = true;
        return;
    }

    const current = createCurrentStage(graph);
    if (current.fingerprint === lastSavedStageFingerprint) {
        setStageSaveState('saved');
        return;
    }

    stageSaveInFlight = true;
    stageSaveCompletion = new Promise<void>(resolve => { resolveStageSaveCompletion = resolve; });
    setStageSaveState('saving');
    const saveStartedAt = performance.now();
    runtimeLog('Saving current stage started', 'debug');
    let saveFailed = false;
    try {
        if (snapshotController.isGaiaProject()) {
            const ok = await snapshotController.save();
            if (!ok) throw new Error(snapshotController.getState().lastError || 'Could not save GAIA project session');
            lastSavedStageFingerprint = current.fingerprint;
            lastStageSaveErrorAt = 0;
            lastStageSaveErrorMessage = null;
            setStageSaveState('saved', `GAIA: ${snapshotController.getProjectTitle()}`);
            runtimeLog(`Saved GAIA project #${linkedGaiaProjectId} session (${Math.round(performance.now() - saveStartedAt)} ms)`, 'debug');
        } else {
            const response = await fetch('/api/stage', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ stage: current.stage })
            });
            if (!response.ok) {
                const data = await response.json().catch(() => ({}));
                throw new Error(data.detail || `Could not save current stage (${response.status})`);
            }
            lastSavedStageFingerprint = current.fingerprint;
            lastStageSaveErrorAt = 0;
            lastStageSaveErrorMessage = null;
            historyManager.markSaved('autosave');
            const latest = createCurrentStage(graph).fingerprint;
            setStageSaveState(latest === lastSavedStageFingerprint ? 'saved' : 'unsaved');
            runtimeLog(`Saving current stage complete (${Math.round(performance.now() - saveStartedAt)} ms)`, 'debug');
        }
    } catch (error) {
        saveFailed = true;
        lastStageSaveErrorAt = performance.now();
        console.error('Could not auto-save current stage', error);
        setStageSaveState('error');
        const message = error instanceof Error ? error.message : String(error);
        if (message !== lastStageSaveErrorMessage) {
            runtimeLog(`Saving current stage failed: ${message}`, 'error');
            lastStageSaveErrorMessage = message;
        }
    } finally {
        stageSaveInFlight = false;
        const resolveCompletion = resolveStageSaveCompletion;
        resolveStageSaveCompletion = null;
        stageSaveCompletion = null;
        resolveCompletion?.();
        if (stageSaveQueued) {
            stageSaveQueued = false;
            scheduleStageSave(saveFailed ? STAGE_SAVE_ERROR_COOLDOWN_MS : DEFAULT_STAGE_SAVE_DELAY_MS);
        }
    }
}

function isAbsoluteFilesystemPath(pathStr: string): boolean {
    return /^(\/|\\|[A-Za-z]:[\\/])/.test(pathStr);
}

function hydrateGaiaWorkspaceFromSession(rawGraph: any, gaiaSession: any): any {
    if (!rawGraph || typeof rawGraph !== 'object') return rawGraph;
    const projectRoot = typeof gaiaSession?.project_root === 'string'
        ? gaiaSession.project_root.replace(/[\\/]+$/, '')
        : '';
    const layers = Array.isArray(gaiaSession?.layers) ? gaiaSession.layers : [];
    const layerByItemId = new Map<string, any>();
    const layerByRelPath = new Map<string, any>();
    for (const layer of layers) {
        if (!layer || typeof layer !== 'object') continue;
        if (layer.item_id != null) {
            layerByItemId.set(String(layer.item_id), layer);
        }
        if (typeof layer.filepath === 'string' && layer.filepath.trim()) {
            layerByRelPath.set(layer.filepath.replace(/\\/g, '/'), layer);
        }
    }

    const resolvePathInfo = (rawPath: unknown, itemIdHint?: unknown): { path: string; layer?: any } => {
        const rawStr = typeof rawPath === 'string' ? rawPath.trim() : '';
        const normStr = rawStr.replace(/\\/g, '/');
        const cleanedHint = (itemIdHint != null && !String(itemIdHint).startsWith('ext:')) ? String(itemIdHint) : '';
        const layer = (cleanedHint ? layerByItemId.get(cleanedHint) : undefined)
            || (normStr ? layerByRelPath.get(normStr) : undefined);
        if (layer?.absolute_path) {
            return { path: String(layer.absolute_path), layer };
        }
        if (rawStr && !isAbsoluteFilesystemPath(rawStr) && projectRoot) {
            return { path: `${projectRoot}/${normStr.replace(/^\/+/, '')}`, layer };
        }
        return { path: rawStr, layer };
    };

    if (!rawGraph.extra || typeof rawGraph.extra !== 'object') rawGraph.extra = {};
    const gp = rawGraph.extra.global_parameters;
    if (gp && typeof gp === 'object') {
        if (typeof gp.total_bars === 'string') {
            const normBars = gp.total_bars.trim().toLowerCase();
            if (normBars === 'auto' || normBars === 'free') {
                gp.total_bars = -1;
            }
        }
    }
    const globalIsFree = gp && typeof gp === 'object' && Number(gp.total_bars) <= 0;

    if (Array.isArray(rawGraph.nodes)) {
        for (const node of rawGraph.nodes) {
            if (!node || typeof node !== 'object' || !node.properties || typeof node.properties !== 'object') continue;
            const props = node.properties;
            const nodeType = String(props.node_type || '');
            const isTrack = node.type === 'Audio/Track' || nodeType === 'track';
            if (isTrack && typeof props.total_bars === 'string') {
                const tb = props.total_bars.trim().toLowerCase();
                if (tb === 'auto' || tb === 'free') {
                    props.total_bars = globalIsFree ? 'global' : -1;
                }
            }

            const hintId = props.asset_ref ?? props.library_item_id;
            const isSample = node.type === 'Audio/Sample' || nodeType === 'sample';
            const isPool = node.type === 'Audio/AssetFilter' || nodeType === 'asset_filter';

            // Recover SampleNode filepath/duration/library_item_id even if stripResolvedPoolState cleared top-level fields
            if (isSample && !(typeof props.filepath === 'string' && props.filepath.trim())) {
                const activeSlotIdx = Math.max(0, Number(props.active_slot ?? 0) || 0);
                const slotFp = Array.isArray(props.slots) ? props.slots[activeSlotIdx]?.filepath : undefined;
                const { path, layer } = resolvePathInfo(slotFp, hintId);
                if (path) props.filepath = path;
                if (layer) {
                    if (layer.item_id != null) {
                        props.library_item_id = layer.item_id;
                        props.is_external = false;
                    }
                    if (Number(layer.duration_seconds) > 0 && !(Number(props.duration_seconds) > 0)) {
                        props.duration_seconds = Number(layer.duration_seconds);
                    }
                }
            }

            if (typeof props.filepath === 'string' && props.filepath.trim()) {
                const { path, layer } = resolvePathInfo(props.filepath, hintId);
                if (path) props.filepath = path;
                if (layer) {
                    if (layer.item_id != null) {
                        props.library_item_id = layer.item_id;
                        props.is_external = false;
                    }
                    if (Number(layer.duration_seconds) > 0 && !(Number(props.duration_seconds) > 0)) {
                        props.duration_seconds = Number(layer.duration_seconds);
                    }
                }
            }
            if (typeof props.output_value === 'string' && props.output_value.trim()) {
                const { path, layer } = resolvePathInfo(props.output_value, props.output_item_id ?? hintId);
                if (path) props.output_value = path;
                if (layer?.item_id != null) {
                    props.output_item_id = layer.item_id;
                }
            }
            if (Array.isArray(props.slots)) {
                for (const slot of props.slots) {
                    if (!slot || typeof slot !== 'object') continue;
                    if (typeof slot.filepath === 'string' && slot.filepath.trim()) {
                        const { path, layer } = resolvePathInfo(slot.filepath, slot.library_item_id ?? hintId);
                        if (path) slot.filepath = path;
                        if (layer) {
                            if (layer.item_id != null) {
                                slot.library_item_id = layer.item_id;
                                slot.is_external = false;
                            }
                            if (Number(layer.duration_seconds) > 0 && !(Number(slot.duration_seconds) > 0)) {
                                slot.duration_seconds = Number(layer.duration_seconds);
                            }
                        }
                    }
                }
            }
            if (Array.isArray(props.selected_items)) {
                for (const item of props.selected_items) {
                    if (!item || typeof item !== 'object') continue;
                    const rawItemPath = item.absolute_path || item.filepath;
                    const { path, layer } = resolvePathInfo(rawItemPath, item.id ?? hintId);
                    if (path) {
                        item.filepath = path;
                        item.absolute_path = path;
                    }
                    if (layer) {
                        if (layer.item_id != null) {
                            item.id = layer.item_id;
                            item.is_external = false;
                            item.source = 'gaia';
                        }
                        if (!item.name && (layer.label || layer.filename)) {
                            item.name = layer.label || layer.filename;
                        }
                        if (Number(layer.duration_seconds) > 0 && !(Number(item.duration_seconds) > 0)) {
                            item.duration_seconds = Number(layer.duration_seconds);
                        }
                    }
                }
                if (isPool && props.selected_items.length === 1) {
                    const only = props.selected_items[0];
                    const onlyPath = only?.absolute_path || only?.filepath;
                    if (onlyPath && !props.output_value) {
                        props.output_value = onlyPath;
                    }
                    if (only?.id != null && props.output_item_id == null) {
                        props.output_item_id = only.id;
                    }
                }
            }
        }
    }
    return rawGraph;
}

let openGaiaProjectRequestId = 0;

async function openGaiaProject(
    projectId: number | string,
    opts: { targetId?: string | null; skipUnsavedCheck?: boolean; graph?: LGraph; canvas?: LGraphCanvas } = {}
): Promise<boolean> {
    const graph = opts.graph || ((window as any).editorGraph as LGraph | undefined);
    const canvas = opts.canvas || ((window as any).editorCanvas as LGraphCanvas | undefined);
    if (!graph) return false;

    if (!opts.skipUnsavedCheck) {
        if (!(await guardUnsavedChanges(`open project #${projectId}`))) {
            return false;
        }
    }

    const reqId = ++openGaiaProjectRequestId;
    const prevHydrating = stageHydrating;
    stageHydrating = true;
    setStageSaveState('loading', `Loading GAIA project #${projectId}`);
    try {
        cancelScheduledStageSave();
        // Cancel any pending DSP invalidation from a previous project/snapshot so it never races the incoming load
        if (dspInvalidateTimer) {
            clearTimeout(dspInvalidateTimer);
            dspInvalidateTimer = null;
        }
        pendingInvalidatedNodes.clear();
        pendingGlobalParamInvalidation = false;
        pendingHasHeavyOfflineCook = false;
        runtimeLog(`Loading GAIA project #${projectId} editor session`, 'common');
        const targetQuery = opts.targetId ? `?target_id=${encodeURIComponent(opts.targetId)}` : '';
        const gaiaRes = await fetch(`${GAIA_API_BASE}/editor/sessions/${encodeURIComponent(String(projectId))}${targetQuery}`, {
            cache: 'no-store',
        });
        if (reqId !== openGaiaProjectRequestId) return false;
        const gaiaSession = await gaiaRes.json().catch(() => ({}));
        if (reqId !== openGaiaProjectRequestId) return false;
        if (!gaiaRes.ok) {
            throw new Error(gaiaSession.detail || `Could not load GAIA project #${projectId}`);
        }
        if (gaiaSession.persistence !== 'project' || gaiaSession.editor_engine !== 'sin') {
            throw new Error(`GAIA item #${projectId} is not a SIN-engine project`);
        }

        // Always build LiteGraph from canonical Base `graph` when present so canonical_id & Base parity stay exact
        let workspace: any = null;
        if (gaiaSession.session_data?.graph) {
            const convertRes = await fetch('/api/graph/convert', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    graph: gaiaSession.session_data.graph,
                    project_root: gaiaSession.project_root || undefined,
                })
            });
            if (reqId !== openGaiaProjectRequestId) return false;
            if (!convertRes.ok) {
                throw new Error('Could not convert canonical GAIA graph to SIN workspace');
            }
            workspace = await convertRes.json();
            if (reqId !== openGaiaProjectRequestId) return false;
        } else if (gaiaSession.session_data?.workspace?.graph) {
            workspace = gaiaSession.session_data.workspace;
        }
        if (!workspace?.graph) {
            throw new Error('GAIA SIN session contains no graph workspace');
        }

        linkedGaiaProjectId = Number(gaiaSession.project_id || projectId);
        linkedGaiaProjectTitle = gaiaSession.title || `Project #${linkedGaiaProjectId}`;
        currentWorkspaceName = null;
        acquireGaiaProjectLock(linkedGaiaProjectId);

        const hydratedGraph = hydrateGaiaWorkspaceFromSession(workspace.graph, gaiaSession);
        const preparedGraph = hydrateGaiaWorkspaceFromSession(prepareWorkspaceGraph(hydratedGraph), gaiaSession);
        closeAllParamWindows();
        activeParamNodeId = null;
        clearActiveWorkspaceManifest();
        graph.configure(preparedGraph);
        loadGlobalFreezeFromGraph(workspace, graph);
        rebuildTrackNodesFromGraph(graph);
        loadGlobalParametersFromGraph(graph);
        updateGraphNodeCollapsing();

        snapshotController.loadGaiaSession(gaiaSession, graph);
        resetEditorHistoryBaseline(graph, gaiaSession.history ?? null, `Opened "${linkedGaiaProjectTitle}"`);

        const desiredSearch = `?gaia_project=${encodeURIComponent(String(linkedGaiaProjectId))}`;
        if (window.location.search !== desiredSearch) {
            window.history.replaceState(null, '', `${window.location.pathname}${desiredSearch}`);
        }

        renderGlobalPathBar?.();
        timelineViewInstance?.resetZoomToFit();
        canvas?.setDirty(true, true);
        void preloadSubtreeAssets(graph);
        lastSavedStageFingerprint = createCurrentStage(graph).fingerprint;
        setStageSaveState('saved', `GAIA: ${linkedGaiaProjectTitle}`);
        updateWorkspaceContextIndicator();
        window.dispatchEvent(new CustomEvent('project-name-changed', {
            detail: { projectName: linkedGaiaProjectTitle }
        }));
        runtimeLog(`Loaded GAIA project #${linkedGaiaProjectId} (${linkedGaiaProjectTitle})`, 'common');
        return true;
    } catch (error) {
        console.error('Could not open GAIA project', error);
        setStageSaveState('error', `Could not load GAIA project #${projectId}`);
        runtimeLog(`Open GAIA project failed: ${error instanceof Error ? error.message : String(error)}`, 'error');
        return false;
    } finally {
        if (reqId === openGaiaProjectRequestId) {
            stageHydrating = prevHydrating;
        }
    }
}

window.addEventListener('open-gaia-project', (evt: Event) => {
    const detail = (evt as CustomEvent)?.detail;
    if (detail?.projectId != null) {
        void openGaiaProject(detail.projectId);
    }
});

async function restoreCurrentStage(graph: LGraph, canvas: LGraphCanvas): Promise<boolean> {
    setStageSaveState('loading');
    stageHydrating = true;
    const restoreStartedAt = performance.now();
    runtimeLog('Restoring current stage started', 'debug');
    try {
        const urlParams = new URLSearchParams(window.location.search);
        const gaiaProjectId = urlParams.get('gaia_project');
        const targetId = urlParams.get('target_id');
        if (gaiaProjectId) {
            return await openGaiaProject(gaiaProjectId, {
                targetId,
                skipUnsavedCheck: true,
                graph,
                canvas,
            });
        }

        const response = await fetch('/api/stage');
        if (response.status === 404) {
            snapshotController.loadStandaloneStage(graph, 'Workspace', null);
            resetEditorHistoryBaseline(graph, null, 'New workspace');
            lastSavedStageFingerprint = createCurrentStage(graph).fingerprint;
            setStageSaveState('saved', 'No saved work yet');
            updateWorkspaceContextIndicator();
            runtimeLog(`No saved stage found (${Math.round(performance.now() - restoreStartedAt)} ms)`, 'common');
            return false;
        }
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.detail || `Could not load current stage (${response.status})`);
        }

        const data = await response.json();
        const stage = data.stage;
        if (!stage?.graph) throw new Error('The saved stage does not contain a graph.');

        closeAllParamWindows();
        activeParamNodeId = null;
        graph.configure(prepareWorkspaceGraph(stage.graph));
        loadGlobalFreezeFromGraph(stage, graph);
        rebuildTrackNodesFromGraph(graph);
        loadGlobalParametersFromGraph(graph);
        updateGraphNodeCollapsing();
        snapshotController.loadStandaloneStage(graph, 'Workspace', stage.snapshots_state ?? null);
        resetEditorHistoryBaseline(graph, stage.history ?? null, 'Restored stage');
        await withGraphEvaluationWindow(async () => {
            const libraryFiles = await syncGraphSampleMetadataFromLibrary(graph, true);
            await resolveAssignedAssetFilters(graph, undefined as any, {
                kind: 'preview',
                globalPreview: false,
                globalFreeze: true,
                libraryFiles
            });
        }).catch(err => {
            console.warn('Could not pre-resolve stage asset pools on restore:', err);
        });
        canvas.setDirty(true, true);
        void preloadSubtreeAssets(graph);
        lastSavedStageFingerprint = JSON.stringify(stage.graph);
        setStageSaveState('saved');
        updateWorkspaceContextIndicator();
        runtimeLog(`Restoring current stage complete (${Math.round(performance.now() - restoreStartedAt)} ms)`, 'common');
        return true;
    } catch (error) {
        console.error('Could not restore current stage', error);
        setStageSaveState('error', 'Could not load last stage');
        runtimeLog(`Restoring current stage failed: ${error instanceof Error ? error.message : String(error)}`, 'error');
        return false;
    } finally {
        stageHydrating = false;
        stageReady = true;
    }
}

function installStageAutosave(graph: LGraph, canvas: HTMLCanvasElement) {
    const graphWithCallbacks = graph as any;
    const previousAfterChange = graphWithCallbacks.onAfterChange;
    graphWithCallbacks.onAfterChange = (...args: any[]) => {
        previousAfterChange?.apply(graph, args);
        if (stageReady && !stageHydrating && !isGraphEvaluating() && !snapshotController.isApplyingSnapshot()) {
            snapshotController.syncLayoutFromLiteGraph(graph);
        }
        scheduleStageSave();
    };

    const previousNodeAdded = graphWithCallbacks.onNodeAdded;
    graphWithCallbacks.onNodeAdded = (node: any) => {
        previousNodeAdded?.call(graph, node);
        if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot()) {
            snapshotController.syncTopologyFromLiteGraph(graph);
            const nodeName = String(node?.properties?.node_name || node?.title || node?.type || 'Node');
            recordEditorHistoryEdit({ label: `Add ${nodeName}`, category: 'topology', nodeId: node?.id, nodeName }, graph);
        }
        scheduleStageSave();
    };

    const previousGraphRemove = graphWithCallbacks.remove;
    if (typeof previousGraphRemove === 'function') {
        graphWithCallbacks.remove = function (node: any, ...rest: any[]) {
            if (!stageReady || stageHydrating || snapshotController.isApplyingSnapshot() || historyManager.isApplying()) {
                return previousGraphRemove.call(this, node, ...rest);
            }
            const nodeName = String(node?.properties?.node_name || node?.title || node?.type || 'Node');
            return withHistoryTransactionSync(
                { label: `Remove ${nodeName}`, category: 'topology', nodeId: node?.id, nodeName },
                () => previousGraphRemove.call(this, node, ...rest),
                this
            );
        };
    }

    const previousNodeRemoved = graphWithCallbacks.onNodeRemoved;
    graphWithCallbacks.onNodeRemoved = (node: any) => {
        previousNodeRemoved?.call(graph, node);
        if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot()) {
            snapshotController.syncTopologyFromLiteGraph(graph);
            const nodeName = String(node?.properties?.node_name || node?.title || node?.type || 'Node');
            recordEditorHistoryEdit({ label: `Remove ${nodeName}`, category: 'topology', nodeId: node?.id, nodeName }, graph);
        }
        scheduleStageSave();
    };

    // LiteGraph finalizes node dragging on mouseup.  The fingerprint check in
    // scheduleStageSave keeps ordinary clicks from producing network writes.
    canvas.addEventListener('mouseup', () => {
        if (stageReady && !stageHydrating && !isGraphEvaluating() && !snapshotController.isApplyingSnapshot()) {
            const moved = snapshotController.syncLayoutFromLiteGraph(graph);
            if (moved) {
                recordEditorHistoryEdit({ label: 'Update canvas layout', category: 'layout', coalesceKey: 'canvas:layout' }, graph);
            }
        }
        scheduleStageSave();
    });
}

window.addEventListener('node-property-changed', (evt: Event) => {
    const detail = (evt as CustomEvent)?.detail;
    if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot() && detail?.nodeId != null && detail?.key) {
        const graph = (window as any).editorGraph as LGraph | undefined;
        const node = graph?.getNodeById?.(detail.nodeId);
        if (node) {
            snapshotController.onLiteGraphNodePropertyChanged(node, String(detail.key));
            const info = formatHistoryPropertyEditLabel(node, String(detail.key), detail.value);
            recordEditorHistoryEdit({
                label: info.label,
                category: info.category,
                nodeId: node.id,
                nodeName: String(node.properties?.node_name || node.title || ''),
                fieldKey: String(detail.key),
                coalesceKey: info.coalesceKey,
                snapshotId: snapshotController.getActiveSnapshotId(),
            }, graph);
        }
    }
    scheduleStageSave();
    timelineViewInstance?.onNodePropertyUpdated(detail?.nodeId, detail?.key);
    if (detail?.key === 'node_name' || detail?.key === 'name' || detail?.key === 'color') {
        renderGlobalPathBar?.();
    }
});
window.addEventListener('node-visualization-toggled', () => {
    if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot()) {
        const graph = (window as any).editorGraph as LGraph | undefined;
        if (graph) {
            snapshotController.syncLayoutFromLiteGraph(graph);
            recordEditorHistoryEdit({ label: 'Toggle node visualizer', category: 'layout' }, graph);
        }
    }
    scheduleStageSave();
});
window.addEventListener('graph-connections-changed', () => {
    if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot()) {
        const graph = (window as any).editorGraph as LGraph | undefined;
        if (graph) {
            snapshotController.syncTopologyFromLiteGraph(graph);
            recordEditorHistoryEdit({ label: 'Update connections', category: 'topology' }, graph);
        }
    }
    scheduleStageSave();
    timelineViewInstance?.scheduleModelRefresh();
    renderGlobalPathBar?.();
});
window.addEventListener('global-parameters-changed', (evt: Event) => {
    if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot()) {
        const gp = (evt as CustomEvent)?.detail || globalParameters;
        recordEditorHistoryEdit({
            label: `Track · ${gp.bpm ?? globalParameters.bpm} BPM`,
            category: 'global',
            coalesceKey: 'global:parameters',
        });
    }
    scheduleStageSave();
    timelineViewInstance?.scheduleModelRefresh();
    renderGlobalPathBar?.();
});
window.addEventListener('set-main-preview-node', () => {
    if (stageReady && !stageHydrating && !snapshotController.isApplyingSnapshot()) {
        const graph = (window as any).editorGraph as LGraph | undefined;
        if (graph) {
            snapshotController.syncTopologyFromLiteGraph(graph);
            recordEditorHistoryEdit({ label: 'Set main preview node', category: 'topology' }, graph);
        }
    }
    scheduleStageSave();
    timelineViewInstance?.scheduleModelRefresh();
});
window.addEventListener('node-properties-refreshed', () => {
    timelineViewInstance?.scheduleModelRefresh();
});
window.addEventListener('modifier-assignment-changed', () => {
    timelineViewInstance?.scheduleModelRefresh();
});
window.addEventListener('pagehide', () => {
    if (lockedGaiaProjectId !== null) {
        releaseGaiaProjectLock(lockedGaiaProjectId, { useBeacon: true });
    }
    if (!stageReady || stageHydrating) return;
    // Linked GAIA projects use explicit Save / Revert (protected by beforeunload when dirty)
    if (snapshotController.isGaiaProject()) return;
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;
    const current = createCurrentStage(graph);
    if (current.fingerprint === lastSavedStageFingerprint) return;
    const payload = JSON.stringify({ stage: current.stage });
    // Browsers impose a 64KB limit on sendBeacon. Only attempt beacon when within quota.
    if (payload.length <= 65536) {
        const body = new Blob([payload], { type: 'application/json' });
        if (navigator.sendBeacon('/api/stage', body)) return;
    }
    void saveCurrentStage();
});

const dockview = new DockviewComponent(dockviewContainer, {
    createComponent: (options: any) => {
        const element = document.createElement('div');
        let disposeComponent = () => { };
        element.style.width = '100%';
        element.style.height = '100%';
        element.style.position = 'relative';

        switch (options.name) {
            case 'graph-editor': {
                mainStageElementRef = element;

                const graphPane = document.createElement('div');
                graphPane.className = 'sin-graph-view-pane';
                graphViewPaneEl = graphPane;

                const canvas = document.createElement('canvas');
                canvas.id = 'graph-canvas';
                canvas.style.width = '100%';
                canvas.style.height = '100%';
                canvas.style.display = 'block';
                canvas.style.backgroundColor = '#ffffff';
                canvas.setAttribute('tabindex', '0');
                graphPane.appendChild(canvas);
                nodeContextToolbar?.dispose();
                nodeContextToolbar = new NodeContextToolbar({ anchorContainer: dockviewContainer });
                nodeContextToolbar.attachTo(graphPane, dockviewContainer);

                const timelinePane = document.createElement('div');
                timelinePane.className = 'sin-timeline-view-pane is-hidden';
                timelineViewPaneEl = timelinePane;

                timelineViewInstance?.dispose();
                timelineViewInstance = new TimelineView({
                    getGraph: () => (window as any).editorGraph,
                    getSelectedNodeIds: () => {
                        const sel = (window as any).editorCanvas?.selected_nodes;
                        const ids = new Set<number>();
                        if (sel && typeof sel === 'object') {
                            for (const node of Object.values(sel) as any[]) {
                                if (node?.id != null) ids.add(Number(node.id));
                            }
                        }
                        return ids;
                    },
                    selectNode: (nodeId, opts) => {
                        const g = (window as any).editorGraph as LGraph | undefined;
                        const gc = (window as any).editorCanvas as LGraphCanvas | undefined;
                        const target = g?.getNodeById?.(nodeId);
                        if (!target) return;
                        gc?.selectNode?.(target);
                        (window as any)._currentlySelectedNode = target;
                        updateGraphNodeCollapsing();
                        if (opts?.openInspector) {
                            openParamWindow(target, { forceOpen: true, initialTab: opts.initialTab });
                        } else if (dockedPropertyPanels().length > 0) {
                            openParamWindow(target, { initialTab: opts?.initialTab });
                        }
                    },
                    seekToSeconds: (sec) => {
                        seekTransportToSeconds(sec);
                    },
                    queryTiledPeaks: async (startSec, endSec, columns) => {
                        if (!sinRealtime.available || !sinRealtimeLoaded) return null;
                        return sinRealtime.queryPeaks({ startSec, endSec, columns });
                    },
                    getLoopEnabled: () => loopEnabled,
                    getMainPreviewNodeId: () => {
                        const g = (window as any).editorGraph as LGraph | undefined;
                        return resolveMainPreviewNode(g)?.id ?? null;
                    },
                    getGlobalParameters: () => ({ ...globalParameters }),
                    openTrackParameters: () => openTrackParamWindow(),
                    onGraphStructureChanged: () => {
                        const g = (window as any).editorGraph as LGraph | undefined;
                        const gc = (window as any).editorCanvas as LGraphCanvas | undefined;
                        if (g) {
                            syncGraphHierarchy(g);
                            syncAllModifierPositions(g);
                            updateGraphNodeCollapsing();
                        }
                        gc?.setDirty?.(true, true);
                        window.dispatchEvent(new CustomEvent('graph-connections-changed'));
                    },
                    onPathNodeChanged: (nodeId) => {
                        renderGlobalPathBar?.(nodeId);
                    },
                    onRowsMetaChanged: () => {
                        syncGlobalBottomDrawer?.();
                    },
                });
                timelinePane.appendChild(timelineViewInstance.element);

                element.appendChild(graphPane);
                element.appendChild(timelinePane);

                disposeComponent = () => {
                    nodeContextToolbar?.dispose();
                    nodeContextToolbar = null;
                    timelineViewInstance?.dispose();
                    timelineViewInstance = null;
                    graphViewPaneEl = null;
                    timelineViewPaneEl = null;
                    mainStageElementRef = null;
                };
                element.addEventListener('contextmenu', (e: MouseEvent) => {
                    e.preventDefault();
                });

                requestAnimationFrame(async () => {
                    const graph = new LGraph();
                    (window as any).editorGraph = graph;
                    loadGlobalParametersFromGraph(graph);

                    // Render connections behind nodes so cables never cross over node text or waveforms
                    if (!graph.config) graph.config = {};
                    (graph.config as any).links_ontop = false;

                    const graphCanvas = new LGraphCanvas(canvas, graph);
                    (window as any).editorCanvas = graphCanvas;

                    graphCanvas.ds.scale = 1.0;
                    graphCanvas.ds.min_scale = 0.05;

                    // Direct 1-to-1 linear straight connections (Point A to Point B)
                    graphCanvas.links_render_mode = LiteGraph.LINEAR_LINK;
                    graphCanvas.render_curved_connections = false;
                    graphCanvas.render_connection_arrows = false;
                    graphCanvas.render_connections_border = false;
                    graphCanvas.render_connections_shadows = false;
                    graphCanvas.default_link_color = "#94a3b8";
                    graphCanvas.connections_width = 2;

                    // Suppress drawing connection dots / anchor points
                    (graphCanvas as any).drawSlot = function () { };

                    (graph as any).onNodeConnectionChange = function () {
                        window.dispatchEvent(new CustomEvent('graph-connections-changed'));
                    };

                    // Clean white canvas background without grid fade
                    graphCanvas.clear_background = true;
                    (graphCanvas as any).clear_background_color = "#ffffff";
                    (graphCanvas as any).background_image = null;
                    (graphCanvas as any).zoom_modify_alpha = false;
                    (graphCanvas as any).render_canvas_border = false;
                    // Hide LiteGraph's diagnostic overlay (coordinates, graph counts, and FPS).
                    graphCanvas.show_info = false;

                    (graphCanvas as any).onDrawForeground = function (ctx: CanvasRenderingContext2D) {
                        const nodesList = (graph as any)?._nodes;
                        if (!graph || !nodesList) return;

                        ctx.save();
                        // Ghost relationships are visual metadata rather than audio
                        // graph links. Draw a dotted edge between the two node borders.
                        for (const ghost of nodesList) {
                            if (!isGhostNode(ghost) || (ghost.flags as any)?.hidden) continue;
                            const source = graph.getNodeById(ghost.properties?.ghost_source_id);
                            if (!source || (source.flags as any)?.hidden) continue;

                            const sourceWidth = source.size?.[0] || 64;
                            const sourceHeight = source.size?.[1] || 64;
                            const ghostWidth = ghost.size?.[0] || 64;
                            const ghostHeight = ghost.size?.[1] || 64;
                            const sourceCenter = [source.pos[0] + sourceWidth / 2, source.pos[1] + sourceHeight / 2];
                            const ghostCenter = [ghost.pos[0] + ghostWidth / 2, ghost.pos[1] + ghostHeight / 2];
                            const dx = ghostCenter[0] - sourceCenter[0];
                            const dy = ghostCenter[1] - sourceCenter[1];
                            if (!dx && !dy) continue;

                            const sourceScale = 1 / Math.max(Math.abs(dx) / (sourceWidth / 2), Math.abs(dy) / (sourceHeight / 2));
                            const ghostScale = 1 / Math.max(Math.abs(dx) / (ghostWidth / 2), Math.abs(dy) / (ghostHeight / 2));

                            ctx.save();
                            ctx.beginPath();
                            ctx.moveTo(sourceCenter[0] + dx * sourceScale, sourceCenter[1] + dy * sourceScale);
                            ctx.lineTo(ghostCenter[0] - dx * ghostScale, ghostCenter[1] - dy * ghostScale);
                            ctx.setLineDash([3, 5]);
                            ctx.lineWidth = 1.75;
                            ctx.lineCap = "round";
                            ctx.strokeStyle = "#8b5cf6";
                            ctx.stroke();
                            ctx.restore();
                        }

                        ctx.restore();
                    };
                    if (graphCanvas.bgcanvas) {
                        graphCanvas.bgcanvas.style.backgroundColor = "#ffffff";
                    }

                    // Context Menu Override for Nodes & Canvas right-clicks
                    const showNodeContextMenuForEvent = (node: any, e: MouseEvent) => {
                        const offset = graphCanvas.convertEventToCanvasOffset(e);
                        const badge = node.getModifierBadgeAtPos?.(offset[0] - node.pos[0], offset[1] - node.pos[1]) || null;
                        if (badge) {
                            node.selectedModifierBadge = badge;
                            node.setDirtyCanvas?.(true, true);
                        }
                        nodeContextMenu.show(e.clientX, e.clientY, node, badge);
                    };

                    graphCanvas.processContextMenu = function (node: any, e: MouseEvent) {
                        if (e) {
                            e.preventDefault?.();
                            e.stopPropagation?.();
                        }
                        if (node) {
                            showNodeContextMenuForEvent(node, e);
                        } else if (hoveredLink) {
                            const targetLink = hoveredLink;
                            const clientX = e ? e.clientX : window.innerWidth / 2;
                            const clientY = e ? e.clientY : window.innerHeight / 2;
                            const offset = this.convertEventToCanvasOffset(e);
                            const canvasPos: [number, number] = [offset[0], offset[1]];

                            hoveredLink = null;
                            canvas.style.cursor = "default";
                            graphCanvas.setDirty(true, true);

                            popupMenu.show(clientX, clientY, (nodeType) => {
                                insertNodeIntoLink(targetLink, nodeType, canvasPos);
                            }, { mode: 'insert', placeholder: 'Insert OP into cable...' });
                        } else {
                            const offset = this.convertEventToCanvasOffset(e);
                            popupMenu.show(e.clientX, e.clientY, (nodeType) => {
                                addRootNode(nodeType, [offset[0], offset[1]]);
                            });
                        }
                        return false;
                    };

                    canvas.addEventListener('contextmenu', (e: MouseEvent) => {
                        e.preventDefault();
                        e.stopPropagation();
                        const offset = graphCanvas.convertEventToCanvasOffset(e);
                        const node = (graphCanvas as any).getNodeOnPos(offset[0], offset[1], (graph as any)._nodes, 0);
                        if (node) {
                            showNodeContextMenuForEvent(node, e);
                        } else if (hoveredLink) {
                            const targetLink = hoveredLink;
                            const clientX = e.clientX;
                            const clientY = e.clientY;
                            const canvasPos: [number, number] = [offset[0], offset[1]];

                            hoveredLink = null;
                            canvas.style.cursor = "default";
                            graphCanvas.setDirty(true, true);

                            popupMenu.show(clientX, clientY, (nodeType) => {
                                insertNodeIntoLink(targetLink, nodeType, canvasPos);
                            }, { mode: 'insert', placeholder: 'Insert OP into cable...' });
                        }
                    });

                    // Override LiteGraph search box to open Node Select popup on double-click
                    graphCanvas.allow_searchbox = true;
                    graphCanvas.showSearchBox = function (e?: MouseEvent) {
                        if (graphCanvas.node_over) return;

                        let canvasPos: [number, number] | undefined = undefined;
                        if (e && typeof graphCanvas.convertEventToCanvasOffset === 'function') {
                            const offset = graphCanvas.convertEventToCanvasOffset(e);
                            canvasPos = [offset[0], offset[1]];
                        }

                        const clickX = e ? e.clientX : window.innerWidth / 2;
                        const clickY = e ? e.clientY : window.innerHeight / 2;

                        popupMenu.show(clickX, clickY, (nodeType) => {
                            addRootNode(nodeType, canvasPos);
                        });
                    };

                    canvas.addEventListener('dblclick', (e: MouseEvent) => {
                        if (graphCanvas.node_over) return;
                        const offset = graphCanvas.convertEventToCanvasOffset(e);
                        popupMenu.show(e.clientX, e.clientY, (nodeType) => {
                            addRootNode(nodeType, [offset[0], offset[1]]);
                        });
                    });

                    canvas.addEventListener('mousemove', (e: MouseEvent) => {
                        if (!graph || e.buttons !== 0 || graphCanvas.node_over || graphCanvas.connecting_node || graphCanvas.dragging_canvas || graphCanvas.node_dragged || (graphCanvas as any).selected_group_resizing) {
                            if (hoveredLink) {
                                hoveredLink = null;
                                canvas.style.cursor = "default";
                                graphCanvas.setDirty(true, true);
                            }
                            return;
                        }

                        const offset = graphCanvas.convertEventToCanvasOffset(e);
                        const canvasX = offset[0];
                        const canvasY = offset[1];
                        const scale = graphCanvas.ds?.scale || 1.0;
                        const threshold = 10 / scale;

                        let closestLink: any = null;
                        let minDistance = threshold;

                        if (graph.links) {
                            for (const linkId in graph.links) {
                                const link = graph.links[linkId];
                                if (!link) continue;

                                const originNode = graph.getNodeById(link.origin_id);
                                const targetNode = graph.getNodeById(link.target_id);
                                if (!originNode || !targetNode) continue;

                                const defaultPosA = originNode.getConnectionPos(false, link.origin_slot);
                                const defaultPosB = targetNode.getConnectionPos(true, link.target_slot);
                                const { origin: posA, target: posB } = getLinkEndpoints(graph, link, defaultPosA, defaultPosB);
                                const { cp1, cp2 } = getLinkControlPoints(posA, posB);

                                const dist = getDistanceToCubicBezier(canvasX, canvasY, posA, cp1, cp2, posB);
                                if (dist < minDistance) {
                                    minDistance = dist;
                                    closestLink = link;
                                }
                            }
                        }

                        if (hoveredLink !== closestLink) {
                            hoveredLink = closestLink;
                            if (hoveredLink) {
                                canvas.style.cursor = "pointer";
                            } else {
                                canvas.style.cursor = "default";
                            }
                            graphCanvas.setDirty(true, true);
                        }
                    });

                    canvas.addEventListener('mousedown', (e: MouseEvent) => {
                        if (e.button === 1) {
                            e.preventDefault();
                            return;
                        }
                        if (e.button === 0 && hoveredLink) {
                            clearLastMouseDownTracking();
                            canvas.focus?.();
                            const isMulti = e.shiftKey || e.ctrlKey;
                            if (isMulti) {
                                if (selectedLinkIds.has(hoveredLink.id)) {
                                    selectedLinkIds.delete(hoveredLink.id);
                                } else {
                                    selectedLinkIds.add(hoveredLink.id);
                                }
                            } else {
                                selectedLinkIds.clear();
                                selectedLinkIds.add(hoveredLink.id);
                                graphCanvas.deselectAllNodes?.();
                            }
                            graphCanvas.setDirty(true, true);
                            e.stopPropagation();
                            e.preventDefault();
                        } else if (e.button === 0 && !hoveredLink && !e.shiftKey && !e.ctrlKey) {
                            if (selectedLinkIds.size > 0) {
                                selectedLinkIds.clear();
                                graphCanvas.setDirty(true, true);
                            }
                        } else if (e.button === 2 && hoveredLink) {
                            const targetLink = hoveredLink;
                            const clientX = e.clientX;
                            const clientY = e.clientY;
                            const offset = graphCanvas.convertEventToCanvasOffset(e);
                            const canvasPos: [number, number] = [offset[0], offset[1]];

                            hoveredLink = null;
                            canvas.style.cursor = "default";
                            graphCanvas.setDirty(true, true);

                            e.stopPropagation();
                            e.preventDefault();

                            popupMenu.show(clientX, clientY, (nodeType) => {
                                insertNodeIntoLink(targetLink, nodeType, canvasPos);
                            }, { mode: 'insert', placeholder: 'Insert OP into cable...' });
                        }
                    }, true);

                    canvas.addEventListener('dragover', (e: DragEvent) => {
                        e.preventDefault();
                        if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
                        const offset = graphCanvas.convertEventToCanvasOffset(e);
                        const dropNode = (graphCanvas as any).getNodeOnPos(offset[0], offset[1], (graph as any)._nodes, 0);
                        if ((graphCanvas as any).library_drop_node !== dropNode) {
                            (graphCanvas as any).library_drop_node = dropNode;
                            graphCanvas.setDirty(true, true);
                        }
                    });

                    canvas.addEventListener('dragleave', () => {
                        if ((graphCanvas as any).library_drop_node) {
                            (graphCanvas as any).library_drop_node = null;
                            graphCanvas.setDirty(true, true);
                        }
                    });

                    if (!(window as any).__sinOsDropGuardInstalled) {
                        (window as any).__sinOsDropGuardInstalled = true;
                        window.addEventListener('dragover', (ev: DragEvent) => {
                            if (ev.dataTransfer?.types?.includes('Files')) {
                                ev.preventDefault();
                            }
                        });
                        window.addEventListener('drop', (ev: DragEvent) => {
                            if (ev.dataTransfer?.types?.includes('Files')) {
                                ev.preventDefault();
                            }
                        });
                    }

                    canvas.addEventListener('drop', async (e: DragEvent) => {
                        e.preventDefault();
                        (graphCanvas as any).library_drop_node = null;
                        graphCanvas.setDirty(true, true);
                        if (!e.dataTransfer) return;

                        try {
                            let items: LibraryDragItem[] = await resolveDroppedAnyItems(e.dataTransfer);
                            if (items.length === 0) {
                                const dataStr = e.dataTransfer.getData('text/plain');
                                if (dataStr) {
                                    items = getLibraryDragItems(JSON.parse(dataStr));
                                }
                            }
                            if (items.length === 0) return;

                            const offset = graphCanvas.convertEventToCanvasOffset(e);
                            const targetNode = (graphCanvas as any).getNodeOnPos(offset[0], offset[1], (graph as any)._nodes, 0);
                            if (targetNode) {
                                await applyLibraryDropToNode(targetNode, items);
                            } else {
                                await addLibraryItemsToCanvas(items, [offset[0], offset[1]]);
                            }
                        } catch (err) {
                            console.error("Failed applying dropped asset item", err);
                        }
                    });

                    let resizeFrame: number | null = null;
                    let renderedWidth = 0;
                    let renderedHeight = 0;
                    const resizeObserver = new ResizeObserver(() => {
                        if (resizeFrame !== null) return;
                        resizeFrame = window.requestAnimationFrame(() => {
                            resizeFrame = null;
                            const width = Math.floor(element.clientWidth);
                            const height = Math.floor(element.clientHeight);
                            if (width <= 0 || height <= 0) return;
                            if (width === renderedWidth && height === renderedHeight) return;

                            renderedWidth = width;
                            renderedHeight = height;
                            canvas.style.width = width + "px";
                            canvas.style.height = height + "px";
                            graphCanvas.resize(width, height);
                            if (graphCanvas.bgcanvas) {
                                graphCanvas.bgcanvas.style.backgroundColor = "#ffffff";
                            }
                            graphCanvas.draw(true, true);
                        });
                    });
                    resizeObserver.observe(element);

                    await restoreCurrentStage(graph, graphCanvas);
                    installStageAutosave(graph, canvas);
                    graph.start();
                    setEditorViewMode(editorViewMode);

                    graphCanvas.onSelectionChange = function () {
                        updateGraphNodeCollapsing();
                        timelineViewInstance?.onGraphSelectionChanged();
                        renderGlobalPathBar?.();
                    };

                    graphCanvas.onNodeSelected = function (node: any) {
                        (window as any)._currentlySelectedNode = node;
                        updateGraphNodeCollapsing();
                        if (dockedPropertyPanels().length > 0) {
                            openParamWindow(node);
                        }
                        timelineViewInstance?.onGraphSelectionChanged();
                        renderGlobalPathBar?.(node?.id != null ? Number(node.id) : null);
                    };

                    graphCanvas.onNodeDeselected = function () {
                        (window as any)._currentlySelectedNode = null;
                        updateGraphNodeCollapsing();
                        if (dockedPropertyPanels().length > 0) {
                            openTrackParamWindow();
                        }
                        timelineViewInstance?.onGraphSelectionChanged();
                        renderGlobalPathBar?.(null);
                    };
                });
                break;
            }
            case 'properties-panel': {
                const nodeId = options.params?.nodeId;
                const graph = (window as any).editorGraph;
                let node = (graph && nodeId != null) ? graph.getNodeById(nodeId) : (window as any)._currentlySelectedNode;
                const onClose = () => {
                    const dv = (window as any).dockview;
                    if (dv) {
                        const p = dv.getGroupPanel(options.id);
                        if (p) p.api.close();
                    } else if (options.api) {
                        options.api.close();
                    }
                };

                if (node?.properties?.disabled || node?.type === 'Audio/Disabled') {
                    const notice = document.createElement('div');
                    notice.className = 'disabled-node-notice';
                    const heading = document.createElement('strong');
                    heading.textContent = 'Node disabled';
                    const details = document.createElement('p');
                    details.textContent = node.properties?.disabled_reason || 'This saved node is unavailable in the current build.';
                    const originalType = document.createElement('code');
                    originalType.textContent = node.properties?.disabled_original_type || 'Unknown node type';
                    notice.append(heading, details, originalType);
                    element.appendChild(notice);
                } else if (node) {
                    try {
                        const win = new PropertiesWindow(element, node, onClose, options.params?.initialTab);
                        disposeComponent = () => win.dispose();
                        win.render().catch(err => {
                            element.innerHTML = `
                                <div style="padding:15px; color:red;">
                                    <div style="margin-bottom:10px;">Async Error rendering properties: ${err}</div>
                                    <button id="err-close">Close</button>
                                </div>
                            `;
                            element.querySelector('#err-close')?.addEventListener('click', onClose);
                        });
                    } catch (err) {
                        element.innerHTML = `
                            <div style="padding:15px; color:red;">
                                <div style="margin-bottom:10px;">Error rendering properties: ${err}</div>
                                <button id="err-close">Close</button>
                            </div>
                        `;
                        element.querySelector('#err-close')?.addEventListener('click', onClose);
                    }
                } else {
                    element.innerHTML = `
                        <div style="padding:15px; color:red; background-color: #fef08a; height: 100%;">
                            <div style="margin-bottom:10px;">Error loading properties (missing node params).</div>
                            <button id="err-close" style="padding:5px 10px; cursor:pointer;">Close</button>
                        </div>
                    `;
                    element.querySelector('#err-close')?.addEventListener('click', onClose);
                }
                break;
            }
            case 'track-properties-panel': {
                const onClose = () => {
                    const dv = (window as any).dockview;
                    if (dv) {
                        const p = dv.getGroupPanel('track_properties');
                        if (p) p.api.close();
                    }
                };
                const win = new TrackPropertiesWindow(element, onClose);
                disposeComponent = () => win.dispose();
                break;
            }
            case 'library-panel': {
                const onClose = () => {
                    toggleLibraryPanel('close');
                };
                const panel = new LibraryPanel(element, onClose);
                disposeComponent = () => panel.dispose();
                break;
            }
        }

        return {
            element,
            init: () => { },
            update: () => { },
            dispose: disposeComponent
        };
    }
});
(window as any).dockview = dockview;

stageSaveStatus = document.createElement('div');
stageSaveStatus.className = 'stage-save-status';
stageSaveStatus.setAttribute('role', 'status');
stageSaveStatus.setAttribute('aria-live', 'polite');
setStageSaveState('loading');

const transportToggle = document.createElement('button');
transportToggle.id = 'transport-bar-toggle';
transportToggle.className = 'transport-bar-toggle';
transportToggle.type = 'button';
transportToggle.setAttribute('aria-label', 'Toggle Bottom Panel');
transportToggle.innerHTML = `
    <svg class="transport-toggle-icon" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <path class="transport-toggle-arrow" d="M3 6l5 5 5-5"/>
    </svg>
`;

const storedTransportState = typeof localStorage !== 'undefined' ? localStorage.getItem('sin-transport-bar-open') : null;
let isTransportOpen = storedTransportState !== null ? storedTransportState === 'true' : false;
const storedTimelineRackState = typeof localStorage !== 'undefined' ? localStorage.getItem('sin-timeline-rack-open') : null;
let isTimelineRackOpen = storedTimelineRackState !== null ? storedTimelineRackState === 'true' : true;

let dockLayoutRaf: number | null = null;
const scheduleDockviewLayout = () => {
    if (dockLayoutRaf !== null) return;
    dockLayoutRaf = window.requestAnimationFrame(() => {
        dockLayoutRaf = null;
        if (dockviewContainer.clientWidth > 0 && dockviewContainer.clientHeight > 0) {
            dockview.layout(dockviewContainer.clientWidth, dockviewContainer.clientHeight);
        }
    });
};

syncGlobalBottomDrawer = () => {
    const isTimeline = editorViewMode === 'timeline';
    if (isTimeline) {
        // No transport bar in Timeline View: the toggle controls the Timeline Bottom Signal Rack!
        playbackFooter.classList.add('is-collapsed');
        timelineViewInstance?.setBottomRackOpen(isTimelineRackOpen);
        transportToggle.classList.toggle('is-collapsed', !isTimelineRackOpen);
        transportToggle.setAttribute('aria-expanded', String(isTimelineRackOpen));
        transportToggle.title = isTimelineRackOpen ? 'Hide Signal Chain Rack' : 'Show Signal Chain Rack';
        const rowsMeta = timelineViewInstance?.getBottomRackRowsMeta() ?? { rowCount: 0, allExpanded: false };
        const showRowsBtn = isTimelineRackOpen && rowsMeta.rowCount > 1;
        timelineToggleRowsBtn.classList.toggle('is-hidden', !showRowsBtn);
        if (showRowsBtn) {
            timelineToggleRowsBtn.textContent = rowsMeta.allExpanded ? 'Collapse Rows' : 'Expand Rows';
        }
    } else {
        // Graph View: Transport Bar opens directly above the global footer line
        playbackFooter.classList.toggle('is-collapsed', !isTransportOpen);
        timelineToggleRowsBtn.classList.add('is-hidden');
        transportToggle.classList.toggle('is-collapsed', !isTransportOpen);
        transportToggle.setAttribute('aria-expanded', String(isTransportOpen));
        transportToggle.title = isTransportOpen ? 'Hide Transport Bar' : 'Show Transport Bar';
    }
    scheduleDockviewLayout();
};

transportToggle.addEventListener('click', () => {
    if (editorViewMode === 'timeline') {
        isTimelineRackOpen = !isTimelineRackOpen;
        if (typeof localStorage !== 'undefined') {
            try { localStorage.setItem('sin-timeline-rack-open', String(isTimelineRackOpen)); } catch { }
        }
    } else {
        isTransportOpen = !isTransportOpen;
        if (typeof localStorage !== 'undefined') {
            try { localStorage.setItem('sin-transport-bar-open', String(isTransportOpen)); } catch { }
        }
    }
    syncGlobalBottomDrawer?.();
});

timelineToggleRowsBtn.addEventListener('click', () => {
    timelineViewInstance?.toggleAllBottomRackRows();
    syncGlobalBottomDrawer?.();
});

// Shared Right-Aligned Active-Preview Ancestor Path Indicator + Waveform HUD Sync
// Invariant: the leftmost crumb is ALWAYS the active preview ancestor displayed in the Transport Bar!
renderGlobalPathBar = (preferredNodeId?: number | null) => {
    globalPathBar.replaceChildren();
    const graph = (window as any).editorGraph as LGraph | undefined;
    if (!graph) {
        masterWaveform.setContext({ label: '' });
        return;
    }

    const mainPreviewNode = resolveMainPreviewNode(graph);
    const auditionIdRaw = (window as any).__sinActiveAuditionNodeId;
    const auditionNode = auditionIdRaw != null ? graph.getNodeById?.(Number(auditionIdRaw)) : null;
    const activePreviewNode = activeRamPreviewNodeId != null ? graph.getNodeById?.(activeRamPreviewNodeId) : null;

    // Active preview ancestor shown in Transport Bar waveform & pinned as leftmost crumb of path
    const previewAncestorNode = auditionNode || activePreviewNode || mainPreviewNode || null;
    const previewAncestorId = previewAncestorNode?.id != null ? Number(previewAncestorNode.id) : null;

    const isAuditioning = Boolean(auditionNode);
    const isSoloPreview = Boolean(
        !isAuditioning
        && previewAncestorNode
        && mainPreviewNode
        && Number(previewAncestorNode.id) !== Number(mainPreviewNode.id)
    );

    if (previewAncestorNode) {
        const ancestorTitle = String(previewAncestorNode.properties?.node_name || previewAncestorNode.title || `Node #${previewAncestorNode.id}`);
        const ancestorColor = (previewAncestorNode as any).nodeColor || previewAncestorNode.properties?.color || previewAncestorNode.color || '#4f46e5';
        const rawBars = previewAncestorNode.properties?.total_bars;
        const barsVal = rawBars != null && rawBars !== '' && Number.isFinite(Number(rawBars))
            ? Number(rawBars)
            : (Number.isFinite(Number(globalParameters.total_bars)) ? Number(globalParameters.total_bars) : null);
        masterWaveform.setContext({
            label: ancestorTitle,
            color: ancestorColor,
            badge: isAuditioning ? 'Audition' : (isSoloPreview ? 'Solo' : ''),
            bpm: sinRealtimeBpm || globalParameters.bpm,
            totalBars: barsVal,
        });
    } else {
        masterWaveform.setContext({
            label: '',
            bpm: globalParameters.bpm,
            totalBars: Number.isFinite(Number(globalParameters.total_bars)) ? Number(globalParameters.total_bars) : null,
        });
    }

    let selectedId: number | null = preferredNodeId != null ? Number(preferredNodeId) : null;
    if (selectedId == null) {
        const curSel = (window as any)._currentlySelectedNode;
        if (curSel?.id != null) {
            selectedId = Number(curSel.id);
        } else {
            const selObj = (window as any).editorCanvas?.selected_nodes;
            const firstSel = selObj && typeof selObj === 'object' ? (Object.values(selObj)[0] as any) : null;
            if (firstSel?.id != null) {
                selectedId = Number(firstSel.id);
            }
        }
    }

    const path = computeScopedAncestorPath(graph, selectedId, previewAncestorId);
    if (path.length === 0) return;

    // When previewing a sub-node alone (or auditioning), show a lightweight 1-click return icon to Main ancestor
    if ((isSoloPreview || isAuditioning) && mainPreviewNode?.id != null) {
        const mainTitle = String(mainPreviewNode.properties?.node_name || mainPreviewNode.title || 'Main');
        const resetBtn = document.createElement('button');
        resetBtn.type = 'button';
        resetBtn.className = 'sin-rack-path-reset';
        resetBtn.title = `Return preview to ${mainTitle}`;
        resetBtn.setAttribute('aria-label', `Return preview to ${mainTitle}`);
        resetBtn.innerHTML = renderIcon('undo');
        resetBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            if ((window as any).__sinActiveAuditionNodeId != null) {
                (window as any).__sinActiveAuditionNodeId = null;
                if (sinRealtime.available) sinRealtime.setAudition({ active: false });
            }
            const wasPlaying = isRealtimeAudioPlaying() || globalAudioScheduler.getIsPlaying();
            void previewNode(Number(mainPreviewNode.id), wasPlaying, false, false);
        });
        globalPathBar.appendChild(resetBtn);
    }

    path.forEach((crumb, idx) => {
        if (idx > 0) {
            const sep = document.createElement('span');
            sep.className = 'sin-rack-path-sep';
            sep.textContent = '›';
            globalPathBar.appendChild(sep);
        }
        const isAncestor = idx === 0;
        const isCurrent = idx === path.length - 1;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = [
            'sin-rack-path-crumb',
            isAncestor ? 'is-ancestor' : '',
            isCurrent ? 'is-current' : '',
        ].filter(Boolean).join(' ');
        btn.title = isAncestor ? `Active preview ancestor: ${crumb.title} (click to select)` : `Select ${crumb.title}`;
        const dot = document.createElement('i');
        dot.className = 'sin-rack-path-dot';
        dot.style.background = crumb.color;
        const label = document.createElement('span');
        label.textContent = crumb.title;
        btn.append(dot, label);
        btn.addEventListener('click', (e) => {
            e.stopPropagation();
            if (editorViewMode === 'timeline') {
                timelineViewInstance?.navigateToPathNode(crumb.nodeId);
            } else {
                const g = (window as any).editorGraph as LGraph | undefined;
                const gc = (window as any).editorCanvas as LGraphCanvas | undefined;
                const target = g?.getNodeById?.(crumb.nodeId);
                if (!target) return;
                gc?.selectNode?.(target);
                (window as any)._currentlySelectedNode = target;
                updateGraphNodeCollapsing();
                if (typeof (gc as any)?.centerOnNode === 'function') {
                    (gc as any).centerOnNode(target);
                }
                if (dockedPropertyPanels().length > 0) {
                    openParamWindow(target);
                }
                renderGlobalPathBar?.(crumb.nodeId);
            }
        });
        globalPathBar.appendChild(btn);
    });
};

// Dock all minimal footer controls inline inside the unified global footer bar (ZERO floating overlays!)
const engineSync = EngineSyncManager.getInstance();
globalFooterLeft.append(transportToggle, stageSaveStatus);
engineSync.attachTo(globalFooterLeft);
new RuntimeLogPanel(dockviewContainer, globalFooterLeft);
globalFooterLeft.appendChild(timelineToggleRowsBtn);

syncGlobalBottomDrawer();
renderGlobalPathBar();

dockview.onDidAddPanel(() => {
    updatePanelToggleButtons();
    nodeContextToolbar?.updatePosition();
    requestAnimationFrame(() => nodeContextToolbar?.updatePosition());
});
dockview.onDidRemovePanel((panel: any) => {
    if (panel.id && panel.id.startsWith('properties_')) {
        const nodeId = parseInt(panel.id.replace('properties_', ''), 10);
        if (activeParamNodeId === nodeId) {
            setActiveParamNodeId(null);
        }
        updateGraphNodeCollapsing();
    }
    updatePanelToggleButtons();
    nodeContextToolbar?.updatePosition();
    requestAnimationFrame(() => nodeContextToolbar?.updatePosition());
});
dockview.onDidActivePanelChange(() => updatePanelToggleButtons());
dockview.onDidMaximizedGroupChange((event: any) => {
    if (event.isMaximized) {
        if (typeof event.group?.api?.exitMaximized === 'function') {
            event.group.api.exitMaximized();
        } else if (typeof (dockview as any).exitMaximizedGroup === 'function') {
            (dockview as any).exitMaximizedGroup();
        }
    }
});

dockview.layout(dockviewContainer.clientWidth, dockviewContainer.clientHeight);
if (typeof ResizeObserver !== 'undefined') {
    const dockRo = new ResizeObserver(() => scheduleDockviewLayout());
    dockRo.observe(dockviewContainer);
}
window.addEventListener('resize', () => scheduleDockviewLayout());

const graphPanel = dockview.addPanel({
    id: 'graph_panel',
    component: 'graph-editor',
    title: 'Graph Editor',
    minimumWidth: 400
});
graphPanel.group.header.hidden = true;

updatePanelToggleButtons();

// Note: parseBpmFromFilename, resolveAssetFilterNode, and advanceAssetPoolSeed are imported from ./ermes/assetResolver.


window.addEventListener('refresh-asset-pool', async (event: Event) => {
    const { modifierId, sampleId } = (event as CustomEvent).detail || {};
    const graph = (window as any).editorGraph as LGraph;
    const modifier = modifierId != null ? graph?.getNodeById(modifierId) : null;
    const sample = sampleId != null ? graph?.getNodeById(sampleId) : null;
    if (!modifier) return;
    try {
        advanceAssetPoolSeed(modifier);
        await resolveAssetFilterNode(modifier, sample, modifier.properties?.playbackMode !== 'Sequential');
        window.dispatchEvent(new CustomEvent('modifier-assignment-changed', { detail: { nodeId: sampleId } }));
        window.dispatchEvent(new CustomEvent('modifier-assignment-changed', { detail: { nodeId: modifierId } }));
    } catch (error) {
        console.error('Asset Pool refresh failed', error);
        alert(error instanceof Error ? error.message : 'Asset Pool refresh failed.');
    }
});

// Note: resolveAssignedAssetFilters, resolveAssetFilterNode, advanceAssetPoolSeed, and serializeNodeSubtree
// are imported from ERMES serialization engine (./ermes/serializer and ./ermes/assetResolver).


function formatApiError(status: number, errJson: any, rawText: string): string {
    const detail = errJson?.detail;
    if (!detail && rawText) return rawText;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
        return detail.map((e: any) => {
            const loc = Array.isArray(e.loc) ? e.loc.filter((l: any) => l !== 'body').join('.') : (e.loc || '');
            return `${loc ? loc + ': ' : ''}${e.msg || JSON.stringify(e)}`;
        }).join('; ');
    }
    if (typeof detail === 'object' && detail !== null) {
        return JSON.stringify(detail);
    }
    return `Status code ${status}`;
}

async function evaluateGraphModifiersAndMetadata(
    graph: LGraph,
    nodeId: number,
    kind: 'render' | 'preview',
    refreshModifiers: boolean = true,
    globalPreview: boolean = false
): Promise<void> {
    await withGraphEvaluationWindow(async () => {
        const libraryFiles = await loggedTask('Resolve graph asset metadata', () =>
            syncGraphSampleMetadataFromLibrary(graph, true, nodeId)
        );
        await loggedTask(`Resolve ${kind} asset pools`, () =>
            resolveAssignedAssetFilters(graph, nodeId, {
                kind,
                globalPreview: kind === 'preview' ? (refreshModifiers ? globalPreview : false) : undefined,
                globalFreeze: refreshModifiers ? isGlobalFreezeActive : true,
                libraryFiles
            })
        );
        if (refreshModifiers) {
            await loggedTask('Resolve random modifiers', () =>
                resolveAssignedRandomModifiers(graph, nodeId, {
                    kind,
                    globalPreview: kind === 'preview' ? globalPreview : undefined,
                    globalFreeze: isGlobalFreezeActive
                })
            );
        }
    });
}

async function throwFormattedResponseError(res: Response, prefix: string): Promise<never> {
    let errJson: any = null;
    let rawText = '';
    try {
        errJson = await res.json();
    } catch {
        try { rawText = await res.text(); } catch { }
    }
    throw new Error(`${prefix}: ${formatApiError(res.status, errJson, rawText)}`);
}

async function renderNode(nodeId: number, autoPlay: boolean = true) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) return;

    const targetNode = graph.getNodeById(nodeId) as any;
    if (targetNode?.renderBtn) {
        targetNode.renderBtn.label = '…';
        (window as any).editorCanvas?.setDirty?.(true, true);
    }
    masterWaveform.clear('Rendering to disk...');
    masterPlayBtn.disabled = true;
    updatePlaybackControls();

    const renderStartedAt = performance.now();
    console.log(`[Render] Starting disk render (/api/render) for node #${nodeId}`);
    runtimeLog(`Disk render requested for node ${nodeId}`, 'common');
    try {
        try {
            await evaluateGraphModifiersAndMetadata(graph, nodeId, 'render', true, false);
        } catch (error) {
            console.error('Asset Filter resolution failed', error);
            const message = error instanceof Error ? error.message : String(error);
            runtimeLog(`Disk render stopped: ${message}`, 'error');
            alert(`Could not resolve the assigned Asset Filter: ${message}`);
            return;
        }
        const payload = await loggedTask('Serialize render graph', () => serializeNodeSubtree(graph, nodeId));
        if (!payload) {
            runtimeLog('Disk render stopped: graph serialization returned no payload', 'error');
            alert("Could not serialize node for rendering.");
            return;
        }

        payload.project_name = getCurrentProjectName();
        if (targetNode?.properties) {
            payload.export_directory = targetNode.properties.export_directory || 'exports';
            payload.export_pattern = targetNode.properties.export_pattern || '{project}_{name}_{idx}';
            payload.export_overwrite_mode = targetNode.properties.export_overwrite_mode || 'incremental';
        }

        // Hybrid export preflight guard for bypassed, stale-manual, or model-missing processor nodes
        try {
            const preRes = await fetch('/api/export/preflight', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (preRes.ok) {
                const preData = await preRes.json();
                if (preData?.has_warnings && Array.isArray(preData.issues) && preData.issues.length > 0) {
                    const proceed = await new Promise<boolean>((resolve) => {
                        const overlay = document.createElement('div');
                        overlay.className = 'sin-export-preflight-overlay';
                        const modal = document.createElement('div');
                        modal.className = 'sin-export-preflight-modal';
                        modal.setAttribute('role', 'dialog');
                        modal.setAttribute('aria-modal', 'true');

                        const heading = document.createElement('h3');
                        heading.className = 'sin-export-preflight-title';
                        heading.textContent = 'Processor Export Warning';

                        const intro = document.createElement('div');
                        intro.style.fontSize = '12px';
                        intro.textContent = 'One or more DSP processor nodes are bypassed, stale, or missing a downloaded model:';

                        const list = document.createElement('ul');
                        list.className = 'sin-export-preflight-list';
                        for (const issue of preData.issues) {
                            const li = document.createElement('li');
                            li.textContent = String(issue?.detail || issue?.state || 'Processor warning');
                            list.appendChild(li);
                        }

                        const actionsRow = document.createElement('div');
                        actionsRow.className = 'sin-export-preflight-actions';

                        const cancelBtn = document.createElement('button');
                        cancelBtn.type = 'button';
                        cancelBtn.className = 'sin-proc-btn';
                        cancelBtn.textContent = 'Cancel';
                        cancelBtn.onclick = () => {
                            overlay.remove();
                            resolve(false);
                        };

                        const bypassBtn = document.createElement('button');
                        bypassBtn.type = 'button';
                        bypassBtn.className = 'sin-proc-btn sin-proc-btn-primary';
                        bypassBtn.textContent = 'Bypass & Proceed';
                        bypassBtn.onclick = () => {
                            overlay.remove();
                            resolve(true);
                        };

                        actionsRow.append(cancelBtn, bypassBtn);
                        modal.append(heading, intro, list, actionsRow);
                        overlay.appendChild(modal);
                        document.body.appendChild(overlay);
                    });

                    if (!proceed) {
                        runtimeLog('Disk render cancelled at processor preflight warning.', 'warning');
                        return;
                    }
                    payload.allow_bypassed_export = true;
                }
            }
        } catch {
            // If preflight endpoint is unavailable, continue directly to /api/render
        }

        const res = await loggedTask('Render audio on server', () =>
            fetch('/api/render', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            })
        );

        if (!res.ok) {
            await throwFormattedResponseError(res, 'Render failed');
        }
        const data = await res.json();
        appendServerRuntimeLog(data.runtime_log);

        if (data.status === 'success' && data.filename) {
            if (data.file_url) {
                masterPlayer.src = data.file_url;
                if (!loopEnabled && autoPlay) masterPlayer.play().catch(e => console.error(e));
            }
            const outPath = data.file_path || data.filename;
            runtimeLog(`Export complete: ${outPath} (${Math.round(performance.now() - renderStartedAt)} ms)`, 'common');
            window.dispatchEvent(new CustomEvent('render-completed', {
                detail: { nodeId, filename: data.filename, filePath: data.file_path, fileUrl: data.file_url }
            }));
        } else {
            console.error("Render failed:", data);
            window.dispatchEvent(new CustomEvent('render-failed', {
                detail: { nodeId, error: data?.detail || 'Render failed' }
            }));
            alert("Render failed, check console.");
        }
    } catch (err) {
        console.error("Error during render:", err);
        const errMsg = (err as Error).message || String(err);
        runtimeLog(`Disk render failed: ${errMsg}`, 'error');
        window.dispatchEvent(new CustomEvent('render-failed', {
            detail: { nodeId, error: errMsg }
        }));
        alert(`Error during render: ${errMsg}`);
    } finally {
        if (targetNode?.renderBtn) {
            targetNode.renderBtn.label = 'R';
            (window as any).editorCanvas?.setDirty?.(true, true);
        }
    }
}

type PreviewRequest = {
    nodeId: number;
    autoplay: boolean;
    globalPreview: boolean;
    refreshModifiers: boolean;
};

let pendingPreviewRequest: PreviewRequest | null = null;
let previewRequestVersion = 0;
let previewWorker: Promise<void> | null = null;
let currentPreviewAbortController: AbortController | null = null;
let currentPreviewSessionId = 0;
let activePreviewAutoplay = false;
let activePreviewNodeIdInFlight: number | null = null;

async function calculatePreview(
    nodeId: number,
    requestVersion: number,
    autoplay: boolean,
    globalPreview: boolean,
    refreshModifiers: boolean
) {
    const graph = (window as any).editorGraph as LGraph;
    if (!graph) throw new Error('Graph is unavailable.');
    const previewStartedAt = performance.now();
    console.log(`[Preview] Starting RAM preview (/api/preview) for node #${nodeId}`);

    if (currentPreviewAbortController) {
        currentPreviewAbortController.abort();
    }
    const abortController = new AbortController();
    currentPreviewAbortController = abortController;
    const sessionId = ++currentPreviewSessionId;
    activePreviewNodeIdInFlight = nodeId;
    activePreviewAutoplay = autoplay || activePreviewAutoplay;

    // Flush any pending debounced parameter invalidations immediately so the backend
    // DAG cache is invalidated before rendering and no late timer aborts this stream.
    if (dspInvalidateTimer) {
        clearTimeout(dspInvalidateTimer);
        dspInvalidateTimer = null;
    }
    if (pendingGlobalParamInvalidation || pendingInvalidatedNodes.size > 0) {
        const idsToInvalidate = pendingGlobalParamInvalidation ? [] : Array.from(pendingInvalidatedNodes);
        pendingInvalidatedNodes.clear();
        pendingGlobalParamInvalidation = false;
        await fetch('/api/preview/invalidate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ node_ids: idsToInvalidate }),
            signal: abortController.signal
        }).catch(() => { });
    }

    activeRamPreviewNodeId = nodeId;
    (window as any).activeRamPreviewNodeId = nodeId;
    renderGlobalPathBar?.();
    const targetNode = graph.getNodeById(nodeId);
    const nodeName = targetNode?.properties?.node_name || targetNode?.title || ('Node #' + nodeId);
    const engineSync = EngineSyncManager.getInstance();
    engineSync.setState(globalAudioScheduler.getIsPlaying() && !activePreviewAutoplay ? 'hot_swapping' : 'dsp_rendering', { nodeId, nodeName });

    if (targetNode) {
        (targetNode as any).isInvalidated = true;
        (targetNode as any).bufferedProgress = 0;
        (targetNode as any).setDirtyCanvas?.(true, true);
    }
    (window as any).editorCanvas?.setDirty?.(true, true);

    try {
        await evaluateGraphModifiersAndMetadata(graph, nodeId, 'preview', refreshModifiers, globalPreview);
        void preloadSubtreeAssets(graph, nodeId);
    } catch (error) {
        console.error('Asset Filter resolution failed', error);
        const message = error instanceof Error ? error.message : String(error);
        throw new Error(`Could not resolve the assigned Asset Filter: ${message}`);
    }
    const payload = await loggedTask('Serialize preview graph', () =>
        serializeNodeSubtree(
            graph,
            nodeId,
            undefined,
            { includeDynamicPools: refreshModifiers }
        )
    );
    if (!payload) {
        throw new Error("Could not serialize node for preview.");
    }

    const keyName = `export_${nodeId}`;
    payload.filename = keyName;

    // Fast path: Native in-process C++ libsin_dsp real-time device audio (zero WAV streaming!)
    let rtAttemptedAndFailed = false;
    let rtFailureMessage = '';
    try {
        const rtAvailable = await sinRealtime.connect();
        if (rtAvailable) {
            const rtRes = await sinRealtime.loadNodeModel({
                model: payload,
                computePeaks: true,
                peakColumns: 512,
                signal: abortController.signal,
            });
            if (rtRes?.aborted || requestVersion !== previewRequestVersion || sessionId !== currentPreviewSessionId) {
                runtimeLog(`Discarded superseded realtime preview for node ${nodeId}`, 'warning');
                return;
            }
            if (rtRes?.ok) {
                sinRealtimeLoaded = true;
                (window as any).__sinRealtimeLoaded = true;
                (window as any).__sinRealtimeTiled = Boolean(rtRes.tiled);
                sinRealtimeHasPyramid = Boolean(rtRes.has_peak_pyramid || rtRes.tiled);
                sinRealtimeBusIds = new Set<string>((rtRes.bus_ids || []).map(String));
                sinRealtimeChainSignatures.clear();
                sinRealtimeLastSentParams.clear();
                for (const gNode of (((graph as any)._nodes || []) as any[])) {
                    if (gNode?.id != null && sinRealtimeBusIds.has(String(gNode.id))) {
                        sinRealtimeChainSignatures.set(String(gNode.id), getChainStructureSignature(gNode.properties?.chain));
                    }
                }
                const activeProbes = irideProbeRegistry.getActiveProbes();
                if (activeProbes.length > 0) {
                    sinRealtime.setProbes(activeProbes);
                }
                if (globalAudioScheduler.getFullAudioBuffer()) {
                    globalAudioScheduler.reset();
                }
                (window as any).activeRamPreviewBuffer = undefined;
                sinRealtimeTargetMode = 'graph';
                sinRealtimeDurationSec = Number(rtRes.duration_sec || 0);
                sinRealtimeBpm = Number(rtRes.bpm || payload.bpm || globalParameters.bpm || 120);
                (window as any).__sinLastPlanGainAutomations = (rtRes.gain_automations && typeof rtRes.gain_automations === 'object')
                    ? rtRes.gain_automations
                    : {};
                timelineViewInstance?.onPlanLoaded(rtRes);
                activeRamPreviewNodeId = nodeId;
                (window as any).activeRamPreviewNodeId = nodeId;
                activeRamPreviewPayload = payload;

                // Keep master footer volume/mute targeted strictly at transparent __monitor__ bus
                if (masterPlayer.muted || masterPlayer.volume !== 1) {
                    sinRealtime.setParam('__monitor__', 'volume', masterPlayer.volume, 0);
                    sinRealtime.setParam('__monitor__', 'mute', masterPlayer.muted ? 1 : 0, 0);
                }

                const inlineMasterPeaks = Array.isArray(rtRes.master_peaks) && rtRes.master_peaks.length > 0 ? rtRes.master_peaks : null;
                const inlineBusPeaks = (rtRes.bus_peaks && typeof rtRes.bus_peaks === 'object') ? rtRes.bus_peaks : null;
                if (inlineMasterPeaks || inlineBusPeaks) {
                    (window as any).__sinRealtimePeaksPending = false;
                    applyRealtimePeaksToGraph(inlineMasterPeaks, inlineBusPeaks, sinRealtimeDurationSec, { postFx: Boolean(rtRes.post_fx) });
                } else if (sinRealtimeDurationSec > 0) {
                    (window as any).__sinRealtimePeaksPending = true;
                    ensureLoadingSpinnerTick();
                    if (masterWaveform.duration <= 0 || Math.abs(masterWaveform.duration - sinRealtimeDurationSec) > 0.25) {
                        masterWaveform.setProgressOnly(sinRealtimeDurationSec, '');
                    }
                    if (!sinRealtimePlaying) {
                        masterWaveform.setPlayback(0, sinRealtimeDurationSec);
                    }
                }
                if (rtRes.manifest && typeof rtRes.manifest === 'object') {
                    await distributeWorkspaceManifest(graph, rtRes.manifest);
                }
                if (rtRes.processor_statuses && typeof rtRes.processor_statuses === 'object') {
                    applyProcessorStatusesToGraph(rtRes.processor_statuses);
                    ensureLoadingSpinnerTick();
                }
                clearSubtreeInvalidated(graph, nodeId);
                if (targetNode) {
                    (targetNode as any).bufferedProgress = 1.0;
                    (targetNode as any).setDirtyCanvas?.(true, true);
                }

                previewRecalculateBtn.disabled = false;
                masterPlayBtn.disabled = false;
                masterStopBtn.disabled = false;
                masterLoopBtn.disabled = false;

                const shouldStartPlayback = activePreviewAutoplay;
                activePreviewAutoplay = false;
                if (shouldStartPlayback) {
                    sinRealtimePlaying = true;
                    sinRealtime.setTransport({
                        playing: true,
                        seekSec: 0,
                        bpm: sinRealtimeBpm,
                        loop: loopEnabled,
                    });
                }

                updatePlaybackControls();
                renderGlobalPathBar?.();
                (window as any).editorCanvas?.setDirty?.(true, true);

                const totalDurationMs = Math.round(performance.now() - previewStartedAt);
                engineSync.setState('idle_synced', {
                    lastRenderDurationMs: Math.round(rtRes.pack_ms ?? totalDurationMs),
                    nodeId,
                    nodeName,
                });
                updateEngineTelemetry({
                    renderMs: Math.round(rtRes.pack_ms ?? totalDurationMs),
                    streamMs: 0,
                    totalMs: totalDurationMs,
                    bufferedPercent: 100,
                });
                runtimeLog(`Live libsin_dsp ready for node ${nodeId} (${totalDurationMs} ms)`, 'common');
                return;
            }
            rtAttemptedAndFailed = true;
            rtFailureMessage = String(rtRes?.error || 'Realtime engine failed to load preview plan');
        }
    } catch (rtErr) {
        console.warn('[SIN Realtime] Falling back to HTTP progressive preview:', rtErr);
    }

    try {
        if (rtAttemptedAndFailed) {
            // Native libsin_dsp engine is connected and already attempted to load this plan;
            // do NOT spawn a duplicate legacy Python /api/preview/stream-progressive render
            // (which would stall CPU/RAM on large files).
            throw new Error(`Realtime engine preview failed: ${rtFailureMessage}`);
        }
        const res = await loggedTask('Connect to progressive preview stream', () =>
            fetch('/api/preview/stream-progressive?format=binary', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
                signal: abortController.signal
            })
        );

        if (!res.ok) {
            await throwFormattedResponseError(res, 'RAM preview failed');
        }

        const isSessionCurrent = () =>
            requestVersion === previewRequestVersion && sessionId === currentPreviewSessionId;

        const finalData = await readProgressivePreviewStream({
            response: res,
            signal: abortController.signal,
            isSessionCurrent,
            decodeWav: (raw) => globalAudioScheduler.decodeWav(raw),
            decodeBase64Wav: (b64) => globalAudioScheduler.decodeBase64Wav(b64),
            onBarChunk: async (chunkData, audioBuf) => {
                if (!isSessionCurrent()) return;
                const stagedProgress = globalAudioScheduler.stageBarChunk({
                    barIndex: chunkData.bar_index,
                    totalBars: chunkData.total_bars,
                    bpm: chunkData.bpm,
                    startSeconds: chunkData.start_seconds,
                    durationSeconds: chunkData.duration_seconds,
                    audioBuffer: audioBuf,
                    peaks: chunkData.peaks
                }, sessionId);

                engineSync.setState('streaming_chunks', {
                    barsReceived: chunkData.bar_index + 1,
                    totalBars: chunkData.total_bars,
                    nodeId,
                    nodeName
                });

                if (targetNode) {
                    (targetNode as any).bufferedProgress = stagedProgress;
                    (targetNode as any).setDirtyCanvas?.(true, true);
                }
                (window as any).editorCanvas?.setDirty?.(true, false);
            }
        });

        const fallbackUrl = `/api/preview/stream/${keyName}`;
        const data = finalData ? {
            status: 'success',
            audio_url: finalData.audio_url || fallbackUrl,
            manifest: finalData.manifest,
            runtime_log: finalData.runtime_log,
            ...finalData
        } : { status: 'success', audio_url: fallbackUrl };
        appendServerRuntimeLog(data.runtime_log);

        if (data.status === 'success' && data.audio_url) {
            if (requestVersion !== previewRequestVersion || sessionId !== currentPreviewSessionId) {
                runtimeLog(`Discarded superseded preview for node ${nodeId}`, 'warning');
                return;
            }
            sinRealtimeLoaded = false;
            (window as any).__sinRealtimeLoaded = false;
            sinRealtimeBusIds.clear();
            sinRealtimeChainSignatures.clear();
            sinRealtimeLastSentParams.clear();
            activeRamPreviewNodeId = nodeId;
            (window as any).activeRamPreviewNodeId = nodeId;
            activeRamPreviewPayload = payload;

            // 1. Atomically commit the full multi-bar session into the scheduler
            globalAudioScheduler.commitSession(sessionId);
            const fullBuf = globalAudioScheduler.getFullAudioBuffer();
            if (fullBuf) {
                (window as any).activeRamPreviewBuffer = fullBuf;
                masterWaveform.setAudioBuffer(fullBuf, data.total_duration || globalAudioScheduler.getTotalDuration());
            }

            // 2. Distribute workspace manifest and await intermediate stem buffers BEFORE starting playback
            // so waveforms never jump or refresh mid-playback.
            if (data.manifest && typeof data.manifest === 'object') {
                await distributeWorkspaceManifest(graph, data.manifest);
            }
            if (requestVersion !== previewRequestVersion || sessionId !== currentPreviewSessionId) {
                return;
            }

            clearSubtreeInvalidated(graph, nodeId);
            if (targetNode) {
                (targetNode as any).bufferedProgress = 1.0;
                (targetNode as any).setDirtyCanvas?.(true, true);
            }

            previewRecalculateBtn.disabled = false;
            masterPlayBtn.disabled = false;
            masterStopBtn.disabled = false;
            masterLoopBtn.disabled = false;

            // 3. Start transport and visual telemetry together only after audio & stems are 100% ready
            const shouldStartPlayback = activePreviewAutoplay;
            activePreviewAutoplay = false;
            if (shouldStartPlayback && !globalAudioScheduler.getIsPlaying()) {
                await globalAudioScheduler.playFromStart();
                startPlaybackTelemetry();
            } else if (globalAudioScheduler.getIsPlaying()) {
                startPlaybackTelemetry();
            }

            updatePlaybackControls();
            renderGlobalPathBar?.();
            (window as any).editorCanvas?.setDirty?.(true, true);

            const totalDurationMs = Math.round(performance.now() - previewStartedAt);
            engineSync.setState('idle_synced', {
                lastRenderDurationMs: finalData?.metrics?.render_ms ?? totalDurationMs,
                nodeId,
                nodeName
            });
            if (finalData?.metrics) {
                updateEngineTelemetry({
                    renderMs: finalData.metrics.render_ms,
                    streamMs: Math.max(0, totalDurationMs - (finalData.metrics.render_ms || 0)),
                    totalMs: totalDurationMs,
                    bufferedPercent: 100
                });
            }
            runtimeLog(`Preview ready for node ${nodeId} (${totalDurationMs} ms)`, 'common');
        } else {
            throw new Error(data.detail || "RAM preview calculation failed.");
        }
    } catch (err) {
        if ((err as any)?.name === 'AbortError' || String(err).includes('aborted') || String(err).includes('BodyStreamBuffer was aborted')) {
            // Silently ignore intentional abort of previous preview stream
            return;
        }
        console.error("Error during RAM preview:", err);
        engineSync.setState('error', {
            errorMessage: (err as Error).message || String(err),
            nodeId,
            nodeName
        });
        if (requestVersion === previewRequestVersion) {
            activePreviewAutoplay = false;
            runtimeLog(`Preview failed for node ${nodeId}: ${(err as Error).message || String(err)}`, 'error');
        }
        if (requestVersion === previewRequestVersion) throw err;
    } finally {
        if (activePreviewNodeIdInFlight === nodeId && requestVersion === previewRequestVersion) {
            activePreviewNodeIdInFlight = null;
        }
    }
}

async function distributeWorkspaceManifest(graph: LGraph, manifest: any): Promise<void> {
    if (!manifest || typeof manifest !== 'object') return;
    activeWorkspaceManifest = manifest;
    (window as any).activeWorkspaceManifest = manifest;
    const nodesMap = manifest.nodes || {};
    const graphNodes = (((graph as any)._nodes || []) as any[]);
    const pendingLoads: Promise<any>[] = [];

    for (const gNode of graphNodes) {
        if (!gNode) continue;
        const manifestEntry = nodesMap[String(gNode.id)];
        if (!manifestEntry) {
            if (gNode.manifestEvents && gNode.manifestEvents.length > 0) {
                gNode.manifestEvents = [];
                gNode.setDirtyCanvas?.(true, true);
            }
            continue;
        }
        if (manifestEntry) {
            const stemUrlChanged = gNode.manifestStemUrl !== manifestEntry.audio_url;
            gNode.manifestStemUrl = manifestEntry.audio_url;
            gNode.manifestEvents = manifestEntry.events || [];
            gNode.manifestStemDuration = manifestEntry.duration_seconds;

            // Sync resolved sample/pool filepath to node (skip overwriting pooled or multi-slot nodes that already have a primary filepath)
            const hasMultiSlots = Array.isArray(gNode.properties?.slots) && gNode.properties.slots.length > 1;
            const isPooledOrSlotted = Boolean(
                manifestEntry.is_pool ||
                manifestEntry.is_dynamic_pool ||
                hasMultiSlots ||
                gNode.properties?.asset_modifier_id != null
            );
            const isDynamicPoolWithPath = Boolean(
                isPooledOrSlotted &&
                gNode.properties &&
                typeof gNode.properties.filepath === 'string' &&
                gNode.properties.filepath.trim().length > 0
            );
            const nativeRealtimeActive = Boolean(sinRealtime.available && sinRealtimeLoaded);
            if (!nativeRealtimeActive && hasMultiSlots && typeof gNode.preloadAllSlotBuffers === 'function') {
                pendingLoads.push(gNode.preloadAllSlotBuffers().catch(() => { }));
            }
            if (!nativeRealtimeActive && Array.isArray(manifestEntry.pool_filepaths)) {
                for (const poolFp of manifestEntry.pool_filepaths) {
                    if (typeof poolFp === 'string' && poolFp.trim().length > 0) {
                        pendingLoads.push(fetchAudioBuffer(poolFp).catch(() => { }));
                    }
                }
            }
            if (manifestEntry.filepath && gNode.properties && !isDynamicPoolWithPath && !hasMultiSlots) {
                const currentPath = String(gNode.properties.filepath || '');
                if (currentPath !== manifestEntry.filepath || (!nativeRealtimeActive && !gNode.audioBuffer)) {
                    gNode.properties.filepath = manifestEntry.filepath;
                    gNode.loadedFilepath = manifestEntry.filepath;
                    gNode.syncActiveSlotFromProperties?.();
                    delete gNode.manifestStemBuffer;
                    // Skip downloading & decoding huge raw files in Chrome when native C++ streams them from disk!
                    if (!nativeRealtimeActive) {
                        pendingLoads.push(
                            fetchAudioBuffer(manifestEntry.filepath).then(buf => {
                                if (buf) {
                                    gNode.audioBuffer = buf;
                                    if (buf.duration) {
                                        gNode.properties.duration_seconds = buf.duration;
                                    }
                                    gNode.setDirtyCanvas?.(true, false);
                                }
                            }).catch(() => { })
                        );
                    }
                }
            }

            // Sample duration metadata inheritance
            if (manifestEntry.duration_seconds && gNode.properties && !gNode.properties.duration_seconds) {
                gNode.properties.duration_seconds = manifestEntry.duration_seconds;
            }

            // Fetch intermediate stem buffers for visible nodes to populate high-fidelity DSP waveforms
            if (manifestEntry.audio_url && manifestEntry.node_type !== 'sample') {
                if (gNode.id === activeRamPreviewNodeId) {
                    const fullBuf = globalAudioScheduler.getFullAudioBuffer();
                    if (fullBuf) {
                        gNode.manifestStemBuffer = fullBuf;
                        gNode._lastRenderedBuffer = fullBuf;
                        gNode._lastRenderedGain = getNodeGainMultiplier(gNode);
                    }
                } else {
                    const shouldFetchStem = (gNode.id === activeParamNodeId || (Boolean(gNode.isVisualizationActive) && !gNode.flags?.collapsed));
                    if (shouldFetchStem && (!gNode.manifestStemBuffer || stemUrlChanged)) {
                        pendingLoads.push(
                            fetchAudioBuffer(manifestEntry.audio_url).then(buf => {
                                if (buf && gNode.id !== activeRamPreviewNodeId) {
                                    gNode.manifestStemBuffer = buf;
                                    gNode._lastRenderedBuffer = buf;
                                    gNode._lastRenderedGain = getNodeGainMultiplier(gNode);
                                    gNode.setDirtyCanvas?.(true, true);
                                }
                            }).catch(() => { })
                        );
                    }
                }
            }
            gNode.setDirtyCanvas?.(true, true);
        }
    }

    if (pendingLoads.length > 0) {
        await Promise.all(pendingLoads);
    }
}

async function runPreviewQueue() {
    try {
        while (pendingPreviewRequest != null) {
            const request = pendingPreviewRequest;
            const requestVersion = previewRequestVersion;
            pendingPreviewRequest = null;
            try {
                await calculatePreview(
                    request.nodeId,
                    requestVersion,
                    request.autoplay,
                    request.globalPreview,
                    request.refreshModifiers
                );
            } catch (error) {
                const isAbort = (error as any)?.name === 'AbortError' || String(error).toLowerCase().includes('abort');
                const isLatest = requestVersion === previewRequestVersion && pendingPreviewRequest == null;
                if (isLatest && !isAbort) {
                    setPreviewFailedState();
                    alert(error instanceof Error ? error.message : 'RAM preview failed.');
                }
            }
        }
    } finally {
        previewWorker = null;
        if (pendingPreviewRequest != null) previewWorker = runPreviewQueue();
    }
}

function previewNode(
    nodeId: number,
    autoplay: boolean = true,
    globalPreview: boolean = false,
    refreshModifiers: boolean = false
): Promise<void> {
    if (dspInvalidateTimer) {
        clearTimeout(dspInvalidateTimer);
        dspInvalidateTimer = null;
    }
    const effectiveAutoplay = autoplay
        || (activePreviewAutoplay && !isRealtimeAudioPlaying() && !globalAudioScheduler.getIsPlaying() && activePreviewNodeIdInFlight === nodeId)
        || Boolean(pendingPreviewRequest?.autoplay && pendingPreviewRequest.nodeId === nodeId);

    if (pendingPreviewRequest) {
        runtimeLog(`Replaced queued preview for node ${pendingPreviewRequest.nodeId}`, 'warning');
    }
    if (currentPreviewAbortController) {
        currentPreviewAbortController.abort();
    }
    activePreviewAutoplay = effectiveAutoplay;
    pendingPreviewRequest = { nodeId, autoplay: effectiveAutoplay, globalPreview, refreshModifiers };
    previewRequestVersion++;
    runtimeLog(`Preview queued for node ${nodeId}`, 'common');
    setPreviewCalculatingState(isRealtimeAudioPlaying() || sinRealtimeLoaded || globalAudioScheduler.getIsPlaying() || !effectiveAutoplay);
    if (!previewWorker) previewWorker = runPreviewQueue();
    return previewWorker;
}

export const NON_DSP_PROPERTIES = new Set([
    'render_enabled',
    'visualization_enabled',
    'visualization_type',
    'visual_width',
    'visual_height',
    'collapsed_step_modifiers',
    'collapsed',
    'collapsedDotMode',
    'pinned',
    'color',
    'bgcolor',
    'boxcolor',
    'icon',
    'shape',
    'pos',
    'size',
    'selected',
    'node_name',
    'name',
    'description',
    'tags',
    'duration_seconds',
    'library_item_id',
    'key_proposal',
    'original_bpm_proposal',
    'key_is_local_override',
    'original_bpm_is_local_override',
    'field_units',
    'field_static_values',
    'field_dynamic_expressions',
    'field_dynamic_enabled',
    'waveform_info_open',
    'waveform_snap_enabled'
]);

let dspInvalidateTimer: any = null;
const pendingInvalidatedNodes = new Set<number>();
let isPointerManipulatingParam = false;
let pendingGlobalParamInvalidation = false;
let pendingHasHeavyOfflineCook = false;

function flushPendingParameterUpdate() {
    if (isPointerManipulatingParam || isGraphEvaluating()) {
        if (pendingGlobalParamInvalidation || pendingInvalidatedNodes.size > 0) {
            scheduleSettledParameterUpdate(pendingHasHeavyOfflineCook ? 420 : 180);
        }
        return;
    }
    if (dspInvalidateTimer) {
        clearTimeout(dspInvalidateTimer);
        dspInvalidateTimer = null;
    }

    const idsToInvalidate = pendingGlobalParamInvalidation ? [] : Array.from(pendingInvalidatedNodes);
    const hadPending = pendingGlobalParamInvalidation || pendingInvalidatedNodes.size > 0;
    pendingInvalidatedNodes.clear();
    pendingGlobalParamInvalidation = false;
    pendingHasHeavyOfflineCook = false;

    if (!hadPending) return;

    const graph = (window as any).editorGraph as LGraph;
    const targetId = activeRamPreviewNodeId ?? (graph ? resolveMainPreviewNode(graph)?.id : undefined);

    fetch('/api/preview/invalidate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ node_ids: idsToInvalidate })
    }).catch(() => { }).finally(() => {
        if (targetId != null) {
            if (isRealtimeAudioPlaying() || globalAudioScheduler.getIsPlaying()) {
                EngineSyncManager.getInstance().setState('hot_swapping');
            }
            void previewNode(targetId, false, false, false);
        }
    });
}

function scheduleSettledParameterUpdate(delayMs = 300) {
    if (dspInvalidateTimer) {
        clearTimeout(dspInvalidateTimer);
    }
    dspInvalidateTimer = setTimeout(() => {
        dspInvalidateTimer = null;
        flushPendingParameterUpdate();
    }, delayMs);
}

window.addEventListener('pointerdown', (e: PointerEvent) => {
    if (e.button === 0) {
        isPointerManipulatingParam = true;
    }
}, { passive: true, capture: true });

const handlePointerFinish = () => {
    if (!isPointerManipulatingParam) return;
    isPointerManipulatingParam = false;
    if (pendingGlobalParamInvalidation || pendingInvalidatedNodes.size > 0) {
        scheduleSettledParameterUpdate(pendingHasHeavyOfflineCook ? 420 : 180);
    }
};
window.addEventListener('pointerup', handlePointerFinish, { passive: true, capture: true });
window.addEventListener('pointercancel', handlePointerFinish, { passive: true, capture: true });
// Native HTML5 Drag-and-Drop swallows pointerup; always clear pointer manipulation state on drag/drop/blur!
window.addEventListener('dragstart', handlePointerFinish, { passive: true, capture: true });
window.addEventListener('dragend', handlePointerFinish, { passive: true, capture: true });
window.addEventListener('drop', handlePointerFinish, { passive: true, capture: true });
window.addEventListener('blur', handlePointerFinish, { passive: true });

function tryPushRealtimeParam(graph: LGraph | null, nodeId: number, propertyKey?: string): boolean {
    if (!sinRealtime.available || !sinRealtimeLoaded || !graph || !propertyKey) return false;
    const node = graph.getNodeById(nodeId) as any;
    const props = node?.properties;
    if (!props) return false;

    const nid = String(nodeId);
    if (!sinRealtimeBusIds.has(nid)) return false;
    if (propertyKey === 'gain' || propertyKey === 'chain') {
        const prevSig = sinRealtimeChainSignatures.get(nid) ?? '';
        const curSig = getChainStructureSignature(props.chain);
        if (prevSig !== curSig) {
            return false; // Structural add/remove/reorder -> reload plan & rebuild C++ BusStages
        }
        const sendBusParamIfChanged = (param: string, val: number, rampMs = 5) => {
            const key = `${nid}:p:${param}`;
            const prev = sinRealtimeLastSentParams.get(key);
            if (prev === undefined || Math.abs(val - prev) > 1e-5) {
                sinRealtimeLastSentParams.set(key, val);
                sinRealtime.setParam(nid, param, val, rampMs);
            }
        };
        const { preDb, postDb } = getPrePostGainDb(props.chain);
        sendBusParamIfChanged('pre_gain_db', preDb, 5);
        sendBusParamIfChanged('post_gain_db', postDb, 5);
        sendBusParamIfChanged('volume', 1.0, 5);
        for (const entry of getUserFxStages(props.chain)) {
            const enVal = entry.module.enabled !== false ? 1 : 0;
            const enKey = `${nid}:s:${entry.stageIndex}:en`;
            if (sinRealtimeLastSentParams.get(enKey) !== enVal) {
                sinRealtimeLastSentParams.set(enKey, enVal);
                sinRealtime.setStageEnabled(nid, entry.stageIndex, enVal === 1);
            }
            for (const pDef of entry.def.params) {
                const pVal = readChainParamValue(entry.module, pDef);
                const pKey = `${nid}:s:${entry.stageIndex}:${pDef.paramIndex}`;
                const prevVal = sinRealtimeLastSentParams.get(pKey);
                if (prevVal === undefined || Math.abs(pVal - prevVal) > 1e-5) {
                    sinRealtimeLastSentParams.set(pKey, pVal);
                    sinRealtime.setStageParam(nid, entry.stageIndex, pDef.paramIndex, pVal, 5);
                }
            }
        }
        return true;
    }
    if (propertyKey === 'pan') {
        sinRealtime.setParam(nid, 'pan', Number(props.pan) || 0, 5);
        return true;
    }
    if (propertyKey === 'muted' || propertyKey === 'mute') {
        sinRealtime.setParam(nid, 'mute', props[propertyKey] ? 1 : 0, 5);
        return true;
    }
    if (propertyKey === 'solo') {
        sinRealtime.setParam(nid, 'solo', props.solo ? 1 : 0, 5);
        return true;
    }
    if (propertyKey === 'crop_start') {
        sinRealtime.setParam(nid, 'crop_start', Number(props.crop_start) || 0, 0);
        return false; // also let waveform/manifest sync after release if needed
    }
    if (propertyKey === 'crop_end') {
        sinRealtime.setParam(nid, 'crop_end', props.crop_end != null ? Number(props.crop_end) : 1, 0);
        return false;
    }
    if (propertyKey === 'warp' || propertyKey === 'repeat' || propertyKey === 'sample_type' || propertyKey === 'sample_mode') {
        return false; // structural mode switch -> repack plan cleanly
    }
    if (
        propertyKey === 'transpose'
        || propertyKey === 'cents'
        || propertyKey === 'stretch_factor'
        || propertyKey === 'original_bpm'
        || propertyKey === 'target_bpm'
        || propertyKey === 'key_match_mode'
        || propertyKey === 'key_match_algorithm'
        || propertyKey === 'key'
    ) {
        const mode = String(props.stretch_mode || '').toLowerCase();
        const isWarp = props.warp !== undefined
            ? Boolean(props.warp)
            : (mode !== 'pitch_shift' && mode !== 'repitch' && mode !== 'varispeed' && mode !== 'off');
        if (!isWarp) {
            // In Warp OFF (Tape mode), Target BPM / Original BPM do not affect DSP
            if (propertyKey === 'original_bpm' || propertyKey === 'target_bpm') {
                return true;
            }
            const keyMatchShift = props.key_match_mode === 'follow' ? (Number(props.key_match_transpose) || 0) : 0;
            const semis = (Number(props.transpose) || 0) + keyMatchShift + (Number(props.cents) || 0) / 100;
            const pitchRate = Math.pow(2, semis / 12);
            const rawFactor = Number(props.stretch_factor);
            const factor = (Number.isFinite(rawFactor) && rawFactor > 0) ? rawFactor : 1;
            const rate = Math.max(0.05, pitchRate * factor);
            sinRealtime.setParam(nid, 'playback_rate', rate, 5);
            return true;
        }
    }
    return false;
}

const HEAVY_OFFLINE_COOK_PROPERTIES = new Set([
    'warp',
    'cents',
    'transpose',
    'stretch_factor',
    'stretch_mode',
    'stretch_algorithm',
    'original_bpm',
    'target_bpm',
    'key_match_mode',
    'key_match_algorithm',
]);

window.addEventListener('sin-sample-audition', (e: Event) => {
    const detail = (e as CustomEvent).detail;
    const nodeId = detail?.nodeId;
    if (nodeId == null) return;
    const graph = (window as any).editorGraph as LGraph | undefined;
    const node = graph?.getNodeById?.(nodeId) as any;
    if (!node) return;

    const nid = String(nodeId);
    const isCurrentlyAuditioning = (window as any).__sinActiveAuditionNodeId === nodeId;
    const isDirectActivePreview = activeRamPreviewNodeId === nodeId && (isRealtimeAudioPlaying() || globalAudioScheduler.getIsPlaying());

    if (isCurrentlyAuditioning) {
        (window as any).__sinActiveAuditionNodeId = null;
        if (sinRealtime.available) {
            sinRealtime.setAudition({ active: false });
            sinRealtime.setTransport({ playing: false });
        }
        sinRealtimePlaying = false;
        updatePlaybackControls();
        renderGlobalPathBar?.();
        return;
    }
    if (isDirectActivePreview) {
        if (sinRealtime.available && sinRealtimeLoaded) {
            sinRealtimePlaying = false;
            sinRealtime.setTransport({ playing: false });
        }
        if (globalAudioScheduler.getIsPlaying()) {
            globalAudioScheduler.pause();
        }
        updatePlaybackControls();
        return;
    }

    // Contextual solo-in-place via native libsin_dsp when this sample belongs to the loaded realtime mix
    if (
        sinRealtime.available
        && sinRealtimeLoaded
        && sinRealtimeTargetMode === 'graph'
        && sinRealtimeBusIds.has(nid)
        && activeRamPreviewNodeId !== nodeId
    ) {
        const props = node.properties || {};
        const cropStart = Number(props.crop_start ?? 0);
        const cropEnd = Number(props.crop_end ?? 1);
        const rawDur = Number(props.duration_seconds)
            || node.audioBuffer?.duration
            || (typeof node.getActivePeakDuration === 'function' ? node.getActivePeakDuration() : 0)
            || 0;
        const rate = typeof node.getEffectivePlaybackRate === 'function' ? node.getEffectivePlaybackRate() : 1;
        const activeSpanSec = rawDur > 0
            ? Math.max(0.05, ((cropEnd - cropStart) * rawDur) / Math.max(0.05, rate))
            : sinRealtimeDurationSec;
        const startBeat = Number(props.start_beat || 0);
        const bpmVal = Math.max(1, sinRealtimeBpm || globalParameters.bpm || 120);
        const startSec = Math.max(0, startBeat * (60 / bpmVal));
        const endSec = sinRealtimeDurationSec > 0
            ? Math.min(sinRealtimeDurationSec, startSec + activeSpanSec)
            : (startSec + activeSpanSec);
        (window as any).__sinActiveAuditionNodeId = nodeId;
        sinRealtimePlaying = true;
        sinRealtime.setAudition({
            active: true,
            nodeId: nid,
            startSec,
            endSec: endSec > startSec ? endSec : 0,
        });
        updatePlaybackControls();
        renderGlobalPathBar?.();
        return;
    }

    // Disconnected or standalone preview -> exact cropped duration, zero-RAM disk streaming via libsin_dsp
    (window as any).__sinActiveAuditionNodeId = null;
    void previewNode(nodeId, true, false, false);
});

window.addEventListener('sin-sample-scrub', (e: Event) => {
    const detail = (e as CustomEvent).detail;
    const nodeId = detail?.nodeId;
    const normPos = Number(detail?.normPos);
    if (nodeId == null || !Number.isFinite(normPos)) return;
    const graph = (window as any).editorGraph as LGraph | undefined;
    const node = graph?.getNodeById?.(nodeId) as any;
    if (!node) return;

    const props = node.properties || {};
    const cropStart = Number(props.crop_start ?? 0);
    const cropEnd = Number(props.crop_end ?? 1);
    const clampedNorm = Math.max(cropStart, Math.min(cropEnd, normPos));
    const rawDur = Number(props.duration_seconds)
        || node.audioBuffer?.duration
        || (typeof node.getActivePeakDuration === 'function' ? node.getActivePeakDuration() : 0)
        || 0;
    if (rawDur <= 0) return;
    const rate = typeof node.getEffectivePlaybackRate === 'function' ? node.getEffectivePlaybackRate() : 1;
    const localSec = Math.max(0, ((clampedNorm - cropStart) * rawDur) / Math.max(0.05, rate));
    const nid = String(nodeId);

    if (activeRamPreviewNodeId === nodeId) {
        seekTransportToSeconds(localSec);
        return;
    }
    if (sinRealtime.available && sinRealtimeLoaded && sinRealtimeTargetMode === 'graph' && sinRealtimeBusIds.has(nid)) {
        const startBeat = Number(props.start_beat || 0);
        const bpmVal = Math.max(1, sinRealtimeBpm || globalParameters.bpm || 120);
        const startSec = Math.max(0, startBeat * (60 / bpmVal));
        seekTransportToSeconds(startSec + localSec);
        return;
    }
    void previewNode(nodeId, false, false, false).then(() => {
        if (activeRamPreviewNodeId === nodeId) {
            seekTransportToSeconds(localSec);
        }
    });
});

window.addEventListener('node-property-changed', (e: any) => {
    if (isGraphEvaluating() || snapshotController.isApplyingSnapshot()) return;
    const changedNodeId = e.detail?.nodeId;
    const propertyKey = e.detail?.key;
    if (changedNodeId == null) return;

    if (propertyKey && NON_DSP_PROPERTIES.has(propertyKey)) {
        // UI visual adjustments do not alter audio DSP; avoid invalidating preview cache or triggering re-renders
        return;
    }

    const graph = (window as any).editorGraph as LGraph;

    // Push Tier-0 live DSP parameters straight to native libsin_dsp (< 5ms on device audio!)
    const handledPureRealtime = tryPushRealtimeParam(graph, changedNodeId, propertyKey);
    if (handledPureRealtime) {
        (graph?.getNodeById(changedNodeId) as any)?.invalidateDownstreamVisualCaches?.();
        (window as any).editorCanvas?.setDirty?.(true, true);
        EngineSyncManager.getInstance().setState('idle_synced');
        return;
    }

    const isHeavyCook = Boolean(propertyKey && HEAVY_OFFLINE_COOK_PROPERTIES.has(propertyKey));
    if (graph) {
        // Never wipe cached JS visual buffers during active drags or offline-cook param edits (like Fine Tune),
        // which would otherwise force synchronous main-thread AudioBuffer recompositing on every drag frame!
        const shouldClearVisuals = !isPointerManipulatingParam && !isHeavyCook;
        markNodeAndAncestorsInvalidated(graph, changedNodeId, shouldClearVisuals);
    }

    EngineSyncManager.getInstance().setState('dirty_pending');
    pendingInvalidatedNodes.add(changedNodeId);
    if (isHeavyCook) {
        pendingHasHeavyOfflineCook = true;
    }

    if (propertyKey === 'active_slot') {
        isPointerManipulatingParam = false;
        scheduleSettledParameterUpdate(80);
    } else if (isHeavyCook) {
        // Leave comfortable breathing room while adjusting non-realtime Tier-2 params (e.g. Fine Tune / Rubber Band)
        // so the GUI stays 100% fluid and only cooks once the user settles on a value.
        if (!isPointerManipulatingParam) {
            scheduleSettledParameterUpdate(480);
        }
    } else if (!isPointerManipulatingParam) {
        scheduleSettledParameterUpdate(320);
    }
});

window.addEventListener('global-parameters-changed', () => {
    if (isGraphEvaluating() || stageHydrating) return;
    const graph = (window as any).editorGraph as LGraph;
    if (graph) {
        for (const node of ((graph as any)._nodes || [])) {
            if (node) {
                (node as any).isInvalidated = true;
                (node as any).setDirtyCanvas?.(true, true);
            }
        }
    }

    EngineSyncManager.getInstance().setState('dirty_pending');
    pendingGlobalParamInvalidation = true;

    if (!isPointerManipulatingParam) {
        scheduleSettledParameterUpdate(300);
    }
});
