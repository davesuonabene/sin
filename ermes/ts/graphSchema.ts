/**
 * Canonical graph authoring contract.
 *
 * LiteGraph remains the editor's storage/runtime format. This module gives
 * callers a smaller, readable format for creating and validating graphs
 * before converting them to LiteGraph workspace data.
 */

import fieldOperatorSpec from '../field_operator_spec.json' with { type: 'json' };
import {
    isFieldOperatorExpression,
    validateFieldOperatorExpression,
    type NodeSlot,
} from './slotLanguage.ts';
export type { NodeSlot } from './slotLanguage.ts';

export const GRAPH_DOCUMENT_FORMAT = 'sin-graph' as const;
export const GRAPH_DOCUMENT_VERSION = 1 as const;

export type GraphNodeType =
    | 'sample'
    | 'sequence'
    | 'arrangement'
    | 'track'
    | 'null'
    | 'preamp_denoise'
    | 'voice_isolator'
    | 'asset_filter'
    | 'modulator'
    | 'random'
    | 'disabled';
export type GraphNodeRole = 'master';
export type GraphConnectionType = 'audio';
export type GraphAttachmentType = 'asset_pool' | 'modulator' | 'random';
export type GraphAssetId = string | number;

/**
 * Pool membership is an exact GAIA key list.
 */
export interface GraphAssetLocator {
    id?: GraphAssetId | null;
    [key: string]: unknown;
}

export type GraphAssetPoolRefreshMode =
    | 'local'
    | 'parent'
    | 'ancestor'
    | 'global'
    | 'off'
    | 'local_refresh'
    | 'parent_refresh'
    | 'global_refresh'
    | 'parent_render'
    | 'ancestor_refresh'
    | 'self_render'
    | 'manual'
    | 'fixed';

export interface GraphAssetPoolSource {
    type: 'playlist';
    id: number;
    name?: string;
}

/** State persisted on an Audio/AssetFilter node. */
export interface GraphAssetPool {
    source?: GraphAssetPoolSource | null;
    selected_items?: GraphAssetLocator[];
    playbackMode?: 'Random' | 'Sequential' | string;
    refresh_mode?: GraphAssetPoolRefreshMode | string;
    seed?: number | string;
    sequence_index?: number;
    fixed_item?: GraphAssetLocator | null;
    accepted_asset_type?: 'audio' | 'midi' | 'sequence_source' | string;
    output_type?: 'asset_path' | string;
    [key: string]: unknown;
}

export interface GraphNodeProperties extends Record<string, unknown> {
    /** Optional readable alias; conversion flattens it to current node fields. */
    asset_pool?: GraphAssetPool;
    slots?: NodeSlot[];
    sample_slot?: string;
    section_slots?: number[];
    seed?: number | string;
}

export interface GraphNode {
    id: string;
    type: GraphNodeType;
    name?: string;
    role?: GraphNodeRole;
    position?: [number, number];
    properties?: GraphNodeProperties;
    /** Readable top-level alias for an asset_filter's persisted pool state. */
    assetPool?: GraphAssetPool;
}

export interface GraphConnection {
    from: string;
    to: string;
    type: GraphConnectionType;
}

/** Non-audio ownership used by AssetFilter/Modulator nodes. */
export interface GraphAttachment {
    owner: string;
    modifier: string;
    type: GraphAttachmentType;
}

export interface GraphSettings {
    bpm: number;
    total_bars: number;
    key: string;
}

export interface GraphDocument {
    format: typeof GRAPH_DOCUMENT_FORMAT;
    version: typeof GRAPH_DOCUMENT_VERSION;
    nodes: GraphNode[];
    connections: GraphConnection[];
    attachments?: GraphAttachment[];
    settings: GraphSettings;
    output: string;
}

export interface GraphValidationResult {
    valid: boolean;
    errors: string[];
}

export interface GraphValidationOptions {
    /** Permit partial documents that do not yet have a master output. */
    requireOutput?: boolean;
}

export interface LiteGraphWorkspacePreset {
    version: 2;
    savedAt: string;
    frozen?: boolean;
    graph: {
        last_node_id: number;
        last_link_id: number;
        nodes: Array<Record<string, unknown>>;
        links: Array<[number, number, number, number, number, GraphConnectionType]>;
        groups: [];
        config: { links_ontop: true };
        extra: {
            global_parameters: GraphSettings;
            global_freeze?: boolean;
            main_preview: { node_id: number; mode: 'auto' };
        };
        version: 0.4;
    };
}

const LITE_GRAPH_NODE_TYPES: Record<GraphNodeType, string> = {
    sample: 'Audio/Sample',
    sequence: 'Audio/Sequence',
    arrangement: 'Audio/Arrangement',
    track: 'Audio/Track',
    null: 'Audio/Null',
    preamp_denoise: 'Audio/PreampDenoise',
    voice_isolator: 'Audio/VoiceIsolator',
    asset_filter: 'Audio/AssetFilter',
    modulator: 'Audio/Modulator',
    random: 'Audio/Random',
    disabled: 'Audio/Disabled'
};

const DEFAULT_NODE_NAMES: Record<GraphNodeType, string> = {
    sample: 'Sample',
    sequence: 'Sequence',
    arrangement: 'Arrangement',
    track: 'Track',
    null: 'Null',
    preamp_denoise: 'Preamp De-Noise',
    voice_isolator: 'Voice Isolator',
    asset_filter: 'Asset Pool',
    modulator: 'Modulator',
    random: 'Random',
    disabled: 'Disabled Node'
};

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isGraphNodeType(value: unknown): value is GraphNodeType {
    return value === 'sample'
        || value === 'sequence'
        || value === 'arrangement'
        || value === 'track'
        || value === 'null'
        || value === 'preamp_denoise'
        || value === 'voice_isolator'
        || value === 'asset_filter'
        || value === 'modulator'
        || value === 'random'
        || value === 'disabled';
}

function isFiniteNumber(value: unknown): value is number {
    return typeof value === 'number' && Number.isFinite(value);
}

function cloneProperties(properties: Record<string, unknown> | undefined): Record<string, unknown> {
    return properties ? { ...properties } : {};
}

function validationError(errors: string[], message: string): void {
    if (!errors.includes(message)) errors.push(message);
}

const GRAPH_POOL_REFRESH_MODES = new Set<string>([
    'local', 'parent', 'ancestor', 'global', 'off',
    'local_refresh', 'parent_refresh', 'global_refresh',
    'parent_render', 'ancestor_refresh', 'self_render', 'manual', 'fixed'
]);

const FIELD_OP_SPEC = Object.fromEntries(
    Object.entries(fieldOperatorSpec as unknown as Record<string, any>)
        .filter(([, spec]) => Array.isArray(spec?.numeric_operators))
) as Record<string, {
    numeric_operators: string[];
    string_operators: string[];
    slot_numeric_props: string[];
}>;
const SUPPORTED_FIELD_OPERATORS_BY_TYPE: Record<string, ReadonlySet<string>> = Object.fromEntries(
    Object.entries(FIELD_OP_SPEC).map(([nt, spec]) => [nt, new Set([...spec.numeric_operators, ...spec.string_operators])])
);
const NUMERIC_OPERATOR_FIELDS = new Set(
    Object.values(FIELD_OP_SPEC).flatMap(spec => spec.numeric_operators)
);

function validateNumericProp(value: unknown, propName: string, nodeLabel: string, errors: string[]): void {
    if (value === undefined || value === null) return;
    if (typeof value === 'number' && Number.isFinite(value)) return;
    if (typeof value === 'string') {
        const trimmed = value.trim();
        if (trimmed && Number.isFinite(Number(trimmed))) return;
        if (NUMERIC_OPERATOR_FIELDS.has(propName) && isFieldOperatorExpression(trimmed)) {
            errors.push(
                `Node "${nodeLabel}": numeric property "${propName}" does not accept Field Operator string "${trimmed}". `
                + `Hint: keep a numeric fallback in "${propName}" and put the expression in properties.field_operators["${propName}"].`
            );
            return;
        }
    }
    errors.push(`Node "${nodeLabel}": property "${propName}" must be a finite number.`);
}

function validateOperatorDict(
    rawOps: unknown,
    nodeType: GraphNodeType,
    chainIds: Set<string>,
    nodeLabel: string,
    errors: string[]
): void {
    if (rawOps === undefined || rawOps === null) return;
    if (!isRecord(rawOps)) {
        errors.push(`Node "${nodeLabel}": "field_operators" must be an object mapping field names to expression strings.`);
        return;
    }
    const allowed = SUPPORTED_FIELD_OPERATORS_BY_TYPE[nodeType];
    const allowedHint = allowed ? [...allowed].sort().join(', ') : 'chain.<module_id>.<param>';
    for (const [opKey, opVal] of Object.entries(rawOps)) {
        if (typeof opVal !== 'string' || !opVal.trim()) {
            errors.push(`Node "${nodeLabel}": field_operators["${opKey}"] must be a non-empty string.`);
            continue;
        }
        let kind: 'numeric' | 'slot' | 'pool';
        if (opKey.startsWith('chain.')) {
            const parts = opKey.split('.');
            if (parts.length < 3 || !parts[1] || !parts[2] || !chainIds.has(parts[1])) {
                errors.push(`Node "${nodeLabel}": field_operators["${opKey}"] references unknown chain module "${parts[1] || ''}".`);
                continue;
            }
            kind = 'numeric';
        } else if (allowed?.has(opKey)) {
            kind = opKey === 'pool_query' ? 'pool' : (opKey === 'sample_slot' ? 'slot' : 'numeric');
        } else {
            errors.push(
                `Node "${nodeLabel}": unsupported field_operators key "${opKey}" for node type "${nodeType}". `
                + `Hint: supported keys are ${allowedHint}.`
            );
            continue;
        }
        const err = validateFieldOperatorExpression(opVal, kind);
        if (err) errors.push(`Node "${nodeLabel}": field_operators["${opKey}"]: ${err}`);
    }
}

function validateNodeOperatorProps(
    nodeType: GraphNodeType,
    properties: Record<string, unknown>,
    nodeId: string,
    errors: string[]
): void {
    const spec = FIELD_OP_SPEC[nodeType];
    const chainIds = new Set(
        Array.isArray(properties.chain)
            ? properties.chain.filter(m => isRecord(m) && m.id != null).map(m => String((m as Record<string, unknown>).id))
            : []
    );
    const validateScope = (obj: Record<string, unknown>, numProps: string[], label: string): void => {
        for (const propName of numProps) validateNumericProp(obj[propName], propName, label, errors);
        if (nodeType === 'sequence' && obj.sample_slot !== undefined && obj.sample_slot !== null) {
            if (typeof obj.sample_slot !== 'string') {
                errors.push(`Node "${label}": "sample_slot" must be a string.`);
            } else if (obj.sample_slot.trim()) {
                const err = validateFieldOperatorExpression(obj.sample_slot, 'slot');
                if (err) errors.push(`Node "${label}": sample_slot: ${err}`);
            }
        }
        if (obj.pool_query !== undefined && obj.pool_query !== null) {
            if (typeof obj.pool_query !== 'string') {
                errors.push(`Node "${label}": "pool_query" must be a string.`);
            } else if (obj.pool_query.trim()) {
                const err = validateFieldOperatorExpression(obj.pool_query, 'pool');
                if (err) errors.push(`Node "${label}": pool_query: ${err}`);
            }
        }
        validateOperatorDict(obj.field_operators, nodeType, chainIds, label, errors);
    };

    validateScope(properties, ['start_beat', 'key_match_transpose', ...(spec?.numeric_operators || [])], nodeId);
    if (Array.isArray(properties.slots)) {
        properties.slots.forEach((slot, idx) => {
            if (isRecord(slot)) validateScope(slot, spec?.slot_numeric_props || [], `${nodeId}.slots[${idx}]`);
        });
    }
}

function validateAssetPoolSource(
    source: unknown,
    nodeId: string,
    errors: string[]
): void {
    if (source === undefined || source === null) return;
    if (!isRecord(source)) {
        errors.push(`Asset pool source on node "${nodeId}" must be an object.`);
        return;
    }
    if (source.type !== 'playlist') {
        errors.push(`Asset pool source.type on node "${nodeId}" must be "playlist".`);
    }
    if (typeof source.id !== 'number' || !Number.isInteger(source.id) || source.id <= 0) {
        errors.push(`Asset pool source.id on node "${nodeId}" must be a positive integer.`);
    }
    if (source.name !== undefined && source.name !== null && typeof source.name !== 'string') {
        errors.push(`Asset pool source.name on node "${nodeId}" must be a string.`);
    }
}

function validateAssetPool(
    value: unknown,
    nodeId: string,
    errors: string[]
): void {
    if (!isRecord(value)) {
        errors.push(`Asset pool on node "${nodeId}" must be an object.`);
        return;
    }

    if (value.filters !== undefined) {
        errors.push(`Asset pool on node "${nodeId}" cannot contain filters; choose exact assets in the Library panel.`);
    }
    validateAssetPoolSource(value.source, nodeId, errors);
    if (value.selected_items !== undefined) {
        if (!Array.isArray(value.selected_items)) {
            errors.push(`Asset pool selected_items on node "${nodeId}" must be an array.`);
        } else {
            value.selected_items.forEach((item, index) => {
                if (!isRecord(item)) {
                    errors.push(`Asset pool item ${index} on node "${nodeId}" must be an object.`);
                    return;
                }
                const hasId = (typeof item.id === 'string' && item.id.trim().length > 0)
                    || (typeof item.id === 'number' && Number.isFinite(item.id));
                if (!hasId) {
                    errors.push(`Asset pool item ${index} on node "${nodeId}" must contain an exact GAIA id.`);
                }
            });
        }
    }
    if (value.playbackMode !== undefined
        && typeof value.playbackMode !== 'string') {
        errors.push(`Asset pool playbackMode on node "${nodeId}" must be a string.`);
    }
    if (value.refresh_mode !== undefined
        && (typeof value.refresh_mode !== 'string' || !GRAPH_POOL_REFRESH_MODES.has(value.refresh_mode))) {
        errors.push(`Asset pool refresh_mode on node "${nodeId}" is unsupported.`);
    }
    if (value.seed !== undefined && !isFiniteNumber(value.seed) && typeof value.seed !== 'string') {
        errors.push(`Asset pool seed on node "${nodeId}" must be numeric or a seed expression string.`);
    }
    if (value.sequence_index !== undefined && !isFiniteNumber(value.sequence_index)) {
        errors.push(`Asset pool sequence_index on node "${nodeId}" must be numeric.`);
    }
    if (value.fixed_item !== undefined && value.fixed_item !== null && !isRecord(value.fixed_item)) {
        errors.push(`Asset pool fixed_item on node "${nodeId}" must be an object or null.`);
    } else if (isRecord(value.fixed_item)) {
        const hasId = (typeof value.fixed_item.id === 'string' && value.fixed_item.id.trim().length > 0)
            || (typeof value.fixed_item.id === 'number' && Number.isFinite(value.fixed_item.id));
        if (!hasId) {
            errors.push(`Asset pool fixed_item on node "${nodeId}" must contain an exact GAIA id.`);
        }
    }
}

function compactAssetLocator(value: unknown): Record<string, unknown> | null {
    if (!isRecord(value)) return null;
    if ((typeof value.id === 'string' && value.id.trim().length > 0)
        || (typeof value.id === 'number' && Number.isFinite(value.id))) {
        return { id: value.id };
    }
    return null;
}

/** Validate a canonical graph document without touching the editor or DOM. */
export function validateGraphDocument(
    value: unknown,
    options: GraphValidationOptions = {}
): GraphValidationResult {
    const errors: string[] = [];
    if (!isRecord(value)) return { valid: false, errors: ['Graph document must be an object.'] };

    if (value.format !== GRAPH_DOCUMENT_FORMAT) {
        errors.push(`Graph format must be "${GRAPH_DOCUMENT_FORMAT}".`);
    }
    if (value.version !== GRAPH_DOCUMENT_VERSION) {
        errors.push(`Graph version must be ${GRAPH_DOCUMENT_VERSION}.`);
    }

    const rawNodes = value.nodes;
    const nodes = Array.isArray(rawNodes) ? rawNodes : [];
    if (!Array.isArray(rawNodes)) errors.push('Graph nodes must be an array.');
    if (nodes.length === 0) errors.push('Graph must contain at least one node.');

    const nodesById = new Map<string, GraphNode>();
    nodes.forEach((rawNode, index) => {
        if (!isRecord(rawNode)) {
            errors.push(`Node ${index} must be an object.`);
            return;
        }

        const id = rawNode.id;
        if (typeof id !== 'string' || !id.trim()) {
            errors.push(`Node ${index} must have a non-empty string id.`);
        } else if (nodesById.has(id)) {
            errors.push(`Node id "${id}" is duplicated.`);
        }

        const type = rawNode.type;
        if (!isGraphNodeType(type)) {
            errors.push(`Node "${String(id || index)}" has an unsupported type.`);
        }

        if (rawNode.name !== undefined && typeof rawNode.name !== 'string') {
            errors.push(`Node "${String(id || index)}" name must be a string.`);
        }
        if (rawNode.role !== undefined && rawNode.role !== 'master') {
            errors.push(`Node "${String(id || index)}" has an unsupported role.`);
        }
        if (rawNode.position !== undefined) {
            const position = rawNode.position;
            if (!Array.isArray(position)
                || position.length !== 2
                || !position.every(isFiniteNumber)) {
                errors.push(`Node "${String(id || index)}" position must be [x, y].`);
            }
        }
        if (rawNode.properties !== undefined && !isRecord(rawNode.properties)) {
            errors.push(`Node "${String(id || index)}" properties must be an object.`);
        }

        if (typeof id === 'string' && id.trim() && isGraphNodeType(type)) {
            const node = rawNode as unknown as GraphNode;
            nodesById.set(id, node);
            const properties = isRecord(rawNode.properties) ? rawNode.properties : {};
            if (type === 'sample' && properties.sample_type !== 'loop' && properties.sample_type !== 'one_shot') {
                errors.push(`Sample node "${id}" must set properties.sample_type to "loop" or "one_shot".`);
            }
            if (properties.asset_pool !== undefined) {
                validateAssetPool(properties.asset_pool, id, errors);
            }
            if (properties.filters !== undefined) {
                errors.push(`Pool filters on node "${id}" are not supported; choose exact assets in the Library panel.`);
            }
            if (properties.selected_items !== undefined || properties.source !== undefined) {
                validateAssetPool({
                    source: properties.source,
                    selected_items: properties.selected_items,
                    playbackMode: properties.playbackMode,
                    refresh_mode: properties.refresh_mode,
                    seed: properties.seed,
                    sequence_index: properties.sequence_index,
                    fixed_item: properties.fixed_item
                }, id, errors);
            }
            if (rawNode.role === 'master' && type !== 'track') {
                errors.push(`Only a track node may have role "master" (node "${id}").`);
            }
            validateNodeOperatorProps(type, properties, id, errors);
        }
    });

    const masterNodes = [...nodesById.values()].filter(node => node.role === 'master');
    if (masterNodes.length > 1) errors.push('Graph may contain only one master node.');

    const rawSettings = value.settings;
    if (!isRecord(rawSettings)) {
        errors.push('Graph settings must be an object.');
    } else {
        if (!isFiniteNumber(rawSettings.bpm) || rawSettings.bpm < 20 || rawSettings.bpm > 300) {
            errors.push('Graph settings.bpm must be between 20 and 300.');
        }
        if (!isFiniteNumber(rawSettings.total_bars) || rawSettings.total_bars <= 0 || rawSettings.total_bars > 128) {
            errors.push('Graph settings.total_bars must be greater than 0 and no more than 128.');
        }
        if (typeof rawSettings.key !== 'string' || !rawSettings.key.trim()) {
            errors.push('Graph settings.key must be a non-empty string.');
        }
    }

    const rawConnections = value.connections;
    const connections = Array.isArray(rawConnections) ? rawConnections : [];
    if (!Array.isArray(rawConnections)) errors.push('Graph connections must be an array.');

    const adjacency = new Map<string, string[]>();
    const incomingCounts = new Map<string, number>();
    const seenConnections = new Set<string>();
    connections.forEach((rawConnection, index) => {
        if (!isRecord(rawConnection)) {
            errors.push(`Connection ${index} must be an object.`);
            return;
        }
        const from = rawConnection.from;
        const to = rawConnection.to;
        if (typeof from !== 'string' || !from.trim() || !nodesById.has(from)) {
            errors.push(`Connection ${index} refers to an unknown source node.`);
        }
        if (typeof to !== 'string' || !to.trim() || !nodesById.has(to)) {
            errors.push(`Connection ${index} refers to an unknown target node.`);
        }
        if (rawConnection.type !== 'audio') {
            errors.push(`Connection ${index} must have type "audio".`);
        }
        if (typeof from !== 'string' || typeof to !== 'string') return;
        if (from === to) errors.push(`Connection ${index} cannot connect a node to itself.`);

        const key = `${from}->${to}:${String(rawConnection.type)}`;
        if (seenConnections.has(key)) errors.push(`Connection "${key}" is duplicated.`);
        seenConnections.add(key);
        if (nodesById.has(from) && nodesById.has(to)) {
            const targets = adjacency.get(from) || [];
            targets.push(to);
            adjacency.set(from, targets);
            incomingCounts.set(to, (incomingCounts.get(to) || 0) + 1);
        }
    });
    for (const [id, count] of incomingCounts.entries()) {
        if (count > 1 && nodesById.get(id)?.type === 'null') {
            errors.push(`Null node "${id}" accepts at most 1 incoming audio connection.`);
        }
    }

    const visiting = new Set<string>();
    const visited = new Set<string>();
    const visit = (id: string): void => {
        if (visiting.has(id)) {
            validationError(errors, `Audio graph contains a cycle involving node "${id}".`);
            return;
        }
        if (visited.has(id)) return;
        visiting.add(id);
        for (const target of adjacency.get(id) || []) visit(target);
        visiting.delete(id);
        visited.add(id);
    };
    for (const id of nodesById.keys()) visit(id);

    const rawAttachments = value.attachments;
    const attachments = Array.isArray(rawAttachments) ? rawAttachments : [];
    if (rawAttachments !== undefined && !Array.isArray(rawAttachments)) {
        errors.push('Graph attachments must be an array.');
    }
    const seenAttachments = new Set<string>();
    const attachedOwners = new Set<string>();
    attachments.forEach((rawAttachment, index) => {
        if (!isRecord(rawAttachment)) {
            errors.push(`Attachment ${index} must be an object.`);
            return;
        }
        const owner = rawAttachment.owner;
        const modifier = rawAttachment.modifier;
        const type = rawAttachment.type;
        if (typeof owner !== 'string' || !nodesById.has(owner)) {
            errors.push(`Attachment ${index} refers to an unknown owner node.`);
        }
        if (typeof modifier !== 'string' || !nodesById.has(modifier)) {
            errors.push(`Attachment ${index} refers to an unknown modifier node.`);
        }
        if (type !== 'asset_pool' && type !== 'modulator' && type !== 'random') {
            errors.push(`Attachment ${index} must have type "asset_pool", "modulator", or "random".`);
        }
        if (typeof owner !== 'string' || typeof modifier !== 'string') return;
        const key = `${owner}->${modifier}:${String(type)}`;
        if (seenAttachments.has(key)) errors.push(`Attachment "${key}" is duplicated.`);
        seenAttachments.add(key);
        if (attachedOwners.has(`${owner}:${type}`)) {
            errors.push(`Node "${owner}" has more than one ${String(type)} attachment.`);
        }
        attachedOwners.add(`${owner}:${type}`);

        const ownerNode = nodesById.get(owner);
        const modifierNode = nodesById.get(modifier);
        if (ownerNode && modifierNode) {
            const expectedModifierType = type === 'asset_pool' ? 'asset_filter' : (type === 'random' ? 'random' : 'modulator');
            if (modifierNode.type !== expectedModifierType) {
                errors.push(`Attachment "${key}" requires a ${expectedModifierType} modifier.`);
            }
            if (type === 'asset_pool' && ownerNode.type !== 'sample' && ownerNode.type !== 'sequence') {
                errors.push(`Asset pool "${modifier}" may only attach to a sample or sequence node.`);
            }
            if (ownerNode.type === 'asset_filter' || ownerNode.type === 'modulator' || ownerNode.type === 'random' || ownerNode.type === 'disabled') {
                errors.push(`Node "${owner}" cannot own a ${String(type)} attachment.`);
            }
        }
    });

    const output = value.output;
    if (options.requireOutput !== false) {
        if (typeof output !== 'string' || !output.trim()) {
            errors.push('Graph output must identify a master node.');
        } else {
            const outputNode = nodesById.get(output);
            if (!outputNode) {
                errors.push(`Graph output refers to unknown node "${output}".`);
            } else {
                if (outputNode.type !== 'track' || outputNode.role !== 'master') {
                    errors.push(`Graph output node "${output}" must be a track with role "master".`);
                }
            }
        }
    }

    return { valid: errors.length === 0, errors };
}

function propertiesForLiteGraphNode(
    node: GraphNode,
    numericIds: Map<string, number>,
    attachments: GraphAttachment[]
): Record<string, unknown> {
    const properties = cloneProperties(node.properties);
    const name = node.name || (typeof properties.node_name === 'string' ? properties.node_name : DEFAULT_NODE_NAMES[node.type]);
    properties.node_name = name;
    properties.node_type = node.type;
    properties.is_main_preview = node.role === 'master';
    if (node.role === 'master') {
        properties.role = 'master';
    }

    const structuredPool = node.assetPool || properties.asset_pool;
    if (structuredPool && isRecord(structuredPool)) {
        for (const key of [
            'source', 'selected_items', 'playbackMode', 'refresh_mode',
            'seed', 'sequence_index', 'fixed_item', 'accepted_asset_type', 'output_type'
        ]) {
            if (properties[key] === undefined && structuredPool[key] !== undefined) {
                properties[key] = structuredPool[key];
            }
        }
        delete properties.filters;
        delete properties.asset_pool;
    }
    delete properties.filters;

    if (Array.isArray(properties.selected_items)) {
        properties.selected_items = properties.selected_items
            .map(compactAssetLocator)
            .filter((item): item is Record<string, unknown> => item !== null);
    }
    if (properties.fixed_item !== undefined && properties.fixed_item !== null) {
        properties.fixed_item = compactAssetLocator(properties.fixed_item);
    }

    // Canonical documents may use a structured asset locator. The current
    // SampleNode still consumes filepath/library_item_id, so bridge it here.
    const asset = properties.asset;
    if (isRecord(asset)) {
        if (properties.filepath === undefined && typeof asset.path === 'string') properties.filepath = asset.path;
        if (properties.library_item_id === undefined && (typeof asset.id === 'number' || typeof asset.id === 'string')) {
            properties.library_item_id = asset.id;
        }
        delete properties.asset;
    }

    for (const attachment of attachments) {
        if (attachment.modifier === node.id && attachment.type === 'asset_pool') {
            const ownerId = numericIds.get(attachment.owner);
            if (ownerId !== undefined) properties.parentId = ownerId;
        }
        if (attachment.owner === node.id && attachment.type === 'asset_pool') {
            const modifierId = numericIds.get(attachment.modifier);
            if (modifierId !== undefined) properties.asset_modifier_id = modifierId;
        }
        if (attachment.modifier === node.id && (attachment.type === 'modulator' || attachment.type === 'random')) {
            const ownerId = numericIds.get(attachment.owner);
            if (ownerId !== undefined) properties.parentId = ownerId;
        }
    }

    if (
        node.type === 'sample'
        || node.type === 'sequence'
        || node.type === 'arrangement'
        || node.type === 'track'
        || node.type === 'null'
        || node.type === 'preamp_denoise'
        || node.type === 'voice_isolator'
    ) {
        const rawGain = properties.gain;
        const rawChain = Array.isArray(properties.chain) ? properties.chain : [];
        if (typeof rawGain === 'number' && Number.isFinite(rawGain) && rawChain.length === 0) {
            const gainLin = rawGain <= -35.9 ? 0 : Number(Math.pow(10, rawGain / 20).toFixed(6));
            properties.chain = [{
                id: 'post_gain_0',
                type: 'gain',
                name: 'Post Gain',
                enabled: true,
                fixed: true,
                params: { gain: gainLin, gain_db: rawGain },
            }];
        }
        delete properties.gain;
    }
    if (node.type === 'disabled') properties.disabled = true;
    if (node.type === 'sequence') {
        if (properties.total_bars === undefined) properties.total_bars = 'global';
        if (Array.isArray(properties.steps)) {
            if (properties.sequence === undefined) {
                properties.sequence = properties.steps.map((s: any) => (s && s.active) ? 1 : 0);
            }
            if (properties.step_parameters === undefined) {
                properties.step_parameters = properties.steps.map((s: any) => {
                    const rawVel = s?.velocity;
                    const vel = rawVel != null ? (rawVel > 1 ? rawVel / 127 : rawVel) : 1;
                    const rawProb = s?.probability;
                    const prob = rawProb != null ? (rawProb > 1 ? rawProb / 100 : rawProb) : 1.0;
                    const rawStart = s?.sample_start;
                    const sampleStart = rawStart != null ? (rawStart > 1 ? rawStart / 100 : rawStart) : 0.0;
                    return {
                        offset: Number(s?.offset || 0),
                        velocity: Number(vel),
                        probability: Number(prob),
                        sample_start: Number(sampleStart),
                        subdivisions: Number(s?.subdivisions || 1),
                        subdivision_enabled: Boolean(s?.subdivisions && s.subdivisions > 1),
                    };
                });
            }
        }
    }
    if (node.type === 'arrangement') {
        if (properties.section_quant === undefined) properties.section_quant = ['auto'];
    }
    if (node.type === 'asset_filter') {
        properties.modifier_kind = 'asset_filter';
        properties.output_type = properties.output_type || 'asset_path';
        if (properties.selected_items === undefined) properties.selected_items = [];
        if (properties.refresh_mode === undefined) properties.refresh_mode = 'global';
        if (properties.playbackMode === undefined) properties.playbackMode = 'Random';
    }
    if (node.type === 'random') {
        properties.node_type = 'random';
        properties.modifier_kind = 'random';
        if (properties.refresh_mode === undefined) properties.refresh_mode = 'global';
        if ((!Array.isArray(properties.destinations) || properties.destinations.length === 0) && Array.isArray(properties.targets)) {
            properties.destinations = properties.targets
                .filter((t: any) => t && typeof t === 'object')
                .map((t: any, idx: number) => {
                    const rawField = String(t.paramKey || t.field || '').trim();
                    const paramKey = rawField.startsWith('step_parameters.') && rawField.split('.').length === 2
                        ? rawField.split('.')[1]
                        : rawField;
                    const defaultBase = paramKey === 'velocity' || paramKey === 'probability' || paramKey === 'gate_length' ? 1 : 0;
                    return {
                        id: String(t.id || `dest_${idx}`),
                        paramKey,
                        paramLabel: String(t.paramLabel || (paramKey.charAt(0).toUpperCase() + paramKey.slice(1))),
                        minPercent: Number(t.minPercent ?? t.min ?? 0),
                        maxPercent: Number(t.maxPercent ?? t.max ?? 0),
                        baseValue: Number(t.baseValue ?? defaultBase),
                        enabled: t.enabled !== false,
                    };
                });
            delete properties.targets;
        }
        if (!Array.isArray(properties.destinations)) properties.destinations = [];
    }
    return properties;
}

/** Compute structured topological layout for nodes lacking explicit canvas coordinates. */
export function computeAutoLayoutPositions(document: GraphDocument): Map<string, [number, number]> {
    const positions = new Map<string, [number, number]>();
    const nodes = document.nodes;
    const connections = document.connections;
    const attachments = document.attachments || [];

    let allHavePositions = true;
    for (const node of nodes) {
        if (node.position) {
            positions.set(node.id, [node.position[0], node.position[1]]);
        } else {
            allHavePositions = false;
        }
    }
    if (allHavePositions) return positions;

    const modifierToOwner = new Map<string, string>();
    const ownerToModifiers = new Map<string, string[]>();
    for (const att of attachments) {
        modifierToOwner.set(att.modifier, att.owner);
        const list = ownerToModifiers.get(att.owner) || [];
        list.push(att.modifier);
        ownerToModifiers.set(att.owner, list);
    }

    const incoming = new Map<string, string[]>();
    const outgoing = new Map<string, string[]>();
    for (const conn of connections) {
        const inc = incoming.get(conn.to) || [];
        inc.push(conn.from);
        incoming.set(conn.to, inc);

        const out = outgoing.get(conn.from) || [];
        out.push(conn.to);
        outgoing.set(conn.from, out);
    }

    const audioNodes = nodes.filter(n => !modifierToOwner.has(n.id));
    const sourceNodes = audioNodes.filter(n => (incoming.get(n.id) || []).length === 0);

    const rowSpacing = 160;
    const startY = 100;
    const colSpacing = 280;
    const sourceX = 320;

    const nodeY = new Map<string, number>();
    sourceNodes.forEach((src, rowIndex) => {
        nodeY.set(src.id, startY + rowIndex * rowSpacing);
    });

    const nodeCol = new Map<string, number>();
    for (const src of sourceNodes) nodeCol.set(src.id, 1);

    let changed = true;
    let iteration = 0;
    while (changed && iteration < 20) {
        changed = false;
        iteration++;
        for (const conn of connections) {
            const fromCol = nodeCol.get(conn.from) ?? 1;
            const currentToCol = nodeCol.get(conn.to) ?? 1;
            if (fromCol + 1 > currentToCol) {
                nodeCol.set(conn.to, fromCol + 1);
                changed = true;
            }
        }
    }

    const outputId = document.output;
    const maxCol = Math.max(1, ...[...nodeCol.values()]);
    if (outputId && nodeCol.has(outputId)) {
        nodeCol.set(outputId, Math.max(maxCol, (nodeCol.get(outputId) || 1)));
    }

    const remainingNodes = audioNodes.filter(n => !nodeY.has(n.id));
    remainingNodes.sort((a, b) => (nodeCol.get(a.id) || 0) - (nodeCol.get(b.id) || 0));
    for (const node of remainingNodes) {
        const inc = incoming.get(node.id) || [];
        const knownYs = inc.map(id => nodeY.get(id)).filter((y): y is number => y !== undefined);
        if (knownYs.length > 0) {
            const avgY = knownYs.reduce((sum, y) => sum + y, 0) / knownYs.length;
            nodeY.set(node.id, avgY);
        } else {
            const nextRow = nodeY.size;
            nodeY.set(node.id, startY + nextRow * rowSpacing);
        }
    }

    for (const node of audioNodes) {
        if (positions.has(node.id)) continue;
        const col = nodeCol.get(node.id) || 1;
        const x = sourceX + (col - 1) * colSpacing;
        const y = nodeY.get(node.id) ?? startY;
        positions.set(node.id, [x, y]);
    }

    for (const [modifierId, ownerId] of modifierToOwner.entries()) {
        if (positions.has(modifierId)) continue;
        const ownerPos = positions.get(ownerId) || [sourceX, startY];
        const modifiers = ownerToModifiers.get(ownerId) || [modifierId];
        const modIndex = modifiers.indexOf(modifierId);
        const x = ownerPos[0] - 220;
        const y = ownerPos[1] + (modIndex * 90);
        positions.set(modifierId, [x, y]);
    }

    for (const node of nodes) {
        if (!positions.has(node.id)) {
            const nextY = startY + positions.size * rowSpacing;
            positions.set(node.id, [sourceX, nextY]);
        }
    }

    return positions;
}

/** Convert a validated canonical document into the editor's LiteGraph shape. */
export function graphDocumentToWorkspacePreset(
    document: GraphDocument,
    savedAt = new Date().toISOString()
): LiteGraphWorkspacePreset {
    const validation = validateGraphDocument(document);
    if (!validation.valid) throw new Error(`Invalid graph document: ${validation.errors.join(' ')}`);

    const autoPositions = computeAutoLayoutPositions(document);
    const numericIds = new Map<string, number>();
    document.nodes.forEach((node, index) => numericIds.set(node.id, index + 1));
    const attachments = document.attachments || [];

    const incomingCounts = new Map<string, number>();
    const targetSlots = new Map<number, number>();
    const outgoingLinks = new Map<number, number[]>();
    document.connections.forEach((connection, index) => {
        const targetId = numericIds.get(connection.to);
        const sourceId = numericIds.get(connection.from);
        if (targetId === undefined || sourceId === undefined) return;
        const targetSlot = incomingCounts.get(connection.to) || 0;
        incomingCounts.set(connection.to, targetSlot + 1);
        targetSlots.set(index, targetSlot);
        const links = outgoingLinks.get(sourceId) || [];
        links.push(index + 1);
        outgoingLinks.set(sourceId, links);
    });

    const nodes = document.nodes.map((node, index) => {
        const numericId = numericIds.get(node.id) as number;
        const incomingCount = incomingCounts.get(node.id) || 0;
        const inputs = !['track', 'sequence', 'arrangement'].includes(node.type)
            ? []
            : Array.from({ length: Math.max(1, incomingCount + 1) }, () => ({
                name: 'Input',
                type: 'audio',
                link: null as number | null
            })).map((input, slot) => {
                const connectionIndex = document.connections.findIndex((connection, connectionPosition) =>
                    connection.to === node.id && targetSlots.get(connectionPosition) === slot
                );
                return connectionIndex >= 0
                    ? { ...input, link: connectionIndex + 1 }
                    : input;
            });
        const links = outgoingLinks.get(numericId) || null;
        const position = node.position || autoPositions.get(node.id) || [index * 260, 180];
        const outputs = ['track', 'sample', 'sequence', 'arrangement'].includes(node.type)
            ? [{ name: 'Audio', type: 'audio', links, slot_index: 0 }]
            : [];
        const nodeProps = propertiesForLiteGraphNode(node, numericIds, attachments);
        let size: [number, number] = [44, 44];
        if (nodeProps.visualization_enabled !== false) {
            const vw = Number(nodeProps.visual_width);
            const vh = Number(nodeProps.visual_height);
            if (Number.isFinite(vw) && vw > 0 && Number.isFinite(vh) && vh > 0) {
                size = [Math.round(vw), Math.round(vh)];
            }
        }
        return {
            id: numericId,
            type: LITE_GRAPH_NODE_TYPES[node.type],
            pos: position,
            size,
            flags: { collapsed: false, hidden: false },
            order: index,
            mode: 0,
            inputs,
            outputs,
            title: node.name || DEFAULT_NODE_NAMES[node.type],
            properties: nodeProps
        } satisfies Record<string, unknown>;
    });

    const links = document.connections.map((connection, index) => [
        index + 1,
        numericIds.get(connection.from) as number,
        0,
        numericIds.get(connection.to) as number,
        targetSlots.get(index) as number,
        connection.type
    ] as [number, number, number, number, number, GraphConnectionType]);
    const outputId = numericIds.get(document.output) as number;

    return {
        version: 2,
        savedAt,
        graph: {
            last_node_id: document.nodes.length,
            last_link_id: document.connections.length,
            nodes,
            links,
            groups: [],
            config: { links_ontop: true },
            extra: {
                global_parameters: { ...document.settings },
                main_preview: { node_id: outputId, mode: 'auto' }
            },
            version: 0.4
        }
    };
}
