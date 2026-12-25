import os
from contextlib import asynccontextmanager

import uvicorn
from agno.os import AgentOS, QueueConfig
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse

from app.agent import claims_recovery_team, db, traces_db
from app.config import settings
from app.db import run_migrations
from app.edi_claims import EDI_DEMO_SCENARIOS
from app.semantica_integration import shared_context

# 1. Custom domain & compliance routes on base FastAPI app
base_app = FastAPI(title="Healthcare EDI 837/835 Denial Recovery API")


@base_app.get("/api/claims/scenarios")
async def list_edi_claim_scenarios():
    """List built-in EDI 837/835 denial recovery scenarios."""
    return JSONResponse(
        content={
            "status": "success",
            "count": len(EDI_DEMO_SCENARIOS),
            "scenarios": {k: v["description"] for k, v in EDI_DEMO_SCENARIOS.items()},
        }
    )


@base_app.get("/api/tracing/backend")
async def get_active_tracing_backend():
    """Report which specialized trace DB backend is wired into Agno setup_tracing."""
    return JSONResponse(
        content={
            "trace_backend": settings.TRACE_BACKEND,
            "trace_db_id": getattr(traces_db, "id", None),
            "durable_queue": settings.QUEUE_DURABLE,
            "queue_per_session": settings.QUEUE_PER_SESSION,
            "queue_max_concurrency": settings.QUEUE_MAX_CONCURRENCY,
            "queue_max_attempts": settings.QUEUE_MAX_ATTEMPTS,
            "model": settings.NVIDIA_MODEL,
        }
    )


@base_app.get("/api/compliance/graph")
async def get_semantica_knowledge_graph():
    """Retrieve full Semantica Knowledge Graph representation for audit dashboards."""
    graph_dict = shared_context.kg.to_dict()
    return JSONResponse(
        content={
            "status": "success",
            "nodes_count": len(graph_dict.get("nodes", [])),
            "edges_count": len(graph_dict.get("edges", [])),
            "graph": graph_dict,
        }
    )


@base_app.get("/api/compliance/export")
async def export_prov_o_compliance_report(output_filename: str = "compliance_audit.ttl"):
    """Export W3C PROV-O RDF Turtle file for HIPAA/compliance auditors."""
    res = shared_context.export_compliance_report(output_path=output_filename, format="turtle")
    if res.get("success") and os.path.exists(output_filename):
        return FileResponse(
            path=output_filename,
            media_type="text/turtle",
            filename=output_filename,
        )
    return JSONResponse(status_code=500, content=res)


@base_app.get("/api/compliance/precedents")
async def get_schema_drift_precedents(scenario: str = Query(..., description="Payer EDI denial scenario")):
    """Query precedent decisions recorded in the Semantica Knowledge Graph."""
    precedents = shared_context.find_precedents(scenario)
    return JSONResponse(
        content={
            "scenario": scenario,
            "count": len(precedents),
            "precedents": precedents,
        }
    )


@asynccontextmanager
async def lifespan(app):
    try:
        ops_url = settings.OPS_DB_URL or settings.NEON_DB_URL
        if ops_url:
            run_migrations(ops_url)
    except Exception as e:
        print(f"[Warning] DB Migration during startup: {e}")
    yield


# 2. Agno 3.3.6 AgentOS with durable queues (agno_jobs), session isolation,
#    and at-most-once execution (max_attempts=1) to prevent duplicate claims.
queue_cfg = (
    QueueConfig(
        durable=True,
        max_concurrency=settings.QUEUE_MAX_CONCURRENCY,
        max_queue_depth=settings.QUEUE_MAX_DEPTH,
        max_attempts=settings.QUEUE_MAX_ATTEMPTS,
        queue_per_session=settings.QUEUE_PER_SESSION,
    )
    if db is not None and settings.QUEUE_DURABLE
    else None
)

agent_os = AgentOS(
    id="edi-claims-recovery-os",
    teams=[claims_recovery_team],
    db=db,
    tracing=False,  # setup_tracing(db=traces_db) is configured explicitly in app/agent.py
    queue=queue_cfg,
    base_app=base_app,
    lifespan=lifespan,
    on_route_conflict="preserve_base_app",
)

app = agent_os.get_app()

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=settings.PORT, reload=True)
