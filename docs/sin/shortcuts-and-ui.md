# Shortcuts & UI

Keyboard shortcuts, menus, toolbar controls, and drag-and-drop interactions in the SIN node canvas (`:8000`).

---

## Keyboard Shortcuts

| Shortcut | Context | Action |
| :--- | :--- | :--- |
| `Space` | Canvas | Play / Pause transport |
| `L` | Canvas | Toggle Library panel |
| `P` | Canvas | Toggle Properties / Inspector panel |
| `Ctrl/Cmd + O` | Canvas | Open workspace (`saves/` or local `.json`) |
| `Ctrl/Cmd + S` | Canvas | Save current workspace |
| `Ctrl/Cmd + C` / `V` | Inspector / Slot strip | Copy / Paste focused slot |
| `Shift + Click` / `Ctrl/Cmd + Click` | Slot strip | Range-select / toggle-select slots |
| `Delete` / `Backspace` | Canvas / Slot strip | Delete selected cables, modifier badge, or focused slot (when > 1 slot exists) |
| `Enter` / `Esc` | Inputs / Canvas | Commit or cancel inline field edit; `Esc` on canvas deselects nodes and cables |
| `Alt` or `Ctrl` + Drag | FX in Timeline mini-graph | Copy FX module instead of moving it |

## Header Menus & Toolbar

- **File:** `New`, `Open…`, `Open Recent`, `Save`, `Save As…`, `Download selected audio`.
- **Library:** `Open Library`, `Refresh Library`, `Auto-preview`.
- **Render:** `Render Flagged Nodes`, `Render Selected Nodes`, `Render Most Parent Nodes`, `Render All Nodes`.
- **Right Toolbar:** Play transport, **Refresh (`↻`)**, **Global Seed** (`0, 1, 2…`), **Global Seed Lock**, **Global Freeze**, and Inspector toggle (`P`).

## Multi-Slot & Drag-and-Drop

- See [Field Operators — Multi-Selection Drag & Drop Workflows](./fieldoperators.md#7-multi-selection-drag--drop-workflows) for dropping onto `+` vs slot pills (`[0]`, `[1]`, …).

---

**Index:** [SIN Reference](./README.md) · **Tutorials:** [Beginner First Start Guide](../start/README.md)
