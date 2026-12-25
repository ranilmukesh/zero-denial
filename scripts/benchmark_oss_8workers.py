"""Equal-resource 8-worker sequential benchmark using REAL long-horizon OSS traces.

Dataset: nvidia/Open-SWE-Traces (v2.0/openhands) — 60 real multi-turn
software-engineering agent trajectories (14.70 MB JSON) with reasoning_content,
tool_calls, tool outputs, patches, and resolved/unresolved labels.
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
MAX_ATTR_CHARS = 8192  # Keeps serialized span payload safely under WispTraceDB's 64 KiB cap
RUN_TAG = f"oss-{uuid.uuid4().hex[:6]}"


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


def _clip(text: Any, limit: int = MAX_ATTR_CHARS) -> Tuple[str, bool]:
    s = "" if text is None else (text if isinstance(text, str) else json.dumps(text))
    if len(s) > limit:
        return s[:limit], True
    return s, False


def convert_dataset(path: str) -> Tuple[List[Tuple[Trace, List[Span]]], Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as f:
        rows = json.load(f)

    items: List[Tuple[Trace, List[Span]]] = []
    span_counts: List[int] = []
    total_raw_chars = 0
    total_stored_chars = 0
    truncated_spans = 0
    resolved_count = 0

    base_start = datetime.now(timezone.utc) - timedelta(hours=2)

    for idx, row in enumerate(rows):
        tid = f"{RUN_TAG}-{row.get('trajectory_id') or idx}"
        instance_id = str(row.get("instance_id") or f"inst-{idx}")
        repo = str(row.get("repo") or "unknown/repo")
        meta = row.get("metadata") or {}
        teacher = (meta.get("teacher_model") or {}).get("name") or "unknown-model"
        resolved = bool(row.get("resolved"))
        if resolved:
            resolved_count += 1

        messages = row.get("messages") or []
        t0 = base_start + timedelta(seconds=idx * 60)
        root_sid = f"{tid}-root"
        spans: List[Span] = []

        # Root trajectory span
        root_dur_ms = max(100, len(messages) * 450)
        root_span = Span(
            span_id=root_sid,
            trace_id=tid,
            parent_span_id=None,
            name=f"openhands.trajectory.{repo}",
            span_kind="AGENT",
            status_code="OK" if resolved else "ERROR",
            status_message=None if resolved else "unresolved",
            start_time=t0,
            end_time=t0 + timedelta(milliseconds=root_dur_ms),
            duration_ms=root_dur_ms,
            attributes={
                "agno.agent.id": "openhands",
                "agent_id": "openhands",
                "gen_ai.request.model": teacher,
                "model": teacher,
                "session_id": instance_id,
                "repo": repo,
                "language": str(row.get("language") or ""),
                "resolved": resolved,
                "num_messages": len(messages),
            },
            created_at=t0,
        )
        spans.append(root_span)

        cursor_ms = 0
        for m_idx, msg in enumerate(messages):
            role = str(msg.get("role") or "unknown")
            raw_content = msg.get("content") or ""
            raw_reason = msg.get("reasoning_content") or ""
            tool_calls = msg.get("tool_calls") or []
            raw_tools = json.dumps(tool_calls) if tool_calls else ""

            total_raw_chars += len(str(raw_content)) + len(str(raw_reason)) + len(raw_tools)

            content_c, c_trunc = _clip(raw_content, MAX_ATTR_CHARS)
            reason_c, r_trunc = _clip(raw_reason, MAX_ATTR_CHARS)
            tools_c, t_trunc = _clip(raw_tools, MAX_ATTR_CHARS)
            if c_trunc or r_trunc or t_trunc:
                truncated_spans += 1
            total_stored_chars += len(content_c) + len(reason_c) + len(tools_c)

            tool_name = ""
            if tool_calls and isinstance(tool_calls, list) and isinstance(tool_calls[0], dict):
                fn = tool_calls[0].get("function") or {}
                tool_name = str(fn.get("name") or tool_calls[0].get("name") or "")

            step_dur = 120 + min(2000, len(str(raw_content)) // 20)
            st = t0 + timedelta(milliseconds=cursor_ms)
            et = st + timedelta(milliseconds=step_dur)
            cursor_ms += step_dur

            kind = "LLM" if role == "assistant" else ("TOOL" if role == "tool" else "INTERNAL")
            est_tokens_in = max(1, (len(str(raw_content)) + len(str(raw_reason))) // 4)
            est_tokens_out = max(1, (len(content_c) + len(tools_c)) // 4) if role == "assistant" else 0

            spans.append(
                Span(
                    span_id=f"{tid}-m{m_idx:03d}",
                    trace_id=tid,
                    parent_span_id=root_sid,
                    name=f"{role}.{tool_name or 'turn'}",
                    span_kind=kind,
                    status_code="OK",
                    status_message=None,
                    start_time=st,
                    end_time=et,
                    duration_ms=step_dur,
                    attributes={
                        "agno.agent.id": "openhands",
                        "agent_id": "openhands",
                        "gen_ai.request.model": teacher,
                        "model": teacher,
                        "tool.name": tool_name,
                        "role": role,
                        "session_id": instance_id,
                        "repo": repo,
                        "gen_ai.usage.input_tokens": est_tokens_in,
                        "gen_ai.usage.output_tokens": est_tokens_out,
                        "gen_ai.usage.cost_usd": round((est_tokens_in * 0.0000003) + (est_tokens_out * 0.0000008), 6),
                        "content_preview": content_c,
                        "reasoning_preview": reason_c,
                        "tool_calls_preview": tools_c,
                    },
                    created_at=st,
                )
            )

        trace = Trace(
            trace_id=tid,
            name=f"{repo}:{instance_id}",
            status="OK" if resolved else "ERROR",
            start_time=spans[0].start_time,
            end_time=spans[-1].end_time,
            duration_ms=int((spans[-1].end_time - spans[0].start_time).total_seconds() * 1000),
            total_spans=len(spans),
            error_count=0 if resolved else 1,
            run_id=f"run-{tid}",
            session_id=instance_id,
            user_id="oss-bench",
            agent_id="openhands",
            team_id="swe-openhands",
            workflow_id=repo,
            created_at=spans[0].start_time,
        )
        items.append((trace, spans))
        span_counts.append(len(spans))

    total_spans = sum(span_counts)
    stats = {
        "dataset": "nvidia/Open-SWE-Traces (v2.0/openhands)",
        "trajectories": len(items),
        "resolved": resolved_count,
        "unresolved": len(items) - resolved_count,
        "total_spans": total_spans,
        "avg_spans_per_trace": round(total_spans / len(items), 1) if items else 0.0,
        "min_spans_per_trace": min(span_counts) if span_counts else 0,
        "max_spans_per_trace": max(span_counts) if span_counts else 0,
        "raw_payload_mb": round(total_raw_chars / (1024 * 1024), 2),
        "stored_payload_mb": round(total_stored_chars / (1024 * 1024), 2),
        "truncated_spans": truncated_spans,
    }
    return items, stats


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


def bench_backend(name: str, db: Any, items: List[Tuple[Trace, List[Span]]], read_n: int = 120) -> Dict[str, Any]:
    total_spans = sum(len(sps) for _, sps in items)
    print(f"\n=== OSS 8-Worker Sequential: {name} ({len(items)} trajectories / {total_spans} spans) ===", flush=True)
    res: Dict[str, Any] = {"backend": name, "workers": MAX_WORKERS, "trajectories": len(items), "total_spans": total_spans}

    if isinstance(db, PostgresDb):
        try:
            db.get_traces(limit=1)
        except Exception:
            pass

    def write_traj(i: int) -> None:
        tr, sps = items[i]
        db.upsert_trace(tr)
        # Write in chunks of 50 spans (realistic BatchSpanProcessor batching for long horizons)
        for k in range(0, len(sps), 50):
            db.create_spans(sps[k : k + 50])

    w_stats = run_parallel(write_traj, len(items))
    res["write_trajectories"] = w_stats
    res["write_spans_per_sec"] = round(total_spans / w_stats["wall_s"], 1) if w_stats["wall_s"] > 0 else 0.0
    print(f"  write: {w_stats} ({res['write_spans_per_sec']} spans/s)", flush=True)

    tids = [items[i % len(items)][0].trace_id for i in range(read_n)]
    res["read_get_trace"] = run_parallel(lambda i: db.get_trace(trace_id=tids[i]), read_n)
    print(f"  get_trace ({read_n} full long-horizon reads): {res['read_get_trace']}", flush=True)

    res["read_filtered_traces"] = run_parallel(lambda i: db.get_traces(agent_id="openhands", limit=20), 60)
    print(f"  get_traces filtered (60 reads): {res['read_filtered_traces']}", flush=True)

    res["read_error_traces"] = run_parallel(lambda i: db.get_traces(status="ERROR", limit=20), 40)
    print(f"  get_traces errors (40 reads): {res['read_error_traces']}", flush=True)

    res["read_trace_stats"] = run_parallel(lambda i: db.get_trace_stats(), 60)
    print(f"  trace_stats (60 reads): {res['read_trace_stats']}", flush=True)
    return res


def bench_traject_pgwire_pooled(items: List[Tuple[Trace, List[Span]]], read_n: int = 120) -> Dict[str, Any]:
    import psycopg_pool
    from psycopg.rows import dict_row

    print("\n=== OSS 8-Worker Sequential: TrajectDB PGwire (Pooled) ===", flush=True)
    pool = psycopg_pool.ConnectionPool(TRAJECT_PGWIRE, min_size=8, max_size=8, open=True, kwargs={"row_factory": dict_row})
    tids = [items[i % len(items)][0].trace_id for i in range(read_n)]

    def read_trace(i: int) -> None:
        tid = tids[i % len(tids)]
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT trace_id, span_id, name, status, duration_ms FROM spans WHERE trace_id = '{tid}'")
                cur.fetchall()

    def read_stats(i: int) -> None:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT model, COUNT(*) AS cnt, AVG(duration_ms) AS avg_ms FROM spans GROUP BY model")
                cur.fetchall()

    r_trace = run_parallel(read_trace, read_n)
    r_stats = run_parallel(read_stats, 60)
    pool.close()
    print(f"  pgwire_pooled get_trace ({read_n} reads): {r_trace}", flush=True)
    print(f"  pgwire_pooled trace_stats (60 reads): {r_stats}", flush=True)
    return {"backend": "TrajectDB PGwire (Pooled)", "workers": MAX_WORKERS, "read_get_trace": r_trace, "read_trace_stats": r_stats}


def main() -> None:
    items, ds_stats = convert_dataset("/opt/bench/oss_open_swe_traces.json")
    print("=== DATASET STATS ===", flush=True)
    print(json.dumps(ds_stats, indent=2), flush=True)

    results: List[Dict[str, Any]] = []

    pg17 = PostgresDb(db_url=PG17_URL, id="oss-pg17")
    results.append(bench_backend("Local PG17 (WSL Docker)", pg17, items))

    traject = TrajectTraceDb(http_url=TRAJECT_HTTP, pgwire_url=TRAJECT_PGWIRE)
    results.append(bench_backend("TrajectDB (WSL Docker, HTTP)", traject, items))
    results.append(bench_traject_pgwire_pooled(items))

    wisp = WispTraceDb(http_url=WISP_HTTP)
    results.append(bench_backend("WispTraceDB (Go Pebble/WAL)", wisp, items))

    if NEON_URL:
        neon = PostgresDb(db_url=NEON_URL, id="oss-neon")
        results.append(bench_backend("Neon Postgres (Cloud, WAN)", neon, items[:10], read_n=20))

    out_path = "/opt/bench/benchmark_oss_8w_results.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"run_tag": RUN_TAG, "dataset_stats": ds_stats, "results": results}, f, indent=2)
    print(f"\nSaved real OSS trace benchmark results to {out_path}", flush=True)


if __name__ == "__main__":
    main()
