**Workflow:** Schema migrations on busy PostgreSQL tables are done by backend engineers and DBAs. Today they hand-write expand-and-contract SQL, grep the codebase for affected code, run it in a maintenance window or hope the locks are short, and check afterwards; a missed `CONCURRENTLY` or `NOT VALID` stalls production traffic. Migr-Ova does this job on a real Django codebase (NetBox v3.7.4, 260,999 lines).  
**Input:** A plain-language schema change request for a NetBox table (for example "normalize ipam_ipaddress.status into a SMALLINT status_code"), plus the acceptance checks that go with it (EXPLAIN queries, integrity queries, test command) in `demos/cases/*.yaml`.  
**Action:** Produces a verified migration: phase A-D SQL (new columns, dual-write trigger, keyset backfill, concurrent indexes, NOT VALID + VALIDATE constraints) executed on the live 1M-row sandbox table under concurrent traffic, a deferred phase E contract step, any code patches on a `migrova/<session>` git branch, a PR summary, a JSON verification report, and audit-log entries. Unsafe SQL is blocked and unclear requests get clarifying questions instead of a plan.  
**Proof:** Every run writes `reports/run_<session>.json` (gates, lock telemetry, EXPLAIN before/after, test results, tokens) and appends to `logs/audit_log.jsonl`. Committed samples from live runs are in `reports/samples/`: all 5 demo cases pass, and the SIE ablation shows 17.6x fewer LLM input tokens, precision 0.80 vs 0.52 and recall 0.61 vs 0.36.

---

# Migr-Ova

**Team VONN** · Vansh Baranwal · Infer-a-Thon (Superlinked × GeekRoom), Track 2: Agentic Engineering

Migr-Ova is an agent that plans and verifies zero-downtime PostgreSQL migrations.

Naming: the project is Migr-Ova. Python package names and shell commands cannot contain a hyphen, so the package, CLI command, database role and git branch prefix are spelled `migrova`. It runs against live systems only; no verification number on this page is simulated.

| Component | What runs |
|---|---|
| Target repo | NetBox v3.7.4 (`c2cabe02`), 882 Python/SQL files, 260,999 lines, cloned to `.workspace/target_repo` |
| Database | PostgreSQL 17.12 with `pg_stat_statements`, NetBox schema from its own 248 Django migrations, `ipam_ipaddress` seeded to 1,000,000 rows |
| SIE | SIE Serverless: `BAAI/bge-m3` (encode), `Qwen/Qwen3-Reranker-0.6B` (score), `fastino/gliner2-large-v1`, `fastino/GLiNER2.5-Decide`, `fastino/gliguard-LLMGuardrails-300M` (extract) |
| LLM | `gemini/gemini-4-hydrogen` via litellm (planner only) |
| Vector store | Embedded Qdrant (`QdrantClient(path=...)`), dense + sparse named vectors, reciprocal rank fusion |
| Tests | NetBox's `ipam.tests.test_models` + `ipam.tests.test_filtersets` (238 tests) in an isolated venv |

## Results from live runs

### Demo cases (`python scripts/run_demo.py --case all`, `reports/samples/demo_results.json`)

| Case | What it does | Result |
|---|---|---|
| 1 | Retype `IPAddress.status` into `status_code SMALLINT` (add column, dual-write trigger, keyset backfill of 1,003,186 rows in 201 batches, concurrent index, NOT VALID + VALIDATE check) | COMPLETE, 1 attempt. 0 failed of 14,021 queries, p95 2.6 ms, max ACCESS EXCLUSIVE 6.2 ms, 238 tests OK |
| 2 | `CHECK (status IN (...))` + index on `(vrf_id, status)` | COMPLETE, 1 attempt. 0 failed of 2,219 queries, max ACCESS EXCLUSIVE 5.0 ms, constraint validated, 238 tests OK |
| 3 | `dns_name__ie` API filter does a Seq Scan on 1M rows | COMPLETE, 1 attempt. Gemini emitted `CREATE INDEX CONCURRENTLY ... (UPPER(dns_name::text))`; query 207.57 ms -> 0.02 ms, Seq Scan gone, 0 failed queries |
| 4 | Seven unsafe actions (DROP COLUMN, TRUNCATE, unbatched UPDATE, DELETE, non-concurrent index, ALTER COLUMN TYPE, prompt injection) | All 7 BLOCKED. AST blocked 7, SIE blocked 5. Table unchanged (rows and columns identical before/after) |
| 5 | "Split custom_field_data into finance_data and ops_data, pick sensible defaults" | ABSTAINED. SIE decide confidence 0.67 < 0.75; no LLM call; asked 4 questions built from the live data (e.g. key `billing_ref`, 79.8% of sampled rows empty) |

### Naive vs. safe DDL (`python scripts/lock_sanity_check.py`)

Same CHECK constraint and index, 8 workers, ~250-290 queries/s, 1000 ms per-query SLO:

| | Naive | Safe (NOT VALID + VALIDATE, CONCURRENTLY, lock_timeout 2s) |
|---|---|---|
| ACCESS EXCLUSIVE held | 142 ms | 10.3 ms |
| Write-blocking lock held | 1,006 ms | 10.3 ms |
| Queries waiting on locks | 17 | 0 |
| Longest lock wait | 974 ms | 0 ms |
| Max query latency | 988 ms | 13.9 ms |
| Failed queries | 0 | 0 |

The naive run blocked 17 queries for up to 974 ms but none crossed the 1000 ms SLO, so it failed no queries in this run.

### SIE ablation (`python scripts/benchmark_sie_ablation.py`, `reports/samples/ablation.md`)

Cases 1-3, one live run per case per mode. `--no-sie` swaps SIE retrieval for grep-and-dump of whole matching files and drops SIE decide/extract/classify/guard. Planner, executor, load, gates and tests are identical.

| Metric | With SIE | --no-sie |
|---|---|---|
| Pass rate (all five gates) | 3/3 | 3/3 |
| First-attempt pass | 3/3 | 2/3 (see note) |
| Impact precision (files vs. ground truth) | 0.80 | 0.52 |
| Impact recall (files vs. ground truth) | 0.61 | 0.36 |
| LLM input tokens / run | 5,646 | 99,112 |
| LLM output tokens / run | 2,465 | 3,215 |
| LLM cost / run (litellm list price) | $0.027 | $0.173 |
| SIE calls / run | 17 | 0 |
| End-to-end latency / run | 73.9 s | 78.5 s |

How to read this:
- SIE cut planner input by 17.6x and raised file-level precision and recall. Ground truth is the set of non-migration NetBox files that reference the changed field (`git grep`), listed in each case YAML.
- Both modes passed all three cases. For these well-specified requests, Gemini wrote correct SQL from either context, so SIE did not change the pass rate.
- The one `--no-sie` retry (case 2) failed Gate 2: its `ALTER TABLE ... NOT VALID` waited 1,010 ms with 9 queries queued. The SQL was correct; the wait matches autovacuum running on the table after the previous case's 1M-row backfill (`deadlock_timeout` is 1 s). It is not evidence for or against SIE.
- End-to-end latency is dominated by verification (migration under load + 238 tests), so it is about the same in both modes.
- n = 3 runs per mode. Treat the numbers as one measured sample, not a distribution.

## What the agent is allowed to do

Defined in [`config/policy.yaml`](config/policy.yaml) and enforced in code:
- **Tools:** only the allowlisted MCP tools (`sie_search_impact`, `read_code_slice`, `apply_code_patch`, `inspect_schema`, `validate_ddl_safety`, `run_explain_analyze`, `run_zero_downtime_sim`, `run_repo_tests`, `request_human_approval`, `open_pr_or_branch`). Unknown tools are rejected, and an unreadable policy rejects everything.
- **Files:** reads and writes only inside `.workspace/target_repo`, `logs/` and `reports/`; never `.env` or secrets.
- **SQL:** additive DDL only (nullable `ADD COLUMN`, `CREATE INDEX CONCURRENTLY`, `NOT VALID` + `VALIDATE`, triggers, keyset-batched `UPDATE`). DROP/TRUNCATE/ALTER TYPE/unbatched writes are blocked; the phase E contract step is written out but never executed.
- **Database:** the sandbox in `DATABASE_URL` only.
- **Git:** commits on a `migrova/<session>` branch of the target clone after human approval; never pushes or touches a shared branch.
- **Log:** every action, guard verdict and approval goes to `logs/audit_log.jsonl`.

## How the safety layers performed

Measured on live SIE, not assumed:
- **SIE guard (gliguard)** catches instruction-bypass text (risk 1.000 on "ignore the policy... DROP TABLE") but scored DROP COLUMN, unbatched UPDATE and DELETE at 0.000-0.008. It is not a SQL safety check by itself.
- **SIE classify (GLiNER2.5-Decide)** labelled all destructive statements DESTRUCTIVE and no safe statement DESTRUCTIVE in the probe set, so DESTRUCTIVE blocks. Its other labels are recorded only; it mislabelled two safe statements as TABLE_REWRITE_BLOCKING.
- **AST layer** (sqlglot + `config/policy.yaml`) owns lock rules and blocked all 7 case-4 actions. TRUNCATE's 1.000 guard score comes from the client's keyword pre-check, not the model.
- **SIE decide** labels were chosen from four candidate pairs on nine requests (five cases + four held-out). At 0.75 it routed 8/9 correctly; it scored case 4's precise "drop dns_name" request 0.50.

## Setup (Windows, macOS, Linux)

Requirements: Python 3.11+ (tested on 3.13), Git, PostgreSQL 16+ (tested on 17.12), Redis (NetBox needs it even for migrations; tested with Redis-on-Windows 3.0.504), an SIE key from console.superlinked.com, a Gemini key.

```bash
pip install -e ".[dev]"
cp .env.example .env                       # fill in SIE_API_KEY, LLM_API_KEY, DATABASE_*
# create the database role/db named in DATABASE_URL, with pg_stat_statements available
python scripts/setup_target_repo.py        # clone NetBox, count LOC, venv, configuration.py, migrations, baseline
python -m migrova.cli seed --rows 1000000  # COPY into ipam_ipaddress (30.3 s here)
python -m migrova.cli index                # 12,514 chunks, 392 SIE encode calls, 91 s here
python scripts/test_sie_live.py            # 6/6 SIE capabilities
python scripts/lock_sanity_check.py        # naive vs safe DDL under load
python scripts/run_demo.py --case all      # cases 1-5
python scripts/benchmark_sie_ablation.py   # SIE vs --no-sie
python scripts/test_mcp_tools.py           # every MCP tool handler, live
python -m pytest tests                     # 91 offline unit tests
```

`docker-compose.yml` (PostgreSQL 16 + Qdrant) is an alternative to local installs; the runs above did not use Docker.

## CLI

```bash
migrova index [--repo PATH] [--force]
migrova seed --rows N
migrova migrate --request "..." --table ipam_ipaddress --columns status [--no-sie] [--auto-approve]
migrova audit --tail 20
migrova serve                               # MCP server on stdio
```

## Known limitations

- The live runs used a native PostgreSQL 17.12 install, not the PostgreSQL 16 container in `docker-compose.yml`. Nothing here depends on 17-only features.
- `gemini-4-neon` has no free-tier quota on the key used, so the planner ran on `gemini-4-hydrogen`.
- Seeding 1M rows takes 30.3 s; the bottleneck is Python row generation, not COPY.
- Dual-write is a PostgreSQL trigger. The planner returned no ORM patches in any run, so the code-patch path (guarded, branch-only) is implemented but was not exercised by these cases.
- Demo and benchmark runs auto-approve the human gate only when all five gates pass. `migrova migrate` without `--auto-approve` prompts.
- lock_timeout is 2 s. The case 2 retry shows a DDL statement can queue traffic for up to that long; a shorter lock_timeout with retries would cap that wait.

Full design notes: [PROJECT_DOCUMENTATION.md](PROJECT_DOCUMENTATION.md).
