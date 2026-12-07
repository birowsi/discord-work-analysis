# Discord Work Analysis (`dmwork`) `v0.2`

[한국어](README.md)

An evidence-grounded Discord analysis engine and NiceGUI Studio (`Discord Analysis Studio`) for consented 1:1 DMs and multi-author server chat exports (JSON/TXT). Every hypothesis is strictly linked to verified verbatim quotes and evidence IDs, defaulting to **판단 불가** (Inconclusive) when evidence is insufficient.

---

## Key Features

- **NiceGUI `Discord Analysis Studio`**: 6-tab workspace (Dashboard, Data, Run, Evidence, History, Settings) with dark mode and KO/EN toggle.
- **Multi-Source DM + Server JSON Merge**: Merges multiple DiscordChatExporter files chronologically with ID deduplication and per-channel context window filtering (`context_window`) around target statements.
- **Flexible Inference Goals**: Supports **Occupation & Work** (default) as well as **Skills/Major**, **Interests/Traits**, **Lifestyle**, and **Custom Free-Form Inference** (`--goal`, `--prompt`).
- **3-Stage Grounded Verification & Audit Log**:
  1. **Extract** — Overlapping `tiktoken` chunking with surrounding conversation context.
  2. **Refine & Review** — Exact offset/substring alignment, deduplication, hobby/joke filtering, and exclusion audit logging (`excluded.jsonl`).
  3. **Synthesize** — Evaluates ranked hypotheses citing verified evidence IDs only (`후보 제시` / `판단 불가`).
- **Checkpointing & Budget Guard**: SQLite (`checkpoint.db`) resume, `--synthesis-only` cache reuse, local `estimate`, `max_usd` cap enforcement, and `normal` / `batch` modes.
- **Local Privacy Controls**: Masks names, aliases, IDs, URLs, emails, Discord mentions, phone patterns, and custom `mask_terms` locally before sending; enforces `store=false` and explicit `--consent`.

---

## Quick Start

### 1. Setup (Python 3.11+)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Set `OPENAI_API_KEY` in `.env` (not required for the offline demo or browsing existing outputs in the UI).

### 2. Launch NiceGUI Studio

```powershell
.\.venv\Scripts\python.exe -m dmwork.studio
```

Create projects, merge multiple server/DM JSON exports, preview local masking, run custom inference goals, and explore verified & excluded evidence interactively.

### 3. Offline Demo & Tests

```powershell
.\.venv\Scripts\python.exe -m tests.demo
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## CLI Usage

```powershell
# 1) Inspect participants
.\.venv\Scripts\python.exe -m dmwork authors examples/sample.json

# 2) Estimate local tokens and USD cost
.\.venv\Scripts\python.exe -m dmwork estimate examples/sample.json --target 20002 --mode normal

# 3) Run occupation analysis (--consent required)
.\.venv\Scripts\python.exe -m dmwork analyze examples/sample.json --target 20002 --mode normal --consent --out output/my-dm

# 4) Run custom inference on merged server + DM JSON
.\.venv\Scripts\python.exe -m dmwork analyze merged.json --target "여울" --multi-author --goal custom --prompt "Infer tech stack and core interests" --consent --out output/my-custom
```

### Options

| Flag | Description |
| --- | --- |
| `--config <path>` | Path to TOML config (default: `config.toml`) |
| `--mode normal \| batch` | Standard Responses API or 24h Batch API |
| `--multi-author` | Allow merged/server exports with 3+ participants |
| `--goal` | Inference preset (`occupation`, `skills`, `interests`, `lifestyle`, `custom`) |
| `--prompt <text>` | Custom inference question or extra focus |
| `--out <dir>` | Output and checkpoint directory (default: `output`) |
| `--consent` | Required confirmation of participant consent (`analyze`) |
| `--synthesis-only` | Reuse completed extract/review cache for synthesis only |
| `--retry-uncertain` / `--retry-invalid` | Retry uncertain normal requests or invalid billed responses |
| `--confirm-unsubmitted <RUN_TAG>` | Re-submit a Batch confirmed unsubmitted in the dashboard |

---

## Outputs

| File | Description |
| --- | --- |
| `report.md` | Final Korean markdown report with evidence IDs and verbatim quotes |
| `analysis.json` | Structured verdict, candidates, rejected hypotheses, conflicts, and refinement stats |
| `evidence.jsonl` | Verified, deduplicated evidence records |
| `excluded.jsonl` | Audit log of items excluded during `refine` and `review` with reasons |
| `usage.json` | Token usage, estimated/settled USD cost, and job summary |
| `checkpoint.db` | SQLite state store for resume and cache reuse |

---

## Project Structure

```text
dmwork/
├── __main__.py   # CLI entrypoint with Rich progress UI
├── engine.py     # Event-driven async pipeline engine
├── studio.py     # NiceGUI Discord Analysis Studio (6 tabs)
├── projects.py   # Multi-project workspace and run artifact manager
├── merger.py     # Multi-file Discord JSON/TXT merger & server context filter
├── core.py       # Config, strict Pydantic schemas, goal-aware prompt builder
├── ingest.py     # Streaming JSON/TXT parsers, local PII masking, token chunking
├── analysis.py   # Quote verification, exclusion audit, citation checks, reporting
├── remote.py     # Async Responses / Batch API runner with backoff retries
└── store.py      # SQLite checkpointing, budget reservation/settlement, run lock
```

---

## Disclaimer & Safety

- Quote verification confirms only that the target authored those masked statements in the export—it does not independently verify employment or credentials.
- Obtain explicit consent before analyzing real conversations and add sensitive names or workplaces to `mask_terms`.
- Never commit `.env`, `output/`, or `projects/` to public repositories (excluded by `.gitignore`).
