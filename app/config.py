import os

from dotenv import load_dotenv

load_dotenv()


class Settings:
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "local")
    ALLOW_SQLITE_FALLBACK: bool = os.getenv("ALLOW_SQLITE_FALLBACK", "false").lower() in ("true", "1", "yes")
    NEON_DB_URL: str = os.getenv(
        "NEON_DB_URL",
        "postgresql+psycopg://postgres:postgres@localhost:5432/integration_recovery_demo",
    )
    # Operational DB override (set to local PG17 cluster in WSL to avoid cloud WAN latency)
    OPS_DB_URL: str = os.getenv("OPS_DB_URL", NEON_DB_URL)

    # Specialized trace backend selector: postgres | trajectdb | wisptracedb
    TRACE_BACKEND: str = os.getenv("TRACE_BACKEND", "postgres").lower()
    TRAJECTDB_HTTP_URL: str = os.getenv("TRAJECTDB_HTTP_URL", "http://127.0.0.1:14318")
    TRAJECTDB_PGWIRE_URL: str = os.getenv(
        "TRAJECTDB_PGWIRE_URL", "postgresql://postgres@127.0.0.1:15433/trajectdb?sslmode=disable"
    )
    WISPTRACEDB_HTTP_URL: str = os.getenv("WISPTRACEDB_HTTP_URL", "http://127.0.0.1:18080")

    # Agno 3.3.6 durable background queue settings
    QUEUE_DURABLE: bool = os.getenv("QUEUE_DURABLE", "true").lower() in ("true", "1", "yes")
    QUEUE_MAX_CONCURRENCY: int = int(os.getenv("QUEUE_MAX_CONCURRENCY", "8"))
    QUEUE_MAX_DEPTH: int = int(os.getenv("QUEUE_MAX_DEPTH", "1000"))
    QUEUE_MAX_ATTEMPTS: int = int(os.getenv("QUEUE_MAX_ATTEMPTS", "1"))
    QUEUE_PER_SESSION: bool = os.getenv("QUEUE_PER_SESSION", "true").lower() in ("true", "1", "yes")

    # LLM Provider (NVIDIA NIM, 30B-100B fast MoE default)
    NVIDIA_API_KEY: str = os.getenv("NVIDIA_API_KEY", "")
    NVIDIA_MODEL: str = os.getenv("NVIDIA_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b")

    PORT: int = int(os.getenv("PORT", "7860"))
    ADMIN_API_KEY: str = os.getenv("ADMIN_API_KEY", "fallback-secret")


settings = Settings()
