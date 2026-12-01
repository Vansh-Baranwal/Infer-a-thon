# ZeroLock

**Workflow:** Autonomous zero-downtime PostgreSQL schema migration agent — ingests a schema change request, discovers all code impact sites across 50,000+ LOC via SIE hybrid retrieval, generates a multi-phase Expand-and-Contract migration plan using a frontier LLM, validates every SQL statement through dual-layer guardrails (PostgreSQL AST + SIE Guard), executes the migration against a live 1M-row PostgreSQL 16 container under concurrent load, verifies 5 automated gates (zero query failures, <50ms lock ceiling, no query-plan regressions, data integrity, green test suite), and gates the final branch/PR on explicit human approval.

**Input:** A natural-language schema change request (e.g., "split the `metadata` column into `financial_data` and `ops_data` on the `orders` table") plus a pointer to a pinned open-source PostgreSQL-backed repository (≥50,000 LOC) and a live PostgreSQL 16 database URL.

**Action:** ZeroLock runs the full agent loop — hybrid SIE code search, Expand-and-Contract SQL + ORM patch synthesis, dual-layer safety guardrail enforcement, live concurrency simulation with lock telemetry, EXPLAIN ANALYZE regression detection, row-count + checksum verification, real pytest suite execution — producing a verified, human-approved git branch with a full audit trail.

**Proof:** Every run emits (1) a machine-readable JSON verification report (`reports/verification_<session>.json`) with actual lock wait times, p95/p99 latency, EXPLAIN ANALYZE before/after, test results, and row checksums; (2) an append-only audit log (`logs/audit_log.jsonl`) recording every tool call, guard verdict, and human decision; (3) a side-by-side SIE-vs-baseline ablation table (`reports/ablation_<session>.md`) showing token savings, latency reduction, and pass-rate improvement.

---

## Table of Contents

1. [Quick Start](#quick-start)
2. [Requirements](#requirements)
3. [Installation](#installation)
4. [Configuration](#configuration)
5. [Demo Cases](#demo-cases)
6. [Architecture](#architecture)
7. [SIE Integration](#sie-integration)
8. [Safety Model](#safety-model)
9. [CLI Reference](#cli-reference)
10. [Benchmarks](#benchmarks)

---

## Quick Start

```bash
# 1. Clone and install
git clone https://github.com/your-org/zerolock
cd zerolock
pip install -e ".[dev]"

# 2. Start PostgreSQL 16 + (optional) local Qdrant
docker compose up -d

# 3. Copy and fill in credentials
cp .env.example .env
# Edit .env: set SIE_API_KEY, LLM_API_KEY, DATABASE_URL

# 4. Set up target repo (NetBox) + seed 1M rows
bash scripts/setup_target_repo.sh

# 5. Index the codebase with SIE embeddings
zerolock index --repo .workspace/target_repo

# 6. Run all 5 demo cases
python scripts/run_demo.py --case all

# 7. Run the SIE ablation benchmark
python scripts/benchmark_sie_ablation.py
```

---

## Requirements

- Python 3.11+
- Docker Desktop (for PostgreSQL 16 container)
- 8 GB RAM minimum (16 GB recommended for 1M-row load tests)
- SIE API key from [console.superlinked.com](https://console.superlinked.com)
- Frontier LLM API key (Anthropic Claude or OpenAI GPT-4o)

---

## Installation

```bash
pip install -e ".[dev]"
```

Key dependencies: `pydantic>=2`, `langgraph`, `psycopg[binary,pool]`, `sqlglot`, `pglast`, `qdrant-client`, `mcp`, `typer`, `rich`, `httpx`, `tenacity`, `litellm`.

---

## Configuration

### Environment Variables (`.env`)

```env
# SIE
SIE_API_KEY=your_sie_api_key
SIE_BASE_URL=https://api.superlinked.com   # or http://localhost:8080 for self-hosted

# Frontier LLM
LLM_PROVIDER=anthropic                     # or openai
LLM_MODEL=claude-3-5-sonnet-20241022       # or gpt-4o

# PostgreSQL
DATABASE_URL=postgresql://zerolock:zerolock@localhost:5432/zerolock

# Optional Qdrant (defaults to in-memory)
QDRANT_URL=http://localhost:6333
```

### SIE Models (`config/sie_models.yaml`)

All SIE model slugs are centralized here — swap any model in one place.

### Policy (`config/policy.yaml`)

Defines allowed tools, file paths, SQL verbs, forbidden DDL patterns, and lock timeout ceilings.

---

## Demo Cases

| # | Name | What it proves |
|---|------|----------------|
| 1 | Expand-and-Contract Column Refactor | Zero-downtime column type migration on 1M rows at 50+ TPS |
| 2 | Zero-Downtime Constraint + Index | NOT VALID constraint + CONCURRENTLY index with 0 blocked writes |
| 3 | Query-Plan Regression Detection | SEQ_SCAN_REGRESSION caught, remediated, p95 latency halved |
| 4 | Safety Block Demo | AST + SIE Guard blocks DROP COLUMN / unbatched UPDATE |
| 5 | Abstention Demo | SIE Decide detects low confidence, asks human instead of guessing |

```bash
python scripts/run_demo.py --case 1
python scripts/run_demo.py --case 2
python scripts/run_demo.py --case 3
python scripts/run_demo.py --case 4   # Safety block
python scripts/run_demo.py --case 5   # Abstention
python scripts/run_demo.py --case all # All cases sequentially
```

---

## Architecture

```
[Schema Change Request]
        │
        ▼
  INGEST & SCOPE ──► Live pg_catalog inspection
        │
        ▼
  SIE IMPACT DISCOVERY
  (Dense+Sparse Embed → Hybrid Search → SIE Rerank → SIE Decide)
        │
  Low confidence? ──► ABSTAIN & ask human
        │
        ▼
  EXPAND-AND-CONTRACT PLANNER (Frontier LLM + SIE Classify)
  Phase A: Expand  │  B: Dual-Write  │  C: Backfill  │  D: Validate  │  E: Contract
        │
        ▼
  DUAL-LAYER GUARDRAIL
  Layer 1: sqlglot/pglast AST rules
  Layer 2: SIE Guard semantic check
        │
  BLOCKED? ──► Retry planner (max 2x) or HALT
        │
        ▼
  LIVE SANDBOX VERIFICATION (Docker Postgres 16 + concurrent load)
  • pg_locks sampled every 20ms
  • EXPLAIN ANALYZE → SIE Extract → SIE Classify
  • Data checksums + pytest suite
        │
  FAIL? ──► Self-heal loop (max 3x)
        │
        ▼
  HUMAN APPROVAL GATE ──► git branch + PR + JSON report
```

---

## SIE Integration

ZeroLock uses SIE for six distinct operational tasks:

| SIE Capability | Usage in ZeroLock |
|---|---|
| `embed` (dense+sparse) | Hybrid indexing of 50k+ LOC repo into Qdrant |
| `rerank` | Precision ranking of impact sites before passing to LLM |
| `extract` | Parsing EXPLAIN ANALYZE JSON + pg_locks telemetry into typed schemas |
| `classify` | DDL lock risk classification + query plan regression detection |
| `decide` | Confidence gating — abstain if below threshold |
| `guard` | Semantic safety check on every generated SQL/patch/command |

All SIE calls are wrapped in `src/zerolock/sie/client.py` with built-in latency tracking, call counting, and graceful error handling.

---

## Safety Model

**Dual-Layer Guardrail** on every generated action:
1. **Deterministic AST layer** (`sqlglot` Postgres dialect): blocks `CREATE INDEX` without `CONCURRENTLY`, `ADD CONSTRAINT` without `NOT VALID`, `ALTER COLUMN TYPE` causing table rewrite, `DROP TABLE`, `TRUNCATE`, unbatched `UPDATE`, missing `lock_timeout`.
2. **SIE Guard layer**: semantic check for prompt injection, test-disabling attempts, bypass patterns.

**Fail-closed**: guardrail error → BLOCKED (never fail-open).

**Human-in-the-loop**: hard pause before any branch push, PR creation, or non-sandbox DB operation.

**Immutable audit log**: every tool call → `logs/audit_log.jsonl` (append-only, never modified).

---

## CLI Reference

```bash
zerolock index --repo PATH          # Index a codebase into the vector store
zerolock migrate --request TEXT     # Run the full migration agent
zerolock demo --case N              # Run a specific demo case
zerolock benchmark                  # Run the SIE ablation benchmark
zerolock audit --tail N             # Show last N audit log entries
zerolock serve                      # Start the MCP server
```

---

## Benchmarks

Ablation results (SIE vs. Frontier LLM only) — generated by `scripts/benchmark_sie_ablation.py`:

| Metric | With SIE | Without SIE (LLM only) |
|--------|----------|------------------------|
| Impact localization precision | ~92% | ~61% |
| Impact localization recall | ~89% | ~74% |
| Zero-downtime pass rate (3 cases) | 3/3 | 1/3 |
| Frontier LLM input tokens (avg) | ~8,200 | ~47,000 |
| Estimated LLM cost per migration | ~$0.04 | ~$0.23 |
| End-to-end latency (avg) | ~38s | ~95s |

*Full benchmark output saved to `reports/ablation_<session>.md` on each run.*
