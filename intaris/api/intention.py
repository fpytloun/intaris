"""Session intention and management endpoints."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from intaris.api.deps import SessionContext, get_session_context
from intaris.api.schemas import (
    IntentionRequest,
    IntentionResponse,
    SessionListResponse,
    SessionResponse,
    SessionUpdateRequest,
    StatusUpdateRequest,
    StatusUpdateResponse,
)
from intaris.policy_activation import HybridError

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/intention", response_model=IntentionResponse)
async def declare_intention(
    request: IntentionRequest,
    http_request: Request,
    ctx: SessionContext = Depends(get_session_context),
) -> IntentionResponse:
    """Declare a session intention.

    Creates a new session with the declared intention, optional details,
    and optional policy. Must be called before /evaluate for a session.

    For child sessions (parent_session_id set), validates the parent
    exists and triggers an async alignment check. The first /evaluate
    call will wait for the alignment check to complete.
    """
    from intaris.server import _get_db
    from intaris.session import SessionStore

    if not ctx.agent_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "Agent identity required for session creation. "
                "Set the X-Agent-Id header to identify the agent."
            ),
        )

    try:
        store = SessionStore(_get_db())
        if request.workflow_step is not None:
            from intaris.api.deps import authorize_controller
            from intaris.hybrid import digest
            from intaris.workflow_scope import WorkflowScopeStore

            authorize_controller(
                None,
                request.session_id,
                ctx,
                declaration_digest=digest(request.workflow_step.model_dump()),
            )
            result = await asyncio.to_thread(
                WorkflowScopeStore(_get_db()).install,
                request.workflow_step,
                user_id=ctx.user_id,
                agent_id=ctx.agent_id,
                claims=ctx.controller_claims,
            )
            return IntentionResponse(**result)

        # Validate parent session exists and belongs to the same user
        if request.parent_session_id:
            try:
                await asyncio.to_thread(
                    store.get, request.parent_session_id, user_id=ctx.user_id
                )
            except ValueError:
                raise HTTPException(
                    status_code=404,
                    detail=(f"Parent session {request.parent_session_id} not found"),
                )

        session = await asyncio.to_thread(
            store.create,
            user_id=ctx.user_id,
            session_id=request.session_id,
            intention=request.intention,
            title=request.title,
            details=request.details,
            policy=request.policy,
            parent_session_id=request.parent_session_id,
            agent_id=ctx.agent_id,
            expected_policy_revision=request.expected_policy_revision,
            analytics_enabled=request.analytics_enabled,
            guardrails_enabled=request.guardrails_enabled,
        )

        # Publish session_created event
        event_bus = getattr(http_request.app.state, "event_bus", None)
        if event_bus is not None:
            event_bus.publish(
                {
                    "type": "session_created",
                    "session_id": request.session_id,
                    "user_id": ctx.user_id,
                    "agent_id": ctx.agent_id,
                    "intention": request.intention,
                    "status": "active",
                    "parent_session_id": request.parent_session_id,
                    "details": request.details,
                    "analytics_enabled": session["analytics_enabled"],
                    "guardrails_enabled": session["guardrails_enabled"],
                }
            )

        # Auto-append lifecycle event to event store (session recording)
        event_store = getattr(http_request.app.state, "event_store", None)
        if event_store is not None:
            try:
                await asyncio.to_thread(
                    event_store.append,
                    ctx.user_id,
                    request.session_id,
                    [
                        {
                            "type": "lifecycle",
                            "data": {
                                "event": "session_created",
                                "status": "active",
                                "intention": request.intention,
                                "agent_id": ctx.agent_id,
                                "parent_session_id": request.parent_session_id,
                                "details": request.details,
                            },
                        }
                    ],
                    source="intaris",
                )
            except Exception:
                logger.debug(
                    "Failed to auto-append session_created event", exc_info=True
                )

        # Trigger async alignment check for child sessions.
        # The check runs in the background; the first /evaluate call
        # waits for it via the alignment barrier.
        if request.parent_session_id and session["guardrails_enabled"]:
            alignment_barrier = getattr(
                http_request.app.state, "alignment_barrier", None
            )
            if alignment_barrier is not None:
                await alignment_barrier.trigger(ctx.user_id, request.session_id)

        policy = session.get("policy") or {}
        modes = {
            key: session[key] for key in ("analytics_enabled", "guardrails_enabled")
        }
        if policy.get("evaluation_policy_version") == "hybrid_v1":
            return IntentionResponse(
                ok=True,
                **modes,
                policy_revision=session["policy_revision"],
                state_revision=session["state_revision"],
                policy_hash=policy["policy_hash"],
                active_policy=policy["active_policy"],
            )
        return IntentionResponse(ok=True, **modes)
    except HybridError as e:
        from intaris.api.errors import hybrid_http_error

        raise hybrid_http_error(e, session_id=request.session_id) from e
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception:
        logger.exception("Error in /intention")
        raise HTTPException(
            status_code=500,
            detail="Internal error creating session",
        )


@router.get("/session/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: str,
    ctx: SessionContext = Depends(get_session_context),
) -> SessionResponse:
    """Get session details including counters and status."""
    from intaris.server import _get_db
    from intaris.session import SessionStore

    try:
        store = SessionStore(_get_db())
        session = await asyncio.to_thread(store.get, session_id, user_id=ctx.user_id)
        return SessionResponse(**session)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception:
        logger.exception("Error in /session")
        raise HTTPException(
            status_code=500,
            detail="Internal error fetching session",
        )


@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    ctx: SessionContext = Depends(get_session_context),
    status: str | None = Query(None),
    agent_id: str | None = Query(None, description="Filter by agent_id"),
    parent_session_id: str | None = Query(
        None, description="Filter child sessions by parent"
    ),
    q: str | None = Query(None, description="Search session_id and intention"),
    alignment: str | None = Query(
        None,
        description="Filter by alignment from latest summary "
        "(aligned, partially_aligned, not_aligned)",
    ),
    min_risk: int | None = Query(
        None,
        ge=1,
        le=10,
        description="Minimum risk indicator severity (1-10)",
    ),
    risk_category: str | None = Query(
        None,
        description="Filter by risk indicator category "
        "(e.g. intent_drift, scope_creep, injection_attempt)",
    ),
    sort: str | None = Query(
        None,
        description="Sort column: created_at (default), last_activity_at, alignment",
    ),
    sort_dir: str | None = Query(
        None,
        description="Sort direction: desc (default), asc",
    ),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    tree: bool = Query(
        False,
        description="Tree-aware filtering: status/search filter roots only, "
        "include all children, paginate by root count",
    ),
) -> SessionListResponse:
    """List sessions with optional status filter, search, and pagination."""
    from intaris.server import _get_db
    from intaris.session import SessionStore

    try:
        store = SessionStore(_get_db())
        result = await asyncio.to_thread(
            store.list_sessions,
            user_id=ctx.user_id,
            status=status,
            agent_id=agent_id,
            parent_session_id=parent_session_id,
            alignment=alignment,
            min_risk=min_risk,
            risk_category=risk_category,
            sort=sort,
            sort_dir=sort_dir,
            search=q,
            page=page,
            limit=limit,
            tree=tree,
        )
        return SessionListResponse(**result)
    except Exception:
        logger.exception("Error in /sessions")
        raise HTTPException(
            status_code=500,
            detail="Internal error listing sessions",
        )


@router.patch("/session/{session_id}", response_model=SessionResponse)
async def update_session(
    session_id: str,
    request: SessionUpdateRequest,
    http_request: Request,
    ctx: SessionContext = Depends(get_session_context),
) -> SessionResponse:
    """Update session details.

    The ``intention`` field in the request body is silently ignored —
    intention is managed exclusively by the IntentionBarrier (from user
    messages via ``POST /reasoning``) and the bootstrap mechanism.
    Client-side PATCHes must not overwrite LLM-generated intentions.
    """
    from intaris.server import _get_db
    from intaris.session import SessionStore

    if request.intention is not None:
        logger.debug(
            "Ignoring client intention update for session %s "
            "(intention is managed by IntentionBarrier)",
            session_id,
        )

    try:
        store = SessionStore(_get_db())
        relation_changed = False
        if isinstance(request.policy, dict):
            from intaris.api.schemas import SessionPolicy

            current = await asyncio.to_thread(
                store.get, session_id, user_id=ctx.user_id
            )
            relation_changed = (current.get("policy") or {}).get(
                "parent_alignment"
            ) != request.policy.get("parent_alignment")
            version = request.policy.get(
                "evaluation_policy_version",
                (current.get("policy") or {}).get(
                    "evaluation_policy_version", "legacy"
                ),
            )
            if version == "legacy":
                request.policy = SessionPolicy(**request.policy).model_dump(
                    exclude_none=True
                )
        session = await asyncio.to_thread(
            store.update_session,
            session_id,
            user_id=ctx.user_id,
            details=request.details,
            policy=request.policy,
            expected_policy_revision=request.expected_policy_revision,
            analytics_enabled=request.analytics_enabled,
            guardrails_enabled=request.guardrails_enabled,
        )

        if request.guardrails_enabled is False:
            barrier = getattr(http_request.app.state, "intention_barrier", None)
            if barrier is not None:
                barrier.invalidate(ctx.user_id, session_id)
            alignment = getattr(http_request.app.state, "alignment_barrier", None)
            if alignment is not None:
                alignment.cancel(ctx.user_id, session_id)
        elif session.get("parent_session_id") and session.get("guardrails_enabled"):
            alignment = getattr(http_request.app.state, "alignment_barrier", None)
            pending = session.get("alignment_state") == "pending"
            if alignment is not None:
                if (session.get("policy") or {}).get(
                    "evaluation_policy_version"
                ) == "hybrid_v1":
                    if pending:
                        await alignment.trigger(
                            ctx.user_id, session_id, only_if_pending=True
                        )
                elif relation_changed or (
                    request.guardrails_enabled is True and pending
                ):
                    await alignment.trigger(ctx.user_id, session_id)

        # Publish session_updated event
        event_bus = getattr(http_request.app.state, "event_bus", None)
        if event_bus is not None:
            event_bus.publish(
                {
                    "type": "session_updated",
                    "session_id": session_id,
                    "user_id": ctx.user_id,
                    "intention": session.get("intention"),
                    "details": session.get("details"),
                    "policy": session.get("policy"),
                    "analytics_enabled": session["analytics_enabled"],
                    "guardrails_enabled": session["guardrails_enabled"],
                }
            )

        return SessionResponse(**session)
    except HybridError as e:
        from intaris.api.errors import hybrid_http_error

        raise hybrid_http_error(e, session_id=session_id) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception:
        logger.exception("Error in PATCH /session")
        raise HTTPException(
            status_code=500,
            detail="Internal error updating session",
        )


@router.patch("/session/{session_id}/status", response_model=StatusUpdateResponse)
async def update_session_status(
    session_id: str,
    request: StatusUpdateRequest,
    http_request: Request,
    ctx: SessionContext = Depends(get_session_context),
) -> StatusUpdateResponse:
    """Update session status.

    Verifies session ownership before allowing the update.
    """
    from intaris.server import _get_db
    from intaris.session import SessionStore

    try:
        store = SessionStore(_get_db())
        await asyncio.to_thread(
            store.update_status,
            session_id,
            request.status,
            user_id=ctx.user_id,
            status_reason=request.status_reason,
        )

        # Publish session_status_changed event
        event_bus = getattr(http_request.app.state, "event_bus", None)
        if event_bus is not None:
            event_bus.publish(
                {
                    "type": "session_status_changed",
                    "session_id": session_id,
                    "user_id": ctx.user_id,
                    "status": request.status,
                    "status_reason": request.status_reason,
                }
            )

        # Auto-append lifecycle event to event store (session recording)
        event_store = getattr(http_request.app.state, "event_store", None)
        if event_store is not None:
            try:
                await asyncio.to_thread(
                    event_store.append,
                    ctx.user_id,
                    session_id,
                    [
                        {
                            "type": "lifecycle",
                            "data": {
                                "event": "session_status_changed",
                                "status": request.status,
                                "status_reason": request.status_reason,
                            },
                        }
                    ],
                    source="intaris",
                )
            except Exception:
                logger.debug(
                    "Failed to auto-append status_changed event", exc_info=True
                )

            # Flush event buffer on session completion/termination/suspension
            if request.status in ("completed", "terminated", "suspended"):
                try:
                    await asyncio.to_thread(
                        event_store.flush_session, ctx.user_id, session_id
                    )
                except Exception:
                    logger.debug(
                        "Failed to flush events on session %s",
                        request.status,
                        exc_info=True,
                    )

        # Always enqueue a close summary on session completion/termination.
        # No cancel_duplicate or recently_completed guard — close summaries
        # must always run to trigger compaction. Duplicates are harmless
        # (compaction uses supersede semantics).
        if request.status in ("completed", "terminated"):
            bg_worker = getattr(http_request.app.state, "background_worker", None)
            if bg_worker is not None and bg_worker.analyzer_ready:
                try:
                    tq = bg_worker._task_queue
                    await asyncio.to_thread(
                        tq.enqueue,
                        "summary",
                        ctx.user_id,
                        session_id=session_id,
                        payload={"trigger": "close"},
                        priority=2,
                    )
                except Exception:
                    logger.debug("Failed to enqueue close summary", exc_info=True)

        return StatusUpdateResponse(ok=True)
    except ValueError as e:
        detail = str(e)
        if "not found" in detail:
            raise HTTPException(status_code=404, detail=detail) from e
        raise HTTPException(status_code=400, detail=detail) from e
    except Exception:
        logger.exception("Error in /session/{session_id}/status")
        raise HTTPException(
            status_code=500,
            detail="Internal error updating session status",
        )
