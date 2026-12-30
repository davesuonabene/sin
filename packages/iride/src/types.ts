export type VisualizationTypeId =
    | 'loop'
    | 'realtime'
    | 'spectrum'
    | 'sample'
    | 'sequence'
    | 'arrangement';

export interface VisualizationTypeOption {
    id: VisualizationTypeId;
    label: string;
}

export interface RenderBox {
    x: number;
    y: number;
    width: number;
    height: number;
}

export interface NodeLevelTelemetry {
    rms: number;
    peak: number;
}

export interface SignalTelemetry {
    time: number;             // Elapsed playback time in seconds
    duration: number;         // Master audio duration in seconds
    beat: number;             // Global beat count
    bar: number;              // Global bar count
    step: number;             // Current 16th-note step index (0-15)
    isPlaying: boolean;       // Playback transport active
    activeNodeIds?: Set<number | string>;
    realtimeScope?: Float32Array | null; // Real-time oscilloscope waveform buffer
    realtimeSpectrum?: Uint8Array | null; // Real-time FFT frequency spectrum buffer
    masterRms?: number;       // Combined stereo master RMS amplitude (0..1+)
    masterPeak?: number;      // Instantaneous pre-clamp master peak (0..1+; >= 0.999 = clip)
    busLevels?: ReadonlyMap<string, NodeLevelTelemetry>; // Per-node/bus RMS & peak telemetry
    nodeSpectra?: ReadonlyMap<string, Float32Array>; // Per-probe normalized [0..1] 128-band log spectra
    nodePeakFreqs?: ReadonlyMap<string, number>; // Per-probe dominant peak frequency in Hz
}

export interface WaveformSignal {
    nodeId?: string;          // Graph node id for per-node telemetry/probe isolation
    probeKey?: string;        // Optional probe key (`nodeId` or `nodeId:stageIndex`)
    isMaster?: boolean;       // True only for the master output / active preview sink
    sampleRate?: number;      // Optional sample rate hint
    buffer?: AudioBuffer | null;
    peaks?: Float32Array | null;
    duration: number;
    cropStart?: number;       // Normalized 0.0 - 1.0
    cropEnd?: number;         // Normalized 0.0 - 1.0
    channels?: number;
    accentColor?: string;
    isTriggered?: boolean;    // Live trigger state from graph (e.g. sequencer step fired)
    triggerProgress?: number; // 0.0 - 1.0 progress through triggered hit window
    playbackProgress?: number;// Explicit normalized playhead position (0.0 - 1.0)
    bufferedProgress?: number;// Normalized RAM buffer fill front (0.0 - 1.0)
    isInvalidated?: boolean;  // True when buffer was dirtied and is refilling
    isLoading?: boolean;      // True while node content/processing is still loading or cooking
    loadingLabel?: string;    // Compact status text shown with the loading spinner
    loadingProgress?: number; // Optional 0.0 - 1.0 progress for cooking/loading indicator
    slotCount?: number;       // Number of slots on this node
    activeSlot?: number;      // Currently active/inspected slot index
}

export interface SequenceStep {
    gate: boolean;
    velocity: number;         // 0.0 - 1.0
    subdivisions?: number;    // 1, 2, 3, 4
    probability?: number;     // 0.0 - 1.0
    sampleStart?: number;     // 0.0 - 1.0
    gateLength?: number;      // 0.0 - 1.0
    slotIndex?: number;       // Resolved upstream sample slot index for this step
}

export interface SequenceSignal {
    stepCount: number;
    steps: SequenceStep[];
    stepLength?: number;      // e.g. 0.25 (16th note)
    accentColor?: string;
    slotCount?: number;       // Number of sequence slots on this node
    activeSlot?: number;      // Currently active/inspected sequence slot index
}

export interface ArrangementSection {
    id?: string | number;
    index: number;
    startBar: number;
    lengthBars: number;
    probability: number;      // 0.0 - 1.0
    quant?: string;
    label?: string;
    slotIndex?: number;       // Resolved upstream slot index for this section
}

export interface ArrangementSignal {
    totalBars: number;
    sections: ArrangementSection[];
    accentColor?: string;
}

export type FieldOperatorOverlaySemantics = 'per_event' | 'per_cycle' | 'once_per_render' | 'time_region';

export interface FieldOperatorOverlayPoint {
    timeSec: number;
    endTimeSec: number;
    value: number;
    triggerIndex: number;
    cycleIndex: number;
    label?: string;
}

export interface FieldOperatorOverlayData {
    valid: boolean;
    error: string | null;
    semantics: FieldOperatorOverlaySemantics;
    semanticsLabel: string;
    expression: string;
    fieldKey: string;
    fieldLabel: string;
    unit: string;
    displayScale: number;
    isInteger: boolean;
    min: number;
    max: number;
    points: FieldOperatorOverlayPoint[];
    constantValue?: number;
}

export interface FieldOperatorOverlaySignal {
    data: FieldOperatorOverlayData;
    viewStartSec: number;
    viewEndSec: number;
    cropStartSec?: number;
    cropEndSec?: number;
    accentColor?: string;
    compact?: boolean;
    playheadSec?: number | null;
    formatValue?: (value: number, unit: string, isInteger: boolean, displayScale: number) => string;
}

export type ScopeMode = 'full' | 'drawn' | 'scrolled';

export interface RendererOptions {
    theme?: 'dark' | 'light';
    accentColor?: string;
    backgroundColor?: string;
    borderColor?: string;
    minified?: boolean;       // Chromeless middle-distance mode: strips internal labels, numbers, and secondary chrome
    isMasterScope?: boolean;  // Toggles real-time audio oscilloscope mode during playback (legacy alias for scopeMode='drawn')
    scopeMode?: ScopeMode;    // 'full' (full stem), 'drawn' (sweep left-to-right), or 'scrolled' (continuous window scroll)
    scopeWindow?: number;     // Window size (seconds) for real-time scope (0 = auto-inherit)
    scopeSpeed?: number;      // Deprecated sweep speed multiplier
    scopeGain?: number;       // Oscilloscope amplitude gain multiplier
}

