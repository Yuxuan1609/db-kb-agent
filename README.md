# DB-KB Agent

> **Turn scattered SQL, DDL, maintenance scripts, and handover documents into a living, evidence-backed database knowledge map.**
>
> 把散落在 SQL、DDL、维护脚本与交接文档里的数据知识，沉淀为以业务域为入口、以四态溯源为底座的可查、可信、可维护的知识地图。

[![Project Website](https://img.shields.io/badge/Website-GitHub%20Pages-0f766e?style=flat-square)](https://yuxuan1609.github.io/db-kb-agent/)
[![Pipeline Deep Dive](https://img.shields.io/badge/Docs-Pipeline%20Deep%20Dive-0284c7?style=flat-square)](https://yuxuan1609.github.io/db-kb-agent/pipeline.html)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square)](docs/DEPENDENCIES.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981?style=flat-square)](LICENSE)

---

## Live Showcase & Architecture Guide

- **Interactive Product Page (ZH / EN)**: [https://yuxuan1609.github.io/db-kb-agent/](https://yuxuan1609.github.io/db-kb-agent/) — includes an interactive synthetic warehouse dispatch map (`ops.daily_dispatch`) with clickable lineage, `v1 → v2` script impact switching, and line-level citation highlighting.
- **Pipeline Deep Dive**: [https://yuxuan1609.github.io/db-kb-agent/pipeline.html](https://yuxuan1609.github.io/db-kb-agent/pipeline.html) — explains the 7-stage build & incremental append pipeline, **Physical Tables vs Logical Entities** merging, and **First-Class `temp_pipeline` Node** folding.

---

## Why DB-KB Agent?

1. **Evidence-First & Four-State Provenance**
   - Every conclusion is explicitly tagged as **`[Fact | Source]`**, **`[Inferred | Source]`**, **`[Pending #QID]`**, or **`[Human Confirmed | Locked]`** with SHA-256 content-addressed source versions and line/cell locators.
   - When materials omit information (e.g., timezone or scheduling cutoffs) or contradict each other (e.g., handover spec vs SQL filter), unknowns stay visibly open instead of being guessed.
2. **Offline-First & Zero Production Database Access**
   - Ingests offline SQL, DDL, scripts, documents, and spreadsheets strictly read-only. Scripts remain marked `unexecuted`; no production credentials or live connections are required.
3. **Minimal Optional Agent Host + Embeddable Plugins**
   - Ships with a lightweight single-layer `L1` coordinator + managed concurrent `custom_subagent` runtime (`host/`) out of the box with no heavy local vector database.
   - The bundled runtime is **optional**: `db_kb` and `catalog_builder` tools, semantic projections, and HTTP routes can be **partially or fully embedded into third-party Agent frameworks** (e.g., Codex or custom enterprise orchestrators).
4. **Superior End-to-End Lineage vs Read-Only `grep` / Traditional RAG**
   - In data-generation and ETL workflows, preserving logical entities, directed cross-script lineage, and first-class `temp_pipeline` nodes delivers markedly clearer upstream/downstream and full processing-flow comprehension than read-only `grep` exploration or chunked RAG.
5. **Unified Workbench & Knowledge Topology Studio**
   - Pre-built React 19 + TypeScript WebUI served directly by FastAPI (no Node.js required to run): `/` three-column conversational workbench + `#/atlas` full-width knowledge topology studio reading the exact same `KBWorkspace` memory projection.

---

## Repository Structure

Components are organized cleanly by responsibility and assembled into a self-contained runnable directory via `tools/assemble.py`:

| Directory | Purpose |
| --- | --- |
| `host/` | Lightweight `L1` agent host, session tree, task runner, tool registry, and FastAPI HTTP/SSE server |
| `backend/` | Built-in `db_kb` knowledge query/maintenance plugin and `catalog_builder` build/append plugin |
| `frontend/app/` | React 19 / TypeScript / Vite workbench & topology studio source code |
| `frontend/static/` | Pre-built frontend bundle served directly by FastAPI (no Node.js needed to run) |
| `demos/` | Two 100% synthetic v0.2 demo catalogs: `dispatch` (`demo_dispatch_v2`, with raw materials) & `settlement` (`demo_settlement_v2`) |
| `configuration/` | Credential-free `config.example.yaml`, `.env.example`, and `pyproject.toml` templates |
| `tools/` | `assemble.py`, `verify_runtime.py`, `start.py`, and `run_tests.py` lifecycle helpers |
| `site/` | Bilingual promotional GitHub Pages site (`index.html` + `pipeline.html`) |
| `docs/` | Detailed [Usage Guide](docs/USAGE.md), [Dependencies](docs/DEPENDENCIES.md), and [Component Boundaries](docs/DELIVERY.md) |
| `validation/` | Offline Python test suite (`validation/tests/`) and sanitized validation metadata |

---

## Quick Start

Requires **Python 3.11+** (verified on Python 3.13). Running the pre-built WebUI does **not** require Node.js.

### 1. Install & Assemble a Runnable Runtime

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\assemble.py --target .\runtime
Copy-Item configuration\.env.example runtime\.env
```

Edit `runtime/.env` and fill in your LLM API keys (`DEEPSEEK_API_KEY`, `CATALOG_GENERATION_API_KEY`). Model names and OpenAI-compatible endpoints can be customized in `runtime/config.yaml`.

### 2. Offline Self-Check & Launch WebUI

```powershell
# Read-only offline verification (0 LLM calls, 0 SQL executions)
.\.venv\Scripts\python.exe tools\verify_runtime.py --runtime .\runtime

# Launch WebUI Workbench & Topology Studio with the synthetic dispatch demo
.\.venv\Scripts\python.exe tools\start.py --runtime .\runtime --demo dispatch --port 8093
```

Open in your browser:
- `http://127.0.0.1:8093/` — Three-column conversational Agent Workbench
- `http://127.0.0.1:8093/#/atlas` — Full-width Knowledge Topology Studio

> **Inspect the UI without API keys**: Append `--dump` to `tools\start.py` to launch in prompt-dump dry-run mode without invoking any live LLM. Running `tools\start.py` without `--dump` requires `DEEPSEEK_API_KEY` in `runtime\.env` (and `CATALOG_GENERATION_API_KEY` for catalog generation).

Ask the main agent to “process one shard at a time” or “allow parallel workers.” To make either choice the default or tune the reading budget, use the [build settings sheet](docs/reference/CATALOG_SETTINGS.md). Partial PDF/Word reads are reported, and substantial coverage gaps pause publication for human approval. [Deployment instructions](docs/USAGE.md#受限部署与发布前核对)

### 3. Run the Offline Regression Test Suite

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe tools\run_tests.py --runtime .\runtime
```

All default regressions run offline with network calls blocked and zero live LLM calls.

---

## Documentation

- [Catalog build settings / 建库配置单](docs/reference/CATALOG_SETTINGS.md) — Shard size, single-agent mode, defaults, and a 256K example
- [Usage Guide (`docs/USAGE.md`)](docs/USAGE.md) — Configuration, demo switching, build/append prompts, and frontend dev workflow
- [Dependencies (`docs/DEPENDENCIES.md`)](docs/DEPENDENCIES.md) — Core, dev, and optional OCR / system-info dependencies
- [Component & Delivery Boundaries (`docs/DELIVERY.md`)](docs/DELIVERY.md) — Runtime layout, synthetic demo notes, and known limits

## License

Released under the [MIT License](LICENSE).
