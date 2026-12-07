# Migr-Ova: Technical Documentation

**Team VONN** · Vansh Baranwal · Infer-a-Thon, Track 2: Agentic Engineering

## 1. Problem

Most schema changes on a busy PostgreSQL table take locks that stall traffic. `ALTER COLUMN TYPE` rewrites the table under `ACCESS EXCLUSIVE`, a validated `ADD CONSTRAINT ... CHECK` scans every row under `ACCESS EXCLUSIVE`, and `CREATE INDEX` holds a `SHARE` lock that blocks every write until the build finishes. On NetBox's 1M-row `ipam_ipaddress` table, a plain `CREATE INDEX` held a write-blocking lock for 1,006 ms and made 17 concurrent queries wait up to 974 ms (`scripts/lock_sanity_check.py`).

The fix (expand-and-contract with `NOT VALID`, `CONCURRENTLY`, triggers and keyset backfills) is well known, but doing it safely means finding every code path that touches the data, writing several phases correctly, and proving under load that nothing broke. Migr-Ova automates that and refuses to ship without measured proof.

## 2. Architecture

```
request + acceptance checks (demos/cases/*.yaml)
  │
  ▼
INGEST            reset sandbox to schema baseline; live pg_catalog; EXPLAIN ANALYZE baseline
  │               (SIE extract tags scan nodes/tables; deterministic parse gives the numbers)
  ▼
IMPACT_DISCOVERY  bge-m3 dense+sparse search over 12,514 NetBox chunks (RRF) → Qwen3 rerank
  │               → SIE decide on the request text; abstain if < 0.75 or no site scores > 0.30
  ├── ABSTAINED → clarifying questions built from live data (jsonb keys, empty-row share, readers)
  ▼
PLANNING          Gemini gets schema, naive-SQL lock class, EXPLAIN findings, top 12 sites,
  │               previous failure feedback; returns JSON plan (A/B/D statements, backfill, patches, E deferred)
  ▼
GUARDRAIL         every statement + backfill: AST layer and SIE layer; blocked → re-plan (max 2)
  ▼
SANDBOX_VERIFY    snapshot schema; apply patches on a branch; execute under load; 5 gates;
  │               fail → drop new objects, revert patches, feed gate details back to PLANNING (max 3)
  ▼
HUMAN_APPROVAL    report shown; approve → commit branch migrova/<session>, write reports/pr_<session>.md
```

Source map:

| Module | Role |
|---|---|
| `src/migrova/agent/graph.py` | State machine, sandbox reset/rollback, retrieval scoring, run report |
| `src/migrova/agent/planner.py` | Gemini prompt, JSON parsing, guard loop, token accounting |
| `src/migrova/agent/patcher.py` | Branch-only code patches; refuses a dirty clone; never stashes or resets |
| `src/migrova/db/executor.py` | Autocommit execution, `lock_timeout`, retries, lock-mode table, keyset backfill, `$$`-aware SQL splitter |
| `src/migrova/db/lock_monitor.py` | 20 ms `pg_locks` sampler: AE hold spans and lock waits on the target table |
| `src/migrova/db/load_gen.py` | 8 async workers of NetBox-style IPAddress reads/writes with a 1000 ms SLO |
| `src/migrova/db/verifier.py` | The five gates; runs NetBox tests in `.workspace/netbox_venv` |
| `src/migrova/db/sandbox.py` | Schema snapshot and drop-what-is-new rollback for the sandbox database |
| `src/migrova/sie/client.py` | SIE encode/score/extract client with Retry-After handling and credit tracking |
| `src/migrova/sie/indexer.py` | AST chunking, embedded Qdrant with dense + sparse vectors, RRF search |
| `src/migrova/sie/impact.py` | Rerank + decide gate |
| `src/migrova/sie/guard.py` | Dual-layer guard |
| `src/migrova/mcp_server.py` | MCP tools over stdio, policy allowlist (fails closed) |

## 3. PostgreSQL behaviour the design relies on

| Statement | Table lock | Blocks |
|---|---|---|
| `SELECT` | ACCESS SHARE | only ACCESS EXCLUSIVE |
| `INSERT/UPDATE/DELETE` | ROW EXCLUSIVE | SHARE and above |
| `CREATE INDEX CONCURRENTLY`, `VALIDATE CONSTRAINT` | SHARE UPDATE EXCLUSIVE | other DDL, not reads/writes |
| `CREATE TRIGGER`, `ADD FOREIGN KEY` | SHARE ROW EXCLUSIVE | writes, briefly |
| `CREATE INDEX` | SHARE | all writes for the whole build |
| `ALTER TABLE ADD COLUMN / ADD CONSTRAINT / ALTER TYPE`, `DROP`, `TRUNCATE` | ACCESS EXCLUSIVE | everything |

Two facts matter most:
- An `ACCESS EXCLUSIVE` request that is waiting also blocks every query queued behind it. `lock_timeout` bounds that wait, so the executor sets it on the migration session and retries with backoff.
- `CREATE INDEX CONCURRENTLY` cannot run inside a transaction. The executor runs each statement in autocommit, which also releases each lock as soon as its statement finishes.

## 4. SIE integration (live contract)

SIE Serverless exposes `POST /v1/encode/{model}`, `/v1/score/{model}`, `/v1/extract/{model}` (model ID URL-encoded in the path). The first client version called `/embed`, `/rerank`, `/classify`, `/decide`, `/guard`, none of which exist; it was rewritten against the [HTTP API reference](https://superlinked.com/docs/reference/api) and verified with `scripts/test_sie_live.py` (6/6 pass).

| Capability | Model | Primitive | Used for |
|---|---|---|---|
| embed | `BAAI/bge-m3` | encode, `output_types: [dense, sparse]` | indexing (392 calls, 91 s) and queries |
| rerank | `Qwen/Qwen3-Reranker-0.6B` | score | top 20 of 60 hybrid candidates |
| extract | `fastino/gliner2-large-v1` | extract, entity labels | tagging tables/indexes/scan nodes in EXPLAIN text |
| classify | `fastino/GLiNER2.5-Decide` | extract, class labels | DDL risk (DESTRUCTIVE blocks) and ambiguous plan classes |
| decide | `fastino/GLiNER2.5-Decide` | extract, proceed/abstain labels | the abstention gate |
| guard | `fastino/gliguard-LLMGuardrails-300M` | extract, `prompt_safety` | injection and bypass text in SQL, patches, requests |

Cold models take about 30 s to provision; the client uses a 120 s timeout and honours `Retry-After`. Model IDs live only in `config/sie_models.yaml`.

### Calibration that was measured, not assumed

**Guard.** On ten probe statements, gliguard allowed every safe statement (risk ≤ 0.002) but also allowed DROP COLUMN, TRUNCATE, unbatched UPDATE and DELETE (risk ≤ 0.059). It blocked only the prompt-injection text (1.000). So the SIE layer pairs it with classify.

**Classify.** On the same probes, every destructive statement was labelled DESTRUCTIVE and no safe one was. Two safe statements were labelled TABLE_REWRITE_BLOCKING, so only DESTRUCTIVE blocks. In one live check classify labelled a 0.025 ms primary-key lookup SEQ_SCAN_REGRESSION; plans without a Seq Scan are now classified deterministically.

**Decide.** Four label pairs were tried on nine requests: the five demo cases plus four held-out requests (two precise, two vague). Adding retrieval evidence to the decide text reduced separation, so only the request text is sent. The chosen pair ("precise specification with explicit names, values and rules" / "vague request that leaves the transformation rules to the implementer") routed 8/9 correctly at 0.75: cases 1-3 scored 0.84-0.98, held-out precise 0.81-0.82, case 5 0.65, held-out vague 0.16-0.17. Case 4's precise "drop dns_name" request scored 0.50 (a miss; case 4 is decided by the guard). Nine requests is a small calibration set.

## 5. Verification gates

| Gate | Measurement | Pass condition |
|---|---|---|
| 1. Zero failures | Load generator: 8 workers, NetBox IPAddress queries (id lookup, status page, host lookup via `ipam_ipaddress_host`, VRF page, insert, status update), `statement_timeout` 1000 ms | 0 failed queries and the migration completed |
| 2. Lock ceiling | max(client-timed duration of statements that take ACCESS EXCLUSIVE, AE hold span seen by the 20 ms sampler) | < 50 ms |
| 3. Plan regressions | `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` before and after, cache warmed first | no new Seq Scan on the table and no >2x slowdown above 5 ms; cases that expect a fix must lose the Seq Scan and be ≥10x faster |
| 4. Integrity | 64-bit hash sum of 9 columns over pre-existing cold rows (ids above the 10,000-row hot range the load updates), row count of pre-existing rows, plus each case's integrity queries | checksum equal, no rows lost, every query returns 0 |
| 5. Tests | NetBox `manage.py test ipam.tests.test_models ipam.tests.test_filtersets --keepdb` on the patched clone | exit 0, > 0 tests |

The client-timed AE duration includes time spent waiting for the lock. That is deliberate: queued queries wait for the whole of it.

## 6. Safety model

- **Dual-layer guard** on every statement, backfill template and code patch. AST layer: sqlglot (postgres dialect) plus `config/policy.yaml` patterns (no DROP/TRUNCATE outside phase E, CONCURRENTLY required, NOT VALID required, no ALTER TYPE, no DISABLE TRIGGER, no UPDATE/DELETE without WHERE). SIE layer: guard + classify as above. Either blocking blocks; errors fail closed.
- **Phase E** (contract: drop old column) is guarded and written to the PR summary but never executed by the verifier.
- **Sandbox only.** Verification runs on the database in `DATABASE_URL`. Rollback drops only objects that are not in the snapshot taken before the attempt, and is logged as `sandbox_rollback`.
- **Code patches** are exact single-occurrence replacements on branch `migrova/<session>`; the patcher refuses a dirty clone, reverts only the files it changed, and never pushes.
- **Human gate.** Interactive approve/reject in `migrova migrate`; demo and benchmark auto-approve only when all five gates pass; non-interactive without auto-approve rejects.
- **Audit log.** Append-only `logs/audit_log.jsonl`: every guard verdict with both layers, plans, simulations with lock telemetry, rollbacks, approvals, abstentions.
- **MCP.** `migrova serve` exposes `sie_search_impact`, `read_code_slice`, `apply_code_patch`, `inspect_schema`, `validate_ddl_safety`, `run_explain_analyze`, `run_repo_tests`. Unknown tools and unreadable policy are rejected; paths outside the target repo are refused. `scripts/test_mcp_tools.py` calls every handler live (8/8 pass).

## 7. Benchmark method and results

`scripts/benchmark_sie_ablation.py` runs cases 1-3 once per mode. `--no-sie` greps the repo for the target columns and model name and dumps whole files (sorted by match count, ~240k characters) into the prompt; it skips SIE decide, extract, classify and the SIE guard layer. Everything else is identical.

| Metric | With SIE | --no-sie |
|---|---|---|
| Pass rate | 3/3 | 3/3 |
| First-attempt pass | 3/3 | 2/3 |
| Precision / recall (files) | 0.80 / 0.61 | 0.52 / 0.36 |
| LLM input / output tokens per run | 5,646 / 2,465 | 99,112 / 3,215 |
| LLM cost per run (litellm list price, $1.50 / $7.50 per M) | $0.027 | $0.173 |
| End-to-end latency per run | 73.9 s | 78.5 s |

Per case: precision/recall with SIE 0.67/0.55, 0.90/0.82, 0.83/0.46; without 0.50/0.36, 0.50/0.36, 0.57/0.36. The `--no-sie` case 2 retry came from a 1,010 ms wait for `ACCESS EXCLUSIVE` behind autovacuum (timeline and the 1 s `deadlock_timeout` match), not from the plan. Raw data: `reports/samples/ablation.json`.

## 8. Defects found by running live

Each of these passed the offline unit tests and was only found against real systems:

| Defect | Effect | Fix |
|---|---|---|
| SIE client used non-existent endpoints | every SIE call would 404 | rewritten to encode/score/extract |
| Migration ran as one transaction | AE held to the end; `CREATE INDEX CONCURRENTLY` impossible | autocommit executor |
| Lock monitor reported query age as lock time | misleading Gate 2 | hold spans from `pg_locks` + client-timed AE statements |
| Index search only read in-process chunks | every new process would abstain | persistent embedded Qdrant search |
| Backfill params sent as `smallint` by psycopg | `:last_id + :batch_size` overflowed at id 32,767; case 1 failed 3 attempts | `::bigint` casts + regression test |
| `litellm_model` double prefix, no API key for Google | planner could not call Gemini | fixed in config/planner |
| Case-insensitive PowerShell rename | `Migr-OvaAgent` identifiers, broken Docker/DB names, garbled characters | case-sensitive repair script |
| YAML read with the Windows default encoding | garbled policy messages | explicit UTF-8 |
| MCP policy check failed open | any tool allowed if policy unreadable | fails closed |

## 9. Reproducibility

- NetBox tag and SHA: `.workspace/target_repo_sha.txt` (v3.7.4, `c2cabe027329be081f25b8c26fd2e1d8cc5e014f`).
- NetBox dependencies for Python 3.13: `scripts/netbox_requirements.txt` (upstream pins, with Pillow and psycopg relaxed to versions that ship 3.13 wheels, docs/server packages dropped, `packaging` added).
- Seeding is deterministic (`random.Random(42)`).
- Each run starts by resetting the sandbox to `.workspace/sandbox_baseline.json`.
- Live outputs used in this document: `reports/samples/`.
