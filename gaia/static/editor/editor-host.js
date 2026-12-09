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

    function setDirty(isDirty) {
        dirty = Boolean(isDirty);
        if (saveBtn) {
            saveBtn.textContent = dirty ? '● Save' : 'Save';
        }
        renderModePill();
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
            const res = await fetch(`/projects/${currentSession.project_id}/editor-session`, {
                method: 'PUT',
                headers: {
                    'Content-Type': 'application/json',
                    'X-Gaia-Editor-Origin': 'gaia-drawer',
                },
                body: JSON.stringify(payload),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || 'Could not save session');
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
