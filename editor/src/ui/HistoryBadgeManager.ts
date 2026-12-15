/**
 * HistoryBadgeManager — Compact "Last edit" status badge + Undo/Redo controls +
 * dropdown popover displaying in-session linear history, recent edit log, and save log.
 */

import {
    type HistoryCategory,
    type HistoryManager,
    type HistoryManagerState,
} from '../state/HistoryManager.ts';

function formatRelativeTime(iso: string | null | undefined, nowMs: number = Date.now()): string {
    if (!iso) return 'Never';
    const parsed = Date.parse(iso);
    if (!Number.isFinite(parsed)) return '—';
    const diffSec = Math.max(0, Math.floor((nowMs - parsed) / 1000));
    if (diffSec < 10) return 'just now';
    if (diffSec < 60) return `${diffSec}s ago`;
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin}m ago`;
    const diffHours = Math.floor(diffMin / 60);
    if (diffHours < 24) return `${diffHours}h ago`;
    const diffDays = Math.floor(diffHours / 24);
    if (diffDays < 7) return `${diffDays}d ago`;
    return formatDateTime(iso);
}

function formatDateTime(iso: string | null | undefined): string {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    try {
        return d.toLocaleString(undefined, {
            month: 'short',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
        });
    } catch {
        return iso.slice(0, 16).replace('T', ' ');
    }
}

function formatShortClock(iso: string | null | undefined): string {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    try {
        return d.toLocaleTimeString(undefined, {
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
        });
    } catch {
        return iso.slice(11, 19);
    }
}

function categoryTag(category: HistoryCategory): string {
    switch (category) {
        case 'fx': return 'FX';
        case 'topology': return 'GRAPH';
        case 'layout': return 'LAYOUT';
        case 'snapshot': return 'SNAP';
        case 'global': return 'GLOBAL';
        case 'session': return 'SESSION';
        default: return 'PARAM';
    }
}

function sourceTag(source: string): string {
    if (source === 'gaia_drawer') return 'GAIA';
    if (source === 'checkpoint') return 'CP';
    if (source === 'autosave') return 'AUTO';
    return 'SIN';
}

export interface HistoryBadgeCallbacks {
    onUndo: () => void;
    onRedo: () => void;
    onJumpToStep: (index: number) => void;
}

export class HistoryBadgeManager {
    private readonly mountEl: HTMLElement;
    private readonly history: HistoryManager;
    private readonly callbacks: HistoryBadgeCallbacks;
    private readonly undoBtn: HTMLButtonElement;
    private readonly redoBtn: HTMLButtonElement;
    private readonly badgeBtn: HTMLButtonElement;
    private popoverEl: HTMLDivElement | null = null;
    private isOpen: boolean = false;
    private activeTab: 'session' | 'edits' | 'saves' = 'session';
    private unsubscribe: (() => void) | null = null;
    private refreshTimer: number | null = null;
    private readonly onDocPointerDown: (e: PointerEvent) => void;
    private readonly onDocKeyDown: (e: KeyboardEvent) => void;

    constructor(mountEl: HTMLElement, history: HistoryManager, callbacks: HistoryBadgeCallbacks) {
        this.mountEl = mountEl;
        this.history = history;
        this.callbacks = callbacks;

        this.undoBtn = document.createElement('button');
        this.undoBtn.type = 'button';
        this.undoBtn.className = 'sin-history-step-btn';
        this.undoBtn.innerHTML = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 14L4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5v0a5.5 5.5 0 0 1-5.5 5.5H11"/></svg>`;
        this.undoBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            this.callbacks.onUndo();
        });

        this.redoBtn = document.createElement('button');
        this.redoBtn.type = 'button';
        this.redoBtn.className = 'sin-history-step-btn';
        this.redoBtn.innerHTML = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 14l5-5-5-5"/><path d="M20 9H9.5A5.5 5.5 0 0 0 4 14.5v0A5.5 5.5 0 0 0 9.5 20H13"/></svg>`;
        this.redoBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            this.callbacks.onRedo();
        });

        this.badgeBtn = document.createElement('button');
        this.badgeBtn.type = 'button';
        this.badgeBtn.className = 'sin-history-badge';
        this.badgeBtn.setAttribute('aria-haspopup', 'true');
        this.badgeBtn.setAttribute('aria-expanded', 'false');
        this.badgeBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            this.togglePopover();
        });

        this.mountEl.replaceChildren(this.undoBtn, this.redoBtn, this.badgeBtn);

        this.onDocPointerDown = (e: PointerEvent) => {
            if (!this.isOpen) return;
            const target = e.target as Node | null;
            if (!target) return;
            if (this.mountEl.contains(target) || this.popoverEl?.contains(target)) return;
            this.closePopover();
        };
        this.onDocKeyDown = (e: KeyboardEvent) => {
            if (e.key === 'Escape' && this.isOpen) {
                e.stopPropagation();
                this.closePopover();
            }
        };
        document.addEventListener('pointerdown', this.onDocPointerDown);
        document.addEventListener('keydown', this.onDocKeyDown);

        this.unsubscribe = this.history.subscribe((state) => {
            this.renderInline(state);
            if (this.isOpen) {
                this.renderPopover(state);
            }
        });

        this.refreshTimer = window.setInterval(() => {
            const state = this.history.getState();
            this.renderInline(state);
            if (this.isOpen) {
                this.renderPopover(state);
            }
        }, 30_000);
    }

    public dispose(): void {
        this.closePopover();
        if (this.refreshTimer !== null) {
            window.clearInterval(this.refreshTimer);
            this.refreshTimer = null;
        }
        this.unsubscribe?.();
        this.unsubscribe = null;
        document.removeEventListener('pointerdown', this.onDocPointerDown);
        document.removeEventListener('keydown', this.onDocKeyDown);
    }

    public openPopover(): void {
        if (this.isOpen) return;
        this.isOpen = true;
        this.badgeBtn.setAttribute('aria-expanded', 'true');
        this.badgeBtn.classList.add('is-open');
        this.ensurePopoverElement();
        this.renderPopover(this.history.getState());
        this.positionPopover();
    }

    public closePopover(): void {
        if (!this.isOpen) return;
        this.isOpen = false;
        this.badgeBtn.setAttribute('aria-expanded', 'false');
        this.badgeBtn.classList.remove('is-open');
        if (this.popoverEl) {
            this.popoverEl.remove();
            this.popoverEl = null;
        }
    }

    public togglePopover(): void {
        if (this.isOpen) this.closePopover();
        else this.openPopover();
    }

    private ensurePopoverElement(): HTMLDivElement {
        if (!this.popoverEl) {
            const el = document.createElement('div');
            el.className = 'sin-history-popover sin-menu-surface';
            el.setAttribute('role', 'dialog');
            el.setAttribute('aria-label', 'Edit and Save History');
            document.body.appendChild(el);
            this.popoverEl = el;
        }
        return this.popoverEl;
    }

    private positionPopover(): void {
        if (!this.popoverEl) return;
        const rect = this.badgeBtn.getBoundingClientRect();
        const popW = Math.min(340, window.innerWidth - 16);
        const left = Math.max(8, Math.min(window.innerWidth - popW - 8, rect.right - popW));
        const top = Math.min(window.innerHeight - 120, rect.bottom + 6);
        this.popoverEl.style.width = `${popW}px`;
        this.popoverEl.style.left = `${Math.round(left)}px`;
        this.popoverEl.style.top = `${Math.round(top)}px`;
    }

    private renderInline(state: HistoryManagerState): void {
        this.undoBtn.disabled = !state.canUndo;
        this.undoBtn.title = state.canUndo
            ? `Undo: ${state.undoLabel} (⌘Z)`
            : 'Nothing to undo (⌘Z)';
        this.undoBtn.setAttribute('aria-label', this.undoBtn.title);

        this.redoBtn.disabled = !state.canRedo;
        this.redoBtn.title = state.canRedo
            ? `Redo: ${state.redoLabel} (⌘⇧Z)`
            : 'Nothing to redo (⌘⇧Z)';
        this.redoBtn.setAttribute('aria-label', this.redoBtn.title);

        const hasEdit = Boolean(state.lastEditedAt);
        const hasSave = Boolean(state.lastSavedAt);
        const relText = hasEdit
            ? `Edited ${formatRelativeTime(state.lastEditedAt)}`
            : (hasSave ? `Saved ${formatRelativeTime(state.lastSavedAt)}` : 'No edits');

        const saveCount = state.persisted.save_log.length;
        const badgeCount = state.editsSinceLastSave > 0
            ? `${state.editsSinceLastSave}`
            : (saveCount > 0 ? `${saveCount}s` : '');

        this.badgeBtn.classList.toggle('has-unsaved-edits', state.editsSinceLastSave > 0);
        this.badgeBtn.title = [
            `Last edit: ${formatDateTime(state.lastEditedAt)}`,
            `Last save: ${formatDateTime(state.lastSavedAt)}`,
            `Click to inspect edit & save history`,
        ].join('\n');

        this.badgeBtn.innerHTML = `
            <span class="sin-history-badge-dot" aria-hidden="true"></span>
            <span class="sin-history-badge-text"></span>
            ${badgeCount ? `<span class="sin-history-badge-count">${badgeCount}</span>` : ''}
        `;
        const textSpan = this.badgeBtn.querySelector('.sin-history-badge-text');
        if (textSpan) textSpan.textContent = relText;
    }

    private renderPopover(state: HistoryManagerState): void {
        const pop = this.ensurePopoverElement();
        pop.replaceChildren();

        // 1. Header
        const header = document.createElement('div');
        header.className = 'sin-history-pop-header';

        const titleWrap = document.createElement('div');
        titleWrap.className = 'sin-history-pop-title-wrap';
        const titleEl = document.createElement('strong');
        titleEl.textContent = 'History';
        const metaPos = document.createElement('span');
        metaPos.className = 'sin-history-pop-pos';
        metaPos.textContent = `${state.cursor}/${Math.max(0, state.stepCount - 1)}`;
        titleWrap.append(titleEl, metaPos);

        const actions = document.createElement('div');
        actions.className = 'sin-history-pop-actions';

        const popUndo = document.createElement('button');
        popUndo.type = 'button';
        popUndo.className = 'sin-snap-action-btn';
        popUndo.textContent = '↶ Undo';
        popUndo.disabled = !state.canUndo;
        popUndo.title = state.undoLabel ? `Undo ${state.undoLabel} (⌘Z)` : 'Nothing to undo';
        popUndo.addEventListener('click', (e) => {
            e.stopPropagation();
            this.callbacks.onUndo();
        });

        const popRedo = document.createElement('button');
        popRedo.type = 'button';
        popRedo.className = 'sin-snap-action-btn';
        popRedo.textContent = '↷ Redo';
        popRedo.disabled = !state.canRedo;
        popRedo.title = state.redoLabel ? `Redo ${state.redoLabel} (⌘⇧Z)` : 'Nothing to redo';
        popRedo.addEventListener('click', (e) => {
            e.stopPropagation();
            this.callbacks.onRedo();
        });

        actions.append(popUndo, popRedo);
        header.append(titleWrap, actions);
        pop.appendChild(header);

        // 2. Last Edited / Last Saved Dates Summary
        const datesBar = document.createElement('div');
        datesBar.className = 'sin-history-dates-bar';

        const editMeta = document.createElement('div');
        editMeta.className = 'sin-history-date-item';
        editMeta.innerHTML = `<span class="sin-history-date-label">Last edit</span><span class="sin-history-date-val"></span>`;
        editMeta.querySelector('.sin-history-date-val')!.textContent = state.lastEditedAt
            ? `${formatDateTime(state.lastEditedAt)} (${formatRelativeTime(state.lastEditedAt)})`
            : 'Never';

        const saveMeta = document.createElement('div');
        saveMeta.className = 'sin-history-date-item';
        saveMeta.innerHTML = `<span class="sin-history-date-label">Last save</span><span class="sin-history-date-val"></span>`;
        saveMeta.querySelector('.sin-history-date-val')!.textContent = state.lastSavedAt
            ? `${formatDateTime(state.lastSavedAt)} (${formatRelativeTime(state.lastSavedAt)})`
            : 'Not saved yet';

        datesBar.append(editMeta, saveMeta);
        pop.appendChild(datesBar);

        // 3. Tabs (Session Undo / Edit Log / Save Log)
        const tabs = document.createElement('div');
        tabs.className = 'sin-history-tabs';
        const tabDefs: Array<{ id: 'session' | 'edits' | 'saves'; label: string; count: number }> = [
            { id: 'session', label: 'Session', count: Math.max(0, state.stepCount - 1) },
            { id: 'edits', label: 'Edit Log', count: state.persisted.recent_edits.length },
            { id: 'saves', label: 'Save Log', count: state.persisted.save_log.length },
        ];
        for (const t of tabDefs) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = `sin-history-tab ${this.activeTab === t.id ? 'is-active' : ''}`;
            btn.textContent = `${t.label} (${t.count})`;
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.activeTab = t.id;
                this.renderPopover(this.history.getState());
            });
            tabs.appendChild(btn);
        }
        pop.appendChild(tabs);

        // 4. List body
        const list = document.createElement('div');
        list.className = 'sin-history-list';

        if (this.activeTab === 'session') {
            if (state.steps.length <= 1) {
                const empty = document.createElement('div');
                empty.className = 'sin-snap-empty-hint';
                empty.textContent = 'No edits in this session yet. Changes appear here for ⌘Z / ⌘⇧Z.';
                list.appendChild(empty);
            } else {
                // Show newest at top so recent changes are immediately visible
                for (let idx = state.steps.length - 1; idx >= 0; idx--) {
                    const step = state.steps[idx];
                    const isCurrent = idx === state.cursor;
                    const isFuture = idx > state.cursor;
                    const row = document.createElement('button');
                    row.type = 'button';
                    row.className = `sin-history-row ${isCurrent ? 'is-current' : ''} ${isFuture ? 'is-future' : ''}`;
                    row.title = isCurrent ? 'Current state' : `Jump to "${step.label}"`;

                    const cat = document.createElement('span');
                    cat.className = 'sin-history-cat';
                    cat.textContent = categoryTag(step.category);

                    const lbl = document.createElement('span');
                    lbl.className = 'sin-history-row-label';
                    lbl.textContent = step.label;

                    const tm = document.createElement('span');
                    tm.className = 'sin-history-row-time';
                    tm.textContent = formatShortClock(step.timestamp);

                    row.append(cat, lbl, tm);
                    row.addEventListener('click', (e) => {
                        e.stopPropagation();
                        this.callbacks.onJumpToStep(idx);
                    });
                    list.appendChild(row);
                }
            }
        } else if (this.activeTab === 'edits') {
            const edits = [...state.persisted.recent_edits].reverse();
            if (edits.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'sin-snap-empty-hint';
                empty.textContent = 'No recorded edits yet.';
                list.appendChild(empty);
            } else {
                for (const ed of edits) {
                    const row = document.createElement('div');
                    row.className = 'sin-history-row is-readonly';

                    const cat = document.createElement('span');
                    cat.className = 'sin-history-cat';
                    cat.textContent = categoryTag(ed.category);

                    const lbl = document.createElement('span');
                    lbl.className = 'sin-history-row-label';
                    lbl.textContent = ed.label;
                    lbl.title = ed.label;

                    const tm = document.createElement('span');
                    tm.className = 'sin-history-row-time';
                    tm.textContent = formatDateTime(ed.at);

                    row.append(cat, lbl, tm);
                    list.appendChild(row);
                }
            }
        } else {
            const saves = [...state.persisted.save_log].reverse();
            if (saves.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'sin-snap-empty-hint';
                empty.textContent = 'No saves logged yet.';
                list.appendChild(empty);
            } else {
                for (const sv of saves) {
                    const row = document.createElement('div');
                    row.className = 'sin-history-row is-readonly is-save-row';

                    const src = document.createElement('span');
                    src.className = 'sin-history-cat is-save';
                    src.textContent = sourceTag(sv.source);

                    const lbl = document.createElement('span');
                    lbl.className = 'sin-history-row-label';
                    lbl.textContent = sv.summary || (sv.edits_since_last_save > 0
                        ? `${sv.edits_since_last_save} edit${sv.edits_since_last_save === 1 ? '' : 's'} saved`
                        : 'Saved');
                    lbl.title = lbl.textContent;

                    const tm = document.createElement('span');
                    tm.className = 'sin-history-row-time';
                    tm.textContent = formatDateTime(sv.at);

                    row.append(src, lbl, tm);
                    list.appendChild(row);
                }
            }
        }

        pop.appendChild(list);
    }
}
