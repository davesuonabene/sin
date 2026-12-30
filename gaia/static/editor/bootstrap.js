import { fetchRegistry } from './engine-registry.js';
import { createTransportController } from './transport.js?v=9';
import { createExportModal } from './export-modal.js?v=3';
import { createEditorHost } from './editor-host.js?v=4';
import { SinEngine } from './engines/sin-engine.js?v=10';
import { SimpleMediaEngine } from './engines/simple-media-engine.js?v=12';
import {
    enhanceSelect,
    enhanceAllSelects,
    enhanceRangeSlider,
    WaveformScrubCanvas,
    formatTransportTime,
    ICONS,
    renderIcon,
} from '/packages/ui/src/index.js?v=2';

window.sinUI = {
    enhanceSelect,
    enhanceAllSelects,
    enhanceRangeSlider,
    WaveformScrubCanvas,
    formatTransportTime,
    ICONS,
    renderIcon,
};

function enhanceStaticSelects() {
    document
        .querySelectorAll('select:not(.file-version-selector):not(.reference-version-selector)')
        .forEach((select) => {
            if (select instanceof HTMLSelectElement) {
                enhanceSelect(select);
            }
        });
}

function initGaiaEditor() {
    if (window.__gaiaEditorBootstrapped) return;
    window.__gaiaEditorBootstrapped = true;

    const transport = createTransportController();
    const exportModal = createExportModal();
    const host = createEditorHost({ exportModal, transport });

    host.registerEngine(new SinEngine());
    host.registerEngine(new SimpleMediaEngine());

    enhanceStaticSelects();
    void fetchRegistry();
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initGaiaEditor, { once: true });
} else {
    initGaiaEditor();
}
