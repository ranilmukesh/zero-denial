"""Minimal Agno BaseDb trace adapters for TrajectDB and WispTraceDB.

Operational state (sessions, memories, durable QueueConfig agno_jobs, app tables)
stays on PostgresDb. These thin adapters implement only Agno's BaseDb tracing
contract so setup_tracing(db=adapter) and AgentOS trace queries work directly
against specialized trace databases without reimplementing Agno's ORM layer.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from agno.db.base import BaseDb
from agno.db.postgres import PostgresDb
from agno.tracing.schemas import Span, Trace

logger = logging.getLogger("app.trace_adapters")


def _to_ns(dt: Optional[datetime]) -> int:
    if dt is None:
        return int(datetime.now(timezone.utc).timestamp() * 1_000_000_000)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000_000)


def _from_ns(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1_000_000_000, tz=timezone.utc)


def _sql_str(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


class BaseTraceOnlyDb(BaseDb):
    """Minimal BaseDb shim for trace-only backends.

    Raises NotImplementedError for non-trace operations because Agno sessions,
    memories, and durable queues (agno_jobs) belong on an OLTP PostgresDb.
    """

    def __init__(self, id: Optional[str] = None) -> None:
        super().__init__(id=id or self.__class__.__name__)

    def _unsupported(self, name: str) -> Any:
        raise NotImplementedError(
            f"{self.__class__.__name__} is a trace-only BaseDb adapter; '{name}' belongs on PostgresDb."
        )

    def table_exists(self, table_name: str) -> bool:
        return table_name in ("agno_traces", "agno_spans")

    def get_latest_schema_version(self, table_name: str):
        return "1"

    def upsert_schema_version(self, table_name: str, version: str):
        return None

    def get_session(self, *args, **kwargs):
        return self._unsupported("get_session")

    def get_sessions(self, *args, **kwargs):
        return self._unsupported("get_sessions")

    def rename_session(self, *args, **kwargs):
        return self._unsupported("rename_session")

    def upsert_session(self, *args, **kwargs):
        return self._unsupported("upsert_session")

    def upsert_sessions(self, *args, **kwargs):
        return self._unsupported("upsert_sessions")

    def delete_session(self, *args, **kwargs):
        return self._unsupported("delete_session")

    def delete_sessions(self, *args, **kwargs):
        return self._unsupported("delete_sessions")

    def get_user_memory(self, *args, **kwargs):
        return self._unsupported("get_user_memory")

    def get_user_memories(self, *args, **kwargs):
        return self._unsupported("get_user_memories")

    def get_user_memory_stats(self, *args, **kwargs):
        return self._unsupported("get_user_memory_stats")

    def get_all_memory_topics(self, *args, **kwargs):
        return self._unsupported("get_all_memory_topics")

    def upsert_user_memory(self, *args, **kwargs):
        return self._unsupported("upsert_user_memory")

    def upsert_memories(self, *args, **kwargs):
        return self._unsupported("upsert_memories")

    def delete_user_memory(self, *args, **kwargs):
        return self._unsupported("delete_user_memory")

    def delete_user_memories(self, *args, **kwargs):
        return self._unsupported("delete_user_memories")

    def clear_memories(self, *args, **kwargs):
        return self._unsupported("clear_memories")

    def get_metrics(self, *args, **kwargs):
        return self._unsupported("get_metrics")

    def calculate_metrics(self, *args, **kwargs):
        return self._unsupported("calculate_metrics")

    def get_knowledge_content(self, *args, **kwargs):
        return self._unsupported("get_knowledge_content")

    def get_knowledge_contents(self, *args, **kwargs):
        return self._unsupported("get_knowledge_contents")

    def upsert_knowledge_content(self, *args, **kwargs):
        return self._unsupported("upsert_knowledge_content")

    def delete_knowledge_content(self, *args, **kwargs):
        return self._unsupported("delete_knowledge_content")

    def create_eval_run(self, *args, **kwargs):
        return self._unsupported("create_eval_run")

    def get_eval_run(self, *args, **kwargs):
        return self._unsupported("get_eval_run")

    def get_eval_runs(self, *args, **kwargs):
        return self._unsupported("get_eval_runs")

    def rename_eval_run(self, *args, **kwargs):
        return self._unsupported("rename_eval_run")

    def delete_eval_runs(self, *args, **kwargs):
        return self._unsupported("delete_eval_runs")

    def get_learning(self, *args, **kwargs):
        return self._unsupported("get_learning")

    def get_learnings(self, *args, **kwargs):
        return self._unsupported("get_learnings")

    def upsert_learning(self, *args, **kwargs):
        return self._unsupported("upsert_learning")

    def delete_learning(self, *args, **kwargs):
        return self._unsupported("delete_learning")


class TrajectTraceDb(BaseTraceOnlyDb):
    """Agno BaseDb trace adapter for TrajectDB (future-agi/trajectdb)."""

    def __init__(
        self,
        http_url: str = "http://127.0.0.1:14318",
        pgwire_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        super().__init__(id="trajectdb-traces")
        self.http_url = http_url.rstrip("/")
        self.pgwire_url = pgwire_url
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.Client(base_url=self.http_url, headers=headers, timeout=timeout)
        self._trace_meta: Dict[str, Trace] = {}

    def _query_http(self, sql: str) -> List[Dict[str, Any]]:
        r = self._client.post("/api/v1/query", json={"query": sql})
        r.raise_for_status()
        return r.json().get("rows", [])

    def _query_pgwire(self, sql: str) -> List[Dict[str, Any]]:
        import psycopg
        from psycopg.rows import dict_row

        assert self.pgwire_url
        with psycopg.connect(self.pgwire_url, row_factory=dict_row, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                return list(cur.fetchall())

    def _query(self, sql: str, use_pgwire: bool = False) -> List[Dict[str, Any]]:
        if use_pgwire and self.pgwire_url:
            return self._query_pgwire(sql)
        return self._query_http(sql)

    @staticmethod
    def _span_to_traject(span: Span) -> Dict[str, Any]:
        attrs = span.attributes or {}
        flat_attrs = {str(k): ("" if v is None else str(v)) for k, v in attrs.items()}
        return {
            "trace_id": span.trace_id,
            "span_id": span.span_id,
            "parent_span_id": span.parent_span_id,
            "name": span.name,
            "kind": span.span_kind or "INTERNAL",
            "status": span.status_code or "UNSET",
            "status_message": span.status_message or "",
            "start_ns": _to_ns(span.start_time),
            "end_ns": _to_ns(span.end_time),
            "duration_ms": float(span.duration_ms or 0.0),
            "agent_name": str(
                attrs.get("agno.agent.name")
                or attrs.get("agno.team.name")
                or attrs.get("agno.agent.id")
                or attrs.get("agno.team.id")
                or attrs.get("agent.id")
                or attrs.get("agent_id")
                or ""
            ),
            "session_id": str(attrs.get("session.id") or attrs.get("agno.session.id") or attrs.get("session_id") or ""),
            "user_id": str(attrs.get("user.id") or attrs.get("agno.user.id") or attrs.get("user_id") or ""),
            "model": str(attrs.get("gen_ai.request.model") or attrs.get("llm.model_name") or attrs.get("model") or ""),
            "tool_name": str(attrs.get("tool.name") or attrs.get("openinference.tool.name") or ""),
            "attributes": flat_attrs,
        }

    @staticmethod
    def _row_to_span(row: Dict[str, Any]) -> Span:
        start_ns = int(row.get("start_ns") or 0)
        end_ns = int(row.get("end_ns") or start_ns)
        attrs = row.get("attributes")
        if isinstance(attrs, str):
            try:
                attrs = json.loads(attrs)
            except Exception:
                attrs = {}
        start_dt = _from_ns(start_ns) if start_ns else datetime.now(timezone.utc)
        end_dt = _from_ns(end_ns) if end_ns else start_dt
        return Span(
            span_id=str(row.get("span_id", "")),
            trace_id=str(row.get("trace_id", "")),
            parent_span_id=row.get("parent_span_id") or None,
            name=str(row.get("name", "")),
            span_kind=str(row.get("kind", "INTERNAL")),
            status_code=str(row.get("status", "UNSET")),
            status_message=row.get("status_message") or None,
            start_time=start_dt,
            end_time=end_dt,
            duration_ms=int(float(row.get("duration_ms") or 0)),
            attributes=attrs if isinstance(attrs, dict) else {},
            created_at=start_dt,
        )

    def upsert_trace(self, trace: Trace) -> None:
        self._trace_meta[trace.trace_id] = trace

    def create_span(self, span: Span) -> None:
        r = self._client.post("/api/v1/spans", json=self._span_to_traject(span))
        r.raise_for_status()

    def create_spans(self, spans: List[Span]) -> None:
        if not spans:
            return
        r = self._client.post("/api/v1/spans/batch", json={"spans": [self._span_to_traject(s) for s in spans]})
        r.raise_for_status()

    def get_span(self, span_id: str) -> Optional[Span]:
        sql = (
            "SELECT trace_id, span_id, parent_span_id, name, kind, status, status_message, "
            f"start_ns, end_ns, duration_ms, attributes FROM spans WHERE span_id = {_sql_str(span_id)} LIMIT 1"
        )
        rows = self._query(sql)
        return self._row_to_span(rows[0]) if rows else None

    def get_spans(
        self,
        trace_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        limit: Optional[int] = 1000,
        use_pgwire: bool = False,
    ) -> List[Span]:
        conds = []
        if trace_id:
            conds.append(f"trace_id = {_sql_str(trace_id)}")
        if parent_span_id:
            conds.append(f"parent_span_id = {_sql_str(parent_span_id)}")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        sql = (
            "SELECT trace_id, span_id, parent_span_id, name, kind, status, status_message, "
            f"start_ns, end_ns, duration_ms, attributes FROM spans {where} LIMIT {int(limit or 1000)}"
        )
        return [self._row_to_span(r) for r in self._query(sql, use_pgwire=use_pgwire)]

    def get_trace(self, trace_id: Optional[str] = None, run_id: Optional[str] = None, use_pgwire: bool = False) -> Optional[Trace]:
        if not trace_id:
            return None
        spans = self.get_spans(trace_id=trace_id, limit=500, use_pgwire=use_pgwire)
        if not spans:
            return self._trace_meta.get(trace_id)
        start_t = min(s.start_time for s in spans)
        end_t = max(s.end_time for s in spans)
        err_count = sum(1 for s in spans if (s.status_code or "").upper() == "ERROR")
        root = next((s for s in spans if not s.parent_span_id), spans[0])
        meta = self._trace_meta.get(trace_id)
        return Trace(
            trace_id=trace_id,
            name=meta.name if meta else root.name,
            status="ERROR" if err_count else "OK",
            start_time=start_t,
            end_time=end_t,
            duration_ms=int((end_t - start_t).total_seconds() * 1000),
            total_spans=len(spans),
            error_count=err_count,
            run_id=meta.run_id if meta else None,
            session_id=meta.session_id if meta else None,
            user_id=meta.user_id if meta else None,
            agent_id=meta.agent_id if meta else None,
            team_id=meta.team_id if meta else None,
            workflow_id=meta.workflow_id if meta else None,
            created_at=start_t,
        )

    def get_traces(
        self,
        run_id: Optional[str] = None,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        team_id: Optional[str] = None,
        workflow_id: Optional[str] = None,
        status: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: Optional[int] = 20,
        page: Optional[int] = 1,
        filter_expr: Optional[Dict[str, Any]] = None,
        use_pgwire: bool = False,
    ) -> Tuple[List[Trace], int]:
        conds = []
        if agent_id:
            conds.append(f"agent_name = {_sql_str(agent_id)}")
        if session_id:
            conds.append(f"session_id = {_sql_str(session_id)}")
        if user_id:
            conds.append(f"user_id = {_sql_str(user_id)}")
        if status:
            conds.append(f"status = {_sql_str(status)}")
        if start_time:
            conds.append(f"start_ns >= {_to_ns(start_time)}")
        if end_time:
            conds.append(f"start_ns <= {_to_ns(end_time)}")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        lim = int(limit or 20)
        offset = max(0, (int(page or 1) - 1) * lim)
        sql = (
            "SELECT trace_id, MIN(start_ns) AS min_ns, MAX(end_ns) AS max_ns, "
            "COUNT(*) AS total_spans, "
            "SUM(CASE WHEN status = 'ERROR' THEN 1 ELSE 0 END) AS err_count "
            f"FROM spans {where} GROUP BY trace_id ORDER BY min_ns DESC LIMIT {lim} OFFSET {offset}"
        )
        rows = self._query(sql, use_pgwire=use_pgwire)
        traces = []
        for r in rows:
            tid = str(r.get("trace_id", ""))
            min_ns = int(r.get("min_ns") or 0)
            max_ns = int(r.get("max_ns") or min_ns)
            err = int(r.get("err_count") or 0)
            start_dt = _from_ns(min_ns) if min_ns else datetime.now(timezone.utc)
            end_dt = _from_ns(max_ns) if max_ns else start_dt
            traces.append(
                Trace(
                    trace_id=tid,
                    name=tid,
                    status="ERROR" if err > 0 else "OK",
                    start_time=start_dt,
                    end_time=end_dt,
                    duration_ms=int((max_ns - min_ns) / 1_000_000) if max_ns >= min_ns else 0,
                    total_spans=int(r.get("total_spans") or 0),
                    error_count=err,
                    run_id=None,
                    session_id=session_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    team_id=None,
                    workflow_id=None,
                    created_at=start_dt,
                )
            )
        return traces, len(traces)

    def get_trace_stats(self, *args, **kwargs) -> Tuple[List[Dict[str, Any]], int]:
        rows = self._query(
            "SELECT agent_name, COUNT(*) AS total_spans, AVG(duration_ms) AS avg_ms FROM spans GROUP BY agent_name"
        )
        return rows, len(rows)

    def get_span_stats(self, *args, **kwargs) -> Tuple[List[Dict[str, Any]], int]:
        rows = self._query(
            "SELECT model, COUNT(*) AS total_calls, AVG(duration_ms) AS avg_ms FROM spans GROUP BY model"
        )
        return rows, len(rows)


class WispTraceDb(BaseTraceOnlyDb):
    """Agno BaseDb trace adapter for WispTraceDB (GuhaneshT/WispTraceDB)."""

    def __init__(self, http_url: str = "http://127.0.0.1:18080", timeout: float = 15.0) -> None:
        super().__init__(id="wisptracedb-traces")
        self.http_url = http_url.rstrip("/")
        self._client = httpx.Client(base_url=self.http_url, timeout=timeout)
        self._trace_meta: Dict[str, Trace] = {}

    @staticmethod
    def _span_to_wisp(span: Span) -> Dict[str, Any]:
        attrs = span.attributes or {}
        st = (span.status_code or "unset").lower()
        if st not in ("ok", "error", "unset"):
            st = "unset"
        return {
            "trace_id": span.trace_id,
            "span_id": span.span_id,
            "parent_span_id": span.parent_span_id or "",
            "start_unix_ns": _to_ns(span.start_time),
            "duration_ms": int(span.duration_ms or 0),
            "agent": str(attrs.get("agno.agent.id") or attrs.get("agent.id") or attrs.get("agent_id") or ""),
            "model": str(attrs.get("gen_ai.request.model") or attrs.get("llm.model_name") or attrs.get("model") or ""),
            "tool": str(attrs.get("tool.name") or attrs.get("openinference.tool.name") or ""),
            "team": str(attrs.get("agno.team.id") or attrs.get("team_id") or ""),
            "status": st,
            "tokens_in": int(attrs.get("gen_ai.usage.input_tokens") or 0),
            "tokens_out": int(attrs.get("gen_ai.usage.output_tokens") or 0),
            "cost_usd": float(attrs.get("gen_ai.usage.cost_usd") or 0.0),
            "payload": {"name": span.name, "attributes": attrs},
        }

    @staticmethod
    def _row_to_span(row: Dict[str, Any]) -> Span:
        start_ns = int(row.get("start_unix_ns") or 0)
        dur_ms = int(row.get("duration_ms") or 0)
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        start_dt = _from_ns(start_ns) if start_ns else datetime.now(timezone.utc)
        end_dt = _from_ns(start_ns + dur_ms * 1_000_000) if start_ns else start_dt
        return Span(
            span_id=str(row.get("span_id", "")),
            trace_id=str(row.get("trace_id", "")),
            parent_span_id=row.get("parent_span_id") or None,
            name=str(payload.get("name") or row.get("tool") or row.get("agent") or "span"),
            span_kind="INTERNAL",
            status_code=str(row.get("status", "unset")).upper(),
            status_message=None,
            start_time=start_dt,
            end_time=end_dt,
            duration_ms=dur_ms,
            attributes=payload.get("attributes") if isinstance(payload, dict) else {},
            created_at=start_dt,
        )

    def upsert_trace(self, trace: Trace) -> None:
        self._trace_meta[trace.trace_id] = trace

    def create_span(self, span: Span) -> None:
        r = self._client.post("/api/v1/spans", json=self._span_to_wisp(span))
        r.raise_for_status()

    def create_spans(self, spans: List[Span]) -> None:
        if not spans:
            return
        r = self._client.post("/api/v1/spans/batch", json=[self._span_to_wisp(s) for s in spans])
        r.raise_for_status()

    def get_span(self, span_id: str) -> Optional[Span]:
        r = self._client.get("/api/v1/traces", params={"limit": 1000, "hours": 24})
        r.raise_for_status()
        for row in r.json().get("spans") or []:
            if row.get("span_id") == span_id:
                return self._row_to_span(row)
        return None

    def get_spans(
        self,
        trace_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        limit: Optional[int] = 1000,
    ) -> List[Span]:
        if trace_id:
            r = self._client.get(f"/api/v1/traces/{trace_id}")
            r.raise_for_status()
            rows = r.json().get("spans") or []
        else:
            r = self._client.get("/api/v1/traces", params={"limit": int(limit or 1000), "hours": 24})
            r.raise_for_status()
            rows = r.json().get("spans") or []
        if parent_span_id:
            rows = [x for x in rows if x.get("parent_span_id") == parent_span_id]
        return [self._row_to_span(x) for x in rows[: int(limit or 1000)]]

    def get_trace(self, trace_id: Optional[str] = None, run_id: Optional[str] = None) -> Optional[Trace]:
        if not trace_id:
            return None
        spans = self.get_spans(trace_id=trace_id, limit=500)
        if not spans:
            return self._trace_meta.get(trace_id)
        start_t = min(s.start_time for s in spans)
        end_t = max(s.end_time for s in spans)
        err_count = sum(1 for s in spans if (s.status_code or "").upper() == "ERROR")
        root = next((s for s in spans if not s.parent_span_id), spans[0])
        meta = self._trace_meta.get(trace_id)
        return Trace(
            trace_id=trace_id,
            name=meta.name if meta else root.name,
            status="ERROR" if err_count else "OK",
            start_time=start_t,
            end_time=end_t,
            duration_ms=int((end_t - start_t).total_seconds() * 1000),
            total_spans=len(spans),
            error_count=err_count,
            run_id=meta.run_id if meta else None,
            session_id=meta.session_id if meta else None,
            user_id=meta.user_id if meta else None,
            agent_id=meta.agent_id if meta else None,
            team_id=meta.team_id if meta else None,
            workflow_id=meta.workflow_id if meta else None,
            created_at=start_t,
        )

    def get_traces(
        self,
        run_id: Optional[str] = None,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        team_id: Optional[str] = None,
        workflow_id: Optional[str] = None,
        status: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: Optional[int] = 20,
        page: Optional[int] = 1,
        filter_expr: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Trace], int]:
        params: Dict[str, Any] = {"limit": int(limit or 20) * 5, "hours": 24}
        if agent_id:
            params["agent"] = agent_id
        if status:
            params["status"] = status.lower()
        r = self._client.get("/api/v1/traces", params=params)
        r.raise_for_status()
        grouped: Dict[str, List[Span]] = {}
        for row in r.json().get("spans") or []:
            sp = self._row_to_span(row)
            grouped.setdefault(sp.trace_id, []).append(sp)
        traces = []
        for tid, sps in grouped.items():
            st = min(s.start_time for s in sps)
            et = max(s.end_time for s in sps)
            err = sum(1 for s in sps if (s.status_code or "").upper() == "ERROR")
            traces.append(
                Trace(
                    trace_id=tid,
                    name=tid,
                    status="ERROR" if err else "OK",
                    start_time=st,
                    end_time=et,
                    duration_ms=int((et - st).total_seconds() * 1000),
                    total_spans=len(sps),
                    error_count=err,
                    run_id=None,
                    session_id=None,
                    user_id=None,
                    agent_id=agent_id,
                    team_id=None,
                    workflow_id=None,
                    created_at=st,
                )
            )
        lim = int(limit or 20)
        return traces[:lim], len(traces)

    def get_trace_stats(self, *args, **kwargs) -> Tuple[List[Dict[str, Any]], int]:
        r = self._client.get("/api/v1/aggregates", params={"hours": 24})
        r.raise_for_status()
        buckets = r.json().get("buckets") or []
        return buckets, len(buckets)

    def get_span_stats(self, *args, **kwargs) -> Tuple[List[Dict[str, Any]], int]:
        return self.get_trace_stats(*args, **kwargs)


class DualWriteTraceDb(BaseTraceOnlyDb):
    """Writes every trace/span to both a primary PostgresDb (for os.agno.com UI)
    and a secondary trace DB (TrajectDB or WispTraceDB) for fast analytics.

    Reads delegate to primary so os.agno.com/traces stays in sync, while
    secondary write failures are logged without breaking live runs.
    """

    def __init__(self, primary: BaseDb, secondary: BaseDb) -> None:
        super().__init__(id=f"dual-{getattr(primary, 'id', 'primary')}+{getattr(secondary, 'id', 'secondary')}")
        self.primary = primary
        self.secondary = secondary

    def upsert_trace(self, trace: Trace) -> None:
        self.primary.upsert_trace(trace)
        try:
            self.secondary.upsert_trace(trace)
        except Exception as e:
            logger.warning("Secondary trace upsert_trace failed (%s): %s", self.secondary.id, e)

    def create_span(self, span: Span) -> None:
        self.primary.create_span(span)
        try:
            self.secondary.create_span(span)
        except Exception as e:
            logger.warning("Secondary trace create_span failed (%s): %s", self.secondary.id, e)

    def create_spans(self, spans: List[Span]) -> None:
        if not spans:
            return
        self.primary.create_spans(spans)
        try:
            self.secondary.create_spans(spans)
        except Exception as e:
            logger.warning("Secondary trace create_spans failed (%s): %s", self.secondary.id, e)

    def get_span(self, span_id: str):
        return self.primary.get_span(span_id)

    def get_spans(self, *args, **kwargs):
        return self.primary.get_spans(*args, **kwargs)

    def get_trace(self, *args, **kwargs):
        return self.primary.get_trace(*args, **kwargs)

    def get_traces(self, *args, **kwargs):
        return self.primary.get_traces(*args, **kwargs)

    def get_trace_stats(self, *args, **kwargs):
        return self.primary.get_trace_stats(*args, **kwargs)

    def get_span_stats(self, *args, **kwargs):
        return self.primary.get_span_stats(*args, **kwargs)


def build_trace_db(settings_obj: Any) -> Optional[BaseDb]:
    """Select the Agno tracing DB backend from settings.TRACE_BACKEND.

    Supported values: postgres | trajectdb | wisptracedb | dual | dual_wisp
    """
    backend = getattr(settings_obj, "TRACE_BACKEND", "postgres").lower()
    ops_url = getattr(settings_obj, "OPS_DB_URL", "") or getattr(settings_obj, "NEON_DB_URL", "")
    if backend == "dual" and ops_url.startswith(("postgresql", "postgres")):
        primary = PostgresDb(db_url=ops_url, id="ops-postgres")
        secondary = TrajectTraceDb(
            http_url=settings_obj.TRAJECTDB_HTTP_URL,
            pgwire_url=settings_obj.TRAJECTDB_PGWIRE_URL,
        )
        return DualWriteTraceDb(primary=primary, secondary=secondary)
    if backend == "dual_wisp" and ops_url.startswith(("postgresql", "postgres")):
        primary = PostgresDb(db_url=ops_url, id="ops-postgres")
        secondary = WispTraceDb(http_url=settings_obj.WISPTRACEDB_HTTP_URL)
        return DualWriteTraceDb(primary=primary, secondary=secondary)
    if backend == "trajectdb":
        return TrajectTraceDb(
            http_url=settings_obj.TRAJECTDB_HTTP_URL,
            pgwire_url=settings_obj.TRAJECTDB_PGWIRE_URL,
        )
    if backend == "wisptracedb":
        return WispTraceDb(http_url=settings_obj.WISPTRACEDB_HTTP_URL)
    if ops_url.startswith(("postgresql", "postgres")):
        return PostgresDb(db_url=ops_url, id="postgres-traces")
    return None
