"""Identical trace & DB benchmark across:
  1. Neon PostgreSQL (cloud) via Agno PostgresDb
  2. Local PostgreSQL 17 (WSL Docker) via Agno PostgresDb
  3. TrajectDB (WSL Docker) via thin TrajectTraceDb(BaseDb) (HTTP + PGwire reads)
  4. WispTraceDB (WSL systemd Go wrapper) via thin WispTraceDb(BaseDb)
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
import uuid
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

RUN_TAG = uuid.uuid4().hex[:8]
AGENTS = ["diagnostic-agent", "compliance-agent"]
MODELS = ["nvidia/nemotron-3.5-lightning-30b-a3b", "qwen/qwen4-35b-a3b"]


def pct(samples: List[float], p: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    idx = min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1))))
    return round(s[idx], 2)


def summarize(samples: List[float]) -> Dict[str, float]:
    return {
        "n": len(samples),
        "p50_ms": pct(samples, 50),
        "p95_ms": pct(samples, 95),
        "p99_ms": pct(samples, 99),
        "mean_ms": round(statistics.mean(samples), 2) if samples else 0.0,
    }


def make_trace_and_spans(idx: int, spans_per_trace: int = 5) -> Tuple[Trace, List[Span]]:
    tid = f"bench-{RUN_TAG}-{idx:04d}"
    base = datetime.now(timezone.utc) - timedelta(seconds=(1000 - idx))
    agent_id = AGENTS[idx % len(AGENTS)]
    model_id = MODELS[idx % len(MODELS)]
    is_err = (idx % 10 == 0)
    spans: List[Span] = []
    root_sid = f"{tid}-s0"
    for j in range(spans_per_trace):
        st = base + timedelta(milliseconds=j * 45)
        dur = 40 + (j * 17)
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
                    "gen_ai.usage.input_tokens": 180 + j * 40,
                    "gen_ai.usage.output_tokens": 60 + j * 15,
                    "gen_ai.usage.cost_usd": 0.0002 * (j + 1),
                    "session_id": f"sess-{RUN_TAG}-{idx % 20}",
                    "scenario": "first_schema_drift" if idx % 2 else "unsafe_order",
                },
                created_at=st,
            )
        )
    trace = Trace(
        trace_id=tid,
        name=f"bench.recovery.{idx}",
        status="ERROR" if is_err else "OK",
        start_time=spans[0].start_time,
        end_time=spans[-1].end_time,
        duration_ms=int((spans[-1].end_time - spans[0].start_time).total_seconds() * 1000),
        total_spans=len(spans),
        error_count=1 if is_err else 0,
        run_id=f"run-{tid}",
        session_id=f"sess-{RUN_TAG}-{idx % 20}",
        user_id="bench-user",
        agent_id=agent_id,
        team_id="b2b-payment-recovery-team",
        workflow_id=None,
        created_at=spans[0].start_time,
    )
    return trace, spans


def time_calls(fn: Callable[[int], Any], count: int) -> List[float]:
    times: List[float] = []
    for i in range(count):
        t0 = time.perf_counter()
        fn(i)
        times.append((time.perf_counter() - t0) * 1000.0)
    return times


def bench_backend(name: str, db: Any, single_n: int = 40, batch_traces: int = 120, spans_per_trace: int = 5, batch_size: int = 50) -> Dict[str, Any]:
    print(f"\n>>> Benchmarking: {name} <<<", flush=True)
    result: Dict[str, Any] = {"backend": name}

    # Ensure Postgres tables exist before timing
    if isinstance(db, PostgresDb):
        t0 = time.perf_counter()
        try:
            db.get_traces(limit=1)
        except Exception:
            pass
        result["init_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    # 1. Single-span writes (SimpleSpanProcessor pattern)
    single_pairs = [make_trace_and_spans(i, spans_per_trace=1) for i in range(single_n)]
    # Warmup 2
    for tr, sps in single_pairs[:2]:
        db.upsert_trace(tr)
        db.create_span(sps[0])
    t_single = time_calls(lambda i: (db.upsert_trace(single_pairs[i][0]), db.create_span(single_pairs[i][1][0])), single_n)
    result["single_span_write"] = summarize(t_single)
    print(f"  single_span_write: {result['single_span_write']}", flush=True)

    # 2. Batch-span writes (BatchSpanProcessor pattern: batch_traces * spans_per_trace)
    all_traces: List[Trace] = []
    all_spans: List[Span] = []
    for i in range(single_n, single_n + batch_traces):
        tr, sps = make_trace_and_spans(i, spans_per_trace=spans_per_trace)
        all_traces.append(tr)
        all_spans.extend(sps)

    t_batch_start = time.perf_counter()
    batch_latencies: List[float] = []
    for tr in all_traces:
        db.upsert_trace(tr)
    for k in range(0, len(all_spans), batch_size):
        chunk = all_spans[k : k + batch_size]
        tb0 = time.perf_counter()
        db.create_spans(chunk)
        batch_latencies.append((time.perf_counter() - tb0) * 1000.0)
    total_batch_s = time.perf_counter() - t_batch_start
    result["batch_write_spans"] = len(all_spans)
    result["batch_write_total_s"] = round(total_batch_s, 3)
    result["batch_write_spans_per_sec"] = round(len(all_spans) / total_batch_s, 1)
    result["batch_chunk_latency"] = summarize(batch_latencies)
    print(f"  batch_write: {len(all_spans)} spans in {total_batch_s:.3f}s ({result['batch_write_spans_per_sec']} spans/s) | chunk={result['batch_chunk_latency']}", flush=True)

    # 3. Point trace lookup get_trace(trace_id)
    sample_tids = [all_traces[i % len(all_traces)].trace_id for i in range(40)]
    t_get_trace = time_calls(lambda i: db.get_trace(trace_id=sample_tids[i]), 40)
    result["get_trace"] = summarize(t_get_trace)
    print(f"  get_trace: {result['get_trace']}", flush=True)

    # 4. Filtered list get_traces(agent_id='diagnostic-agent', limit=20)
    t_list = time_calls(lambda i: db.get_traces(agent_id="diagnostic-agent", limit=20), 25)
    result["get_traces_filtered"] = summarize(t_list)
    print(f"  get_traces_filtered: {result['get_traces_filtered']}", flush=True)

    # 5. Error-filtered list get_traces(status='ERROR', limit=20)
    t_err = time_calls(lambda i: db.get_traces(status="ERROR", limit=20), 20)
    result["get_traces_errors"] = summarize(t_err)
    print(f"  get_traces_errors: {result['get_traces_errors']}", flush=True)

    # 6. Optional PGwire comparison for TrajectDB
    if isinstance(db, TrajectTraceDb) and db.pgwire_url:
        t_pg_trace = time_calls(lambda i: db.get_trace(trace_id=sample_tids[i], use_pgwire=True), 25)
        t_pg_list = time_calls(lambda i: db.get_traces(agent_id="diagnostic-agent", limit=20, use_pgwire=True), 20)
        result["pgwire_get_trace"] = summarize(t_pg_trace)
        result["pgwire_get_traces_filtered"] = summarize(t_pg_list)
        print(f"  pgwire_get_trace: {result['pgwire_get_trace']}", flush=True)
        print(f"  pgwire_get_traces_filtered: {result['pgwire_get_traces_filtered']}", flush=True)

    # 7. Analytical stats / rollups
    t_stats = time_calls(lambda i: db.get_trace_stats(), 15)
    result["trace_stats"] = summarize(t_stats)
    print(f"  trace_stats: {result['trace_stats']}", flush=True)

    return result


def main() -> None:
    print(f"=== Benchmark Run Tag: {RUN_TAG} ===", flush=True)
    results: List[Dict[str, Any]] = []

    pg17 = PostgresDb(db_url=PG17_URL, id="bench-pg17")
    results.append(bench_backend("Local PG17 (WSL Docker)", pg17))

    if NEON_URL:
        neon = PostgresDb(db_url=NEON_URL, id="bench-neon")
        results.append(bench_backend("Neon Postgres (Cloud)", neon))

    traject = TrajectTraceDb(http_url=TRAJECT_HTTP, pgwire_url=TRAJECT_PGWIRE)
    results.append(bench_backend("TrajectDB (WSL Docker)", traject))

    wisp = WispTraceDb(http_url=WISP_HTTP)
    results.append(bench_backend("WispTraceDB (Go Pebble/WAL)", wisp))

    out_path = "/opt/bench/benchmark_results.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"run_tag": RUN_TAG, "results": results}, f, indent=2)
    print(f"\nSaved full JSON results to {out_path}", flush=True)


if __name__ == "__main__":
    main()
