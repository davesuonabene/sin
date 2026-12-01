/**
 * Shared UI helpers for Inspector Snapshot delta dots, Revert/Push context menus,
 * Library right-click menus, and the Unsaved Changes Save/Discard/Cancel modal.
 */

import { type ParamDeltaInfo, type SnapshotController } from '../state/SnapshotController.ts';

let activeController: SnapshotController | null = null;
let openContextMenuEl: HTMLElement | null = null;

export function setActiveSnapshotController(controller: SnapshotController | null): void {
    activeController = controller;
}

export function getActiveSnapshotController(): SnapshotController | null {
    return activeController;
}

export function closeFloatingContextMenu(): void {
    if (openContextMenuEl) {
        openContextMenuEl.remove();
        openContextMenuEl = null;
    }
}

function formatShortVal(path: string | null, val: any): string {
    if (val === undefined || val === null) return '—';
    if (typeof val === 'boolean') return val ? 'On' : 'Off';
    if (typeof val === 'number') {
        if (path && (path.endsWith('gain_db') || path.endsWith('threshold_db') || path.endsWith('_gain'))) {
            const sign = val > 0.05 ? '+' : '';
            return `${sign}${val.toFixed(1)} dB`;
        }
        return Number.isInteger(val) ? String(val) : val.toFixed(2);
    }
    return String(val);
}

export interface ContextMenuItem {
    label: string;
    hint?: string;
    danger?: boolean;
    onSelect: () => void;
}

export function showFloatingContextMenu(
    clientX: number,
    clientY: number,
    items: ContextMenuItem[],
    headerText?: string
): void {
    closeFloatingContextMenu();
    if (typeof document === 'undefined' || items.length === 0) return;

    const menu = document.createElement('div');
    menu.className = 'sin-context-menu';
    menu.setAttribute('role', 'menu');

    if (headerText) {
        const hdr = document.createElement('div');
        hdr.className = 'sin-context-menu-header';
        hdr.textContent = headerText;
        hdr.title = headerText;
        menu.appendChild(hdr);
    }

    for (const item of items) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `sin-context-menu-item${item.danger ? ' is-danger' : ''}`;
        btn.setAttribute('role', 'menuitem');
        const lbl = document.createElement('span');
        lbl.textContent = item.label;
        btn.appendChild(lbl);
        if (item.hint) {
            const hint = document.createElement('span');
            hint.style.fontSize = '10px';
            hint.style.color = '#94a3b8';
            hint.textContent = item.hint;
            btn.appendChild(hint);
        }
        btn.addEventListener('click', (e) => {
            e.stopPropagation();
            closeFloatingContextMenu();
            item.onSelect();
        });
        menu.appendChild(btn);
    }

    document.body.appendChild(menu);
    openContextMenuEl = menu;

    const rect = menu.getBoundingClientRect();
    const x = Math.max(6, Math.min(window.innerWidth - rect.width - 6, clientX));
    const y = Math.max(6, Math.min(window.innerHeight - rect.height - 6, clientY));
    menu.style.left = `${Math.round(x)}px`;
    menu.style.top = `${Math.round(y)}px`;

    const dismiss = (ev: Event) => {
        if (ev.type === 'keydown' && (ev as KeyboardEvent).key !== 'Escape') return;
        if (ev.type === 'pointerdown' && menu.contains(ev.target as Node)) return;
        closeFloatingContextMenu();
        document.removeEventListener('pointerdown', dismiss, true);
        document.removeEventListener('keydown', dismiss, true);
        window.removeEventListener('blur', dismiss);
    };
    requestAnimationFrame(() => {
        document.addEventListener('pointerdown', dismiss, true);
        document.addEventListener('keydown', dismiss, true);
        window.addEventListener('blur', dismiss);
    });
}

export function showSnapshotDeltaContextMenu(clientX: number, clientY: number, info: ParamDeltaInfo): void {
    if (!activeController || !info.isOverridden || !info.canonicalNodeId || !info.path) return;
    const ctrl = activeController;
    const nodeId = info.canonicalNodeId;
    const path = info.path;
    const companionPath = info.companionPath;
    const baseText = formatShortVal(path, info.baseValue);

    showFloatingContextMenu(
        clientX,
        clientY,
        [
            {
                label: 'Revert to Base',
                hint: baseText,
                danger: true,
                onSelect: () => { ctrl.revertOverride(nodeId, path, companionPath); },
            },
            {
                label: 'Push to Base',
                hint: '↑ All',
                onSelect: () => { ctrl.promoteOverride(nodeId, path, companionPath); },
            },
        ],
        `Override in ${info.snapshotLabel}`
    );
}

/**
 * Attaches a minimal reactive amber delta dot to an Inspector parameter label or FX control.
 * Returns a `sync()` function to re-evaluate override state after edits or snapshot switches.
 */
export function attachSnapshotDeltaIndicator(options: {
    containerEl: HTMLElement;
    highlightEl?: HTMLElement;
    highlightClass?: string;
    node: any;
    fieldKey?: string;
    moduleBypassId?: string;
}): () => void {
    const {
        containerEl,
        highlightEl,
        highlightClass = 'is-snap-overridden',
        node,
        fieldKey,
        moduleBypassId,
    } = options;

    let dotEl: HTMLSpanElement | null = null;
    let lastInfo: ParamDeltaInfo | null = null;

    const getInfo = (): ParamDeltaInfo | null => {
        if (!activeController) return null;
        if (moduleBypassId) {
            return activeController.getModuleBypassDeltaInfo(node, moduleBypassId);
        }
        if (fieldKey) {
            return activeController.getParamDeltaInfo(node, fieldKey);
        }
        return null;
    };

    const handleTrigger = (e: MouseEvent) => {
        const info = getInfo();
        if (!info?.isOverridden || !info.canonicalNodeId || !info.path) return;
        e.preventDefault();
        e.stopPropagation();
        if (e.altKey) {
            activeController?.revertOverride(info.canonicalNodeId, info.path, info.companionPath);
        } else {
            showSnapshotDeltaContextMenu(e.clientX, e.clientY, info);
        }
    };

    const sync = () => {
        const info = getInfo();
        lastInfo = info;
        const overridden = Boolean(info?.isOverridden);
        if (highlightEl) {
            highlightEl.classList.toggle(highlightClass, overridden);
        }
        if (overridden && info) {
            if (!dotEl || !dotEl.isConnected) {
                dotEl = document.createElement('span');
                dotEl.className = 'sin-snap-delta-dot';
                dotEl.addEventListener('click', handleTrigger);
                dotEl.addEventListener('contextmenu', handleTrigger);
                containerEl.appendChild(dotEl);
            }
            const baseText = formatShortVal(info.path, info.baseValue);
            dotEl.title = `Overridden in "${info.snapshotLabel}" (Base: ${baseText}) · Click for Revert/Push · Alt+Click to revert`;
        } else if (dotEl) {
            dotEl.remove();
            dotEl = null;
        }
    };

    containerEl.addEventListener('contextmenu', (e) => {
        if (lastInfo?.isOverridden) {
            handleTrigger(e);
        }
    });

    if (typeof window !== 'undefined') {
        const onStateChanged = () => {
            if (!containerEl.isConnected) {
                window.removeEventListener('snapshot-state-changed', onStateChanged);
                return;
            }
            sync();
        };
        window.addEventListener('snapshot-state-changed', onStateChanged);
    }

    sync();
    return sync;
}

export type UnsavedPromptChoice = 'save' | 'discard' | 'cancel';

export function promptUnsavedChanges(currentTitle: string, nextActionLabel: string = 'continue'): Promise<UnsavedPromptChoice> {
    if (typeof document === 'undefined') {
        return Promise.resolve('discard');
    }
    return new Promise<UnsavedPromptChoice>((resolve) => {
        const overlay = document.createElement('div');
        overlay.className = 'sin-confirm-overlay';
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');

        const dialog = document.createElement('div');
        dialog.className = 'sin-confirm-dialog';

        const heading = document.createElement('h4');
        heading.textContent = 'Unsaved changes';

        const body = document.createElement('p');
        body.textContent = `"${currentTitle}" has unsaved Base or Snapshot changes. Save before you ${nextActionLabel}?`;

        const actions = document.createElement('div');
        actions.className = 'sin-confirm-actions';

        const finish = (choice: UnsavedPromptChoice) => {
            document.removeEventListener('keydown', onKey);
            overlay.remove();
            resolve(choice);
        };

        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'sin-confirm-btn';
        cancelBtn.textContent = 'Cancel';
        cancelBtn.onclick = () => finish('cancel');

        const discardBtn = document.createElement('button');
        discardBtn.type = 'button';
        discardBtn.className = 'sin-confirm-btn is-danger';
        discardBtn.textContent = 'Discard';
        discardBtn.onclick = () => finish('discard');

        const saveBtn = document.createElement('button');
        saveBtn.type = 'button';
        saveBtn.className = 'sin-confirm-btn is-primary';
        saveBtn.textContent = 'Save';
        saveBtn.onclick = () => finish('save');

        actions.append(cancelBtn, discardBtn, saveBtn);
        dialog.append(heading, body, actions);
        overlay.appendChild(dialog);
        document.body.appendChild(overlay);

        overlay.addEventListener('click', (e) => {
            if (e.target === overlay) finish('cancel');
        });
        const onKey = (e: KeyboardEvent) => {
            if (e.key === 'Escape') {
                e.stopPropagation();
                finish('cancel');
            }
        };
        document.addEventListener('keydown', onKey);
        saveBtn.focus();
    });
}
