"""
SEPHIROTH — FastAPI backend.

LLM inference runs through the Google Gemini API (see README's privacy
notice). Launch (from repo root, with `platform/` on PYTHONPATH):

    PYTHONPATH=.:platform uvicorn api.main:app --reload
"""

import logging
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from api.routers import (
    agents,
    alerts,
    approvals,
    audit,
    automation_memory,
    dashboard,
    encounters,
    followups,
    internal,
    medical,
    notifications,
    patients,
    portal,
    quality,
    rag,
    result_reviews,
    results,
    review,
    scheduling,
)
from api.workflows.subscriptions import register_subscriptions
from auth import router as auth_router_module
from auth.deps import require_clinician
from core.config import settings
from core.db import init_db
from core.logging import setup_logging
from core.rate_limit import limiter

setup_logging(debug=settings.debug)
request_logger = logging.getLogger("api.request")

# Loud, unmissable at every boot — a local `uvicorn --reload` with
# DATABASE_URL pointed at Supabase (easy to do by accident: `.env` is one
# line to edit and boot doesn't otherwise say which database it landed on)
# means every manual `curl`/test run during that session hits real data
# instead of a local sandbox, including the automatic `alembic upgrade
# head` in `init_db()` below.
_db_host = settings.database_url.split("@")[-1].split("/")[0]
logging.getLogger("api.startup").warning("Connecting to database host: %s", _db_host)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    register_subscriptions()
    yield


app = FastAPI(
    title=settings.api_title,
    description=(
        "AI-powered decision support for healthcare professionals. "
        "Research/education use — not a medical device."
    ),
    version=settings.api_version,
    lifespan=lifespan,
)

app.state.limiter = limiter
# Starlette types the handler against bare `Exception`; slowapi's is narrowed to
# `RateLimitExceeded`, which is correct but contravariant against that stub.
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Defense-in-depth headers absent by default from FastAPI/Starlette.
    HSTS only outside dev/test: it's a promise ("always use HTTPS for this
    host") that would be actively wrong to make while developing over
    plain http://127.0.0.1."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # This API never serves rendered HTML from user content, except the
    # auto-generated docs (Swagger UI needs its own CDN script/style).
    if request.url.path not in ("/docs", "/redoc"):
        response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    if settings.environment not in ("development", "test"):
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    return response


@app.middleware("http")
async def request_logging(request: Request, call_next):
    """Tag every request with an id and log a one-line summary."""
    request_id = uuid4().hex[:12]
    request.state.request_id = request_id
    start = time.perf_counter()
    response = await call_next(request)
    duration_ms = round((time.perf_counter() - start) * 1000)
    request_logger.info(
        "request_id=%s method=%s path=%s status=%s duration_ms=%s",
        request_id,
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    response.headers["X-Request-ID"] = request_id
    return response


# Every route in these five routers carries PHI (patient records,
# consultations, or aggregates derived from them) and is clinician-only.
# `dependencies=` at the router level (rather than per-handler
# `Depends(...)`) means a new route added to any of these files is
# protected the moment it exists, closing the class of bug rather than
# today's instances of it.
_clinician_only = [Depends(require_clinician)]

app.include_router(auth_router_module.router, prefix="/api/auth", tags=["auth"])
app.include_router(agents.router, prefix="/api/agents", tags=["agents"], dependencies=_clinician_only)
app.include_router(patients.router, prefix="/api/patients", tags=["patients"], dependencies=_clinician_only)
app.include_router(medical.router, prefix="/api/medical", tags=["medical"], dependencies=_clinician_only)
app.include_router(
    encounters.router, prefix="/api/encounters", tags=["encounters"], dependencies=_clinician_only
)
app.include_router(quality.router, prefix="/api/quality", tags=["quality"], dependencies=_clinician_only)
app.include_router(rag.router, prefix="/api/rag", tags=["rag"], dependencies=_clinician_only)
app.include_router(
    dashboard.router, prefix="/api/dashboard", tags=["dashboard"], dependencies=_clinician_only
)
app.include_router(audit.router, prefix="/api/audit", tags=["audit"], dependencies=_clinician_only)
app.include_router(alerts.router, prefix="/api/alerts", tags=["alerts"], dependencies=_clinician_only)
app.include_router(
    approvals.router, prefix="/api/approvals", tags=["approvals"], dependencies=_clinician_only
)
app.include_router(
    followups.router, prefix="/api/followups", tags=["followups"], dependencies=_clinician_only
)
app.include_router(
    automation_memory.router,
    prefix="/api/automation-memory",
    tags=["automation-memory"],
    dependencies=_clinician_only,
)
# Patient portal, scheduling, and results: each mixes roles per-route (no
# blanket guard) — see portal.py/scheduling.py/results.py.
app.include_router(portal.router, prefix="/api/portal", tags=["portal"])
app.include_router(scheduling.router, prefix="/api/scheduling", tags=["scheduling"])
app.include_router(results.router, prefix="/api/results", tags=["results"])
app.include_router(
    result_reviews.router, prefix="/api/results", tags=["results"], dependencies=_clinician_only
)
# Notifications: every route is scoped to the caller's own identity
# (`get_current_user`), so it mixes roles per-route like the three above
# rather than carrying a blanket clinician-only guard.
app.include_router(notifications.router, prefix="/api/notifications", tags=["notifications"])
# The workflow tick: no /api prefix, no JWT-based dependency — see
# internal.py's docstring for why. Guarded by its own shared-secret check.
app.include_router(internal.router, tags=["internal"])
# Read-only consultation review (AB#15): its own token, not a user JWT -- see
# review.py. 404 until `review_token` is set.
app.include_router(review.router, prefix="/api/review", tags=["review"])


@app.get("/health")
async def health_check():
    """Liveness only — no I/O, never flaps. This is what Render's
    `healthCheckPath` polls; pointing it at a DB-touching endpoint would let
    a transient Supabase pooler blip trigger an unnecessary restart.

    `model` is the *answering* model (chat, i.e. `ollama_model` for
    `"split"`); `/api/agents/status` carries the vision model separately.
    """
    model = {
        "gemini": settings.gemini_model,
        "groq": settings.groq_model,
        "ollama": settings.ollama_model,
        "split": settings.ollama_model,
        "meta": settings.meta_model,
    }[settings.llm_provider]
    return {
        "status": "healthy",
        "version": settings.api_version,
        "model": model,
        "provider": settings.llm_provider,
        "local_only": settings.is_local_provider,
    }


def _llm_configured() -> bool:
    """Whether the configured provider has what it needs to answer, without
    performing any model I/O (`/health/ready` does none today; this doesn't
    add any). A local provider needs no API key — Ollama reachability is
    deliberately not probed here."""
    if settings.is_local_provider:
        return True
    if settings.llm_provider == "groq":
        return bool(settings.groq_api_key)
    if settings.llm_provider == "meta":
        return bool(settings.meta_api_key)
    return bool(settings.gemini_api_key)


@app.get("/health/ready")
async def readiness_check(response: Response, deep: bool = False):
    """Readiness check: real dependency probes, for humans and the
    post-deploy smoke test — not the Render liveness probe above.

    `deep=1` goes one step further than `llm: "configured"` (a no-I/O
    check) and actually calls the configured client's own `health()` —
    the same reachability probe `/consult` and the dashboard already use
    (a real `GET /models`-equivalent against Gemini/Groq/Ollama, not a
    chat completion) — so "Ollama is up but the wrong model name" or "the
    key is revoked" shows up here instead of only at the first real
    consultation. Off by default: it's one extra round-trip to the
    provider on every call, which the liveness-sensitive callers above
    (Render, the smoke test) don't want paying for on every poll.
    `llm_vision` is reported when the client exposes a separate vision
    probe (`VisionChatSplitClient.vision_health()`, for `split` mode) and
    never gates `ok` — AB#68/AB#67: vision failing must not flip the app
    to "not ready" any more than it 503s `/consult` today."""
    from sqlalchemy import text

    from core.db import SessionLocal
    from sephiroth.models import get_llm_client

    checks: dict[str, str] = {}
    try:
        async with SessionLocal() as session:
            await session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {type(exc).__name__}"
    checks["llm"] = "configured" if _llm_configured() else "unconfigured"
    checks["llm_provider"] = settings.llm_provider

    ok = checks["database"] == "ok"

    if deep and checks["llm"] == "configured":
        client = get_llm_client()
        try:
            chat_ok = await client.health()
        except Exception:
            chat_ok = False
        checks["llm_chat"] = "ok" if chat_ok else "unreachable"
        ok = ok and chat_ok

        vision_health = getattr(client, "vision_health", None)
        if callable(vision_health):
            try:
                vision_ok = await vision_health()
            except Exception:
                vision_ok = False
            checks["llm_vision"] = "ok" if vision_ok else "unreachable"

    if not ok:
        response.status_code = 503
    return {"status": "ready" if ok else "degraded", "checks": checks}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
