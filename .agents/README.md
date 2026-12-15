# Agent Configuration & Knowledge Index

This directory holds rules, memory, skills, and historical notes for AI agents working on **SIN** and **GAIA**.

## Directory Map

| Path | Purpose | Status |
| :--- | :--- | :--- |
| [../AGENTS.md](../AGENTS.md) | Canonical project guidance (auto-loaded by agents) | Active |
| [rules/architecture-and-boundaries.md](./rules/architecture-and-boundaries.md) | Subsystem roles & boundaries (SIN / GAIA / ERMES) | Active (candidates for compaction with `AGENTS.md`) |
| [memory/sin-agent-workflow-guide.md](./memory/sin-agent-workflow-guide.md) | System overview, 4-command CLI, composition recipes, test tiers | Working memory |
| [memory/engine.md](./memory/engine.md) | Progressive RAM preview, `SINB` streaming, `GaplessAudioScheduler`, `EngineSyncManager`, HAL roadmap | Working memory |
| [memory/live-premix-vault-workflow.md](./memory/live-premix-vault-workflow.md) | Live multitrack pre-mix calibration targets & vault rollout status | Working memory |
| [skills/gaia-manager/SKILL.md](./skills/gaia-manager/SKILL.md) | Querying GAIA vaults/items/playlists and submitting metadata proposals | Skill |
| [skills/sin-editor/SKILL.md](./skills/sin-editor/SKILL.md) | Constructing, validating, converting, and rendering `sin-graph` patches | Skill |
| [skills/live-session-cropper/SKILL.md](./skills/live-session-cropper/SKILL.md) | Conservative song-boundary detection & snapshot cropping | Skill |
| [skills/live-premix/SKILL.md](./skills/live-premix/SKILL.md) | Closed-loop live multitrack Pre-Mix calibration (v4.1) | Skill |
| [archive/notifications.md](./archive/notifications.md) | Historical bug & resolution log (2026-10-08) | Archived |

## Project Documentation

User guides, beginner tutorials, and architecture specs live under [../docs/README.md](../docs/README.md):
- `docs/start/` — Beginner First Start Guide & starter patches
- `docs/gaia/` — GAIA library, vaults, projects, and playlists
- `docs/sin/` — SIN nodes, field operators, and UI shortcuts
- `docs/architecture/` — Technical architecture ([ARCHITECTURE.md](../docs/architecture/ARCHITECTURE.md)) and canonical schema ([GRAPH_SCHEMA.md](../docs/architecture/GRAPH_SCHEMA.md))
- `docs/archive/` — Historical design notes ([NODE_EDITOR_AGENT_NOTES.md](../docs/archive/NODE_EDITOR_AGENT_NOTES.md))
