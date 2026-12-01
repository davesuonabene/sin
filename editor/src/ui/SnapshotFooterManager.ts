/**
 * SnapshotFooterManager — Minimal, in-context Base + Delta Snapshot control
 * mounted inside `#global-footer-transport` between the Loop button and Volume.
 */

import { type SnapshotDeltaEntry } from '../../../ermes/ts/snapshot.ts';
import { type SnapshotController, type SnapshotControllerState } from '../state/SnapshotController.ts';

function formatShortTime(sec: number): string {
    if (!Number.isFinite(sec) || sec < 0) return '0:00';
    const whole = Math.round(sec);
    const h = Math.floor(whole / 3600);
    const m = Math.floor((whole % 3600) / 60);
    const s = whole % 60;
    if (h > 0) {
        return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
    }
    return `${m}:${String(s).padStart(2, '0')}`;
}

function formatDeltaValue(entry: SnapshotDeltaEntry, rawVal: any): string {
    if (rawVal === undefined || rawVal === null) return '—';
    if (typeof rawVal === 'boolean') return rawVal ? 'On' : 'Off';
    if (typeof rawVal === 'number') {
        if (entry.path.endsWith('gain_db') || entry.path.endsWith('threshold_db') || entry.path.endsWith('_gain')) {
            const sign = rawVal > 0.05 ? '+' : '';
            return `${sign}${rawVal.toFixed(1)} dB`;
        }
        if (entry.isCrop) {
            return `${(rawVal * 100).toFixed(1)}%`;
        }
        return Number.isInteger(rawVal) ? String(rawVal) : rawVal.toFixed(2);
    }
    return String(rawVal);
}

export class SnapshotFooterManager {
    private readonly mountEl: HTMLElement;
    private readonly controller: SnapshotController;
    private readonly triggerBtn: HTMLButtonElement;
    private readonly quickSaveBtn: HTMLButtonElement;
    private popoverEl: HTMLDivElement | null = null;
    private isOpen: boolean = false;
    private deltasExpanded: boolean = true;
    private editingRenameId: string | null = null;
    private unsubscribe: (() => void) | null = null;
    private readonly onDocPointerDown: (e: PointerEvent) => void;
    private readonly onDocKeyDown: (e: KeyboardEvent) => void;

    constructor(mountEl: HTMLElement, controller: SnapshotController) {
        this.mountEl = mountEl;
        this.controller = controller;

        this.triggerBtn = document.createElement('button');
        this.triggerBtn.type = 'button';
        this.triggerBtn.className = 'sin-snap-pill';
        this.triggerBtn.setAttribute('aria-haspopup', 'true');
        this.triggerBtn.setAttribute('aria-expanded', 'false');
        this.triggerBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            this.togglePopover();
        });

        this.quickSaveBtn = document.createElement('button');
        this.quickSaveBtn.type = 'button';
        this.quickSaveBtn.className = 'sin-snap-quick-save';
        this.quickSaveBtn.title = 'Save changes (⌘S)';
        this.quickSaveBtn.setAttribute('aria-label', 'Save changes');
        this.quickSaveBtn.innerHTML = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>`;
        this.quickSaveBtn.hidden = true;
        this.quickSaveBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            void this.controller.save();
        });

        this.mountEl.replaceChildren(this.triggerBtn, this.quickSaveBtn);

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

        this.unsubscribe = this.controller.subscribe((state) => {
            this.renderInline(state);
            if (this.isOpen) {
                this.renderPopover(state);
            }
        });
    }

    public dispose(): void {
        this.closePopover();
        this.unsubscribe?.();
        this.unsubscribe = null;
        document.removeEventListener('pointerdown', this.onDocPointerDown);
        document.removeEventListener('keydown', this.onDocKeyDown);
    }

    public openPopover(): void {
        if (this.isOpen) return;
        this.isOpen = true;
        this.triggerBtn.setAttribute('aria-expanded', 'true');
        this.triggerBtn.classList.add('is-open');
        this.ensurePopoverElement();
        this.renderPopover(this.controller.getState());
        this.positionPopover();
    }

    public closePopover(): void {
        if (!this.isOpen) return;
        this.isOpen = false;
        this.editingRenameId = null;
        this.triggerBtn.setAttribute('aria-expanded', 'false');
        this.triggerBtn.classList.remove('is-open');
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
            el.className = 'sin-snap-popover sin-menu-surface';
            el.setAttribute('role', 'dialog');
            el.setAttribute('aria-label', 'Snapshot Manager');
            document.body.appendChild(el);
            this.popoverEl = el;
        }
        return this.popoverEl;
    }

    private positionPopover(): void {
        if (!this.popoverEl) return;
        const rect = this.triggerBtn.getBoundingClientRect();
        const popW = Math.min(312, window.innerWidth - 16);
        const left = Math.max(8, Math.min(window.innerWidth - popW - 8, rect.left + rect.width / 2 - popW / 2));
        const bottom = Math.max(34, window.innerHeight - rect.top + 6);
        this.popoverEl.style.width = `${popW}px`;
        this.popoverEl.style.left = `${Math.round(left)}px`;
        this.popoverEl.style.bottom = `${Math.round(bottom)}px`;
    }

    private renderInline(state: SnapshotControllerState): void {
        const activeSnap = state.activeSnapshotId
            ? state.snapshots.find(s => s.id === state.activeSnapshotId) || null
            : null;
        const isGaia = state.mode === 'gaia' && state.projectId !== null;
        const isMutedStandalone = !isGaia && state.snapshots.length === 0 && !state.dirty;

        const rawLabel = activeSnap ? (activeSnap.label || activeSnap.id) : 'Base';
        const shortLabel = rawLabel.length > 20 ? `${rawLabel.slice(0, 19)}…` : rawLabel;
        const deltaCount = activeSnap ? this.controller.getDeltaCount(activeSnap.id) : 0;

        this.triggerBtn.classList.toggle('is-snapshot', Boolean(activeSnap));
        this.triggerBtn.classList.toggle('is-dirty', state.dirty);
        this.triggerBtn.classList.toggle('is-muted', isMutedStandalone);
        this.triggerBtn.title = activeSnap
            ? `Snapshot: ${rawLabel}${state.dirty ? ' (unsaved)' : ''} — Click to switch, inspect deltas, or save`
            : `${isGaia ? `GAIA: ${state.projectTitle} · ` : ''}Base${state.dirty ? ' (unsaved)' : ''} — Click to manage snapshots`;

        const dirtyDotHtml = state.dirty ? '<span class="sin-snap-dirty-dot" aria-label="Unsaved changes"></span>' : '';
        const countBadgeHtml = activeSnap && deltaCount > 0
            ? `<span class="sin-snap-pill-count">${deltaCount}Δ</span>`
            : (!activeSnap && state.snapshots.length > 0
                ? `<span class="sin-snap-pill-count">${state.snapshots.length}</span>`
                : '');

        this.triggerBtn.innerHTML = `
            <span class="sin-snap-pill-glyph" aria-hidden="true">◈</span>
            <span class="sin-snap-pill-label"></span>
            ${countBadgeHtml}
            ${dirtyDotHtml}
            <span class="sin-snap-pill-caret" aria-hidden="true">▾</span>
        `;
        const lblSpan = this.triggerBtn.querySelector('.sin-snap-pill-label');
        if (lblSpan) lblSpan.textContent = shortLabel;

        this.quickSaveBtn.hidden = !state.dirty;
        this.quickSaveBtn.disabled = state.saving;
        this.quickSaveBtn.title = state.saving
            ? 'Saving…'
            : (isGaia ? `Save "${state.projectTitle}" to project.json (⌘S)` : 'Save snapshots (⌘S)');
    }

    private renderPopover(state: SnapshotControllerState): void {
        const pop = this.ensurePopoverElement();
        pop.replaceChildren();

        const isGaia = state.mode === 'gaia' && state.projectId !== null;
        const activeSnap = state.activeSnapshotId
            ? state.snapshots.find(s => s.id === state.activeSnapshotId) || null
            : null;

        // 1. Compact Header
        const header = document.createElement('div');
        header.className = 'sin-snap-pop-header';

        const titleWrap = document.createElement('div');
        titleWrap.className = 'sin-snap-pop-title-wrap';
        const contextTag = document.createElement('span');
        contextTag.className = `sin-snap-context-badge ${isGaia ? 'is-gaia' : ''}`;
        contextTag.textContent = isGaia ? 'GAIA' : 'STAGE';
        const titleEl = document.createElement('span');
        titleEl.className = 'sin-snap-pop-title';
        titleEl.textContent = state.projectTitle;
        titleEl.title = state.projectTitle;
        titleWrap.append(contextTag, titleEl);

        const headerActions = document.createElement('div');
        headerActions.className = 'sin-snap-pop-actions';

        const newBtn = document.createElement('button');
        newBtn.type = 'button';
        newBtn.className = 'sin-snap-action-btn';
        newBtn.textContent = '+ New';
        newBtn.title = activeSnap ? 'Create snapshot cloning current overrides' : 'Create new snapshot from Base';
        newBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            const created = this.controller.createSnapshot(undefined, {
                cloneFromId: activeSnap?.id ?? null,
                activate: true,
            });
            this.editingRenameId = created.id;
            this.renderPopover(this.controller.getState());
            this.positionPopover();
        });
        headerActions.appendChild(newBtn);

        if (state.dirty) {
            const revertBtn = document.createElement('button');
            revertBtn.type = 'button';
            revertBtn.className = 'sin-snap-action-btn';
            revertBtn.textContent = 'Revert';
            revertBtn.title = 'Discard unsaved edits to Base & Snapshots';
            revertBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.controller.revert();
            });

            const saveBtn = document.createElement('button');
            saveBtn.type = 'button';
            saveBtn.className = 'sin-snap-action-btn is-primary';
            saveBtn.textContent = state.saving ? 'Saving…' : 'Save';
            saveBtn.disabled = state.saving;
            saveBtn.title = 'Save Base & Snapshots (⌘S)';
            saveBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                void this.controller.save();
            });
            headerActions.append(revertBtn, saveBtn);
        }

        header.append(titleWrap, headerActions);
        pop.appendChild(header);

        if (state.lastError) {
            const errBar = document.createElement('div');
            errBar.className = 'sin-snap-error';
            errBar.textContent = state.lastError;
            pop.appendChild(errBar);
        }

        // 2. Base + Snapshots List
        const list = document.createElement('div');
        list.className = 'sin-snap-list';

        // Pinned Base row
        const baseRow = document.createElement('div');
        baseRow.className = `sin-snap-row is-base ${!activeSnap ? 'is-active' : ''}`;
        baseRow.innerHTML = `
            <span class="sin-snap-row-dot" aria-hidden="true"></span>
            <span class="sin-snap-row-label">Base</span>
            <span class="sin-snap-row-meta">Full mix · shared FX</span>
        `;
        baseRow.addEventListener('click', (e) => {
            e.stopPropagation();
            this.editingRenameId = null;
            this.controller.selectSnapshot(null);
        });
        list.appendChild(baseRow);

        for (const snap of state.snapshots) {
            const isSelected = snap.id === state.activeSnapshotId;
            const row = document.createElement('div');
            row.className = `sin-snap-row ${isSelected ? 'is-active' : ''}`;
            row.dataset.snapId = snap.id;

            const dot = document.createElement('span');
            dot.className = 'sin-snap-row-dot';
            dot.setAttribute('aria-hidden', 'true');

            const isRenaming = this.editingRenameId === snap.id;
            let labelNode: HTMLElement;
            if (isRenaming) {
                const input = document.createElement('input');
                input.type = 'text';
                input.className = 'sin-snap-rename-input';
                input.value = snap.label || snap.id;
                const commitRename = () => {
                    const val = input.value.trim();
                    this.editingRenameId = null;
                    if (val && val !== snap.label) {
                        this.controller.renameSnapshot(snap.id, val);
                    } else {
                        this.renderPopover(this.controller.getState());
                    }
                };
                input.addEventListener('click', ev => ev.stopPropagation());
                input.addEventListener('keydown', ev => {
                    ev.stopPropagation();
                    if (ev.key === 'Enter') commitRename();
                    if (ev.key === 'Escape') {
                        this.editingRenameId = null;
                        this.renderPopover(this.controller.getState());
                    }
                });
                input.addEventListener('blur', commitRename, { once: true });
                requestAnimationFrame(() => {
                    input.focus();
                    input.select();
                });
                labelNode = input;
            } else {
                const span = document.createElement('span');
                span.className = 'sin-snap-row-label';
                span.textContent = snap.label || snap.id;
                span.title = snap.label || snap.id;
                span.addEventListener('dblclick', (ev) => {
                    ev.stopPropagation();
                    this.editingRenameId = snap.id;
                    this.renderPopover(this.controller.getState());
                });
                labelNode = span;
            }

            const metaWrap = document.createElement('span');
            metaWrap.className = 'sin-snap-row-meta';
            const metaParts: string[] = [];
            if (typeof snap.meta?.start_sec === 'number' && typeof snap.meta?.end_sec === 'number') {
                metaParts.push(`${formatShortTime(snap.meta.start_sec)}–${formatShortTime(snap.meta.end_sec)}`);
            }
            const dCount = this.controller.getDeltaCount(snap.id);
            if (dCount > 0) {
                metaParts.push(`${dCount}Δ`);
            }
            metaWrap.textContent = metaParts.join(' · ');

            const rowBtns = document.createElement('div');
            rowBtns.className = 'sin-snap-row-btns';

            const renameBtn = document.createElement('button');
            renameBtn.type = 'button';
            renameBtn.className = 'sin-snap-row-icon';
            renameBtn.title = 'Rename snapshot';
            renameBtn.textContent = '✎';
            renameBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.editingRenameId = snap.id;
                this.renderPopover(this.controller.getState());
            });

            const dupBtn = document.createElement('button');
            dupBtn.type = 'button';
            dupBtn.className = 'sin-snap-row-icon';
            dupBtn.title = 'Duplicate snapshot';
            dupBtn.textContent = '⧉';
            dupBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.controller.duplicateSnapshot(snap.id);
            });

            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'sin-snap-row-icon is-danger';
            delBtn.title = 'Delete snapshot';
            delBtn.textContent = '×';
            delBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.controller.deleteSnapshot(snap.id);
            });

            rowBtns.append(renameBtn, dupBtn, delBtn);
            row.append(dot, labelNode, metaWrap, rowBtns);

            row.addEventListener('click', (e) => {
                if (isRenaming) return;
                e.stopPropagation();
                this.controller.selectSnapshot(snap.id);
            });
            list.appendChild(row);
        }

        if (state.snapshots.length === 0) {
            const hint = document.createElement('div');
            hint.className = 'sin-snap-empty-hint';
            hint.textContent = 'No snapshots yet — click + New to capture deltas.';
            list.appendChild(hint);
        }

        pop.appendChild(list);

        // 3. Active Snapshot Deltas Drawer (when a Snapshot is active)
        if (activeSnap) {
            const allDeltas = this.controller.getActiveDeltas();
            const paramDeltas = allDeltas.filter(d => !d.isCrop);
            const cropDeltas = allDeltas.filter(d => d.isCrop);

            const section = document.createElement('div');
            section.className = 'sin-snap-deltas-section';

            const secHeader = document.createElement('button');
            secHeader.type = 'button';
            secHeader.className = 'sin-snap-deltas-toggle';
            const cropNote = cropDeltas.length > 0 && typeof activeSnap.meta?.duration_sec === 'number'
                ? ` · Cut ${formatShortTime(activeSnap.meta.duration_sec)}`
                : '';
            secHeader.innerHTML = `
                <span>${this.deltasExpanded ? '▾' : '▸'} Active Deltas (${paramDeltas.length})${cropNote}</span>
            `;
            secHeader.addEventListener('click', (e) => {
                e.stopPropagation();
                this.deltasExpanded = !this.deltasExpanded;
                this.renderPopover(this.controller.getState());
                this.positionPopover();
            });
            section.appendChild(secHeader);

            if (this.deltasExpanded) {
                const dList = document.createElement('div');
                dList.className = 'sin-snap-deltas-list';
                if (paramDeltas.length === 0) {
                    const none = document.createElement('div');
                    none.className = 'sin-snap-empty-hint';
                    none.textContent = 'Inherits all Base FX & level settings.';
                    dList.appendChild(none);
                } else {
                    for (const delta of paramDeltas) {
                        const dRow = document.createElement('div');
                        dRow.className = 'sin-snap-delta-row';

                        const info = document.createElement('div');
                        info.className = 'sin-snap-delta-info';
                        const nameEl = document.createElement('span');
                        nameEl.className = 'sin-snap-delta-node';
                        nameEl.textContent = delta.nodeName;
                        const paramEl = document.createElement('span');
                        paramEl.className = 'sin-snap-delta-param';
                        paramEl.textContent = `${delta.label}: ${formatDeltaValue(delta, delta.snapshotValue)}`;
                        paramEl.title = `Base: ${formatDeltaValue(delta, delta.baseValue)} → Snapshot: ${formatDeltaValue(delta, delta.snapshotValue)}`;
                        info.append(nameEl, paramEl);

                        const dBtns = document.createElement('div');
                        dBtns.className = 'sin-snap-delta-btns';

                        const promoteBtn = document.createElement('button');
                        promoteBtn.type = 'button';
                        promoteBtn.className = 'sin-snap-row-icon';
                        promoteBtn.title = 'Push to Base (updates all non-overridden snapshots)';
                        promoteBtn.textContent = '↑';
                        promoteBtn.addEventListener('click', (e) => {
                            e.stopPropagation();
                            this.controller.promoteOverride(delta.nodeId, delta.path, delta.companionPath);
                        });

                        const revertBtn = document.createElement('button');
                        revertBtn.type = 'button';
                        revertBtn.className = 'sin-snap-row-icon is-danger';
                        revertBtn.title = `Revert to Base (${formatDeltaValue(delta, delta.baseValue)})`;
                        revertBtn.textContent = '×';
                        revertBtn.addEventListener('click', (e) => {
                            e.stopPropagation();
                            this.controller.revertOverride(delta.nodeId, delta.path, delta.companionPath);
                        });

                        dBtns.append(promoteBtn, revertBtn);
                        dRow.append(info, dBtns);
                        dList.appendChild(dRow);
                    }
                }
                section.appendChild(dList);
            }

            pop.appendChild(section);
        }

        // Scroll active row into view neatly
        const activeRowEl = list.querySelector('.sin-snap-row.is-active') as HTMLElement | null;
        if (activeRowEl && typeof activeRowEl.scrollIntoView === 'function') {
            requestAnimationFrame(() => activeRowEl.scrollIntoView({ block: 'nearest' }));
        }
    }
}
