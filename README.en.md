# Discord Work Analysis (`dmwork`) `v0.1`

[한국어](README.md)

A Python CLI that extracts, verifies, and synthesizes work-related statements from consented 1:1 Discord DM exports (JSON/TXT) into structured Korean reports. Every claim is grounded in verified verbatim quotes and evidence IDs; when evidence is insufficient, the conclusion defaults to **판단 불가** (Inconclusive).

> **Status: `v0.1` (CLI Engine)** — Ships the core verification pipeline (`dmwork`), SQLite checkpointing, and strict USD budget controls.

---

## Key Features

- **3-Stage Grounded Pipeline**:
  1. **Extract** — Streams messages into overlapping `tiktoken` chunks (default 12.5%) to capture work-related quotes with surrounding context.
  2. **Refine & Review** — Verifies exact substring/offset alignment against source messages, deduplicates spans, filters out hobbies/jokes/secondhand stories, and flags conflicting statements.
  3. **Synthesize** — Evaluates broad occupation hypotheses strictly citing verified evidence IDs (`후보 제시` / `판단 불가`).
- **Checkpointing & Resume**: Persists job states, intermediate responses, and Batch IDs in SQLite (`checkpoint.db`), enabling safe resume and `--synthesis-only` cache reuse.
- **Conservative Budget Guard**: Local token/USD estimation (`estimate`), pre-request worst-case cost reservation, `max_usd` cap enforcement, and `normal` / `batch` API modes.
- **Local Privacy Controls**: Masks author names, aliases, IDs, URLs, emails, Discord mentions, phone-like patterns, and custom `mask_terms` locally before sending; enforces `store=false` and explicit `--consent`.

---

## Quick Start

### 1. Setup (Python 3.11+)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Add your `OPENAI_API_KEY` to `.env` (not required for the offline demo).

### 2. Run Offline Demo

```powershell
.\.venv\Scripts\python.exe -m tests.demo
```

Runs the full pipeline end-to-end against bundled synthetic fixtures ([`examples/sample.json`](examples/sample.json)) and a mock HTTP transport, writing results to `output/offline-example/report.md`.

---

## CLI Usage

```powershell
# 1) Inspect participants and target IDs
.\.venv\Scripts\python.exe -m dmwork authors examples/sample.json

# 2) Estimate local token usage and USD cost
.\.venv\Scripts\python.exe -m dmwork estimate examples/sample.json --target 20002 --mode normal

# 3) Run analysis (--consent required)
.\.venv\Scripts\python.exe -m dmwork analyze examples/sample.json --target 20002 --mode normal --consent --out output/my-dm

# Batch mode
.\.venv\Scripts\python.exe -m dmwork analyze examples/sample.txt --target "여울" --mode batch --consent --out output/my-batch
```

### Options

| Flag | Description |
| --- | --- |
| `--config <path>` | Path to TOML config (default: `config.toml`) |
| `--mode normal \| batch` | Use standard Responses API or 24h Batch API |
| `--out <dir>` | Output and checkpoint directory (default: `output`) |
| `--consent` | Required confirmation of participant consent for analysis and API transfer |
| `--synthesis-only` | Reuse completed extract/review cache and re-run synthesis only |
| `--retry-uncertain` | Retry normal requests left uncertain after connection loss |
| `--retry-invalid` | Retry billed requests rejected, truncated, or failing schema validation |
| `--confirm-unsubmitted <RUN_TAG>` | Re-submit a Batch confirmed unsubmitted in the OpenAI dashboard |

---

## Configuration (`config.toml`)

Configure models, reasoning `effort`, chunking budgets, concurrency, pricing rates, `max_usd` cap, `mask_terms`, and `txt_time_format` in `config.toml`.

```toml
chunk_tokens = 6000
overlap = 0.125
synthesis_tokens = 32000
max_usd = 15.00
mask_terms = []
```

---

## Outputs

| File | Description |
| --- | --- |
| `report.md` | Final Korean markdown report with evidence IDs and verbatim quotes |
| `analysis.json` | Structured verdict, candidates, rejected hypotheses, conflicts, and refinement stats |
| `evidence.jsonl` | Verified, deduplicated evidence records (one JSON object per line) |
| `usage.json` | Token counts, estimated/settled USD cost, reservations, and job state summary |
| `checkpoint.db` | SQLite state store for resume and cache reuse |

---

## Project Structure

```text
dmwork/
├── __main__.py   # CLI entrypoint, pipeline orchestration, estimation & resume flags
├── core.py       # Config loader, strict Pydantic schemas, system prompts
├── ingest.py     # Streaming JSON/TXT parsers, local PII masking, token chunking
├── analysis.py   # Quote verification, deduplication, citation checks, report rendering
├── remote.py     # Async Responses / Batch API runner with backoff retries
└── store.py      # SQLite checkpointing, budget reservation/settlement, run lock
```

---

## Disclaimer & Safety

- Quote verification confirms only that the target authored those masked statements in the export—it does not independently verify employment or credentials.
- Always obtain explicit consent before analyzing real conversations and add sensitive names or workplaces to `mask_terms`.
- Never commit `.env` or `output/` directories to public repositories (excluded by `.gitignore`).
