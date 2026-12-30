function $(id) {
    return document.getElementById(id);
}

const OPENABLE_TYPES = new Set([
    'project',
    'audio',
    'track',
    'sample',
    'video',
    'multitrack',
    'zoom_h4',
    'folder',
    'collection',
]);

function resolveEntryItemId(entry) {
    if (!entry) return null;
    if (entry.kind === 'content') {
        return entry.content?.child_id || entry.itemId || entry.item?.id || entry.collection?.id || null;
    }
    if (entry.kind === 'subfolder') {
        return entry.itemId || entry.item?.id || entry.folderItem?.item?.id || entry.content?.child_id || null;
    }
    return entry.item?.id || entry.itemId || entry.collection?.id || (Number.isFinite(Number(entry.id)) ? Number(entry.id) : null);
}

function isEntryOpenable(entry) {
    if (!entry) return false;
    if (!resolveEntryItemId(entry)) return false;
    const item = entry.kind === 'content' ? entry.content : entry.item;
    if (item && (item.availability || 'ready') !== 'ready') return false;
    if (entry.kind === 'content') return Boolean(entry.content?.streamable || entry.content?.child_id);
    const entryType = String(entry.type || entry.item?.type || '').toLowerCase();
    return OPENABLE_TYPES.has(entryType);
}

export function createEditorHost({ exportModal, transport }) {
    const drawer = $('media-editor-drawer');
    const titleEl = $('media-editor-title');
    const detailEl = $('media-editor-detail');
    const modePill = $('editor-mode-pill');
    const historyBadgeBtn = $('editor-history-badge');
    const statusEl = $('media-editor-status');
    const trackInfoEl = $('media-editor-track-info');
    const targetSelect = $('editor-target-select');
    const checkpointsWrap = $('editor-checkpoints-wrap');
    const checkpointSelect = $('editor-checkpoint-select');
    const checkpointSaveBtn = $('editor-checkpoint-save');
    const checkpointRestoreBtn = $('editor-checkpoint-restore');
    const checkpointDeleteBtn = $('editor-checkpoint-delete');
    const saveBtn = $('editor-save-btn');
    const saveAsProjectBtn = $('editor-save-as-project-btn');
    const closeBtn = $('media-editor-close');
    const viewport = $('editor-engine-viewport');
    const lockOverlay = $('editor-external-lock-overlay');
    const toggleBtn = $('media-editor-toggle');

    const engines = new Map();
    const externalLocks = new Map();
    let currentSession = null;
    let currentEntry = null;
    let selectedLibraryEntry = null;
    let mountedEngine = null;
    let dirty = false;
    let opened = false;
    let isExternallyLocked = false;
    let lockedProjectId = null;
    let lockEventSource = null;
    let lockReconnectTimer = null;
    let statusClearTimer = null;
    let sessionLoadController = null;
    let sessionLoadGen = 0;

    // Lightweight linear session history + persisted Last Edit / Save Log
    const MAX_UNDO = 60;
    const COALESCE_MS = 650;
    let historySteps = [];
    let historyCursor = -1;
    let historySeq = 0;
    let applyingHistory = false;
    let lastCoalesceAt = 0;
    let editsSinceLastSave = 0;
    let historyMeta = {
        last_edited_at: null,
        last_saved_at: null,
        edit_count_total: 0,
        recent_edits: [],
        save_log: [],
    };
    let historyPopoverEl = null;
    let historyOpen = false;
    let historyTab = 'session';

    function formatRelTime(iso) {
        if (!iso) return '';
        const ms = Date.parse(iso);
        if (!Number.isFinite(ms)) return '';
        const sec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
        if (sec < 10) return 'just now';
        if (sec < 60) return `${sec}s ago`;
        const min = Math.floor(sec / 60);
        if (min < 60) return `${min}m ago`;
        const hr = Math.floor(min / 60);
        if (hr < 24) return `${hr}h ago`;
        return `${Math.floor(hr / 24)}d ago`;
    }

    function formatShortDate(iso) {
        if (!iso) return '—';
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return String(iso);
        try {
            return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
        } catch {
            return String(iso).slice(0, 16).replace('T', ' ');
        }
    }

    function normalizeHistoryMeta(raw) {
        if (!raw || typeof raw !== 'object') {
            return { last_edited_at: null, last_saved_at: null, edit_count_total: 0, recent_edits: [], save_log: [] };
        }
        return {
            last_edited_at: raw.last_edited_at || null,
            last_saved_at: raw.last_saved_at || null,
            edit_count_total: Number(raw.edit_count_total || 0),
            recent_edits: Array.isArray(raw.recent_edits) ? raw.recent_edits.slice(-50) : [],
            save_log: Array.isArray(raw.save_log) ? raw.save_log.slice(-30) : [],
        };
    }

    function closeHistoryPopover() {
        if (!historyOpen) return;
        historyOpen = false;
        historyBadgeBtn?.setAttribute('aria-expanded', 'false');
        historyBadgeBtn?.classList.remove('is-open');
        if (historyPopoverEl) {
            historyPopoverEl.remove();
            historyPopoverEl = null;
        }
    }

    function resetHistoryFromSession(session) {
        historyMeta = normalizeHistoryMeta(session?.history);
        editsSinceLastSave = 0;
        lastCoalesceAt = 0;
        const payload = mountedEngine?.getSavePayload?.();
        if (payload) {
            historySteps = [{
                id: `base-${++historySeq}`,
                at: historyMeta.last_edited_at || historyMeta.last_saved_at || new Date().toISOString(),
                label: 'Session opened',
                category: 'session',
                payloadJson: JSON.stringify(payload),
            }];
            historyCursor = 0;
        } else {
            historySteps = [];
            historyCursor = -1;
        }
        renderHistoryBadge();
        if (historyOpen) renderHistoryPopover();
    }

    function recordDrawerEdit(label = 'Edit', category = 'param') {
        if (applyingHistory || !mountedEngine?.getSavePayload) return;
        const payload = mountedEngine.getSavePayload();
        if (!payload) return;
        const json = JSON.stringify(payload);
        if (historyCursor < 0 || !historySteps.length) {
            historySteps = [{
                id: `base-${++historySeq}`,
                at: new Date().toISOString(),
                label: 'Session opened',
                category: 'session',
                payloadJson: json,
            }];
            historyCursor = 0;
            return;
        }
        const curr = historySteps[historyCursor];
        if (curr && curr.payloadJson === json) return;

        const nowMs = Date.now();
        const nowIso = new Date(nowMs).toISOString();
        const canCoalesce = historyCursor === historySteps.length - 1
            && historyCursor > 0
            && (nowMs - lastCoalesceAt) <= COALESCE_MS;

        if (canCoalesce && curr) {
            curr.at = nowIso;
            curr.payloadJson = json;
            const lastLog = historyMeta.recent_edits[historyMeta.recent_edits.length - 1];
            if (lastLog && lastLog.id === curr.id) {
                lastLog.at = nowIso;
            }
            historyMeta.last_edited_at = nowIso;
            lastCoalesceAt = nowMs;
        } else {
            if (historyCursor < historySteps.length - 1) {
                historySteps.splice(historyCursor + 1);
            }
            const id = `gd-${++historySeq}-${nowMs.toString(36)}`;
            historySteps.push({ id, at: nowIso, label, category, payloadJson: json });
            while (historySteps.length > MAX_UNDO + 1) {
                historySteps.shift();
            }
            historyCursor = historySteps.length - 1;
            lastCoalesceAt = nowMs;
            historyMeta.recent_edits.push({ id, at: nowIso, label, category });
            if (historyMeta.recent_edits.length > 50) {
                historyMeta.recent_edits.splice(0, historyMeta.recent_edits.length - 50);
            }
            historyMeta.edit_count_total = Math.max(historyMeta.edit_count_total + 1, historyMeta.recent_edits.length);
            historyMeta.last_edited_at = nowIso;
            editsSinceLastSave += 1;
        }
        renderHistoryBadge();
        if (historyOpen) renderHistoryPopover();
    }

    function applyHistoryIndex(nextIdx) {
        if (nextIdx < 0 || nextIdx >= historySteps.length || !mountedEngine?.restoreHistorySnapshot) return false;
        const step = historySteps[nextIdx];
        if (!step) return false;
        applyingHistory = true;
        try {
            historyCursor = nextIdx;
            lastCoalesceAt = 0;
            const parsed = JSON.parse(step.payloadJson);
            mountedEngine.restoreHistorySnapshot(parsed);
            const atBaseline = nextIdx === 0 && editsSinceLastSave === 0;
            dirty = !atBaseline;
            if (saveBtn) saveBtn.textContent = dirty ? '● Save' : 'Save';
            renderModePill();
            renderHistoryBadge();
            if (historyOpen) renderHistoryPopover();
            return true;
        } finally {
            applyingHistory = false;
        }
    }

    function performUndo() {
        if (!opened || isExternallyLocked || historyCursor <= 0) return false;
        const undone = historySteps[historyCursor];
        if (applyHistoryIndex(historyCursor - 1)) {
            setStatus(`Undo: ${undone?.label || 'Edit'}`);
            return true;
        }
        return false;
    }

    function performRedo() {
        if (!opened || isExternallyLocked || historyCursor < 0 || historyCursor >= historySteps.length - 1) return false;
        const redone = historySteps[historyCursor + 1];
        if (applyHistoryIndex(historyCursor + 1)) {
            setStatus(`Redo: ${redone?.label || 'Edit'}`);
            return true;
        }
        return false;
    }

    function renderHistoryBadge() {
        if (!historyBadgeBtn) return;
        if (!currentSession || currentSession.persistence !== 'project') {
            historyBadgeBtn.classList.add('hidden');
            closeHistoryPopover();
            return;
        }
        historyBadgeBtn.classList.remove('hidden');
        const hasEdit = Boolean(historyMeta.last_edited_at);
        const hasSave = Boolean(historyMeta.last_saved_at);
        const text = hasEdit
            ? `Edited ${formatRelTime(historyMeta.last_edited_at)}`
            : (hasSave ? `Saved ${formatRelTime(historyMeta.last_saved_at)}` : 'No edits');
        const saveCount = historyMeta.save_log.length;
        const countBadge = editsSinceLastSave > 0 ? String(editsSinceLastSave) : (saveCount > 0 ? `${saveCount}s` : '');
        historyBadgeBtn.classList.toggle('has-unsaved', editsSinceLastSave > 0 || dirty);
        historyBadgeBtn.title = `Last edit: ${formatShortDate(historyMeta.last_edited_at)} · Last save: ${formatShortDate(historyMeta.last_saved_at)}`;
        historyBadgeBtn.innerHTML = `<span class="editor-history-badge-dot"></span><span></span>${countBadge ? `<span class="editor-history-badge-count">${countBadge}</span>` : ''}`;
        const labelSpan = historyBadgeBtn.querySelectorAll('span')[1];
        if (labelSpan) labelSpan.textContent = text;
    }

    function renderHistoryPopover() {
        if (!historyOpen || !historyBadgeBtn) return;
        if (!historyPopoverEl) {
            historyPopoverEl = document.createElement('div');
            historyPopoverEl.className = 'editor-history-popover';
            historyPopoverEl.setAttribute('role', 'dialog');
            document.body.appendChild(historyPopoverEl);
        }
        const pop = historyPopoverEl;
        pop.replaceChildren();

        const head = document.createElement('div');
        head.className = 'editor-history-pop-head';
        const headTitle = document.createElement('strong');
        headTitle.textContent = `History (${Math.max(0, historyCursor)}/${Math.max(0, historySteps.length - 1)})`;
        const headBtns = document.createElement('div');
        headBtns.style.display = 'flex';
        headBtns.style.gap = '4px';

        const undoBtn = document.createElement('button');
        undoBtn.type = 'button';
        undoBtn.className = 'ui-btn ui-btn--bordered secondary micro-btn';
        undoBtn.textContent = '↶ Undo';
        undoBtn.disabled = isExternallyLocked || historyCursor <= 0;
        undoBtn.addEventListener('click', e => { e.stopPropagation(); performUndo(); });

        const redoBtn = document.createElement('button');
        redoBtn.type = 'button';
        redoBtn.className = 'ui-btn ui-btn--bordered secondary micro-btn';
        redoBtn.textContent = '↷ Redo';
        redoBtn.disabled = isExternallyLocked || historyCursor >= historySteps.length - 1;
        redoBtn.addEventListener('click', e => { e.stopPropagation(); performRedo(); });

        headBtns.append(undoBtn, redoBtn);
        head.append(headTitle, headBtns);
        pop.appendChild(head);

        const dates = document.createElement('div');
        dates.className = 'editor-history-pop-dates';
        const d1 = document.createElement('div');
        d1.innerHTML = '<strong>Last edit</strong><span></span>';
        d1.querySelector('span').textContent = historyMeta.last_edited_at ? formatShortDate(historyMeta.last_edited_at) : 'Never';
        const d2 = document.createElement('div');
        d2.innerHTML = '<strong>Last save</strong><span></span>';
        d2.querySelector('span').textContent = historyMeta.last_saved_at ? formatShortDate(historyMeta.last_saved_at) : 'Not saved yet';
        dates.append(d1, d2);
        pop.appendChild(dates);

        const tabs = document.createElement('div');
        tabs.className = 'editor-history-pop-tabs';
        for (const [id, label, count] of [
            ['session', 'Session', Math.max(0, historySteps.length - 1)],
            ['edits', 'Edits', historyMeta.recent_edits.length],
            ['saves', 'Saves', historyMeta.save_log.length],
        ]) {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = `editor-history-pop-tab${historyTab === id ? ' is-active' : ''}`;
            b.textContent = `${label} (${count})`;
            b.addEventListener('click', e => { e.stopPropagation(); historyTab = id; renderHistoryPopover(); });
            tabs.appendChild(b);
        }
        pop.appendChild(tabs);

        const list = document.createElement('div');
        list.className = 'editor-history-pop-list';
        if (historyTab === 'session') {
            for (let i = historySteps.length - 1; i >= 0; i -= 1) {
                const st = historySteps[i];
                const row = document.createElement('div');
                row.className = `editor-history-pop-row is-clickable${i === historyCursor ? ' is-current' : ''}${i > historyCursor ? ' is-future' : ''}`;
                row.innerHTML = `<span class="editor-history-pop-tag">${st.category.toUpperCase()}</span><span class="editor-history-pop-lbl"></span><span class="editor-history-pop-time">${formatShortDate(st.at)}</span>`;
                row.querySelector('.editor-history-pop-lbl').textContent = st.label;
                row.addEventListener('click', e => { e.stopPropagation(); applyHistoryIndex(i); });
                list.appendChild(row);
            }
        } else if (historyTab === 'edits') {
            for (const ed of [...historyMeta.recent_edits].reverse()) {
                const row = document.createElement('div');
                row.className = 'editor-history-pop-row';
                row.innerHTML = `<span class="editor-history-pop-tag">${String(ed.category || 'EDIT').toUpperCase()}</span><span class="editor-history-pop-lbl"></span><span class="editor-history-pop-time">${formatShortDate(ed.at)}</span>`;
                row.querySelector('.editor-history-pop-lbl').textContent = ed.label;
                list.appendChild(row);
            }
        } else {
            for (const sv of [...historyMeta.save_log].reverse()) {
                const row = document.createElement('div');
                row.className = 'editor-history-pop-row';
                row.innerHTML = `<span class="editor-history-pop-tag">${String(sv.source || 'SAVE').toUpperCase()}</span><span class="editor-history-pop-lbl"></span><span class="editor-history-pop-time">${formatShortDate(sv.at)}</span>`;
                row.querySelector('.editor-history-pop-lbl').textContent = sv.summary || `${sv.edits_since_last_save || 0} edits saved`;
                list.appendChild(row);
            }
        }
        if (!list.children.length) {
            const empty = document.createElement('div');
            empty.className = 'editor-history-pop-row';
            empty.textContent = 'No entries yet.';
            list.appendChild(empty);
        }
        pop.appendChild(list);

        const rect = historyBadgeBtn.getBoundingClientRect();
        const w = Math.min(328, window.innerWidth - 16);
        const left = Math.max(8, Math.min(window.innerWidth - w - 8, rect.left));
        const top = Math.min(window.innerHeight - 160, rect.bottom + 6);
        pop.style.left = `${Math.round(left)}px`;
        pop.style.top = `${Math.round(top)}px`;
    }

    function setTrackInfo(text) {
        if (!trackInfoEl) return;
        trackInfoEl.textContent = String(text || '').trim();
    }

    function formatDefaultTrackInfo(session) {
        if (!session) return '';
        const parts = [];
        if (session.editor_engine === 'sin') {
            const count = Array.isArray(session.layers) ? session.layers.length : (session.targets?.length || 0);
            if (count > 0) parts.push(`${count} ${count === 1 ? 'track' : 'tracks'}`);
            const sr = session.layers?.[0]?.sample_rate || session.current_target?.sample_rate;
            if (sr) parts.push(`${Math.round(Number(sr) / 100) / 10} kHz`);
            const bpm = session.session_data?.graph?.settings?.bpm;
            if (bpm && !count) parts.push(`${bpm} BPM`);
        } else {
            const t = session.current_target || session.targets?.[0];
            if (t?.media_kind === 'video') {
                if (t.width && t.height) parts.push(`${t.width}×${t.height}`);
                if (t.fps) parts.push(`${Number(t.fps).toFixed(2).replace(/\.00$/, '')} fps`);
                if (t.video_codec) parts.push(String(t.video_codec).toUpperCase());
            } else if (t) {
                if (t.is_multitrack) {
                    const lc = Array.isArray(t.layers) ? t.layers.length : (t.layer_count || 0);
                    parts.push(`${lc} ${lc === 1 ? 'track' : 'tracks'} · Sum`);
                }
                if (t.sample_rate) parts.push(`${Math.round(Number(t.sample_rate) / 100) / 10} kHz`);
                if (!t.is_multitrack && t.channels) parts.push(t.channels === 1 ? 'Mono' : `${t.channels} ch`);
            }
        }
        return parts.join(' · ');
    }

    function setStatus(message, isError = false) {
        if (!statusEl) return;
        if (statusClearTimer) {
            window.clearTimeout(statusClearTimer);
            statusClearTimer = null;
        }
        const text = String(message || '').trim();
        statusEl.textContent = text;
        statusEl.classList.toggle('is-error', Boolean(isError));
        if (text && !isError && !text.endsWith('…')) {
            statusClearTimer = window.setTimeout(() => {
                if (statusEl.textContent === text) {
                    statusEl.textContent = '';
                }
            }, 2600);
        }
    }

    function setDirty(isDirty, { recordHistory = true } = {}) {
        const wasDirty = dirty;
        dirty = Boolean(isDirty);
        if (dirty && recordHistory && !applyingHistory) {
            recordDrawerEdit('Edit', 'param');
        }
        if (dirty !== wasDirty || (dirty && recordHistory)) {
            if (saveBtn) {
                saveBtn.textContent = dirty ? '● Save' : 'Save';
            }
            renderModePill();
            renderHistoryBadge();
        }
    }

    function renderModePill() {
        if (!modePill) return;
        if (!currentSession) {
            modePill.textContent = 'Idle';
            modePill.title = '';
            modePill.className = 'editor-mode-pill ui-badge';
            return;
        }
        if (isExternallyLocked) {
            modePill.textContent = 'Locked · SIN';
            modePill.title = 'This project is currently open in SIN Editor. Close it in SIN to unlock.';
            modePill.className = 'editor-mode-pill ui-badge is-locked';
            return;
        }
        const kindLabel = currentSession.project_kind_label || currentSession.project_kind || 'Media';
        const engLabel = currentSession.editor_engine_label || currentSession.editor_engine || '';
        const isSin = currentSession.editor_engine === 'sin';
        if (currentSession.persistence === 'project') {
            modePill.textContent = `${isSin ? 'SIN' : 'Project'}${dirty ? ' •' : ''}`;
            modePill.title = `Project · ${kindLabel} · ${engLabel}${dirty ? ' (Unsaved changes)' : ''}`;
            modePill.className = 'editor-mode-pill ui-badge is-project';
        } else {
            modePill.textContent = 'Scratch';
            modePill.title = `Scratch (Unsaved) · ${kindLabel} · ${engLabel} — export freely or save as a project`;
            modePill.className = 'editor-mode-pill ui-badge is-ephemeral';
        }
    }

    function renderCheckpoints(checkpoints = []) {
        if (!checkpointsWrap || !checkpointSelect) return;
        const canSave = Boolean(currentSession?.can_save && currentSession?.project_id);
        checkpointsWrap.classList.toggle('hidden', !canSave);
        if (!canSave) return;
        const hasCheckpoints = checkpoints.length > 0;
        const previousVal = checkpointSelect.value;
        checkpointSelect.innerHTML = '<option value="">Checkpoints…</option>';
        for (const cp of checkpoints) {
            const opt = document.createElement('option');
            opt.value = cp.id;
            const dateStr = cp.created_at ? String(cp.created_at).slice(5, 16).replace('T', ' ') : '';
            opt.textContent = `${cp.label || cp.id}${dateStr ? ` · ${dateStr}` : ''}`;
            checkpointSelect.appendChild(opt);
        }
        if (previousVal && checkpoints.some(cp => cp.id === previousVal)) {
            checkpointSelect.value = previousVal;
        }
        const hasSelection = Boolean(checkpointSelect.value);
        checkpointSelect.disabled = isExternallyLocked;
        checkpointSelect.classList.toggle('hidden', !hasCheckpoints);
        window.sinUI?.enhanceSelect?.(checkpointSelect, { size: 'sm' })?.sync?.();
        if (checkpointSaveBtn) {
            checkpointSaveBtn.disabled = isExternallyLocked;
        }
        if (checkpointRestoreBtn) {
            checkpointRestoreBtn.classList.toggle('hidden', !hasCheckpoints);
            checkpointRestoreBtn.disabled = isExternallyLocked || !hasSelection;
        }
        if (checkpointDeleteBtn) {
            checkpointDeleteBtn.classList.toggle('hidden', !hasCheckpoints);
            checkpointDeleteBtn.disabled = isExternallyLocked || !hasSelection;
        }
    }

    function renderHeaderControls() {
        if (!currentSession) {
            if (titleEl) titleEl.textContent = 'No media';
            if (detailEl) {
                detailEl.textContent = '';
                detailEl.classList.add('hidden');
            }
            targetSelect?.classList.add('hidden');
            targetSelect?.__sinDropdownController?.sync?.();
            checkpointsWrap?.classList.add('hidden');
            saveBtn?.classList.add('hidden');
            saveAsProjectBtn?.classList.add('hidden');
            renderModePill();
            return;
        }

        if (titleEl) {
            titleEl.textContent = currentSession.title || 'Untitled';
            titleEl.title = currentSession.title || 'Untitled';
        }
        if (detailEl) {
            const count = currentSession.targets?.length || 0;
            if (currentSession.persistence === 'project' && count > 1) {
                detailEl.textContent = `${count} tracks`;
                detailEl.classList.remove('hidden');
            } else {
                detailEl.textContent = '';
                detailEl.classList.add('hidden');
            }
        }

        // Target selector dropdown inside header (only when multi-target & non-SIN or helpful)
        const targets = currentSession.targets || [];
        if (targetSelect) {
            if (targets.length > 1 && currentSession.editor_engine !== 'sin') {
                targetSelect.classList.remove('hidden');
                targetSelect.innerHTML = '';
                for (const t of targets) {
                    const opt = document.createElement('option');
                    opt.value = t.id;
                    opt.textContent = t.label;
                    targetSelect.appendChild(opt);
                }
                const activeId = currentSession.current_target?.id
                    || currentSession.session_data?.active_target_id
                    || targets[0]?.id;
                if (activeId) targetSelect.value = activeId;
            } else {
                targetSelect.classList.add('hidden');
            }
            targetSelect.disabled = isExternallyLocked;
            window.sinUI?.enhanceSelect?.(targetSelect, { size: 'sm' })?.sync?.();
        }

        // Save vs Save as Project buttons
        const canSave = Boolean(currentSession.can_save);
        if (saveBtn) {
            saveBtn.classList.toggle('hidden', !canSave);
            saveBtn.disabled = !canSave || isExternallyLocked;
            saveBtn.textContent = dirty ? '● Save' : 'Save';
        }
        if (saveAsProjectBtn) {
            saveAsProjectBtn.classList.toggle('hidden', canSave);
            saveAsProjectBtn.disabled = canSave || isExternallyLocked;
        }

        renderCheckpoints(currentSession.checkpoints || []);
        renderModePill();
        renderHistoryBadge();
        setTrackInfo(formatDefaultTrackInfo(currentSession));
    }

    function getActiveSelectedEntry() {
        return window.gaiaAppBridge?.getSelectedEntry?.() || selectedLibraryEntry;
    }

    function updateToggleButton() {
        if (!toggleBtn) return;
        if (opened) {
            toggleBtn.disabled = false;
            toggleBtn.textContent = 'Close';
            toggleBtn.title = 'Close editor drawer';
            return;
        }
        const sel = getActiveSelectedEntry();
        const canOpen = isEntryOpenable(sel);
        toggleBtn.disabled = !canOpen;
        toggleBtn.textContent = 'Editor';
        toggleBtn.title = canOpen ? 'Open editor for selected item' : 'Select an item to open in editor';
    }

    function confirmDiscardIfDirty() {
        if (isExternallyLocked) return true;
        if (!dirty) return true;
        return window.confirm('Discard unsaved editor changes?');
    }

    function applyLocksSnapshot(locksObj) {
        externalLocks.clear();
        if (locksObj && typeof locksObj === 'object') {
            for (const [rawPid, info] of Object.entries(locksObj)) {
                const pid = Number(rawPid);
                if (Number.isFinite(pid) && info && info.locked !== false) {
                    externalLocks.set(pid, info);
                }
            }
        }
    }

    function syncExternalLockState({ allowAutoReload = true } = {}) {
        const nextProjectId = (opened && currentSession?.persistence === 'project' && currentSession?.project_id != null)
            ? Number(currentSession.project_id)
            : null;
        const nextLocked = Boolean(nextProjectId !== null && externalLocks.has(nextProjectId));
        const unlockedSameProject = isExternallyLocked
            && !nextLocked
            && lockedProjectId !== null
            && nextProjectId === lockedProjectId
            && opened;

        isExternallyLocked = nextLocked;
        lockedProjectId = nextLocked ? nextProjectId : null;

        drawer?.classList.toggle('is-externally-locked', nextLocked);
        lockOverlay?.classList.toggle('hidden', !nextLocked);
        if (viewport) {
            viewport.inert = nextLocked;
        }
        mountedEngine?.setExternalLock?.(nextLocked);
        renderHeaderControls();

        if (nextLocked) {
            setStatus('Locked — open in SIN Editor');
        } else if (unlockedSameProject && allowAutoReload) {
            dirty = false;
            void reloadCurrentSession().then(() => {
                if (!isExternallyLocked && opened) {
                    setStatus('Unlocked — reloaded latest project from SIN.');
                }
            });
        } else if (statusEl?.textContent === 'Locked — open in SIN Editor') {
            setStatus('');
        }
    }

    function connectLockEvents() {
        fetch('/editor/locks', { cache: 'no-store' })
            .then(res => (res.ok ? res.json() : null))
            .then(data => {
                if (!data?.locks) return;
                applyLocksSnapshot(data.locks);
                syncExternalLockState({ allowAutoReload: false });
            })
            .catch(() => { });

        if (typeof EventSource === 'undefined' || lockEventSource) return;
        try {
            const es = new EventSource('/editor/locks/events');
            lockEventSource = es;
            es.addEventListener('locks', event => {
                try {
                    const data = JSON.parse(event.data || '{}');
                    applyLocksSnapshot(data.locks || {});
                    syncExternalLockState({ allowAutoReload: true });
                } catch {
                    // Ignore malformed SSE payload
                }
            });
            es.onerror = () => {
                if (es.readyState === EventSource.CLOSED) {
                    lockEventSource = null;
                    if (!lockReconnectTimer) {
                        lockReconnectTimer = window.setTimeout(() => {
                            lockReconnectTimer = null;
                            connectLockEvents();
                        }, 3000);
                    }
                }
            };
        } catch {
            // EventSource unavailable
        }
    }

    function showDrawer() {
        opened = true;
        drawer?.classList.remove('hidden');
        transport?.closeQuickVideo?.();
        transport?.setEditorOpen?.(true);
        updateToggleButton();
    }

    function getRestorableEditorState() {
        if (!opened || !currentSession || currentSession.root_item_id == null) return null;
        return {
            itemId: Number(currentSession.root_item_id),
            targetId: currentSession.current_target?.id || null,
            ephemeral: currentSession.persistence === 'ephemeral',
        };
    }

    function emitEditorStateChanged() {
        window.dispatchEvent(new CustomEvent('gaia:editor-state-changed', {
            detail: getRestorableEditorState(),
        }));
    }

    function close({ force = false } = {}) {
        if (!opened && !sessionLoadController && !currentSession) return true;
        if (opened && !force && !confirmDiscardIfDirty()) return false;
        sessionLoadGen += 1;
        if (sessionLoadController) {
            sessionLoadController.abort();
            sessionLoadController = null;
        }
        opened = false;
        drawer?.classList.add('hidden');
        if (mountedEngine) {
            mountedEngine.unmount();
            mountedEngine = null;
        }
        currentSession = null;
        currentEntry = null;
        dirty = false;
        historySteps = [];
        historyCursor = -1;
        closeHistoryPopover();
        syncExternalLockState({ allowAutoReload: false });
        setStatus('');
        setTrackInfo('');
        renderHeaderControls();
        transport?.setEditorOpen?.(false);
        updateToggleButton();
        emitEditorStateChanged();
        return true;
    }

    async function loadAndMountSession(url, entry = null, { silentOnMissing = false } = {}) {
        const gen = ++sessionLoadGen;
        if (sessionLoadController) {
            sessionLoadController.abort();
        }
        const ac = new AbortController();
        sessionLoadController = ac;
        try {
            setStatus('Loading…');
            const res = await fetch(url, { signal: ac.signal, cache: 'no-store' });
            const session = await res.json().catch(() => ({}));
            if (gen !== sessionLoadGen) return;
            if (!res.ok) {
                if (silentOnMissing) {
                    setStatus('');
                    emitEditorStateChanged();
                    return;
                }
                throw new Error(session.detail || 'Could not open editor session');
            }

            const nextEngineId = session.editor_engine || 'simple_media';
            const nextEngine = engines.get(nextEngineId);
            if (!nextEngine) {
                throw new Error(`No frontend engine registered for '${nextEngineId}'`);
            }

            currentSession = session;
            if (entry) currentEntry = entry;
            dirty = false;
            showDrawer();
            renderHeaderControls();

            if (mountedEngine && mountedEngine === nextEngine) {
                mountedEngine.onSessionUpdated(session);
            } else {
                mountedEngine?.unmount?.();
                mountedEngine = nextEngine;
                mountedEngine.mount(viewport, session, api);
            }
            resetHistoryFromSession(session);
            setStatus('');
            renderHeaderControls();
            syncExternalLockState({ allowAutoReload: false });
            emitEditorStateChanged();
        } catch (err) {
            if (err?.name === 'AbortError' || gen !== sessionLoadGen) return;
            if (silentOnMissing) {
                setStatus('');
                emitEditorStateChanged();
                return;
            }
            setStatus(err.message || 'Could not open editor', true);
            showDrawer();
        } finally {
            if (sessionLoadController === ac) {
                sessionLoadController = null;
            }
            updateToggleButton();
        }
    }

    async function openItem(itemId, { targetId = null, ephemeral = false, entry = null, silentOnMissing = false } = {}) {
        if (!itemId) return;
        const params = new URLSearchParams();
        if (targetId) params.set('target_id', targetId);
        if (ephemeral) params.set('ephemeral', 'true');
        const qs = params.toString() ? `?${params.toString()}` : '';
        await loadAndMountSession(`/editor/sessions/${encodeURIComponent(itemId)}${qs}`, entry, { silentOnMissing });
    }

    async function openForEntry(entry, { ephemeral = false } = {}) {
        const itemId = resolveEntryItemId(entry);
        if (!itemId) return false;
        const nextSameItem = currentSession
            && Number(currentSession.root_item_id) === Number(itemId)
            && Boolean(ephemeral) === (currentSession.persistence === 'ephemeral');
        if (!nextSameItem && opened && !confirmDiscardIfDirty()) {
            return false;
        }
        // Stop library preview audio cleanly without interfering with an already-mounted editor driver
        window.gaiaAudioPreview?.stop?.();
        let targetId = null;
        if (entry?.kind === 'content' && entry.content?.child_id) {
            targetId = `item:${entry.content.child_id}`;
        }
        await openItem(itemId, { targetId, ephemeral, entry });
        return true;
    }

    async function requestTarget(entry) {
        if (!opened) return false;
        return openForEntry(entry);
    }

    async function reloadCurrentSession() {
        if (!currentSession) return;
        await openItem(currentSession.root_item_id, {
            targetId: currentSession.current_target?.id || null,
            ephemeral: currentSession.persistence === 'ephemeral',
            entry: currentEntry,
        });
    }

    async function saveCurrentProjectSession() {
        if (isExternallyLocked) {
            setStatus('Locked — open in SIN Editor', true);
            return;
        }
        if (!currentSession?.can_save || !currentSession?.project_id || !mountedEngine) return;
        const payload = mountedEngine.getSavePayload?.();
        if (!payload) return;
        try {
            if (saveBtn) saveBtn.disabled = true;
            setStatus('Saving project session…');
            const bodyPayload = {
                ...payload,
                history: {
                    last_edited_at: historyMeta.last_edited_at,
                    edit_count_total: historyMeta.edit_count_total,
                    edits_since_last_save: editsSinceLastSave,
                    recent_edits: historyMeta.recent_edits.slice(-50),
                },
            };
            const res = await fetch(`/projects/${currentSession.project_id}/editor-session`, {
                method: 'PUT',
                headers: {
                    'Content-Type': 'application/json',
                    'X-Gaia-Editor-Origin': 'gaia-drawer',
                },
                body: JSON.stringify(bodyPayload),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || 'Could not save session');
            if (data.history) {
                historyMeta = normalizeHistoryMeta(data.history);
            }
            editsSinceLastSave = 0;
            mountedEngine.clearDirty?.();
            setDirty(false);
            setStatus('Saved project session.');
        } catch (err) {
            setStatus(err.message || 'Save failed', true);
        } finally {
            if (saveBtn) saveBtn.disabled = isExternallyLocked || !currentSession?.can_save;
        }
    }

    function openSaveAsProjectDialog() {
        if (!currentSession || !window.gaiaAppBridge?.openProjectDialog) return;
        const rootId = Number(currentSession.root_item_id);
        const sourceEntry = currentEntry && Number(resolveEntryItemId(currentEntry)) === rootId
            ? currentEntry
            : {
                kind: 'asset',
                id: `item:${rootId}`,
                type: currentSession.root_type || 'audio',
                title: currentSession.title || `Item #${rootId}`,
                item: {
                    id: rootId,
                    type: currentSession.root_type || 'audio',
                    title: currentSession.title || `Item #${rootId}`,
                    absolute_path: '',
                },
            };

        const initData = mountedEngine?.getProjectInitData?.()
            || mountedEngine?.getSavePayload?.()?.data
            || {};

        const targetKind = currentSession.project_kind || 'audio';
        window.gaiaAppBridge.openProjectDialog({
            sources: [sourceEntry],
            projectKind: targetKind,
            editorEngine: targetKind === 'video' ? 'simple_media' : 'sin',
            defaultName: currentSession.title || '',
            title: 'Save as Project',
            moveSources: ['multitrack', 'zoom_h4'].includes(currentSession.root_type),
            initialSession: {
                engine: 'simple_media',
                data: initData,
            },
            onCreated: createdProject => {
                if (createdProject?.id) {
                    dirty = false;
                    void openItem(createdProject.id);
                }
            },
        });
    }

    // Bind host header listeners
    targetSelect?.addEventListener('change', () => {
        const nextId = targetSelect.value;
        mountedEngine?.handleTargetSelect?.(nextId);
        if (currentSession?.current_target) {
            const nextDesc = (currentSession.targets || []).find(t => t.id === nextId);
            if (nextDesc) currentSession.current_target = nextDesc;
        }
        emitEditorStateChanged();
    });

    checkpointSelect?.addEventListener('change', () => {
        const cid = checkpointSelect.value;
        const hasVal = Boolean(cid);
        if (checkpointRestoreBtn) checkpointRestoreBtn.disabled = !hasVal;
        if (checkpointDeleteBtn) checkpointDeleteBtn.disabled = !hasVal;
        if (hasVal) {
            const cp = (currentSession?.checkpoints || []).find(c => c.id === cid);
            const label = cp?.label || cid;
            setStatus(`Backup "${label}" selected — click Restore to replace the active project.`);
        } else {
            setStatus('');
        }
    });

    checkpointSaveBtn?.addEventListener('click', async () => {
        if (isExternallyLocked) return;
        const pid = currentSession?.project_id;
        if (!pid) return;
        if (dirty) {
            await saveCurrentProjectSession();
        }
        const nextNum = (currentSession.checkpoints?.length || 0) + 1;
        const label = window.prompt('Checkpoint label:', `Checkpoint ${nextNum}`);
        if (label === null) return;
        try {
            setStatus('Saving checkpoint…');
            const res = await fetch(`/projects/${pid}/checkpoints`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ label: label.trim() || null }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || 'Could not save checkpoint');
            currentSession.checkpoints = [...(currentSession.checkpoints || []), data.checkpoint];
            if (checkpointSelect) checkpointSelect.value = '';
            renderCheckpoints(currentSession.checkpoints);
            setStatus(`Saved backup checkpoint "${data.checkpoint?.label || 'Checkpoint'}".`);
        } catch (err) {
            setStatus(err.message || 'Checkpoint failed', true);
        }
    });

    checkpointRestoreBtn?.addEventListener('click', async () => {
        if (isExternallyLocked) return;
        const pid = currentSession?.project_id;
        const cid = checkpointSelect?.value;
        if (!pid || !cid) return;
        const cp = (currentSession?.checkpoints || []).find(c => c.id === cid);
        const label = cp?.label || cid;
        if (!window.confirm(`Replace the active project graph with backup "${label}"? Unsaved changes will be lost, while the backup itself remains saved.`)) return;
        try {
            setStatus('Restoring checkpoint…');
            const res = await fetch(`/projects/${pid}/checkpoints/${encodeURIComponent(cid)}/restore`, {
                method: 'POST',
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || 'Could not restore checkpoint');
            dirty = false;
            if (checkpointSelect) checkpointSelect.value = '';
            await reloadCurrentSession();
            setStatus(`Restored "${label}" as the active project.`);
        } catch (err) {
            setStatus(err.message || 'Restore failed', true);
        }
    });

    checkpointDeleteBtn?.addEventListener('click', async () => {
        if (isExternallyLocked) return;
        const pid = currentSession?.project_id;
        const cid = checkpointSelect?.value;
        if (!pid || !cid) return;
        try {
            const res = await fetch(`/projects/${pid}/checkpoints/${encodeURIComponent(cid)}`, {
                method: 'DELETE',
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || 'Could not delete checkpoint');
            currentSession.checkpoints = data.checkpoints || [];
            renderCheckpoints(currentSession.checkpoints);
            setStatus('Deleted checkpoint.');
        } catch (err) {
            setStatus(err.message || 'Delete failed', true);
        }
    });

    saveBtn?.addEventListener('click', () => {
        void saveCurrentProjectSession();
    });

    saveAsProjectBtn?.addEventListener('click', () => {
        openSaveAsProjectDialog();
    });

    closeBtn?.addEventListener('click', () => {
        close();
    });

    toggleBtn?.addEventListener('click', () => {
        if (opened) {
            close();
            return;
        }
        const sel = getActiveSelectedEntry();
        if (isEntryOpenable(sel)) {
            void openForEntry(sel);
        }
    });

    window.addEventListener('gaia:selection', event => {
        selectedLibraryEntry = event.detail?.entry || null;
        updateToggleButton();
    });

    historyBadgeBtn?.addEventListener('click', event => {
        event.stopPropagation();
        if (historyOpen) {
            closeHistoryPopover();
        } else {
            historyOpen = true;
            historyBadgeBtn.setAttribute('aria-expanded', 'true');
            historyBadgeBtn.classList.add('is-open');
            renderHistoryPopover();
        }
    });

    document.addEventListener('pointerdown', event => {
        if (!historyOpen) return;
        const t = event.target;
        if (historyBadgeBtn?.contains(t) || historyPopoverEl?.contains(t)) return;
        closeHistoryPopover();
    });

    document.addEventListener('pointerup', () => {
        lastCoalesceAt = 0;
    }, true);

    window.addEventListener('keydown', event => {
        if (event.key === 'Escape' && historyOpen) {
            closeHistoryPopover();
            return;
        }
        if (!opened || isExternallyLocked) return;
        const activeEl = document.activeElement;
        if (activeEl && (activeEl.tagName === 'INPUT' || activeEl.tagName === 'TEXTAREA' || activeEl.isContentEditable)) {
            return;
        }
        if ((event.metaKey || event.ctrlKey) && !event.altKey) {
            const k = event.key.toLowerCase();
            if (k === 'z' && !event.shiftKey) {
                if (performUndo()) {
                    event.preventDefault();
                    event.stopPropagation();
                }
            } else if ((k === 'z' && event.shiftKey) || (k === 'y' && !event.shiftKey && event.ctrlKey)) {
                if (performRedo()) {
                    event.preventDefault();
                    event.stopPropagation();
                }
            }
        }
    }, true);

    const api = {
        registerEngine(engineInstance) {
            if (engineInstance?.id) {
                engines.set(engineInstance.id, engineInstance);
            }
        },
        openItem,
        openForEntry,
        requestTarget,
        reloadCurrentSession,
        refresh() {
            if (opened && currentSession) {
                void reloadCurrentSession();
            }
        },
        close,
        isOpen: () => opened,
        isExternallyLocked: () => isExternallyLocked,
        isProjectExternallyLocked: (pid) => externalLocks.has(Number(pid)),
        getCurrentSession: () => currentSession,
        getRestorableEditorState,
        setStatus,
        setTrackInfo,
        setDirty,
        recordEdit: recordDrawerEdit,
        undo: performUndo,
        redo: performRedo,
        save: saveCurrentProjectSession,
        openExportModal(options) {
            exportModal?.openExportModal?.(options);
        },
    };

    window.gaiaEditorHost = api;
    window.gaiaMediaEditor = {
        openForEntry,
        requestTarget,
        refresh: () => api.refresh(),
    };

    connectLockEvents();
    updateToggleButton();
    return api;
}
