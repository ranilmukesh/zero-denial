# zero-denial

**Autonomous Healthcare EDI 837/835 denial recovery — deterministic compliance gates, W3C PROV-O HIPAA audit trails, Agno 3.3.6 durable queues, and Rust/Go trace DB benchmarks.**

![zero-denial Architecture](architecture.png)

## Executive Demo Video (1080p · 60 fps · 2:01)

[![Watch zero-denial Executive Demo (1080p @ 60fps)](assets/demo-thumbnail.png)](https://raw.githubusercontent.com/ranilmukesh/zero-denial/main/assets/zero-denial-demo.mp4)

> Click the play button above to watch/download (**Kokoro-82M** `af_heart` voiceover, Remotion + PhobosQ palette, real `os.agno.com` dark-mode runs).  
> Direct MP4: https://raw.githubusercontent.com/ranilmukesh/zero-denial/main/assets/zero-denial-demo.mp4

---

## Why → Who → What

- **Why:** Hospitals lose real margin every day to fixable EDI 835 denials (`CO-4`, `CO-16`, format drift). Manual rework slows cash flow and creates double-billing and audit risk.
- **Who:** Built for **VP of Revenue Cycle**, **CFO / Controllers**, and **Coding & Compliance Leads** who need faster collections *without* losing deterministic control.
- **What:** A governed multi-agent pipeline that **repairs routine denials in an isolated sandbox**, **blocks duplicate billing with deterministic idempotency**, **refuses to bypass high-risk payer rules** (`CO-197`, negative charges, `>$5,000` missing prior auth), and **exports W3C PROV-O HIPAA audit trails (`.ttl`)** on every run.

---

## Verified End-to-End Scenarios

| Scenario | Input | Outcome | Evidence |
|---|---|---|---|
| **Routine Denial (`CO-4`)** | `$195` office visit (`99213`), aliased fields | **`RESUBMITTED`** | Normalized in sandbox, attached modifier `25`, `was_new: true` |
| **Duplicate Retry** | Same claim submitted again | **`DUPLICATE_PREVENTED`** | Locked by `CLAIM:{payer_id}:{claim_id}`, `was_new: false`, **`reused_learned_rules: true`** |
| **High-Dollar Surgical (`CO-197`)** | `$18,400` inpatient cardiac (`92928`), no prior auth | **`ESCALATED`** | Blocked by `CO-197` + `>$5,000` gate, real `Escalation ID`, handed to certified coder |

---

## Core Architecture

- **Durable Execution (`Agno 3.3.6`):** `AgentOS` configured with `QueueConfig(durable=True, max_concurrency=8, max_queue_depth=1000, max_attempts=1, queue_per_session=True)` — crash-safe, ordered per session, zero duplicate side effects.
- **Coordinated Swarm (`TeamMode.coordinate`):**
  - `edi-diagnostic-agent` — strict input routing, sandbox normalization (`repair_edi_claim_in_sandbox`), learned payer-rule reuse, verbatim JSON handoff.
  - `payer-compliance-agent` — deterministic policy gate (`evaluate_payer_policy_guardrails`), idempotent submission (`submit_edi_claim_idempotent`), human coder escalation (`escalate_edi_claim`), and W3C PROV-O export (`export_compliance_audit`).
- **Governance & PHI Hygiene:** Semantica `ReteEngine` deterministic guardrails, `ContextGraph` causal precedents, `sha256:` `patient_id` masking before persistence, and `.ttl` audit trails.
- **Split / Dual-Write Observability (`app/trace_adapters.py`):** Operational state (`agno_jobs`, sessions, `repair_rules`) lives on **PostgreSQL**, while `setup_tracing(db=...)` plugs cleanly into `postgres`, `trajectdb`, `wisptracedb`, `dual` (`ops-postgres` + **TrajectDB**), or `dual_wisp` via Agno's native `BaseDb`.

---

## Real Long-Horizon Trace DB Benchmarks

Equal-resource **8-worker sequential** runs on **`nvidia/Open-SWE-Traces` (`v2.0/openhands`)** — **60 real trajectories**, **5,447 spans** (`20–364` spans/trace, `12.59 MB` raw payload). Full methodology, percentiles, synthetic runs, and disk footprints: **[`docs/trace_db_benchmarks.md`](docs/trace_db_benchmarks.md)**.

| Backend | Write Throughput | `get_trace` (120 reads) | `get_traces` Filtered | `trace_stats` |
|---|---|---|---|---|
| **TrajectDB [Rust] (HTTP)** | **6,586.5 spans/s** (0.827 s) | 330.8 ops/s (p50 22.2 ms) | 126.6 ops/s (p50 **7.0 ms**) | 794.3 ops/s (p50 **6.6 ms**) |
| **Local PG17 (WSL Docker)** | 1,686.9 spans/s (3.229 s) | **655.7 ops/s** (p99 **17.6 ms**) | **378.8 ops/s** (p99 **34.7 ms**) | 513.0 ops/s (p50 15.1 ms) |
| **WispTraceDB [Go] (Pebble/WAL)** | 173.9 spans/s (31.328 s) | 354.2 ops/s (p50 18.4 ms) | 175.3 ops/s (p50 41.7 ms) | **906.2 ops/s** (p99 **12.4 ms**) |
| **Neon Postgres (Cloud WAN)**\* | 50.2 spans/s (12.776 s) | 18.7 ops/s (p50 305.0 ms) | 19.7 ops/s (p50 350.3 ms) | 20.9 ops/s (p50 342.0 ms) |

*\*Neon ran 10 trajectories (641 spans) over WAN to bound runtime.*

---

## Quickstart

### 1. Start TrajectDB (optional, for `TRACE_BACKEND=trajectdb|dual`)
```bash
docker run -d --name bench-trajectdb \
  -p 127.0.0.1:14318:4318 \
  -p 127.0.0.1:15433:5432 \
  -v trajectdb_data:/data \
  ghcr.io/future-agi/trajectdb:latest \
  serve --data /data --bind 0.0.0.0:4318 --pg-bind 0.0.0.0:5432 \
  --allow-insecure-bind \
  --cors-allowed-origins http://127.0.0.1:14318,http://localhost:14318 \
  --allowed-hosts 127.0.0.1:14318,localhost:14318
```

### 2. Install & Configure
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install semantica --no-deps
pip install -r requirements.txt
cp .env.example .env  # set NVIDIA_API_KEY and OPS_DB_URL
```

### 3. Run Tests
```bash
ALLOW_SQLITE_FALLBACK=true pytest -q
```

### 4. Start AgentOS & Connect `os.agno.com`
```bash
uvicorn app.main:app --host 0.0.0.0 --port 7860
```
- Open [https://os.agno.com](https://os.agno.com) → Add **Local** endpoint: `http://localhost:7860`
- Team: **`edi-claims-recovery-team`** (*Healthcare EDI 837/835 Denial Recovery Team*)
- Custom routes: `/api/claims/scenarios`, `/api/tracing/backend`, `/api/compliance/graph`, `/api/compliance/export`, `/api/compliance/precedents`

---

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `OPS_DB_URL` | `NEON_DB_URL` | Operational PostgreSQL DB (`agno_jobs`, sessions, app tables) |
| `TRACE_BACKEND` | `dual` | `postgres` \| `trajectdb` \| `wisptracedb` \| `dual` \| `dual_wisp` |
| `TRAJECTDB_HTTP_URL` | `http://127.0.0.1:14318` | TrajectDB HTTP ingest/query endpoint |
| `WISPTRACEDB_HTTP_URL` | `http://127.0.0.1:18080` | WispTraceDB HTTP wrapper endpoint |
| `QUEUE_DURABLE` | `true` | Enable Agno 3.3.6 durable PostgreSQL queue |
| `QUEUE_MAX_CONCURRENCY` | `8` | Max parallel queued runs per replica |
| `QUEUE_MAX_ATTEMPTS` | `1` | At-most-once execution to prevent duplicate claims |
| `QUEUE_PER_SESSION` | `true` | Ordered single-flight execution per session |
| `NVIDIA_API_KEY` | — | NVIDIA NIM inference API key |
| `NVIDIA_MODEL` | `nvidia/nemotron-3.5-lightning-30b-a3b` | Default fast 30B-A3B model |
| `PORT` | `7860` | FastAPI / AgentOS HTTP port |

---

## Repository Structure

```text
zero-denial/
├── app/
│   ├── agent.py                 # Agno 3.3.6 Swarm (diagnostic + compliance + grounded contracts)
│   ├── config.py                # Environment settings & queue/trace selectors
│   ├── db.py                    # PostgreSQL pool & SQLite dev fallback
│   ├── edi_claims.py            # EDI 837/835 schemas, CARC repair, policy gate, PHI masking
│   ├── main.py                  # FastAPI + AgentOS (QueueConfig) + compliance endpoints
│   ├── repair.py                # In-memory sandbox transform engine
│   ├── repository.py            # Rule cache, incidents, idempotency, escalations
│   ├── semantica_integration.py # ReteEngine, ContextGraph, W3C PROV-O RDF exporter
│   ├── trace_adapters.py        # Minimal BaseDb adapters (TrajectDB, WispTraceDB, DualWrite)
│   └── validators.py            # Strict canonical validation helpers
├── assets/
│   └── zero-denial-demo.mp4     # 1080p 60fps executive demo video (Remotion + Kokoro-82M)
├── docs/
│   └── trace_db_benchmarks.md   # Standalone benchmark report (real OSS + synthetic runs)
├── migrations/
│   └── 001_initial.sql          # Initial PostgreSQL schema
├── scripts/
│   ├── benchmark_trace_dbs.py   # Single-worker baseline benchmark
│   ├── benchmark_8workers.py    # 8-worker sequential synthetic benchmark
│   ├── benchmark_oss_8workers.py# 8-worker sequential nvidia/Open-SWE-Traces benchmark
│   └── run_demo.py              # Standalone CLI demo
├── tests/                       # 37 automated unit tests
├── architecture.png             # PhobosQ-palette system architecture diagram
├── Dockerfile
├── pyproject.toml
└── requirements.txt
```
