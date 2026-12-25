"""Equal-resource 8-worker sequential benchmark across all 4 DB backends.

Each database runs sequentially (one at a time) with ThreadPoolExecutor(max_workers=8)
so every backend gets identical CPU, memory, and disk bandwidth.
Uses pooled connections for Postgres & TrajectDB PGwire and keep-alive httpx
clients for HTTP backends.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Tuple

from dotenv import load_dotenv

sys.path.insert(0, "/opt/bench/plici-demo")
load_dotenv("/opt/bench/plici-demo/.env")

from agno.db.postgres import PostgresDb
from agno.tracing.schemas import Span, Trace

from app.trace_adapters import TrajectTraceDb, WispTraceDb

PG17_URL = "postgresql+psycopg://postgres:postgres@127.0.0.1:15432/integration_recovery_demo"
NEON_URL = os.getenv("NEON_DB_URL", "")
TRAJECT_HTTP = "http://127.0.0.1:14318"
TRAJECT_PGWIRE = "postgresql://postgres@127.0.0.1:15433/trajectdb?sslmode=disable"
WISP_HTTP = "http://127.0.0.1:18080"

MAX_WORKERS = 8
RUN_TAG = f"w8-{uuid.uuid4().hex[:6]}"
AGENTS = ["diagnostic-agent", "compliance-agent"]
MODELS = ["nvidia/nemotron-3.5-lightning-30b-a3b", "qwen/qwen4-35b-a3b"]


def pct(samples: List[float], p: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    idx = min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1))))
    return round(s[idx], 2)


def summarize(samples: List[float], wall_s: float) -> Dict[str, Any]:
    return {
        "n": len(samples),
        "wall_s": round(wall_s, 3),
        "ops_per_sec": round(len(samples) / wall_s, 1) if wall_s > 0 else 0.0,
        "p50_ms": pct(samples, 50),
        "p95_ms": pct(samples, 95),
        "p99_ms": pct(samples, 99),
        "mean_ms": round(statistics.mean(samples), 2) if samples else 0.0,
    }


def make_batch(idx: int, spans_per_trace: int = 5) -> Tuple[Trace, List[Span]]:
    tid = f"{RUN_TAG}-{idx:05d}"
    base = datetime.now(timezone.utc) - timedelta(seconds=(2000 - idx))
    agent_id = AGENTS[idx % len(AGENTS)]
    model_id = MODELS[idx % len(MODELS)]
    is_err = (idx % 10 == 0)
    root_sid = f"{tid}-s0"
    spans: List[Span] = []
    for j in range(spans_per_trace):
        st = base + timedelta(milliseconds=j * 30)
        dur = 35 + j * 12
        et = st + timedelta(milliseconds=dur)
        status = "ERROR" if (is_err and j == spans_per_trace - 1) else "OK"
        spans.append(
            Span(
                span_id=f"{tid}-s{j}",
                trace_id=tid,
                parent_span_id=None if j == 0 else root_sid,
                name="recovery.team" if j == 0 else f"recovery.step.{j}",
                span_kind="AGENT" if j == 0 else ("LLM" if j == 1 else "TOOL"),
                status_code=status,
                status_message="policy_violation" if status == "ERROR" else None,
                start_time=st,
                end_time=et,
                duration_ms=dur,
                attributes={
                    "agno.agent.id": agent_id,
                    "agent_id": agent_id,
                    "gen_ai.request.model": model_id,
                    "model": model_id,
                    "gen_ai.usage.input_tokens": 200 + j * 25,
                    "gen_ai.usage.output_tokens": 70 + j * 10,
                    "gen_ai.usage.cost_usd": 0.0002 * (j + 1),
                    "session_id": f"sess-{RUN_TAG}-{idx % 32}",
                },
                created_at=st,
            )
        )
    tr = Trace(
        trace_id=tid,
        name=f"bench.{idx}",
        status="ERROR" if is_err else "OK",
        start_time=spans[0].start_time,
        end_time=spans[-1].end_time,
        duration_ms=int((spans[-1].end_time - spans[0].start_time).total_seconds() * 1000),
        total_spans=len(spans),
        error_count=1 if is_err else 0,
        run_id=f"run-{tid}",
        session_id=f"sess-{RUN_TAG}-{idx % 32}",
        user_id="bench-user",
        agent_id=agent_id,
        team_id="b2b-payment-recovery-team",
        workflow_id=None,
        created_at=spans[0].start_time,
    )
    return tr, spans


def run_parallel(fn: Callable[[int], Any], total: int, max_workers: int = MAX_WORKERS) -> Dict[str, Any]:
    latencies: List[float] = []
    lock = threading.Lock()

    def wrapped(i: int) -> None:
        t0 = time.perf_counter()
        fn(i)
        dt = (time.perf_counter() - t0) * 1000.0
        with lock:
            latencies.append(dt)

    w0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        list(ex.map(wrapped, range(total)))
    wall = time.perf_counter() - w0
    return summarize(latencies, wall)


def bench_8w(name: str, db: Any, n_traces: int = 160, spans_per_trace: int = 5, n_reads: int = 160) -> Dict[str, Any]:
    print(f"\n=== 8-Worker Sequential: {name} ===", flush=True)
    res: Dict[str, Any] = {"backend": name, "workers": MAX_WORKERS}

    items = [make_batch(i, spans_per_trace=spans_per_trace) for i in range(n_traces)]
    # Warmup schema if PostgresDb
    if isinstance(db, PostgresDb):
        try:
            db.get_traces(limit=1)
        except Exception:
            pass

    # 1. Concurrent 8-worker write: each worker upserts 1 trace + batch-inserts its 5 spans
    def write_one(i: int) -> None:
        tr, sps = items[i]
        db.upsert_trace(tr)
        db.create_spans(sps)

    res["write_trace_plus_5spans"] = run_parallel(write_one, n_traces)
    res["write_spans_per_sec"] = round((n_traces * spans_per_trace) / res["write_trace_plus_5spans"]["wall_s"], 1)
    print(f"  write ({n_traces} traces / {n_traces * spans_per_trace} spans): {res['write_trace_plus_5spans']} ({res['write_spans_per_sec']} spans/s)", flush=True)

    # 2. Concurrent 8-worker point trace reads
    tids = [items[i % len(items)][0].trace_id for i in range(n_reads)]
    res["read_get_trace"] = run_parallel(lambda i: db.get_trace(trace_id=tids[i]), n_reads)
    print(f"  get_trace ({n_reads} reads): {res['read_get_trace']}", flush=True)

    # 3. Concurrent 8-worker filtered reads
    res["read_filtered_traces"] = run_parallel(lambda i: db.get_traces(agent_id="diagnostic-agent", limit=20), 80)
    print(f"  get_traces filtered (80 reads): {res['read_filtered_traces']}", flush=True)

    # 4. Concurrent 8-worker stats/rollups
    res["read_trace_stats"] = run_parallel(lambda i: db.get_trace_stats(), 80)
    print(f"  trace_stats (80 reads): {res['read_trace_stats']}", flush=True)

    return res


def bench_traject_pgwire_pooled(n_reads: int = 160) -> Dict[str, Any]:
    import psycopg_pool
    from psycopg.rows import dict_row

    print("\n=== 8-Worker Sequential: TrajectDB PGwire (Pooled) ===", flush=True)
    pool = psycopg_pool.ConnectionPool(TRAJECT_PGWIRE, min_size=8, max_size=8, open=True, kwargs={"row_factory": dict_row})
    tids = [f"{RUN_TAG}-{i:05d}" for i in range(n_reads)]

    def read_trace(i: int) -> None:
        tid = tids[i % len(tids)]
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT trace_id, span_id, name, status, duration_ms FROM spans WHERE trace_id = '{tid}'")
                cur.fetchall()

    def read_stats(i: int) -> None:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT agent_name, COUNT(*) AS cnt, AVG(duration_ms) AS avg_ms FROM spans GROUP BY agent_name")
                cur.fetchall()

    r_trace = run_parallel(read_trace, n_reads)
    r_stats = run_parallel(read_stats, 80)
    pool.close()
    print(f"  pgwire_pooled get_trace ({n_reads} reads): {r_trace}", flush=True)
    print(f"  pgwire_pooled trace_stats (80 reads): {r_stats}", flush=True)
    return {"backend": "TrajectDB PGwire (Pooled)", "workers": MAX_WORKERS, "read_get_trace": r_trace, "read_trace_stats": r_stats}


def main() -> None:
    print(f"=== 8-WORKER SEQUENTIAL BENCHMARK | tag={RUN_TAG} | workers={MAX_WORKERS} ===", flush=True)
    out: List[Dict[str, Any]] = []

    pg17 = PostgresDb(db_url=PG17_URL, id="w8-pg17")
    out.append(bench_8w("Local PG17 (WSL Docker)", pg17))

    traject = TrajectTraceDb(http_url=TRAJECT_HTTP, pgwire_url=TRAJECT_PGWIRE)
    out.append(bench_8w("TrajectDB (WSL Docker, HTTP)", traject))
    out.append(bench_traject_pgwire_pooled())

    wisp = WispTraceDb(http_url=WISP_HTTP)
    out.append(bench_8w("WispTraceDB (Go Pebble/WAL)", wisp))

    # Neon gets smaller count (40 traces, 40 reads) to avoid hammering free-tier cloud DB over WAN
    if NEON_URL:
        neon = PostgresDb(db_url=NEON_URL, id="w8-neon")
        out.append(bench_8w("Neon Postgres (Cloud, WAN)", neon, n_traces=40, spans_per_trace=5, n_reads=40))

    path = "/opt/bench/benchmark_8w_results.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"run_tag": RUN_TAG, "workers": MAX_WORKERS, "results": out}, f, indent=2)
    print(f"\nSaved 8-worker results to {path}", flush=True)


if __name__ == "__main__":
    main()
