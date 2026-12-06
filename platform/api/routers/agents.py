"""Agent consultation endpoints — auth-protected, persisted per user."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.fast_path import try_fast_path
from api.pdf_export import render_consultation_pdf
from api.services.auto_grading import schedule_auto_grade
from auth.deps import get_current_user
from core.config import is_local_llm_provider, settings
from core.db import SessionLocal, get_session
from core.rate_limit import key_by_user_or_ip, limiter
from data.rag import SEED_GUIDELINES
from data.schemas import AIEvaluation, Consultation, ResponseRating, User
from intelligence.mcp.vision_server import _active_vision_model_name
from sephiroth.context import recent_consultation_summaries
from sephiroth.models import get_llm_client
from sephiroth.runtime import run_consultation, stream_consultation
from sephiroth.telemetry.explain import build_explanation

router = APIRouter()

# How long `consult_stream`'s event loop waits for the next real event
# before emitting an SSE keep-alive comment — module-level so a test can
# shrink it instead of sleeping for the real duration.
SSE_HEARTBEAT_SECONDS = 10

logger = logging.getLogger("api.consultations")

DISCLAIMER = "Decision support only — not a diagnosis. Professional review required."


class ConsultRequest(BaseModel):
    query: str = Field(..., min_length=3, description="Clinical question")
    patient_id: str = ""
    context: Dict[str, Any] = Field(
        default_factory=dict,
        description="Optional patient context: medications, lab_results, image_path, history",
    )


class ConsultResponse(BaseModel):
    id: str
    answer: str
    agents_involved: List[str]
    tool_calls: List[Dict[str, Any]]
    citation_report: Dict[str, Any] = {}
    explanation: Dict[str, Any] = {}
    verification_report: Dict[str, Any] = {}
    abstention: Optional[Dict[str, Any]] = None
    trace: Optional[Dict[str, Any]] = None
    disclaimer: str = DISCLAIMER


async def _ensure_llm() -> None:
    if not await get_llm_client().health():
        provider = settings.llm_provider
        if is_local_llm_provider(provider):
            # `health()` now probes only the chat path (see
            # `VisionChatSplitClient.health()`), so this message is
            # guaranteed to name the dependency that was actually probed.
            detail = (
                f"Ollama is not reachable or model '{settings.ollama_model}' is unavailable. "
                "Check that `ollama serve` is running and the model is pulled."
            )
        elif provider == "groq":
            detail = (
                f"Groq is not reachable or model '{settings.groq_model}' is unavailable. "
                "Check GROQ_API_KEY and quota."
            )
        elif provider == "meta":
            detail = (
                f"Meta is not reachable or model '{settings.meta_model}' is unavailable. "
                "Check META_API_KEY and quota."
            )
        else:
            detail = (
                f"Gemini is not reachable or model '{settings.gemini_model}' is unavailable. "
                "Check GEMINI_API_KEY and quota."
            )
        raise HTTPException(status_code=503, detail=detail)


async def _persist(
    session: AsyncSession,
    user: User,
    request: ConsultRequest,
    state: Dict[str, Any],
) -> Consultation:
    trace = state.get("trace") or {}
    # VerificationReport.supported_claim_ratio is a derived @property, not a
    # serialized field — recompute it from the claims list already in the
    # (frozen-shape) verification_report dict rather than from the trace dump.
    verification_claims = state.get("verification_report", {}).get("claims", [])
    supported_ratio = (
        sum(1 for c in verification_claims if c.get("status") == "supported") / len(verification_claims)
        if verification_claims
        else 1.0
    )
    consultation = Consultation(
        id=str(uuid4()),
        user_id=user.id,
        patient_id=request.patient_id or None,
        query=request.query,
        answer=state.get("final_answer", ""),
        agents=sorted(state.get("agent_outputs", {}).keys()),
        tool_calls=state.get("tool_calls", []),
        citation_report=state.get("citation_report", {}),
        verification_report=state.get("verification_report", {}),
        abstention=state.get("abstention") or {},
        trace=trace or None,
        trace_id=trace.get("trace_id"),
        risk_level=trace.get("risk_level"),
        abstained=(state.get("abstention") or {}).get("status") == "abstain",
        supported_claim_ratio=supported_ratio,
    )
    session.add(consultation)
    await session.commit()
    logger.info("consultation_persisted consultation_id=%s", consultation.id[:8])
    # Separate commit: AIEvaluation.consultation_id is a plain FK column, not
    # an ORM relationship() SQLAlchemy's unit-of-work can use to order the
    # two inserts — flushing both in one transaction risked (and once hit,
    # against Supabase) inserting AIEvaluation before Consultation existed.
    abstention_status = (state.get("abstention") or {}).get("status", "answer")
    ai_eval = AIEvaluation(
        id=str(uuid4()),
        patient_id=consultation.patient_id,
        consultation_id=consultation.id,
        eval_type="consultation",
        # Same derived-not-self-reported confidence signal Consultation
        # itself stores (decision #15) — never a value the model reports.
        confidence=supported_ratio,
        requires_human_review=abstention_status != "answer" or consultation.risk_level == "high",
    )
    logger.info(
        "adding_ai_eval ai_eval_id=%s consultation_id=%s", ai_eval.id[:8], ai_eval.consultation_id[:8]
    )
    session.add(ai_eval)
    await session.commit()
    logger.info("ai_eval_persisted ai_eval_id=%s", ai_eval.id[:8])
    # Detached: grading a sample must never slow or fail the clinician's answer.
    schedule_auto_grade(consultation.id)
    # Audit trail: one line per persisted consultation.
    logger.info(
        "consultation_id=%s user=%s patient=%s agents=%s tool_calls=%s fabricated_citations=%s",
        consultation.id[:8],
        user.email,
        consultation.patient_id or "-",
        len(consultation.agents),
        len(consultation.tool_calls),
        len((consultation.citation_report or {}).get("fabricated", [])),
    )

    return consultation


@router.post("/consult", response_model=ConsultResponse)
@limiter.limit("20/hour", key_func=key_by_user_or_ip)
async def consult(
    request: Request,
    body: ConsultRequest,
    user: User = Depends(get_current_user),
) -> ConsultResponse:
    """Run the single-specialist clinical workflow (ADR-016) and persist it
    to the user's history.

    Deliberately does not hold a request-scoped session (no `Depends(get_session)`)
    across `run_consultation()` — that call can take a while (one specialist,
    up to 6 tool rounds, throttled by the shared LLM rate limiter) and an open
    session would pin a pooled connection idle-in-transaction for the whole
    run. Same short-lived-session pattern `consult_stream` already uses below.
    """
    if not settings.enable_agents:
        raise HTTPException(status_code=503, detail="Agent workflow is disabled")
    await _ensure_llm()

    context = dict(body.context)
    if body.patient_id:
        async with SessionLocal() as lookup_session:
            context["recent_consultations"] = await recent_consultation_summaries(
                body.patient_id, lookup_session
            )

    state = await run_consultation(
        get_llm_client(),
        query=body.query,
        patient_id=body.patient_id,
        context=context,
    )
    async with SessionLocal() as session:
        consultation = await _persist(session, user, body, dict(state))
    return ConsultResponse(
        id=consultation.id,
        answer=consultation.answer,
        agents_involved=consultation.agents,
        tool_calls=consultation.tool_calls,
        citation_report=consultation.citation_report,
        explanation=dict(state).get("explanation", {}),
        verification_report=consultation.verification_report,
        abstention=consultation.abstention or None,
        trace=consultation.trace,
    )


@router.post("/consult/stream")
@limiter.limit("20/hour", key_func=key_by_user_or_ip)
async def consult_stream(
    request: Request,
    body: ConsultRequest,
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Stream the multi-agent workflow as Server-Sent Events.

    Emits `routing`, one `agent_completed` per specialist, then `final`.
    The consultation is persisted once the final event is produced.
    """
    if not settings.enable_agents:
        raise HTTPException(status_code=503, detail="Agent workflow is disabled")
    await _ensure_llm()

    context = dict(body.context)
    if body.patient_id:
        async with SessionLocal() as lookup_session:
            context["recent_consultations"] = await recent_consultation_summaries(
                body.patient_id, lookup_session
            )

    # Fast path: pure data retrieval (RAG lookup, drug interaction check)
    # needs no LLM synthesis at all — see api/fast_path.py's module
    # docstring for why this is a safety improvement, not just a speed
    # one. None means "doesn't apply here", falls through unchanged.
    async with SessionLocal() as fp_session:
        fast = await try_fast_path(body.query, body.patient_id, context, fp_session)

    async def event_stream():
        if fast is not None:
            abstention = fast["abstention"]
            yield f"data: {json.dumps({'event': 'routing', 'agents': [fast['source']]})}\n\n"
            agent_completed_payload = {
                "event": "agent_completed",
                "agent": fast["source"],
                "tool_calls": fast["tool_calls"],
            }
            yield f"data: {json.dumps(agent_completed_payload, default=str)}\n\n"
            final_event = {
                "event": "final",
                "answer": fast["final_answer"],
                "agents_involved": [fast["source"]],
                "tool_calls": fast["tool_calls"],
                "citation_report": fast["citation_report"],
                "verification_report": {"claims": [], "contradictions": []},
                "abstention": abstention,
                "explanation": build_explanation(
                    [fast["source"]], fast["tool_calls"], fast["citation_report"]
                ),
                "trace": {},
            }
            yield f"data: {json.dumps(final_event, default=str)}\n\n"

            final_state = {
                "final_answer": fast["final_answer"],
                "agent_outputs": {fast["source"]: ""},
                "tool_calls": fast["tool_calls"],
                "citation_report": fast["citation_report"],
                "verification_report": {"claims": [], "contradictions": []},
                "abstention": abstention,
                "trace": {},
            }
            async with SessionLocal() as session:
                consultation = await _persist(session, user, body, final_state)
            yield f"data: {json.dumps({'event': 'persisted', 'id': consultation.id})}\n\n"
            return

        final_state: Dict[str, Any] = {}
        agen = stream_consultation(
            get_llm_client(),
            query=body.query,
            patient_id=body.patient_id,
            context=context,
        )
        try:
            # A local model's chat/verification round can run 30-90s — a
            # browser-/proxy-level idle-connection timeout was observed
            # closing the socket silently (no SSE `error` event, just a dead
            # connection) around 30s of no bytes. An SSE comment line
            # (ignored by EventSource, invisible to the frozen event
            # contract in docs/00-migration-charter.md) keeps the connection
            # demonstrably alive without adding a new event type.
            #
            # `asyncio.wait` (not `wait_for`) on purpose: `wait_for` cancels
            # its awaitable when the timeout elapses, and cancelling
            # `agen.__anext__()` kills the underlying async generator —
            # every heartbeat tick would silently truncate the consultation
            # after its first real event. `wait`'s timeout just stops
            # waiting; the pending task keeps running underneath and is
            # reused on the next loop iteration.
            pending = asyncio.ensure_future(agen.__anext__())
            while True:
                done, _ = await asyncio.wait({pending}, timeout=SSE_HEARTBEAT_SECONDS)
                if not done:
                    yield ": keep-alive\n\n"
                    continue
                try:
                    event = pending.result()
                except StopAsyncIteration:
                    break
                pending = asyncio.ensure_future(agen.__anext__())

                if event["event"] == "final":
                    final_state = {
                        "final_answer": event["answer"],
                        "agent_outputs": {a: "" for a in event["agents_involved"]},
                        "tool_calls": event["tool_calls"],
                        "citation_report": event["citation_report"],
                        "verification_report": event.get("verification_report", {}),
                        "abstention": event.get("abstention"),
                        "trace": event.get("trace"),
                    }
                yield f"data: {json.dumps(event, default=str)}\n\n"
        except Exception as exc:  # surface errors as an SSE event, not a dropped socket
            yield f"data: {json.dumps({'event': 'error', 'detail': str(exc)})}\n\n"
            return
        finally:
            # Exiting the loop early (the except above, or a client
            # disconnect) can leave `pending` mid-flight — never let it run
            # unobserved past this generator's lifetime.
            if not pending.done():
                pending.cancel()

        # Persist outside the request-scoped session (the response is streaming),
        # then tell the client its id so Export PDF works without a reload.
        if final_state:
            async with SessionLocal() as session:
                consultation = await _persist(session, user, body, final_state)
            yield f"data: {json.dumps({'event': 'persisted', 'id': consultation.id})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


_AGENT_KEYS = {
    "Evidence": "evidence",
    "Radiology": "radiology",
    "Laboratory": "laboratory",
    "Drug Safety": "drug-safety",
    "Coordinator": "coordinator",
}


@router.get(
    "/knowledge-scope",
    summary="Topic categories the evidence corpus covers, for the chat widget's empty state",
)
async def knowledge_scope(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """Derived from the committed corpus definition (`SEED_GUIDELINES`), not
    a live DB query — this is what determines the knowledge scope; the
    seeded Postgres table is just its materialization. Sorted, deduped
    category slugs; the frontend owns turning them into display labels."""
    categories = sorted({d.metadata.get("category") for d in SEED_GUIDELINES if d.metadata.get("category")})
    return {"categories": categories}


@router.get("/status", summary="Per-agent usage + LLM health, for the Agents Activity page")
async def agents_status(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Moved here (was previously folded into `/api/dashboard/stats`) when
    the dashboard was redesigned around a critical-patients list — this data
    is about agents, not "what needs my attention today," and belongs in
    this router. Behavior unchanged from the old dashboard endpoint."""
    all_agents_used = (await session.scalars(select(Consultation.agents))).all()
    usage = {name: 0 for name in _AGENT_KEYS}
    for agents_list in all_agents_used:
        for name, key in _AGENT_KEYS.items():
            if key in (agents_list or []):
                usage[name] += 1
    # `laboratory`/`coordinator` were removed as live agents in SPEC-029
    # (Phase 14) — kept here only so a consultation persisted before that
    # phase still shows its historical usage correctly (`docs/00-migration-
    # charter.md` §2.3). No consultation running today can ever add to
    # either count: `coordinator` was always kept out of `Consultation.agents`
    # by design (`RunState.coordinator_result`, not `agent_results`), so its
    # count can only ever be 0 going forward.
    usage["Coordinator"] = 0

    client = get_llm_client()
    llm_ok = await client.health()
    try:
        vision_health = getattr(client, "vision_health", None)
        if vision_health is not None:
            vision_ok = await vision_health()
        else:
            vision_ok = bool(getattr(client, "supports_vision", False))
    except Exception:
        vision_ok = False
    provider = settings.llm_provider
    model = {
        "gemini": settings.gemini_model,
        "groq": settings.groq_model,
        "ollama": settings.ollama_model,
        "split": settings.ollama_model,
        "meta": settings.meta_model,
    }[provider]
    return {
        "agents": [
            {"name": name, "status": "ready" if llm_ok else "offline", "consultations": usage[name]}
            for name in _AGENT_KEYS
        ],
        "system": {
            "llm": "online" if llm_ok else "offline",
            "model": model,
            "provider": provider,
            "local_only": is_local_llm_provider(provider),
            "vision": "online" if vision_ok else "offline",
            "vision_model": _active_vision_model_name(settings),
        },
    }


@router.get("/history")
async def history(
    limit: int = 20,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[Dict[str, Any]]:
    """The current user's past consultations, newest first."""
    rows = (
        await session.scalars(
            select(Consultation)
            .where(Consultation.user_id == user.id)
            .order_by(Consultation.created_at.desc())
            .limit(min(limit, 100))
        )
    ).all()
    ratings = {
        r.consultation_id: r
        for r in (
            await session.scalars(
                select(ResponseRating).where(
                    ResponseRating.user_id == user.id,
                    ResponseRating.consultation_id.in_([c.id for c in rows]),
                )
            )
        ).all()
    }
    return [
        {
            "id": c.id,
            "query": c.query,
            "answer": c.answer,
            "agents_involved": c.agents,
            "tool_calls": c.tool_calls,
            "citation_report": c.citation_report,
            "verification_report": c.verification_report,
            "abstention": c.abstention or None,
            "trace": c.trace,
            # Derived on read — improving the templates needs no backfill.
            "explanation": build_explanation(c.agents, c.tool_calls, c.citation_report),
            "patient_id": c.patient_id,
            "created_at": c.created_at.isoformat(),
            "acted_on": c.acted_on,
            "acted_at": c.acted_at.isoformat() if c.acted_at else None,
            "outcome": c.outcome,
            "outcome_at": c.outcome_at.isoformat() if c.outcome_at else None,
            "rating": _rating_out(ratings.get(c.id)),
        }
        for c in rows
    ]


_OUTCOMES = ("improved", "not_improved", "unclear")


class ConsultationUpdate(BaseModel):
    """Partial update for the "My Recommendations" workflow — a clinician
    marking whether they acted on a past consultation's answer, and later,
    separately, whether the patient improved. Either field alone is a valid
    request; both get their own timestamp since they're recorded at
    different times, not atomically."""

    acted_on: Optional[bool] = None
    outcome: Optional[str] = Field(None, pattern="^(" + "|".join(_OUTCOMES) + ")$")


@router.patch("/history/{consultation_id}", summary="Mark a consultation acted-on and/or its outcome")
async def update_consultation_outcome(
    consultation_id: str,
    body: ConsultationUpdate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    consultation = await session.scalar(
        select(Consultation).where(Consultation.id == consultation_id, Consultation.user_id == user.id)
    )
    if consultation is None:
        raise HTTPException(status_code=404, detail="Consultation not found")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if body.acted_on is not None:
        consultation.acted_on = body.acted_on
        consultation.acted_at = now
    if body.outcome is not None:
        consultation.outcome = body.outcome
        consultation.outcome_at = now
    await session.commit()

    return {
        "id": consultation.id,
        "acted_on": consultation.acted_on,
        "acted_at": consultation.acted_at.isoformat() if consultation.acted_at else None,
        "outcome": consultation.outcome,
        "outcome_at": consultation.outcome_at.isoformat() if consultation.outcome_at else None,
    }


RATING_REASONS = ("incorrect", "incomplete", "unsafe", "no_sources", "other")


class RatingIn(BaseModel):
    """A clinician's verdict on one answer. `reason` and `comment` only mean
    something for "down"; an "up" drops them rather than storing text nobody
    asked to keep."""

    value: Literal["up", "down"]
    reason: Optional[Literal["incorrect", "incomplete", "unsafe", "no_sources", "other"]] = None
    comment: str = Field("", max_length=500)


def _rating_out(rating: Optional[ResponseRating]) -> Optional[Dict[str, Any]]:
    if rating is None:
        return None
    return {
        "value": rating.value,
        "reason": rating.reason,
        "comment": rating.comment,
        "updated_at": rating.updated_at.isoformat() if rating.updated_at else None,
    }


@router.post(
    "/consultations/{consultation_id}/rating", summary="Rate a consultation's answer (useful / not useful)"
)
@limiter.limit("60/minute", key_func=key_by_user_or_ip)
async def rate_consultation(
    request: Request,
    consultation_id: str,
    body: RatingIn,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Save the caller's rating of their own consultation; rating again replaces it.

    A "down" enters the review queue as pending; changing it (to "up", or to a
    different "down") clears any earlier review, since that review judged a
    verdict that no longer stands.
    """
    consultation = await session.scalar(
        select(Consultation).where(Consultation.id == consultation_id, Consultation.user_id == user.id)
    )
    if consultation is None:
        raise HTTPException(status_code=404, detail="Consultation not found")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    down = body.value == "down"
    reason = body.reason if down else None
    comment = body.comment.strip() if down else ""

    rating = await session.scalar(
        select(ResponseRating).where(
            ResponseRating.consultation_id == consultation.id, ResponseRating.user_id == user.id
        )
    )
    if rating is None:
        rating = ResponseRating(
            id=str(uuid4()), consultation_id=consultation.id, user_id=user.id, created_at=now
        )
        session.add(rating)
    unchanged = rating.value == body.value and rating.reason == reason and rating.comment == comment
    rating.trace_id = consultation.trace_id
    rating.value = body.value
    rating.reason = reason
    rating.comment = comment
    rating.updated_at = now
    if not unchanged:
        rating.review_status = "pending" if down else None
        rating.review_outcome = None
        rating.review_note = ""
        rating.reviewed_by = None
        rating.reviewed_at = None
    await session.commit()
    logger.info(
        "response_rated consultation_id=%s value=%s reason=%s", consultation.id[:8], body.value, reason or "-"
    )
    return _rating_out(rating) or {}


@router.get("/recommendations/stats", summary="Effectiveness ratio across the current user's own history")
async def recommendation_stats(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, int]:
    """Raw counts, not a pre-formatted string — computed over the user's
    FULL history (never truncated the way `/history`'s `limit` is), so the
    ratio stays accurate regardless of how much of the list the UI renders."""
    total = (
        await session.scalar(select(func.count(Consultation.id)).where(Consultation.user_id == user.id)) or 0
    )
    acted_on = (
        await session.scalar(
            select(func.count(Consultation.id)).where(
                Consultation.user_id == user.id, Consultation.acted_on.is_(True)
            )
        )
        or 0
    )
    improved = (
        await session.scalar(
            select(func.count(Consultation.id)).where(
                Consultation.user_id == user.id, Consultation.outcome == "improved"
            )
        )
        or 0
    )
    return {"total": total, "acted_on": acted_on, "improved": improved}


@router.get("/history/{consultation_id}/export", summary="Export a consultation as PDF")
async def export_consultation(
    consultation_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Download one of the current user's consultations as a PDF report."""
    consultation = await session.scalar(
        select(Consultation).where(Consultation.id == consultation_id, Consultation.user_id == user.id)
    )
    if consultation is None:
        raise HTTPException(status_code=404, detail="Consultation not found")

    explanation = build_explanation(
        consultation.agents, consultation.tool_calls, consultation.citation_report
    )
    # reportlab's SimpleDocTemplate.build() is synchronous and CPU-bound —
    # offload it so one export doesn't stall every other in-flight request
    # on the single-worker event loop.
    pdf_bytes = await run_in_threadpool(render_consultation_pdf, consultation, explanation)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="consultation-{consultation.id[:8]}.pdf"'},
    )


class AskAgentRequest(BaseModel):
    agent: str = Field(..., description="radiology|drug-safety|evidence")
    query: str
    context: Optional[Dict[str, Any]] = None


@router.post("/ask")
async def ask_single_agent(
    request: AskAgentRequest,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Query one specialist agent directly (not persisted)."""
    from intelligence.agents import DrugSafetyAgent, EvidenceAgent, RadiologyAgent

    agents = {
        "radiology": RadiologyAgent,
        "drug-safety": DrugSafetyAgent,
        "evidence": EvidenceAgent,
    }
    agent_cls = agents.get(request.agent)
    if agent_cls is None:
        raise HTTPException(status_code=404, detail=f"Unknown agent '{request.agent}'")
    await _ensure_llm()

    result = await agent_cls(get_llm_client()).run(request.query, request.context)
    return {"agent": request.agent, "answer": result.content, "tool_calls": result.tool_calls}
