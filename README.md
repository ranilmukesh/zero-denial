# zero-denial

**Healthcare EDI 837/835 denial recovery with deterministic compliance gates, W3C PROV-O HIPAA audit trails, Agno 3.3.6 durable queues, and Rust/Go trace DB benchmarks.**

![zero-denial Architecture](architecture.png)

---

## Why This Exists

Healthcare Revenue Cycle Management (RCM) teams lose significant margin to preventable EDI 837/835 denials triggered by clearinghouse and payer schema drift—renamed keys (`proc_code` → `cpt_code`, `diag_code` → `icd10_code`, `total_charge` → `billed_amount`), stringified charges, lowercase statuses, or missing `CO-4` modifier `25` annotations.

Handing raw claim repair directly to an LLM is unsafe: a hallucinated edit can cause silent upcoding, negative charge adjustments, unauthorized high-dollar resubmissions (`CO-197`), or duplicate claims. **`zero-denial` enforces a zero-LLM-bypass guarantee**:

1. **Non-mutating sandbox repair**: Normalization runs on an in-memory copy (`repair_edi_claim_in_sandbox`) and must pass strict Pydantic + regex EDI 837 validation (`validate_edi_837_claim`) before moving downstream.
2. **Deterministic compliance gate**: `evaluate_payer_policy_guardrails` blocks non-positive `billed_amount`, missing `prior_auth_id` on `CO-197` or claims exceeding `$5,000`, and invalid 10-digit NPIs. LLMs cannot override a `VIOLATIONS` verdict—unsafe claims immediately route to `escalate_edi_claim` for human certified coder review.

---

## Core Architecture Highlights

- **Agno 3.3.6 Durable Queue & Team Orchestration**: `AgentOS` (`id="edi-claims-recovery-os"`) runs with `QueueConfig(durable=True, max_concurrency=8, max_queue_depth=1000, max_attempts=1, queue_per_session=True)` backed by `agno_jobs` on PostgreSQL for session-isolated, at-most-once execution.
- **Two-Agent Coordinate Pipeline (`TeamMode.coordinate`)**:
  - `edi-diagnostic-agent` loads scenarios (`load_edi_scenario`), checks historical precedents (`query_knowledge_graph_precedents`), normalizes CARC/schema drift in memory (`run_edi_recovery_pipeline`), and halts without submitting.
  - `payer-compliance-agent` runs the deterministic policy gate (`evaluate_edi_compliance_gate`), executes idempotent resubmission (`submit_edi_claim_idempotent`) or human escalation (`escalate_edi_claim`), and writes the compliance audit (`export_compliance_audit`).
- **HIPAA PHI Hygiene & Deterministic Idempotency**: `mask_phi_patient_id` hashes `patient_id` to `sha256:<16-hex>` before persistence or escalation. `submit_edi_claim_idempotent` keys `processed_orders` by `CLAIM:{payer_id}:{claim_id}` and persists approved field transforms (`rename`, `to_float`, `uppercase`) to `repair_rules` for zero-shot reuse on repeat payer denials.
- **Semantica Rete + W3C PROV-O Audit Lineage**: `SemanticaSharedContext` combines `ContextGraph`, `ProvenanceManager`, `ReteEngine`, `VectorStore` (`faiss`), and `RDFExporter` to track entity/transform provenance and export W3C PROV-O RDF Turtle audit trails via `GET /api/compliance/export`.
- **Pluggable Trace Backends (`TRACE_BACKEND`)**: OLTP state stays on `PostgresDb` (`OPS_DB_URL`), while `setup_tracing(db=traces_db)` switches cleanly across `TRACE_BACKEND=postgres|trajectdb|wisptracedb|dual` (plus `dual_wisp`) via `BaseDb` adapters in [`app/trace_adapters.py`](app/trace_adapters.py). `dual` writes simultaneously to PostgreSQL (keeping `os.agno.com` traces in sync) and TrajectDB.

---

## Trace Database Benchmarks (`nvidia/Open-SWE-Traces`)

Equal-resource **8-worker sequential** (`ThreadPoolExecutor(max_workers=8)`) benchmark on **60 real multi-turn trajectories / 5,447 spans** from `nvidia/Open-SWE-Traces` (`v2.0/openhands`, `12.59 MB` raw, `50` spans/batch). Full methodology, synthetic short-horizon results, storage footprints, and tail-latency analysis are in [`docs/trace_db_benchmarks.md`](docs/trace_db_benchmarks.md).

| Backend | Write Throughput (Wall Time) | Write Latency (p50 / p95 / p99) | `get_trace` (120 reads) | `get_traces` Filtered (60 reads) | `get_traces` ERROR (40 reads) | `trace_stats` (60 reads) |
|---|---:|---:|---:|---:|---:|---:|
| **TrajectDB (HTTP)** | **6,586.5 spans/s** (0.827 s) | **82.86 / 164.59 / 318.02 ms** | 330.8 ops/s (p50 22.23, p99 73.34 ms) | 126.6 ops/s (p50 **7.00**, p95 426.61 ms) | 243.5 ops/s (p50 **2.64**, p99 160.53 ms) | 794.3 ops/s (p50 **6.63**, p99 26.64 ms) |
| **TrajectDB PGwire (Pooled)** | — | — | 515.3 ops/s (p50 **9.37**, p99 101.59 ms) | — | — | 546.1 ops/s (p50 13.72, p99 17.37 ms) |
| **Local PG17 (WSL Docker)** | 1,686.9 spans/s (3.229 s) | 404.99 / 744.73 / 1,008.51 ms | **655.7 ops/s** (p50 11.46, **p99 17.62 ms**) | **378.8 ops/s** (p50 18.45, **p99 34.66 ms**) | **423.9 ops/s** (p50 17.61, **p99 23.80 ms**) | 513.0 ops/s (p50 15.06, p99 19.78 ms) |
| **WispTraceDB (Go Pebble/WAL)** | 173.9 spans/s (31.328 s) | 3,996.79 / 7,248.32 / 9,563.65 ms | 354.2 ops/s (p50 18.44, p99 66.80 ms) | 175.3 ops/s (p50 41.67, p99 65.92 ms) | 206.6 ops/s (p50 36.80, p99 44.28 ms) | **906.2 ops/s** (p50 7.82, **p99 12.38 ms**) |
| **Neon Postgres (Cloud WAN)\*** | 50.2 spans/s (12.776 s) | 5,911.83 / 12,030.20 / 12,030.20 ms | 18.7 ops/s (p50 304.98, p99 761.43 ms) | 19.7 ops/s (p50 350.25, p99 727.41 ms) | 19.1 ops/s (p50 345.41, p99 869.82 ms) | 20.9 ops/s (p50 341.96, p99 755.43 ms) |

*\*Neon Postgres executed 10 trajectories (641 spans) and 20 `get_trace` reads over WAN.*

---

## Repository Structure

```text
zero-denial/
├── app/
│   ├── __init__.py
│   ├── agent.py                   # edi-diagnostic-agent, payer-compliance-agent, claims_recovery_team
│   ├── config.py                  # Settings loader (DB, trace backend, Agno queue, NVIDIA NIM)
│   ├── db.py                      # psycopg_pool connection management & migration runner
│   ├── edi_claims.py              # EDI 837/835 validation, sandbox repair, policy gate, PHI masking, tools
│   ├── main.py                    # FastAPI routes + Agno 3.3.6 AgentOS with QueueConfig
│   ├── repair.py                  # Sandbox repair engine for generic order schema drift
│   ├── repository.py              # OLTP persistence (repair_rules, incidents, processed_orders, escalations)
│   ├── schemas.py                 # Pydantic schema & repair models
│   ├── semantica_integration.py   # Semantica ContextGraph, ProvenanceManager, ReteEngine, RDFExporter
│   ├── tools.py                   # Legacy order-recovery Agno tools & scenarios
│   ├── trace_adapters.py          # TrajectTraceDb, WispTraceDb, DualWriteTraceDb (BaseDb adapters)
│   └── validators.py              # Canonical order & business rule validators
├── docs/
│   └── trace_db_benchmarks.md     # Full benchmark report (Open-SWE-Traces + synthetic + storage)
├── migrations/
│   └── 001_initial.sql            # PostgreSQL schema for rules, incidents, attempts, idempotency, escalations
├── scripts/
│   ├── benchmark_8workers.py      # 8-worker synthetic trace benchmark
│   ├── benchmark_oss_8workers.py  # 8-worker nvidia/Open-SWE-Traces benchmark
│   ├── benchmark_trace_dbs.py     # Single-worker trace DB baseline
│   ├── export_app_codebase.py     # Utility to export app/*.py to Markdown
│   └── run_demo.py                # End-to-end 4-scenario CLI demo
├── tests/
│   ├── test_agent_tools.py
│   ├── test_edi_claims.py         # EDI 837/835, CO-4/CO-197 gate, PHI masking, trace adapter tests
│   ├── test_repair.py
│   ├── test_repository.py
│   ├── test_semantica.py
│   └── test_validators.py
├── .dockerignore
├── .env.example
├── .gitignore
├── Dockerfile
├── architecture.png
├── pyproject.toml
├── README.md
└── requirements.txt
```

---

## Configuration (`.env`)

Copy `.env.example` to `.env` and populate your credentials:

| Variable | Default / Example | Description |
|---|---|---|
| `OPS_DB_URL` | `postgresql+psycopg://postgres:postgres@127.0.0.1:15432/zero_denial` | Primary PostgreSQL URL for Agno sessions, `agno_jobs`, and claims OLTP tables |
| `NEON_DB_URL` | `postgresql+psycopg://user:password@your-neon-host.neon.tech/zero_denial?sslmode=require` | Cloud PostgreSQL fallback/connection URL |
| `TRACE_BACKEND` | `dual` | Trace storage mode: `postgres`, `trajectdb`, `wisptracedb`, `dual`, or `dual_wisp` |
| `TRAJECTDB_HTTP_URL` | `http://127.0.0.1:14318` | TrajectDB HTTP ingestion/query endpoint |
| `TRAJECTDB_PGWIRE_URL` | `postgresql://postgres@127.0.0.1:15433/trajectdb?sslmode=disable` | TrajectDB PGwire endpoint for pooled SQL trace reads |
| `WISPTRACEDB_HTTP_URL` | `http://127.0.0.1:18080` | WispTraceDB HTTP endpoint |
| `NVIDIA_API_KEY` | `nvapi-your-key-here` | NVIDIA NIM API key |
| `NVIDIA_MODEL` | `nvidia/nemotron-3.5-lightning-30b-a3b` | Default NVIDIA NIM model ID |
| `QUEUE_DURABLE` | `true` | Enable Agno 3.3.6 PostgreSQL-backed `agno_jobs` durable queue |
| `QUEUE_MAX_CONCURRENCY` | `8` | Max concurrent background queue workers |
| `QUEUE_MAX_ATTEMPTS` | `1` | At-most-once claim execution (`1` prevents duplicate submissions) |
| `QUEUE_PER_SESSION` | `true` | Serialize queued runs per session |
| `PORT` | `7860` | AgentOS FastAPI/Uvicorn port |

---

## Quickstart

### 1. Install & Configure

```bash
cp .env.example .env
pip install -r requirements.txt
```

### 2. Run the Test Suite

```bash
pytest
```

### 3. (Optional) Start TrajectDB for `TRACE_BACKEND=trajectdb` or `dual`

When running TrajectDB in Docker with host port mapping (`14318` HTTP, `15433` PGwire), pass explicit `--cors-allowed-origins` and `--allowed-hosts` so local clients and `AgentOS` requests are accepted:

```bash
docker run -d --name zero-denial-trajectdb \
  -p 127.0.0.1:14318:4318 \
  -p 127.0.0.1:15433:5432 \
  ghcr.io/future-agi/trajectdb:latest \
  /usr/local/bin/trajectdb serve \
    --data /data \
    --bind 0.0.0.0:4318 \
    --pg-bind 0.0.0.0:5432 \
    --allow-insecure-bind \
    --cors-allowed-origins http://127.0.0.1:14318,http://localhost:14318 \
    --allowed-hosts 127.0.0.1:14318,localhost:14318
```

### 4. Start AgentOS on Port `7860`

```bash
uvicorn app.main:app --host 0.0.0.0 --port 7860
```

Useful domain & audit endpoints exposed on `http://localhost:7860`:
- `GET /api/claims/scenarios` — Built-in EDI 837/835 scenarios (`clean_claim`, `first_edi_denial`, `repeated_edi_denial`, `unsafe_upcoding_claim`)
- `GET /api/tracing/backend` — Active `TRACE_BACKEND`, queue config, and model status
- `GET /api/compliance/graph` — Live Semantica Knowledge Graph JSON
- `GET /api/compliance/export` — Export W3C PROV-O RDF Turtle (`compliance_audit.ttl`)
- `GET /api/compliance/precedents?scenario=...` — Query stored denial repair precedents

### 5. Connect `os.agno.com`

1. Open [https://os.agno.com](https://os.agno.com) in your browser.
2. Add a local OS endpoint pointing to `http://localhost:7860`.
3. Select **Healthcare EDI 837/835 Denial Recovery Team** (`edi-claims-recovery-team`) to dispatch scenarios and inspect durable queue jobs and traces.
