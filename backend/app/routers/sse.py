"""Server-Sent Events endpoint for real-time push."""

import asyncio
import logging
from types import SimpleNamespace
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from app.database import SessionLocal
from app.models import UserMapping
from app.services.sse_broker import broker, sse_event_stream

logger = logging.getLogger("sse")
router = APIRouter(prefix="/api/v1/events", tags=["sse"])

# One long-lived subscription queue per user for the polling fallback so we
# don't re-subscribe (queue leak) on every poll or drain a parallel SSE stream.
_poll_queues: dict[str, asyncio.Queue] = {}


async def _get_sse_user(
    request: Request,
    token: Optional[str] = Query(None),
) -> SimpleNamespace:
    """Authenticate SSE connections via query param or Authorization header.

    EventSource API cannot set custom headers, so the token is passed
    as a query parameter (?token=...). We also support the standard
    Authorization header as fallback.

    Uses its own short-lived session instead of Depends(get_db): a yield
    dependency stays open until the response ends, i.e. for the whole SSE
    connection, which left one "idle in transaction" DB connection per open
    client for hours. Returns plain values, not the ORM object.
    """
    with SessionLocal() as db:
        mapping = await _resolve_user_mapping(request, token, db)
        return SimpleNamespace(
            hub_user_id=mapping.hub_user_id,
            matrix_user_id=mapping.matrix_user_id,
        )


async def _resolve_user_mapping(request: Request, token: Optional[str], db) -> UserMapping:
    from app.hub_sso import is_sso_enabled, validate_hub_token
    from app.auth import _get_or_create_hub_shadow_user
    from app.config import SECRET_KEY, ALGORITHM
    from jose import JWTError, jwt

    # Try query param first, then Authorization header
    auth_token = token
    if not auth_token:
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            auth_token = auth_header[7:]

    if not auth_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    # Try Hub SSO
    if is_sso_enabled():
        hub_info = validate_hub_token(auth_token)
        if hub_info:
            return await _get_or_create_hub_shadow_user(hub_info, db)

    # Fallback to local JWT
    try:
        payload = jwt.decode(auth_token, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        if not username:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    mapping = (
        db.query(UserMapping)
        .filter(UserMapping.hub_user_id == username)
        .first()
    )
    if not mapping:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    return mapping


@router.get("/stream")
async def event_stream(
    client: str = Query("web", max_length=20),
    current_user: SimpleNamespace = Depends(_get_sse_user),
):
    """SSE stream of real-time events for the authenticated user.

    client=android marks connections from the Android app (see
    SSEBroker.is_connected / push_notifier.py)."""
    client = "android" if client == "android" else "web"
    logger.info("SSE: User %s connected (matrix: %s, client: %s)",
                current_user.hub_user_id, current_user.matrix_user_id, client)
    q = broker.subscribe(current_user.hub_user_id, client)
    return StreamingResponse(
        sse_event_stream(current_user.hub_user_id, q),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/poll")
async def poll_events(
    current_user: SimpleNamespace = Depends(_get_sse_user),
) -> List[dict]:
    """Poll for pending events (fallback when SSE/EventSource doesn't work).

    Returns all queued events for this user and immediately returns.
    If no events are pending, returns an empty list.
    """
    user_id = current_user.hub_user_id

    # Reuse a single long-lived poll queue per user instead of subscribing on
    # every request (which would leak dead queues into broker._subscribers) or
    # draining all queues (which would steal events from a parallel SSE stream).
    q = _poll_queues.get(user_id)
    if q is None:
        q = broker.subscribe(user_id)
        _poll_queues[user_id] = q

    events = []
    # Drain only this user's dedicated poll queue
    while True:
        try:
            event = q.get_nowait()
            if event.get("type") != "keepalive":
                events.append(event)
        except asyncio.QueueEmpty:
            break

    return events
