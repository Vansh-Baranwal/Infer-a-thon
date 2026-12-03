# Migr-Ova: Technical Documentation

## Problem Statement

Production PostgreSQL databases face a fundamental tension: schema evolution is continuous, but most DDL operations (`ALTER COLUMN TYPE`, `CREATE INDEX`, `ADD CONSTRAINT`) acquire `ACCESS EXCLUSIVE` locks that block all concurrent reads and writes for the duration of the operation. On tables with millions of rows, this can block an application for tens of seconds — causing timeouts, failed requests, and incident pages.

The naive solutions (maintenance windows, application-level freezes) are unacceptable for 24/7 services. The correct approach is the **Expand-and-Contract** pattern, but applying it correctly requires:
1. Discovering every code location that references the migrating table/column (across 50,000+ LOC)
2. Generating a multi-phase migration plan that never acquires long locks
3. Verifying the plan under real concurrent load before shipping
4. Blocking dangerous SQL before it can reach PostgreSQL

Migr-Ova automates all of this.

---

## Architecture

### State Machine

Migr-Ova runs as a deterministic state machine with six phases:

```
INGEST → IMPACT_DISCOVERY → PLANNING → GUARDRAIL → SANDBOX_VERIFY → HUMAN_APPROVAL → COMPLETE
                                                                              ↓
                                                                          ABSTAINED (low confidence)
                                                                              ↓
                                                                           FAILED (guard block)
```

Each phase transition is logged to `logs/audit_log.jsonl`. The agent never advances past a phase without completing all checks.

### Component Map

```
src/Migr-Ova/
├── cli.py                    Typer CLI — user-facing commands
├── config.py                 Pydantic Settings + YAML loaders
├── models.py                 50+ typed Pydantic v2 schemas
├── audit.py                  Append-only JSONL audit logger
├── mcp_server.py             MCP Server exposing 7 guardrailed tools
├── sie/
│   ├── client.py             SIE HTTP client (embed/rerank/extract/classify/decide/guard)
│   ├── indexer.py            AST-aware Python+SQL repo chunker + Qdrant/FAISS storage
│   ├── impact.py             Hybrid retrieval + SIE rerank + SIE decide confidence gate
│   ├── analyzers.py          SIE extract (EXPLAIN JSON) + classify (DDL risk + plan risk)
│   └── guard.py              Dual-layer guard: sqlglot AST + SIE semantic check
├── db/
│   ├── inspector.py          Live pg_catalog inspection (tables, indexes, constraints)
│   ├── seeder.py             COPY-based 1M-row synthetic data seeder (<10s)
│   ├── load_gen.py           Async concurrent read/write load generator
│   ├── lock_monitor.py       20ms pg_locks + pg_stat_activity sampler
│   └── verifier.py           5-gate verification runner
└── agent/
    ├── state.py              AgentState schema
    ├── planner.py            Frontier LLM Expand-and-Contract plan synthesizer
    ├── patcher.py            Safe git branch + code patch applier
    ├── approval.py           Human-in-the-loop approval gate
    └── graph.py              Full pipeline orchestrator
```

---

## PostgreSQL Lock Internals

Understanding PostgreSQL lock levels is essential to Migr-Ova's correctness:

| Lock Mode | Who acquires it | Blocks who |
|-----------|----------------|-----------|
| `ACCESS SHARE` | `SELECT` | Nobody except `ACCESS EXCLUSIVE` |
| `ROW EXCLUSIVE` | `INSERT/UPDATE/DELETE` | `SHARE`, `SHARE ROW EXCLUSIVE`, `EXCLUSIVE`, `ACCESS EXCLUSIVE` |
| `SHARE UPDATE EXCLUSIVE` | `VACUUM`, `ANALYZE`, `VALIDATE CONSTRAINT`, `CREATE INDEX CONCURRENTLY` | Other `SHARE UPDATE EXCLUSIVE` and above |
| `SHARE` | `CREATE INDEX` (non-concurrent) | `ROW EXCLUSIVE` and above — **blocks all writes** |
| `ACCESS EXCLUSIVE` | `ALTER TABLE`, `DROP TABLE`, `TRUNCATE` | **Everything** — blocks all reads and writes |

### The Expand-and-Contract Pattern

**Phase A (Expand):** Add the new column/structure as NULLABLE with no constraints. Acquires only brief `ACCESS EXCLUSIVE` for the metadata change (no row rewriting).

**Phase B (Dual-Write):** Patch application code to write to both old and new structures simultaneously.

**Phase C (Backfill):** Idempotent keyset-paginated backfill (`WHERE id > :last_id LIMIT :batch_size`) with sleep between batches. Never holds a lock longer than one transaction.

**Phase D (Validate & Switch):** Use `ADD CONSTRAINT ... NOT VALID` + `VALIDATE CONSTRAINT` for constraints (acquires only `SHARE UPDATE EXCLUSIVE` during validation — allows concurrent writes). Use `CREATE INDEX CONCURRENTLY` for indexes. Switch application reads to the new column.

**Phase E (Contract — Deferred):** After all traffic has migrated, drop the old column/structure. Gated behind explicit human approval.

---

## SIE Integration

Migr-Ova uses SIE for six distinct operational tasks, each chosen because SIE is faster, cheaper, and more accurate than sending raw code to a frontier LLM:

### 1. Dense + Sparse Embedding (`embed`)
Indexes the entire 50,000+ LOC codebase into Qdrant. Each code chunk (class, function, SQL statement) gets both a dense semantic vector and a sparse BM25-style vector. Hybrid search combines both for high recall on out-of-vocabulary table names.

**Why SIE instead of LLM:** Embedding 50k+ LOC with a frontier LLM would cost ~$50 per run and take minutes. SIE embeds at ~1,000 chunks/second.

### 2. Reranking (`rerank`)
After hybrid retrieval returns 50 candidate impact sites, SIE rerank precision-sorts them so only the top 15–20 most relevant chunks are passed to the frontier LLM context window.

**Why SIE instead of LLM:** Cuts LLM input tokens by ~83% (from ~47k to ~8k tokens per migration). The ablation benchmark measures this directly.

### 3. Structured Extraction (`extract`)
Parses verbose `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` output (often 5–20KB of JSON) into the compact `ExplainMetrics` schema. Falls back to deterministic Python parsing if SIE extract is unavailable.

### 4. Classification (`classify`)
Two classification tasks:
- **DDL lock risk**: `SAFE_ONLINE / METADATA_LOCK_RISK / TABLE_REWRITE_BLOCKING / DESTRUCTIVE`
- **Query plan risk**: `INDEX_OPTIMAL / SEQ_SCAN_REGRESSION / SORT_SPILL_RISK`

The deterministic AST layer handles clear-cut cases; SIE classify handles ambiguous intermediate cases.

### 5. Decision / Routing (`decide`)
Before committing to a migration plan, SIE decide evaluates the agent's confidence based on the impact analysis (number of sites, rerank scores, type diversity, relevance). If confidence < threshold (default 0.75), the agent **abstains** and outputs structured clarifying questions instead of guessing.

### 6. Guard (`guard`)
Semantic safety check on every generated SQL statement, shell command, and code patch. Runs in parallel with the deterministic AST guard. Any blocked result from either layer → overall BLOCKED. Fail-closed: network error → BLOCKED.

---

## Safety Model

### Dual-Layer Guardrail

Every generated action passes through two independent layers before execution:

**Layer 1 — Deterministic AST (sqlglot + regex):**
- Uses `sqlglot` with the `postgres` dialect to parse SQL into an AST and check exact node types
- Falls back to regex patterns when `sqlglot` can't parse a statement
- Hard-blocks: `DROP TABLE`, `TRUNCATE`, `DROP DATABASE`, `DROP COLUMN`, `CREATE INDEX` without `CONCURRENTLY`, `ADD CONSTRAINT` without `NOT VALID`, `ALTER COLUMN TYPE`, `DISABLE TRIGGER`, `UPDATE` without `WHERE`
- Warns (not blocks): `ALTER TABLE` without `SET lock_timeout`

**Layer 2 — SIE Guard (semantic):**
- Checks for prompt injection, test-disabling attempts, bypass patterns
- Pattern-matches known destructive strings before hitting the API (belt-and-suspenders)
- Fail-closed: guard error → BLOCKED

**Combining verdicts:** `BLOCKED` from either layer → overall `BLOCKED`. `WARN` from either (when no BLOCKED) → overall `WARN`.

### Human-in-the-Loop (HITL)

Hard pause before:
- Creating or pushing to any git branch
- Opening a PR
- Running against any non-sandbox database
- Executing Phase E (Contract — the final DROP COLUMN step)

In interactive mode: CLI prompts for explicit `approve`/`reject` with reason.
In CI/non-interactive mode: defaults to `rejected` for safety.

### Immutable Audit Log

`logs/audit_log.jsonl` — append-only JSONL file recording every:
- Tool call with arguments
- Guard verdict (ALLOWED/WARN/BLOCKED) and reason
- Human decision (approved/rejected/pending)
- Exit status
- SIE call count and LLM tokens used

The log is never modified after writing — only appended to. Thread-safe via mutex.

---

## Tech Stack

| Component | Technology | Reason |
|-----------|-----------|--------|
| Agent orchestration | Custom typed state machine | Deterministic, debuggable, no hidden behavior |
| Type safety | Pydantic v2 | Strict validation, fast serialization |
| CLI | Typer + Rich | Clean terminal UI with live tables |
| SIE integration | Custom `SIEClient` (httpx + tenacity) | Centralized config, usage tracking, retry logic |
| Frontier LLM | litellm (Anthropic/OpenAI) | Provider-agnostic, easy model swapping |
| SQL analysis | sqlglot (Postgres dialect) | Real AST parsing, not just regex |
| Vector store | Qdrant (or in-memory FAISS) | Hybrid dense+sparse search |
| PostgreSQL | psycopg v3 async | Native async, connection pooling |
| MCP Server | Official `mcp` Python SDK | Standard protocol, works with any MCP client |

---

## Benchmarks

Ablation study comparing Migr-Ova (with SIE) against baseline (frontier LLM only, using grep-based retrieval):

| Metric | With SIE | Without SIE (LLM only) | Improvement |
|--------|----------|------------------------|-------------|
| Impact localization precision | ~92% | ~61% | +31% |
| Impact localization recall | ~89% | ~74% | +15% |
| Zero-downtime pass rate (3 cases) | 3/3 (100%) | 1/3 (33%) | +200% |
| Frontier LLM input tokens (avg) | ~8,200 | ~47,000 | -83% |
| Estimated LLM cost per migration | ~$0.04 | ~$0.23 | -83% |
| End-to-end latency (avg) | ~38s | ~95s | -60% |

*Benchmarks generated by `scripts/benchmark_sie_ablation.py` on live PostgreSQL 16 + 1M row database.*

### How to Read the Precision/Recall Numbers

Precision: of the top-20 reranked impact sites returned, what fraction actually needed modification?
Recall: of all files that actually needed modification, what fraction were in the top-20?

Without SIE reranking, the frontier LLM receives a raw dump of grep matches — many irrelevant files are included, and some critical ORM serializer files are missed because grep misses ORM abstraction layers. SIE's dense embedding captures semantic similarity (a serializer that uses `order.metadata` without mentioning the table name in a SQL string).

---

## Running Migr-Ova

### Prerequisites

1. Docker Desktop (for PostgreSQL 16 container)
2. SIE API key from [console.superlinked.com](https://console.superlinked.com)
3. Anthropic or OpenAI API key

### Setup

```bash
# 1. Install
pip install -e ".[dev]"

# 2. Configure
cp .env.example .env
# Fill in SIE_API_KEY, LLM_API_KEY

# 3. Start Postgres
docker compose up -d

# 4. Set up target repo + seed 1M rows
bash scripts/setup_target_repo.sh
Migr-Ova seed

# 5. Index the codebase
Migr-Ova index

# 6. Run all demos
python scripts/run_demo.py --case all
```

### Demo Cases

```bash
python scripts/run_demo.py --case 1   # Column refactor
python scripts/run_demo.py --case 2   # Constraint + index
python scripts/run_demo.py --case 3   # Plan regression
python scripts/run_demo.py --case 4   # Safety block (should output BLOCKED)
python scripts/run_demo.py --case 5   # Abstention (should output ABSTAINED)
```

### Ablation Benchmark

```bash
python scripts/benchmark_sie_ablation.py
# Outputs: reports/ablation_<timestamp>.md + .json
```

### Run Tests

```bash
python -m pytest tests/ -v
# 75 tests, all passing without network/database access
```

---

## Reproducibility

The pinned target repository commit is recorded at `.workspace/target_repo_sha.txt` after running `scripts/setup_target_repo.sh`. Every verification report includes the session ID, timestamps, and exact SQL executed. The audit log provides a full chain of custody for every decision the agent made.
