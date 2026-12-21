"""Recording session endpoints for UI event capture."""

from datetime import datetime, timedelta
from typing import Optional
from uuid import UUID

import asyncio
import json
import secrets

from fastapi import APIRouter, Depends, HTTPException, status, Response, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse, FileResponse, JSONResponse
from redis.asyncio import Redis as AsyncRedis
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.security import get_current_active_user
from app.database import get_db
from app.models import RecordingSession, RecordedEvent, RecordingStatus, Project, ApiKey, PlaybackRun, PlaybackStepResult, PlaybackStatus, PlaybackStepStatus, Environment, BrowserConfig, AllowedDomain, RecordingComment, RecordingCommentEdit, CommentType, User, UserRole
from app.api.deps import get_api_key, verify_project_access, get_validated_api_key, get_api_key_or_user, get_domain_or_api_key_auth, verify_comment_token
from app.services.system_settings import ui_logs_accepted
from app.services.stream_manager import StreamEventBroadcaster, format_event_for_mcp, get_redis_for_streaming


# Admin API: listing, reading, editing, exporting and replaying sessions.
# Served only by the full ("admin") app, which is reachable over the VPN.
router = APIRouter()

# Event collection: the only endpoints the embedded recorder snippet calls.
# This is the whole surface of the public ingest app (see app.main).
public_router = APIRouter()


# =============================================================================
# Stream Broadcasting Helper
# =============================================================================

async def _broadcast_events_to_stream(session_id: UUID, events: list):
    """
    Broadcast recorded events to WebSocket stream clients.

    Runs asynchronously without blocking the HTTP response.
    """
    try:
        redis = await get_redis_for_streaming()
        try:
            for event in events:
                event_dict = {
                    "id": str(event.id),
                    "sequence": event.sequence,
                    "timestamp": event.timestamp.isoformat(),
                    "event_type": event.event_type,
                    "url": event.url,
                    "selector_css": event.selector_css,
                    "selector_xpath": event.selector_xpath,
                    "selector_text": event.selector_text,
                    "selector_test_id": event.selector_test_id,
                    "selector_aria": event.selector_aria,
                    "tag_name": event.tag_name,
                    "element_id": event.element_id,
                    "element_type": event.element_type,
                    "label_text": event.label_text,
                    "value": event.value,
                    "coordinates": event.coordinates,
                    "key_info": event.key_info,
                    "extra_data": event.extra_data,
                }

                # Publish to Redis (picked up by WebSocket subscribers)
                await StreamEventBroadcaster.publish_event(
                    redis,
                    str(session_id),
                    "event_recorded",
                    format_event_for_mcp(event_dict),
                    sequence=event.sequence,
                )
        finally:
            await redis.close()
    except Exception as e:
        # Log error but don't fail the request
        print(f"Failed to broadcast events to stream: {e}")


async def _broadcast_session_event(session_id: UUID, event_type: str, data: dict):
    """
    Broadcast session lifecycle events (started, stopped, etc.).

    Runs asynchronously without blocking the HTTP response.
    """
    try:
        redis = await get_redis_for_streaming()
        try:
            await StreamEventBroadcaster.publish_event(
                redis,
                str(session_id),
                event_type,
                data,
            )
        finally:
            await redis.close()
    except Exception as e:
        print(f"Failed to broadcast session event: {e}")


# Request/Response schemas
class RecordingStartRequest(BaseModel):
    """Request to start a new recording session."""
    name: str = Field(..., min_length=1, max_length=255)
    url: str
    user_agent: Optional[str] = None
    viewport_width: Optional[int] = None
    viewport_height: Optional[int] = None


class RecordingStartResponse(BaseModel):
    """Response after starting a recording session.

    session_id is null (and accepted false) when UI log ingestion is closed:
    no session was created and the recorder must not record.
    """
    session_id: Optional[UUID]
    name: str
    status: str
    accepted: bool = True
    message: Optional[str] = None

    class Config:
        from_attributes = True


class EventCoordinates(BaseModel):
    """Mouse coordinates for click events."""
    x: int
    y: int


class KeyInfo(BaseModel):
    """Keyboard event information."""
    key: Optional[str] = None
    code: Optional[str] = None
    ctrl: bool = False
    alt: bool = False
    shift: bool = False
    meta: bool = False


class RecordedEventCreate(BaseModel):
    """Schema for a single recorded event."""
    sequence: int
    timestamp: datetime
    event_type: str  # click, input, select, navigation, submit, focus, blur, scroll, keydown

    # Selectors (multiple strategies)
    selector_css: Optional[str] = None
    selector_xpath: Optional[str] = None
    selector_text: Optional[str] = None
    selector_test_id: Optional[str] = None
    selector_aria: Optional[str] = None

    # Element metadata
    tag_name: Optional[str] = None
    element_id: Optional[str] = None
    element_classes: Optional[str] = None  # JSON array
    element_name: Optional[str] = None
    element_type: Optional[str] = None
    element_role: Optional[str] = None
    label_text: Optional[str] = None
    placeholder: Optional[str] = None

    # Event data
    value: Optional[str] = None
    url: Optional[str] = None
    coordinates: Optional[EventCoordinates] = None
    key_info: Optional[KeyInfo] = None
    extra_data: Optional[dict] = None


class EventsBatchRequest(BaseModel):
    """Batch of events to record."""
    events: list[RecordedEventCreate]


class RecordingSessionResponse(BaseModel):
    """Full recording session with events."""
    id: UUID
    project_id: Optional[UUID]
    name: str
    url: str
    status: str
    user_agent: Optional[str]
    viewport_width: Optional[int]
    viewport_height: Optional[int]
    domain: Optional[str] = None
    client_ip: Optional[str] = None
    created_at: datetime
    stopped_at: Optional[datetime]
    event_count: int
    comment_count: int = 0

    class Config:
        from_attributes = True


class SessionRenameRequest(BaseModel):
    """Request to rename a recording session."""
    name: str = Field(..., min_length=1, max_length=255)


class AllowedDomainCreate(BaseModel):
    """Request to create an allowed domain."""
    domain: str = Field(..., min_length=1, max_length=255)
    is_enabled: bool = True


class AllowedDomainUpdate(BaseModel):
    """Request to update an allowed domain."""
    domain: Optional[str] = None
    is_enabled: Optional[bool] = None


class AllowedDomainResponse(BaseModel):
    """Response for an allowed domain."""
    id: UUID
    project_id: UUID
    domain: str
    is_enabled: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class SessionExportRequest(BaseModel):
    """Request to export sessions for AI analysis."""
    session_ids: list[UUID]


class RecordedEventResponse(BaseModel):
    """Response schema for a recorded event."""
    id: UUID
    sequence: int
    timestamp: datetime
    event_type: str
    selector_css: Optional[str]
    selector_xpath: Optional[str]
    selector_text: Optional[str]
    selector_test_id: Optional[str]
    selector_aria: Optional[str]
    tag_name: Optional[str]
    element_id: Optional[str]
    label_text: Optional[str]
    value: Optional[str]
    url: Optional[str]
    coordinates: Optional[dict]
    key_info: Optional[dict]
    extra_data: Optional[dict] = None
    # User annotations
    step_label: Optional[str]
    should_screenshot: bool
    parameters: Optional[dict]
    notes: Optional[str]

    class Config:
        from_attributes = True


class EventMetadataUpdate(BaseModel):
    """Request schema for updating event metadata."""
    step_label: Optional[str] = None
    should_screenshot: Optional[bool] = None
    parameters: Optional[dict] = None
    notes: Optional[str] = None


class CommentCreateRequest(BaseModel):
    """Request to add a comment to a recording session (design §4).

    The comment token travels in the body (no custom headers) so the
    recorder's ACAO:* CORS and sendBeacon/keepalive stay usable.
    """
    token: str
    type: str = Field(..., pattern="^(bug|issue|improvement)$")
    text: str = Field(..., min_length=1)
    anchor_sequence: Optional[int] = None
    anchor_timestamp: Optional[datetime] = None
    anchor_url: Optional[str] = None


class CommentUpdateRequest(BaseModel):
    """Request to edit a comment (author only, via comment token)."""
    token: str
    text: str = Field(..., min_length=1)


class CommentDeleteRequest(BaseModel):
    """Optional body for comment deletion (author via comment token).

    Admins authenticate with their user JWT instead and omit the token.
    """
    token: Optional[str] = None


class CommentResponse(BaseModel):
    """A recording comment with its edit history."""
    id: UUID
    session_id: UUID
    user_id: UUID
    author_name: Optional[str] = None
    author_email: Optional[str] = None
    type: str
    text: str
    anchor_sequence: Optional[int]
    anchor_timestamp: Optional[datetime]
    anchor_url: Optional[str]
    created_at: datetime
    updated_at: datetime
    edit_count: int = 0

    class Config:
        from_attributes = True


class CommentEditResponse(BaseModel):
    """One entry in a comment's append-only edit history (who, when, previous text)."""
    id: UUID
    comment_id: UUID
    editor_user_id: UUID
    editor_name: Optional[str] = None
    editor_email: Optional[str] = None
    previous_text: str
    created_at: datetime

    class Config:
        from_attributes = True


# =============================================================================
# Comment-auth device flow (design §2)
# =============================================================================


class CommentAuthStartRequest(BaseModel):
    """Begin comment-auth: the recorder asks for an auth URL to open."""
    session_id: UUID


class CommentAuthStartResponse(BaseModel):
    """Nonce + URL the user opens in a new tab to authenticate."""
    nonce: str
    auth_url: str
    expires_in: int


class CommentAuthPollResponse(BaseModel):
    """Poll result: pending (202) or a scoped comment token (200)."""
    status: str
    token: Optional[str] = None
    commenter_name: Optional[str] = None
    expires_in: Optional[int] = None


# =============================================================================
# Endpoints
# =============================================================================


@public_router.post("/recorder/sessions", response_model=RecordingStartResponse, status_code=status.HTTP_201_CREATED)
async def start_recording(
    request: RecordingStartRequest,
    response: Response,
    raw_request: Request = None,
    db: Session = Depends(get_db),
    auth_info: tuple = Depends(get_domain_or_api_key_auth),
):
    """
    Start a new recording session.

    Accepts both API key and domain-based auth (Origin header).
    Returns a session_id that should be used for all subsequent event submissions.

    When UI log ingestion is closed no session is created (it would stay
    empty): the call answers 200 with session_id=null, accepted=false and a
    message, and the recorder snippet does not start recording. Not an error,
    so customer pages log no failures while ingestion is closed.
    """
    if not ui_logs_accepted(db):
        response.status_code = status.HTTP_200_OK
        return RecordingStartResponse(
            session_id=None,
            name=request.name,
            status="ingestion_closed",
            accepted=False,
            message="UI log ingestion is currently disabled; no recording session was created.",
        )

    project_id, auth_method = auth_info

    if not project_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Authentication must be scoped to a project",
        )

    # Extract domain and client IP from request
    origin = None
    client_ip = None
    if raw_request:
        origin_header = raw_request.headers.get("origin") or raw_request.headers.get("referer")
        if origin_header:
            from urllib.parse import urlparse
            origin = urlparse(origin_header).hostname
        forwarded = raw_request.headers.get("x-forwarded-for", "")
        client_ip = forwarded.split(",")[0].strip() if forwarded else (raw_request.client.host if raw_request.client else None)

    session = RecordingSession(
        project_id=project_id,
        name=request.name,
        url=request.url,
        user_agent=request.user_agent,
        viewport_width=request.viewport_width,
        viewport_height=request.viewport_height,
        domain=origin,
        client_ip=client_ip,
        status=RecordingStatus.recording,
    )
    db.add(session)
    db.commit()
    db.refresh(session)

    # Broadcast session started event
    asyncio.create_task(_broadcast_session_event(session.id, "session_started", {
        "name": session.name,
        "url": session.url,
        "domain": session.domain,
    }))

    return RecordingStartResponse(
        session_id=session.id,
        name=session.name,
        status=session.status.value,
    )


@public_router.post("/recorder/sessions/{session_id}/events", status_code=status.HTTP_201_CREATED)
async def record_events(
    session_id: UUID,
    request: EventsBatchRequest,
    response: Response,
    db: Session = Depends(get_db),
    auth_info: tuple = Depends(get_domain_or_api_key_auth),
):
    """
    Record a batch of UI events for a session.

    Events are batched by the recorder snippet and sent periodically.
    Also broadcasts events to any connected stream clients in real-time.

    When an admin has closed ingestion (Settings > System > UI log ingestion)
    the batch is discarded without being stored and the call answers 200
    (not 201: nothing was created) with accepted=false. It is deliberately not an error: the
    snippet re-queues failed batches, so an error would make browsers retry
    and grow their queue for as long as ingestion stays closed.
    """
    if not ui_logs_accepted(db):
        response.status_code = status.HTTP_200_OK
        return {
            "recorded": 0,
            "accepted": False,
            "discarded": len(request.events),
            "message": "UI log ingestion is currently disabled; events were discarded.",
        }

    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    if session.status != RecordingStatus.recording:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Recording session is not active")

    recorded_events = []
    for event_data in request.events:
        event = RecordedEvent(
            session_id=session_id,
            sequence=event_data.sequence,
            timestamp=event_data.timestamp,
            event_type=event_data.event_type,
            selector_css=event_data.selector_css,
            selector_xpath=event_data.selector_xpath,
            selector_text=event_data.selector_text,
            selector_test_id=event_data.selector_test_id,
            selector_aria=event_data.selector_aria,
            tag_name=event_data.tag_name,
            element_id=event_data.element_id,
            element_classes=event_data.element_classes,
            element_name=event_data.element_name,
            element_type=event_data.element_type,
            element_role=event_data.element_role,
            label_text=event_data.label_text,
            placeholder=event_data.placeholder,
            value=event_data.value,
            url=event_data.url,
            coordinates=event_data.coordinates.model_dump() if event_data.coordinates else None,
            key_info=event_data.key_info.model_dump() if event_data.key_info else None,
            extra_data=event_data.extra_data,
        )
        db.add(event)
        recorded_events.append(event)

    db.commit()

    # Broadcast events to stream clients (fire and forget)
    asyncio.create_task(_broadcast_events_to_stream(session_id, recorded_events))

    return {"recorded": len(request.events), "accepted": True}


@public_router.post("/recorder/sessions/{session_id}/stop", response_model=RecordingSessionResponse)
async def stop_recording(
    session_id: UUID,
    db: Session = Depends(get_db),
    auth_info: tuple = Depends(get_domain_or_api_key_auth),
):
    """Stop a recording session."""
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    session.status = RecordingStatus.stopped
    session.stopped_at = datetime.utcnow()
    db.commit()
    db.refresh(session)

    event_count = db.query(RecordedEvent).filter(RecordedEvent.session_id == session_id).count()
    comment_count = db.query(RecordingComment).filter(RecordingComment.session_id == session_id).count()

    # Broadcast session stopped event
    asyncio.create_task(_broadcast_session_event(session_id, "session_stopped", {
        "event_count": event_count,
        "stopped_at": session.stopped_at.isoformat(),
    }))

    return RecordingSessionResponse(
        id=session.id,
        project_id=session.project_id,
        name=session.name,
        url=session.url,
        status=session.status.value,
        user_agent=session.user_agent,
        viewport_width=session.viewport_width,
        viewport_height=session.viewport_height,
        domain=session.domain,
        client_ip=session.client_ip,
        created_at=session.created_at,
        stopped_at=session.stopped_at,
        event_count=event_count,
        comment_count=comment_count,
    )


@router.get("/recorder/sessions", response_model=list[RecordingSessionResponse])
async def list_recordings(
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
    project: Optional[Project] = Depends(verify_project_access),
    domain: Optional[str] = None,
    limit: int = 500,
):
    """List all recording sessions, optionally filtered by project, domain, and limit."""
    query = db.query(RecordingSession)
    if project:
        query = query.filter(RecordingSession.project_id == project.id)
    if domain:
        query = query.filter(RecordingSession.domain == domain)

    sessions = query.order_by(RecordingSession.created_at.desc()).limit(min(limit, 5000)).all()

    result = []
    for session in sessions:
        event_count = db.query(RecordedEvent).filter(RecordedEvent.session_id == session.id).count()
        comment_count = db.query(RecordingComment).filter(RecordingComment.session_id == session.id).count()
        result.append(RecordingSessionResponse(
            id=session.id,
            project_id=session.project_id,
            name=session.name,
            url=session.url,
            status=session.status.value,
            user_agent=session.user_agent,
            viewport_width=session.viewport_width,
            viewport_height=session.viewport_height,
            domain=session.domain,
            client_ip=session.client_ip,
            created_at=session.created_at,
            stopped_at=session.stopped_at,
            event_count=event_count,
            comment_count=comment_count,
        ))
    return result


@router.get("/recorder/sessions/{session_id}", response_model=RecordingSessionResponse)
async def get_recording(
    session_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Get a recording session by ID."""
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    event_count = db.query(RecordedEvent).filter(RecordedEvent.session_id == session_id).count()
    comment_count = db.query(RecordingComment).filter(RecordingComment.session_id == session_id).count()

    return RecordingSessionResponse(
        id=session.id,
        project_id=session.project_id,
        name=session.name,
        url=session.url,
        status=session.status.value,
        user_agent=session.user_agent,
        viewport_width=session.viewport_width,
        viewport_height=session.viewport_height,
        domain=session.domain,
        client_ip=session.client_ip,
        created_at=session.created_at,
        stopped_at=session.stopped_at,
        event_count=event_count,
        comment_count=comment_count,
    )


@router.get("/recorder/sessions/{session_id}/events", response_model=list[RecordedEventResponse])
async def get_recording_events(
    session_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Get all events for a recording session."""
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    events = db.query(RecordedEvent).filter(
        RecordedEvent.session_id == session_id
    ).order_by(RecordedEvent.timestamp, RecordedEvent.sequence).all()

    return [
        RecordedEventResponse(
            id=e.id,
            sequence=e.sequence,
            timestamp=e.timestamp,
            event_type=e.event_type,
            selector_css=e.selector_css,
            selector_xpath=e.selector_xpath,
            selector_text=e.selector_text,
            selector_test_id=e.selector_test_id,
            selector_aria=e.selector_aria,
            tag_name=e.tag_name,
            element_id=e.element_id,
            label_text=e.label_text,
            value=e.value,
            url=e.url,
            coordinates=e.coordinates,
            key_info=e.key_info,
            extra_data=e.extra_data,
            step_label=e.step_label,
            should_screenshot=e.should_screenshot or False,
            parameters=e.parameters,
            notes=e.notes,
        )
        for e in events
    ]


@router.patch("/recorder/sessions/{session_id}/events/{event_id}", response_model=RecordedEventResponse)
async def update_event_metadata(
    session_id: UUID,
    event_id: UUID,
    data: EventMetadataUpdate,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Update event annotations (label, screenshot flag, parameters, notes)."""
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    event = db.query(RecordedEvent).filter(
        RecordedEvent.id == event_id,
        RecordedEvent.session_id == session_id,
    ).first()
    if not event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    # Update fields that are provided
    if data.step_label is not None:
        event.step_label = data.step_label
    if data.should_screenshot is not None:
        event.should_screenshot = data.should_screenshot
    if data.parameters is not None:
        event.parameters = data.parameters
    if data.notes is not None:
        event.notes = data.notes

    db.commit()
    db.refresh(event)

    return RecordedEventResponse(
        id=event.id,
        sequence=event.sequence,
        timestamp=event.timestamp,
        event_type=event.event_type,
        selector_css=event.selector_css,
        selector_xpath=event.selector_xpath,
        selector_text=event.selector_text,
        selector_test_id=event.selector_test_id,
        selector_aria=event.selector_aria,
        tag_name=event.tag_name,
        element_id=event.element_id,
        label_text=event.label_text,
        value=event.value,
        url=event.url,
        coordinates=event.coordinates,
        key_info=event.key_info,
        extra_data=event.extra_data,
        step_label=event.step_label,
        should_screenshot=event.should_screenshot or False,
        parameters=event.parameters,
        notes=event.notes,
    )


@router.patch("/recorder/sessions/{session_id}", response_model=RecordingSessionResponse)
async def rename_session(
    session_id: UUID,
    request: SessionRenameRequest,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Rename a recording session."""
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    session.name = request.name
    db.commit()
    db.refresh(session)

    event_count = db.query(RecordedEvent).filter(RecordedEvent.session_id == session_id).count()
    comment_count = db.query(RecordingComment).filter(RecordingComment.session_id == session_id).count()

    return RecordingSessionResponse(
        id=session.id,
        project_id=session.project_id,
        name=session.name,
        url=session.url,
        status=session.status.value,
        user_agent=session.user_agent,
        viewport_width=session.viewport_width,
        viewport_height=session.viewport_height,
        domain=session.domain,
        client_ip=session.client_ip,
        created_at=session.created_at,
        stopped_at=session.stopped_at,
        event_count=event_count,
        comment_count=comment_count,
    )


@router.delete("/recorder/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_recording(
    session_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Delete a recording session and all its events."""
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    db.delete(session)
    db.commit()


# =============================================================================
# Session comments (user feedback on the journey, design §4)
# =============================================================================


def _comment_to_response(comment: RecordingComment) -> CommentResponse:
    """Serialise a RecordingComment with author info and edit count."""
    author = comment.user
    return CommentResponse(
        id=comment.id,
        session_id=comment.session_id,
        user_id=comment.user_id,
        author_name=author.name if author else None,
        author_email=author.email if author else None,
        type=comment.type.value if hasattr(comment.type, "value") else comment.type,
        text=comment.text,
        anchor_sequence=comment.anchor_sequence,
        anchor_timestamp=comment.anchor_timestamp,
        anchor_url=comment.anchor_url,
        created_at=comment.created_at,
        updated_at=comment.updated_at,
        edit_count=len(comment.edits) if comment.edits else 0,
    )


@router.post("/recorder/sessions/{session_id}/comments", response_model=CommentResponse, status_code=status.HTTP_201_CREATED)
async def create_comment(
    session_id: UUID,
    request: CommentCreateRequest,
    db: Session = Depends(get_db),
):
    """Add a comment to a recording session.

    Auth: scoped comment token in the body (verify_comment_token). Works on
    sessions in any status so viewers can comment during review too.
    """
    user = verify_comment_token(request.token, session_id, db)

    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    comment = RecordingComment(
        session_id=session_id,
        user_id=user.id,
        type=CommentType(request.type),
        text=request.text,
        anchor_sequence=request.anchor_sequence,
        anchor_timestamp=request.anchor_timestamp,
        anchor_url=request.anchor_url,
    )
    db.add(comment)
    db.commit()
    db.refresh(comment)

    return _comment_to_response(comment)


@router.patch("/recorder/comments/{comment_id}", response_model=CommentResponse)
async def update_comment(
    comment_id: UUID,
    request: CommentUpdateRequest,
    db: Session = Depends(get_db),
):
    """Edit a comment (author only). Every edit is logged in recording_comment_edits."""
    comment = db.query(RecordingComment).filter(RecordingComment.id == comment_id).first()
    if not comment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")

    user = verify_comment_token(request.token, comment.session_id, db)

    if comment.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the comment author can edit")

    # Append-only edit log: preserve who/when/previous text before overwriting.
    db.add(RecordingCommentEdit(
        comment_id=comment.id,
        editor_user_id=user.id,
        previous_text=comment.text,
    ))
    comment.text = request.text
    db.commit()
    db.refresh(comment)

    return _comment_to_response(comment)


@router.delete("/recorder/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_comment(
    comment_id: UUID,
    raw_request: Request = None,
    request: Optional[CommentDeleteRequest] = None,
    db: Session = Depends(get_db),
):
    """Delete a comment: author via comment token, or admin via user auth (cookie/bearer)."""
    comment = db.query(RecordingComment).filter(RecordingComment.id == comment_id).first()
    if not comment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")

    authorised = False

    # Path 1: comment token (author)
    if request and request.token:
        user = verify_comment_token(request.token, comment.session_id, db)
        if comment.user_id == user.id:
            authorised = True

    # Path 2: authenticated admin user (cookie / Authorization bearer)
    if not authorised and raw_request is not None:
        from app.core.security import get_token_from_request, verify_access_token
        token = get_token_from_request(raw_request)
        if token:
            token_data = verify_access_token(token)
            if token_data:
                admin_user = db.query(User).filter(User.id == token_data.user_id).first()
                if admin_user and admin_user.is_active and admin_user.role == UserRole.admin:
                    authorised = True

    if not authorised:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Comment token (author) or admin session required")

    db.delete(comment)
    db.commit()


@router.get("/recorder/sessions/{session_id}/comments", response_model=list[CommentResponse])
async def list_comments(
    session_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """List comments for a session (Recordings page is already authed)."""
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    comments = db.query(RecordingComment).filter(
        RecordingComment.session_id == session_id
    ).order_by(RecordingComment.created_at).all()

    return [_comment_to_response(c) for c in comments]


@router.get("/recorder/comments/{comment_id}/edits", response_model=list[CommentEditResponse])
async def list_comment_edits(
    comment_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """List the edit history of a comment (Recordings page is already authed).

    Returns the append-only recording_comment_edits rows (who, when, previous
    text) ordered oldest-first so the UI can render the change history.
    """
    comment = db.query(RecordingComment).filter(RecordingComment.id == comment_id).first()
    if not comment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")

    edits = db.query(RecordingCommentEdit).filter(
        RecordingCommentEdit.comment_id == comment_id
    ).order_by(RecordingCommentEdit.created_at).all()

    return [
        CommentEditResponse(
            id=e.id,
            comment_id=e.comment_id,
            editor_user_id=e.editor_user_id,
            editor_name=e.editor.name if e.editor else None,
            editor_email=e.editor.email if e.editor else None,
            previous_text=e.previous_text,
            created_at=e.created_at,
        )
        for e in edits
    ]


# =============================================================================
# Comment-auth device flow (design §2)
#
# The recorder opens {auth_url} in a new tab where the user authenticates
# (cookie). Complete marks the nonce; the recorder polls the nonce endpoint and
# receives a short-lived scoped comment JWT (scope=comment, sid=session_id).
# Mirrors the CLI device flow (auth.py). The comment token travels in request
# bodies so the recorder's ACAO:* CORS / sendBeacon stay usable; it is never
# logged.
# =============================================================================

_COMMENT_AUTH_TTL_S = 180          # nonce lifetime
_COMMENT_TOKEN_TTL_S = 4 * 3600    # scoped comment token lifetime
_COMMENT_AUTH_RL_LIMIT = 10        # start requests per window
_COMMENT_AUTH_RL_WINDOW_S = 60


def _comment_auth_redis():
    """Sync Redis client for the nonce store (same pattern as auth.py CLI flow)."""
    import redis as _redis
    return _redis.from_url(get_settings().redis_url)


@router.post(
    "/recorder/comment-auth/start",
    response_model=CommentAuthStartResponse,
    status_code=status.HTTP_201_CREATED,
)
async def comment_auth_start(
    request: CommentAuthStartRequest,
    raw_request: Request = None,
    db: Session = Depends(get_db),
):
    """Start comment-auth: return a nonce and the URL to open in a new tab.

    Unauthenticated (the viewer has no session yet). Rate-limited per
    session+IP to blunt nonce farming. The session must exist.
    """
    session = db.query(RecordingSession).filter(RecordingSession.id == request.session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    client_ip = raw_request.client.host if raw_request and raw_request.client else "unknown"
    rl_key = f"sliples:comment_auth_rl:{request.session_id}:{client_ip}"

    _r = _comment_auth_redis()
    try:
        attempts = _r.incr(rl_key)
        if attempts == 1:
            _r.expire(rl_key, _COMMENT_AUTH_RL_WINDOW_S)
        if attempts > _COMMENT_AUTH_RL_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many comment-auth starts; try again shortly",
            )

        nonce = secrets.token_urlsafe(32)
        _r.set(
            f"sliples:comment_auth:{nonce}",
            json.dumps({"status": "pending", "session_id": str(request.session_id)}),
            ex=_COMMENT_AUTH_TTL_S,
        )
    finally:
        _r.close()

    auth_url = f"{get_settings().frontend_url}/comment-auth/{nonce}"
    return CommentAuthStartResponse(nonce=nonce, auth_url=auth_url, expires_in=_COMMENT_AUTH_TTL_S)


@router.post("/recorder/comment-auth/{nonce}/complete")
async def comment_auth_complete(
    nonce: str,
    current_user: User = Depends(get_current_active_user),
):
    """Mark a nonce as authenticated by the signed-in user (cookie auth).

    Any active user may comment; no project/workspace membership check (decided).
    """
    _r = _comment_auth_redis()
    try:
        key = f"sliples:comment_auth:{nonce}"
        raw = _r.get(key)
        if raw is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment-auth not found or expired")
        data = json.loads(raw)
        if data.get("status") != "pending":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Comment-auth already completed")
        data["status"] = "complete"
        data["user_id"] = str(current_user.id)
        data["user_name"] = current_user.name
        _r.set(key, json.dumps(data), ex=_COMMENT_AUTH_TTL_S)
    finally:
        _r.close()

    return {"status": "complete"}


@router.get("/recorder/comment-auth/{nonce}", response_model=CommentAuthPollResponse)
async def comment_auth_poll(nonce: str, db: Session = Depends(get_db)):
    """Poll for a scoped comment token after the user completes auth.

    202 while pending, 200 with a 4h scoped comment JWT when complete, 404 if
    the nonce expired. The nonce is single-use: deleted once the token is minted.
    The token is returned to the caller and never logged.
    """
    _r = _comment_auth_redis()
    try:
        key = f"sliples:comment_auth:{nonce}"
        raw = _r.get(key)
        if raw is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment-auth not found or expired")
        data = json.loads(raw)
        if data.get("status") != "complete":
            return JSONResponse(status_code=202, content={"status": "pending"})
        # Single-use: consume the nonce before minting.
        _r.delete(key)
    finally:
        _r.close()

    user_id = data.get("user_id")
    try:
        user_uuid = UUID(user_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Comment-auth user invalid")
    user = db.query(User).filter(User.id == user_uuid).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Comment-auth user inactive")

    settings = get_settings()
    from jose import jwt as _jwt
    now = datetime.utcnow()
    token = _jwt.encode(
        {
            "sub": str(user.id),
            "email": user.email,
            "scope": "comment",
            "sid": data.get("session_id"),
            "iat": now,
            "exp": now + timedelta(seconds=_COMMENT_TOKEN_TTL_S),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )

    return CommentAuthPollResponse(
        status="complete",
        token=token,
        commenter_name=user.name,
        expires_in=_COMMENT_TOKEN_TTL_S,
    )


# =============================================================================
# Session Export (AI-optimized format)
# =============================================================================


@router.post("/recorder/sessions/export")
async def export_sessions(
    request: SessionExportRequest,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """
    Export one or more sessions in an AI-analysis-optimized format.

    Returns a structured JSON with session metadata and a compact event log
    designed for token-efficient LLM consumption.
    """
    sessions_data = []

    for sid in request.session_ids:
        session = db.query(RecordingSession).filter(RecordingSession.id == sid).first()
        if not session:
            continue

        events = db.query(RecordedEvent).filter(
            RecordedEvent.session_id == sid
        ).order_by(RecordedEvent.timestamp, RecordedEvent.sequence).all()

        compact_events = []
        for e in events:
            entry = {
                "seq": e.sequence,
                "t": e.timestamp.isoformat(),
                "type": e.event_type,
            }
            if e.url:
                entry["url"] = e.url
            if e.selector_test_id:
                entry["target"] = f"[data-testid={e.selector_test_id}]"
            elif e.selector_aria:
                entry["target"] = f"[aria-label={e.selector_aria}]"
            elif e.element_id:
                entry["target"] = f"#{e.element_id}"
            elif e.selector_css:
                entry["target"] = e.selector_css
            if e.value:
                entry["value"] = e.value[:200]
            if e.key_info:
                entry["key"] = e.key_info
            if e.coordinates:
                entry["pos"] = e.coordinates
            if e.extra_data:
                entry["extra"] = e.extra_data

            compact_events.append(entry)

        sessions_data.append({
            "id": str(session.id),
            "name": session.name,
            "url": session.url,
            "domain": session.domain,
            "user_agent": session.user_agent,
            "viewport": f"{session.viewport_width}x{session.viewport_height}" if session.viewport_width else None,
            "started": session.created_at.isoformat(),
            "stopped": session.stopped_at.isoformat() if session.stopped_at else None,
            "events": compact_events,
        })

    return {
        "format": "sliples-session-export-v1",
        "exported_at": datetime.utcnow().isoformat(),
        "session_count": len(sessions_data),
        "sessions": sessions_data,
    }


# =============================================================================
# Domain Management
# =============================================================================


@router.get("/projects/{project_id}/domains", response_model=list[AllowedDomainResponse])
async def list_domains(
    project_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """List all allowed domains for a project."""
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    domains = db.query(AllowedDomain).filter(
        AllowedDomain.project_id == project_id
    ).order_by(AllowedDomain.created_at.desc()).all()

    return domains


@router.post("/projects/{project_id}/domains", response_model=AllowedDomainResponse, status_code=status.HTTP_201_CREATED)
async def add_domain(
    project_id: UUID,
    request: AllowedDomainCreate,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Add a new allowed domain to a project."""
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    existing = db.query(AllowedDomain).filter(
        AllowedDomain.project_id == project_id,
        AllowedDomain.domain == request.domain,
    ).first()
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Domain already exists for this project")

    domain = AllowedDomain(
        project_id=project_id,
        domain=request.domain,
        is_enabled=request.is_enabled,
    )
    db.add(domain)
    db.commit()
    db.refresh(domain)

    return domain


@router.patch("/projects/{project_id}/domains/{domain_id}", response_model=AllowedDomainResponse)
async def update_domain(
    project_id: UUID,
    domain_id: UUID,
    request: AllowedDomainUpdate,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Update an allowed domain (edit domain name or toggle enabled)."""
    domain = db.query(AllowedDomain).filter(
        AllowedDomain.id == domain_id,
        AllowedDomain.project_id == project_id,
    ).first()
    if not domain:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Domain not found")

    if request.domain is not None:
        domain.domain = request.domain
    if request.is_enabled is not None:
        domain.is_enabled = request.is_enabled

    db.commit()
    db.refresh(domain)

    return domain


@router.delete("/projects/{project_id}/domains/{domain_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_domain(
    project_id: UUID,
    domain_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Delete an allowed domain from a project."""
    domain = db.query(AllowedDomain).filter(
        AllowedDomain.id == domain_id,
        AllowedDomain.project_id == project_id,
    ).first()
    if not domain:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Domain not found")

    db.delete(domain)
    db.commit()


@router.get("/recorder/ignored-domains")
async def get_ignored_domains(
    _auth = Depends(get_api_key_or_user),
):
    """Get all ignored domains with their request counts."""
    import redis
    from app.config import get_settings
    settings = get_settings()
    r = redis.from_url(settings.redis_url)
    data = r.hgetall("sliples:ignored_domains")
    r.close()
    return [
        {"domain": k.decode(), "count": int(v)}
        for k, v in sorted(data.items(), key=lambda x: int(x[1]), reverse=True)
    ]


@router.delete("/recorder/ignored-domains/{domain}", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_ignored_domain(
    domain: str,
    _auth = Depends(get_api_key_or_user),
):
    """Remove a domain from the ignored list."""
    import redis
    from app.config import get_settings
    settings = get_settings()
    r = redis.from_url(settings.redis_url)
    r.hdel("sliples:ignored_domains", domain)
    r.close()


# =============================================================================
# Playback Endpoints
# =============================================================================


class PlaybackStartRequest(BaseModel):
    """Request to start a playback run."""
    environment_id: UUID
    browser: str = "chrome"
    viewport_width: Optional[int] = None
    viewport_height: Optional[int] = None


class PlaybackRunResponse(BaseModel):
    """Response for a playback run."""
    id: UUID
    session_id: UUID
    environment_id: UUID
    browser: str
    status: str
    viewport_width: Optional[int]
    viewport_height: Optional[int]
    started_at: Optional[datetime]
    finished_at: Optional[datetime]
    duration_ms: Optional[int]
    progress_message: Optional[str]
    total_steps: int
    passed_steps: int
    failed_steps: int
    created_at: datetime

    class Config:
        from_attributes = True


class PlaybackStepResultResponse(BaseModel):
    """Response for a playback step result."""
    id: UUID
    event_id: UUID
    sequence: int
    status: str
    duration_ms: Optional[int]
    error_message: Optional[str]
    selector_used: Optional[str]
    screenshot_url: Optional[str]

    class Config:
        from_attributes = True


@router.post("/recorder/sessions/{session_id}/playback", response_model=PlaybackRunResponse, status_code=status.HTTP_201_CREATED)
async def start_playback(
    session_id: UUID,
    request: PlaybackStartRequest,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """
    Start a playback run for a recording session.

    This will queue the playback for execution in a Celery worker.
    """
    from app.workers.tasks import execute_playback

    # Verify session exists
    session = db.query(RecordingSession).filter(RecordingSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recording session not found")

    # Verify environment exists and has the requested browser
    environment = db.query(Environment).filter(Environment.id == request.environment_id).first()
    if not environment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Environment not found")

    browser_config = db.query(BrowserConfig).filter(
        BrowserConfig.environment_id == environment.id,
        BrowserConfig.browser == request.browser
    ).first()
    if not browser_config:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Browser '{request.browser}' not configured for environment '{environment.name}'"
        )

    # Create playback run
    playback_run = PlaybackRun(
        session_id=session_id,
        environment_id=request.environment_id,
        browser=request.browser,
        viewport_width=request.viewport_width or session.viewport_width,
        viewport_height=request.viewport_height or session.viewport_height,
        status=PlaybackStatus.pending,
    )
    db.add(playback_run)
    db.commit()
    db.refresh(playback_run)

    # Queue for execution
    execute_playback.delay(str(playback_run.id))

    return PlaybackRunResponse(
        id=playback_run.id,
        session_id=playback_run.session_id,
        environment_id=playback_run.environment_id,
        browser=playback_run.browser,
        status=playback_run.status.value,
        viewport_width=playback_run.viewport_width,
        viewport_height=playback_run.viewport_height,
        started_at=playback_run.started_at,
        finished_at=playback_run.finished_at,
        duration_ms=playback_run.duration_ms,
        progress_message=playback_run.progress_message,
        total_steps=playback_run.total_steps,
        passed_steps=playback_run.passed_steps,
        failed_steps=playback_run.failed_steps,
        created_at=playback_run.created_at,
    )


@router.get("/recorder/sessions/{session_id}/playback", response_model=list[PlaybackRunResponse])
async def list_playback_runs(
    session_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """List all playback runs for a recording session."""
    runs = db.query(PlaybackRun).filter(
        PlaybackRun.session_id == session_id
    ).order_by(PlaybackRun.created_at.desc()).all()

    return [
        PlaybackRunResponse(
            id=run.id,
            session_id=run.session_id,
            environment_id=run.environment_id,
            browser=run.browser,
            status=run.status.value,
            viewport_width=run.viewport_width,
            viewport_height=run.viewport_height,
            started_at=run.started_at,
            finished_at=run.finished_at,
            duration_ms=run.duration_ms,
            progress_message=run.progress_message,
            total_steps=run.total_steps,
            passed_steps=run.passed_steps,
            failed_steps=run.failed_steps,
            created_at=run.created_at,
        )
        for run in runs
    ]


@router.get("/recorder/playback/{playback_id}", response_model=PlaybackRunResponse)
async def get_playback_run(
    playback_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Get a playback run by ID."""
    run = db.query(PlaybackRun).filter(PlaybackRun.id == playback_id).first()
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Playback run not found")

    return PlaybackRunResponse(
        id=run.id,
        session_id=run.session_id,
        environment_id=run.environment_id,
        browser=run.browser,
        status=run.status.value,
        viewport_width=run.viewport_width,
        viewport_height=run.viewport_height,
        started_at=run.started_at,
        finished_at=run.finished_at,
        duration_ms=run.duration_ms,
        progress_message=run.progress_message,
        total_steps=run.total_steps,
        passed_steps=run.passed_steps,
        failed_steps=run.failed_steps,
        created_at=run.created_at,
    )


@router.get("/recorder/playback/{playback_id}/results", response_model=list[PlaybackStepResultResponse])
async def get_playback_results(
    playback_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Get step results for a playback run."""
    results = db.query(PlaybackStepResult).filter(
        PlaybackStepResult.playback_run_id == playback_id
    ).order_by(PlaybackStepResult.sequence).all()

    return [
        PlaybackStepResultResponse(
            id=r.id,
            event_id=r.event_id,
            sequence=r.sequence,
            status=r.status.value,
            duration_ms=r.duration_ms,
            error_message=r.error_message,
            selector_used=r.selector_used,
            screenshot_url=r.screenshot_url,
        )
        for r in results
    ]


@router.get("/recorder/playback/{playback_id}/report")
async def get_playback_report(
    playback_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Get HTML report for a playback run."""
    run = db.query(PlaybackRun).filter(PlaybackRun.id == playback_id).first()
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Playback run not found")

    if not run.report_html:
        # Generate on demand if not present
        from app.services.playback_report_generator import PlaybackReportGenerator
        generator = PlaybackReportGenerator(db)
        generator.save_report(str(playback_id))
        db.refresh(run)

    from fastapi.responses import HTMLResponse
    return HTMLResponse(content=run.report_html or "<html><body>Report not available</body></html>")


# =============================================================================
# WebSocket for live playback updates
# =============================================================================

@router.websocket("/ws/playback/{playback_id}")
async def websocket_playback_updates(
    websocket: WebSocket,
    playback_id: UUID,
):
    """
    WebSocket endpoint for real-time playback updates.

    Connects to Redis pub/sub to receive updates from the Celery worker
    and forwards them to the client in real-time.

    Message types sent to client:
    - "connected": Initial connection confirmation with current playback state
    - "status": Progress update (status, current step, passed/failed counts)
    - "step_result": Individual step completion with event details
    - "completed": Playback finished
    - "error": If something goes wrong

    The client should send "ping" messages periodically for keepalive.
    """
    from app.database import SessionLocal
    from app.services.websocket_pubsub import get_playback_channel, get_redis_async

    playback_id_str = str(playback_id)

    # Verify playback run exists
    db = SessionLocal()
    try:
        run = db.query(PlaybackRun).filter(PlaybackRun.id == playback_id).first()
        if not run:
            await websocket.close(code=4004, reason="Playback run not found")
            return

        # Get current state to send on connection
        initial_state = {
            "id": playback_id_str,
            "status": run.status.value,
            "progress_message": run.progress_message,
            "total_steps": run.total_steps,
            "passed_steps": run.passed_steps,
            "failed_steps": run.failed_steps,
        }
    finally:
        db.close()

    await websocket.accept()

    # Send initial state
    await websocket.send_json({
        "type": "connected",
        "data": initial_state,
    })

    # If already completed, close connection
    if initial_state["status"] in ["passed", "failed"]:
        await websocket.send_json({
            "type": "completed",
            "data": initial_state,
        })
        await websocket.close()
        return

    # Subscribe to Redis channel for updates
    redis: Optional[AsyncRedis] = None
    pubsub = None

    async def redis_listener():
        nonlocal redis, pubsub
        try:
            redis = await get_redis_async()
            pubsub = redis.pubsub()
            channel = get_playback_channel(playback_id_str)
            await pubsub.subscribe(channel)

            async for message in pubsub.listen():
                if message["type"] == "message":
                    try:
                        data = json.loads(message["data"])
                        await websocket.send_json(data)

                        if data.get("type") == "completed":
                            break
                    except json.JSONDecodeError:
                        pass
                    except Exception:
                        break
        except asyncio.CancelledError:
            pass
        finally:
            if pubsub:
                await pubsub.unsubscribe(get_playback_channel(playback_id_str))
                await pubsub.close()
            if redis:
                await redis.close()

    async def keepalive_handler():
        try:
            while True:
                message = await websocket.receive_text()
                if message == "ping":
                    await websocket.send_text("pong")
        except WebSocketDisconnect:
            pass
        except asyncio.CancelledError:
            pass

    # Run both tasks concurrently
    listener_task = asyncio.create_task(redis_listener())
    keepalive_task = asyncio.create_task(keepalive_handler())

    try:
        done, pending = await asyncio.wait(
            [listener_task, keepalive_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
    except Exception:
        pass
    finally:
        listener_task.cancel()
        keepalive_task.cancel()


@public_router.get("/recorder/snippet.js", response_class=PlainTextResponse)
async def get_recorder_snippet(
    api_key: Optional[str] = None,
    endpoint: Optional[str] = None,
    project_id: Optional[str] = None,
    mode: Optional[str] = None,
    response: Response = None,
):
    """
    Get the recorder JavaScript snippet.

    Supports two auth modes:
    - api_key mode: Pass api_key param, snippet sends X-API-Key header
    - domain mode: No api_key needed, server checks Origin header against allowed_domains

    Query params:
    - api_key: API key for authentication (optional if domain mode)
    - endpoint: Optional custom API endpoint (defaults to this server)
    - project_id: Optional project ID to associate recordings with
    - mode: "domain" for domain-based auth (no API key needed)
    """
    if response:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Cache-Control"] = "no-cache, must-revalidate"

    auth_mode = mode or ("domain" if not api_key else "api_key")
    config = {
        "apiKey": api_key or "",
        "endpoint": endpoint or "/api/v1",
        "projectId": project_id,
        "authMode": auth_mode,
    }

    snippet = f"""// Sliples UI Recorder v2 - Domain-based auth + JS/Network error capture
(function() {{
  'use strict';

  const CONFIG = {json.dumps(config)};

  const SliplesRecorder = {{
    sessionId: null,
    events: [],
    sequence: 0,
    isRecording: false,
    flushInterval: null,
    lastEventTime: null,
    // Recorder user comments (design #248): scoped comment token + cached name,
    // comment-auth orchestration state, and the Shadow-DOM comment UI.
    commentToken: null,
    commenterName: null,
    _commentAuthNonce: null,
    _commentAuthPollTimer: null,
    _commentUI: null,

    getHeaders: function() {{
      const h = {{'Content-Type': 'application/json'}};
      if (CONFIG.authMode === 'api_key' && CONFIG.apiKey) h['X-API-Key'] = CONFIG.apiKey;
      return h;
    }},

    getCssSelector: function(el) {{
      if (!el || el === document.body) return 'body';
      if (el.id) return '#' + CSS.escape(el.id);
      const path = [];
      while (el && el !== document.body) {{
        let selector = el.tagName.toLowerCase();
        if (el.id) {{ selector = '#' + CSS.escape(el.id); path.unshift(selector); break; }}
        if (el.className && typeof el.className === 'string') {{
          const classes = el.className.trim().split(/\\s+/).filter(c => c && !c.match(/^(hover|active|focus|ng-|\\d)/));
          if (classes.length) selector += '.' + classes.slice(0, 2).map(c => CSS.escape(c)).join('.');
        }}
        const parent = el.parentElement;
        if (parent) {{
          const siblings = Array.from(parent.children).filter(c => c.tagName === el.tagName);
          if (siblings.length > 1) selector += ':nth-of-type(' + (siblings.indexOf(el) + 1) + ')';
        }}
        path.unshift(selector);
        el = parent;
      }}
      return path.join(' > ');
    }},

    getXPath: function(el) {{
      if (!el) return '';
      if (el.id) return '//*[@id="' + el.id + '"]';
      const parts = [];
      while (el && el.nodeType === Node.ELEMENT_NODE) {{
        let index = 1, sibling = el.previousSibling;
        while (sibling) {{ if (sibling.nodeType === Node.ELEMENT_NODE && sibling.tagName === el.tagName) index++; sibling = sibling.previousSibling; }}
        parts.unshift(el.tagName.toLowerCase() + '[' + index + ']');
        el = el.parentNode;
      }}
      return '/' + parts.join('/');
    }},

    getLabelText: function(el) {{
      if (el.labels && el.labels.length) return el.labels[0].textContent.trim();
      const ariaLabel = el.getAttribute('aria-label');
      if (ariaLabel) return ariaLabel;
      const labelledBy = el.getAttribute('aria-labelledby');
      if (labelledBy) {{ const labelEl = document.getElementById(labelledBy); if (labelEl) return labelEl.textContent.trim(); }}
      const parentLabel = el.closest('label');
      if (parentLabel) return parentLabel.textContent.trim();
      return null;
    }},

    getElementData: function(el) {{
      if (!el || !el.tagName) return {{}};
      return {{
        selector_css: this.getCssSelector(el),
        selector_xpath: this.getXPath(el),
        selector_text: el.textContent ? el.textContent.trim().substring(0, 100) : null,
        selector_test_id: el.getAttribute('data-testid') || el.getAttribute('data-test-id'),
        selector_aria: el.getAttribute('aria-label'),
        tag_name: el.tagName.toLowerCase(),
        element_id: el.id || null,
        element_classes: el.className && typeof el.className === 'string' ? JSON.stringify(el.className.split(/\\s+/).filter(Boolean)) : null,
        element_name: el.name || null,
        element_type: el.type || null,
        element_role: el.getAttribute('role'),
        label_text: this.getLabelText(el),
        placeholder: el.placeholder || null,
      }};
    }},

    record: function(type, el, extra) {{
      if (!this.isRecording) return;
      const event = {{
        sequence: this.sequence++,
        timestamp: new Date().toISOString(),
        event_type: type,
        url: window.location.href,
        ...this.getElementData(el),
        ...extra,
      }};
      this.events.push(event);
      this.lastEventTime = Date.now();
      try {{ localStorage.setItem('_sliples_last_event', String(this.lastEventTime)); }} catch(e) {{}}
    }},

    flush: async function() {{
      if (!this.events.length || !this.sessionId) return;
      const batch = this.events.splice(0, this.events.length);
      try {{
        const resp = await fetch(CONFIG.endpoint + '/recorder/sessions/' + this.sessionId + '/events', {{
          method: 'POST',
          headers: this.getHeaders(),
          body: JSON.stringify({{ events: batch }}),
        }});
        if (!resp.ok) this.events.unshift(...batch);
      }} catch (e) {{
        this.events.unshift(...batch);
      }}
    }},

    // Synchronous flush for page unload/navigation: the page may be killed before
    // an awaited fetch resolves, so use keepalive (or sendBeacon as last resort).
    // The buffer is NOT re-queued on failure - the page is going away anyway.
    flushOnUnload: function() {{
      if (!this.events.length || !this.sessionId) return;
      const batch = this.events.splice(0, this.events.length);
      const url = CONFIG.endpoint + '/recorder/sessions/' + this.sessionId + '/events';
      const body = JSON.stringify({{ events: batch }});
      try {{
        fetch(url, {{
          method: 'POST',
          headers: this.getHeaders(),
          body: body,
          keepalive: true,
        }});
      }} catch (e) {{
        // sendBeacon cannot carry X-API-Key; domain auth via Origin header still works
        try {{ navigator.sendBeacon(url, new Blob([body], {{ type: 'application/json' }})); }} catch (e2) {{}}
      }}
    }},

    setupUnloadFlush: function() {{
      const self = this;
      this._onPageHide = function() {{ self.flushOnUnload(); }};
      this._onVisibilityChange = function() {{
        if (document.visibilityState === 'hidden') self.flushOnUnload();
      }};
      window.addEventListener('pagehide', this._onPageHide);
      document.addEventListener('visibilitychange', this._onVisibilityChange);
      // Flush before a form's default full-page navigation kills the page
      const origSubmit = this._handleSubmit;
      this._handleSubmit = function(e) {{
        origSubmit.call(self, e);
        self.flushOnUnload();
      }};
    }},

    teardownUnloadFlush: function() {{
      if (this._onPageHide) window.removeEventListener('pagehide', this._onPageHide);
      if (this._onVisibilityChange) document.removeEventListener('visibilitychange', this._onVisibilityChange);
    }},

    handleClick: function(e) {{
      const rect = e.target.getBoundingClientRect();
      this.record('click', e.target, {{ coordinates: {{ x: Math.round(e.clientX - rect.left), y: Math.round(e.clientY - rect.top) }} }});
    }},

    handleInput: function(e) {{
      clearTimeout(e.target._sliplesTimeout);
      const el = e.target;
      el._sliplesTimeout = setTimeout(() => {{
        const isSensitive = el.type === 'password' || el.autocomplete === 'current-password' || el.autocomplete === 'new-password';
        this.record('input', el, {{ value: isSensitive ? '***' : el.value }});
      }}, 500);
    }},

    handleChange: function(e) {{
      const el = e.target;
      const isSensitive = el.type === 'password' || el.autocomplete === 'current-password' || el.autocomplete === 'new-password';
      this.record('change', el, {{ value: isSensitive ? '***' : el.value }});
    }},
    handleSubmit: function(e) {{ this.record('submit', e.target); }},

    handleKeydown: function(e) {{
      if (['Enter', 'Tab', 'Escape', 'Backspace', 'Delete'].includes(e.key) || e.ctrlKey || e.metaKey) {{
        this.record('keydown', e.target, {{ key_info: {{ key: e.key, code: e.code, ctrl: e.ctrlKey, alt: e.altKey, shift: e.shiftKey, meta: e.metaKey }} }});
      }}
    }},

    // --- Recorder user comments (design #248) ---
    // Hotkey Ctrl+Shift+Y: opens the comment-auth tab on Sliples (original window
    // is not navigated away), then polls for a scoped comment token. Works on
    // Windows, Linux and macOS because it uses Ctrl (not Cmd/metaKey).
    handleCommentHotkey: function(e) {{
      if (!(e.ctrlKey && e.shiftKey && (e.key || '').toLowerCase() === 'y')) return;
      e.preventDefault();
      this.beginCommentAuth();
    }},

    // Kick off comment-auth: ask the backend for a nonce + auth_url, open it in a
    // new tab, and start polling. If we already hold a usable token just show the UI.
    beginCommentAuth: function() {{
      if (this.commentToken) {{ this.showCommentIcon(); return; }}
      if (this._commentAuthNonce) return; // an auth flow is already in flight
      const self = this;
      if (!this.sessionId) return;
      fetch(CONFIG.endpoint + '/recorder/comment-auth/start', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ session_id: this.sessionId }}),
      }})
        .then(function(r) {{ if (!r.ok) throw new Error('start failed: ' + r.status); return r.json(); }})
        .then(function(data) {{
          self._commentAuthNonce = data.nonce;
          window.open(data.auth_url, '_blank', 'noopener');
          self._pollCommentAuth(data.nonce, (data.expires_in || 180) * 1000);
        }})
        .catch(function(e) {{ console.error('[Sliples] comment-auth start failed:', e); }});
    }},

    _pollCommentAuth: function(nonce, ttlMs) {{
      const self = this;
      const deadline = Date.now() + ttlMs;
      const tick = function() {{
        if (Date.now() > deadline) {{ self._commentAuthNonce = null; return; }}
        fetch(CONFIG.endpoint + '/recorder/comment-auth/' + nonce)
          .then(function(r) {{
            if (r.status === 202) {{ self._commentAuthPollTimer = setTimeout(tick, 2000); return; }}
            if (r.status === 404) {{ self._commentAuthNonce = null; return; }}
            if (!r.ok) throw new Error('poll failed: ' + r.status);
            return r.json().then(function(d) {{
              self._commentAuthNonce = null;
              self._setCommentToken(d.token, d.commenter_name, d.expires_in);
            }});
          }})
          .catch(function(e) {{
            console.error('[Sliples] comment-auth poll failed:', e);
            self._commentAuthNonce = null;
          }});
      }};
      tick();
    }},

    _setCommentToken: function(token, name, expiresIn) {{
      if (!token) return;
      this.commentToken = token;
      if (name) this.commenterName = name;
      try {{
        localStorage.setItem('_sliples_comment_token', token);
        localStorage.setItem('_sliples_comment_token_exp', String(Date.now() + (expiresIn || 14400) * 1000));
        if (name) localStorage.setItem('_sliples_commenter_name', name);
      }} catch (e) {{}}
      this.showCommentIcon();
    }},

    // Adopt a cached token from a previous page (same session) if it is still valid.
    _restoreCommentToken: function() {{
      try {{
        const token = localStorage.getItem('_sliples_comment_token');
        const exp = parseInt(localStorage.getItem('_sliples_comment_token_exp') || '0', 10);
        if (token && exp && Date.now() < exp) {{
          this.commentToken = token;
          this.commenterName = localStorage.getItem('_sliples_commenter_name') || this.commenterName;
        }} else if (token) {{
          this._clearCommentToken();
        }}
      }} catch (e) {{}}
    }},

    _clearCommentToken: function() {{
      this.commentToken = null;
      try {{
        localStorage.removeItem('_sliples_comment_token');
        localStorage.removeItem('_sliples_comment_token_exp');
      }} catch (e) {{}}
    }},

    // Show the lower-left comment icon (Shadow-DOM overlay, isolated from host CSS).
    showCommentIcon: function() {{
      if (!this.commentToken) return;
      if (this._commentUI) {{ this._commentUI.icon.style.display = 'flex'; return; }}
      const self = this;
      const host = document.createElement('div');
      host.id = '__sliples_comment_host';
      document.body.appendChild(host);
      const root = host.attachShadow({{ mode: 'open' }});
      root.innerHTML = '' +
        '<style>' +
        ':host{{all:initial}}' +
        '#icon{{position:fixed;bottom:16px;left:16px;z-index:2147483647;width:44px;height:44px;border-radius:50%;background:#2563eb;color:#fff;display:flex;align-items:center;justify-content:center;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.3);font-size:22px;line-height:1;border:none}}' +
        '#panel{{position:fixed;bottom:70px;left:16px;z-index:2147483647;width:280px;background:#fff;border:1px solid #d1d5db;border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,.2);padding:12px;display:none;font-family:system-ui,sans-serif}}' +
        '#panel.open{{display:block}}' +
        'label{{display:block;font-size:12px;margin:8px 0 4px;color:#374151}}' +
        'select,textarea{{width:100%;box-sizing:border-box;font-size:13px;padding:6px;border:1px solid #d1d5db;border-radius:4px}}' +
        'textarea{{min-height:70px;resize:vertical}}' +
        '#as{{font-size:11px;color:#6b7280;margin-bottom:4px}}' +
        '#row{{display:flex;gap:8px;margin-top:10px}}' +
        'button{{flex:1;padding:8px;font-size:13px;border-radius:4px;border:1px solid transparent;cursor:pointer}}' +
        '#save{{background:#2563eb;color:#fff}}' +
        '#cancel{{background:#f3f4f6;color:#374151}}' +
        '</style>' +
        '<button id="icon" title="Add a comment (Ctrl+Shift+Y)" aria-label="Add a comment">&#128172;</button>' +
        '<div id="panel" role="dialog" aria-label="Add a comment">' +
        '<div id="as"></div>' +
        '<label for="type">Type</label>' +
        '<select id="type"><option value="bug">bug</option><option value="issue">issue</option><option value="improvement">improvement</option></select>' +
        '<label for="text">Comment</label>' +
        '<textarea id="text" placeholder="Describe the bug, issue or improvement"></textarea>' +
        '<div id="row"><button id="cancel">Cancel</button><button id="save">Save</button></div>' +
        '</div>';
      const icon = root.getElementById('icon');
      const panel = root.getElementById('panel');
      const asEl = root.getElementById('as');
      const typeEl = root.getElementById('type');
      const textEl = root.getElementById('text');
      asEl.textContent = this.commenterName ? ('Commenting as ' + this.commenterName) : '';
      icon.addEventListener('click', function() {{ panel.classList.toggle('open'); }});
      root.getElementById('cancel').addEventListener('click', function() {{ panel.classList.remove('open'); }});
      root.getElementById('save').addEventListener('click', function() {{
        self.submitComment(typeEl.value, textEl.value);
        textEl.value = '';
        panel.classList.remove('open');
      }});
      this._commentUI = {{ host: host, icon: icon, panel: panel }};
    }},

    // Capture the journey anchor and POST the comment immediately (keepalive so it
    // survives navigation). Token travels in the body -> no custom headers -> ACAO:*.
    submitComment: function(type, text) {{
      if (!this.commentToken || !this.sessionId || !text) return;
      const body = JSON.stringify({{
        token: this.commentToken,
        type: type,
        text: text,
        anchor_sequence: this.sequence - 1,
        anchor_timestamp: new Date().toISOString(),
        anchor_url: window.location.href,
      }});
      try {{
        fetch(CONFIG.endpoint + '/recorder/sessions/' + this.sessionId + '/comments', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: body,
          keepalive: true,
        }}).catch(function(e) {{ console.error('[Sliples] comment send failed:', e); }});
      }} catch (e) {{
        console.error('[Sliples] comment send failed:', e);
      }}
    }},

    // JS error and network error capture
    setupErrorCapture: function() {{
      // JS exceptions
      this._onError = (event) => {{
        this.record('js_error', null, {{
          extra_data: {{
            message: event.message,
            filename: event.filename,
            lineno: event.lineno,
            colno: event.colno,
            stack: event.error ? event.error.stack : null,
          }}
        }});
      }};
      window.addEventListener('error', this._onError);

      // Unhandled promise rejections
      this._onUnhandledRejection = (event) => {{
        this.record('js_error', null, {{
          extra_data: {{
            message: 'Unhandled Promise Rejection',
            reason: event.reason ? (event.reason.message || String(event.reason)) : 'unknown',
            stack: event.reason && event.reason.stack ? event.reason.stack : null,
          }}
        }});
      }};
      window.addEventListener('unhandledrejection', this._onUnhandledRejection);

      // Network error capture via fetch monkey-patch
      const origFetch = window.fetch;
      const self = this;
      window.fetch = function() {{
        const url = arguments[0] instanceof Request ? arguments[0].url : String(arguments[0]);
        // Skip our own requests
        if (url.includes('/recorder/sessions/')) return origFetch.apply(this, arguments);
        return origFetch.apply(this, arguments).then(resp => {{
          if (!resp.ok && resp.status >= 400) {{
            self.record('network_error', null, {{
              extra_data: {{ url: url, status: resp.status, statusText: resp.statusText, method: (arguments[1] && arguments[1].method) || 'GET' }}
            }});
          }}
          return resp;
        }}).catch(err => {{
          self.record('network_error', null, {{
            extra_data: {{ url: url, error: err.message, method: (arguments[1] && arguments[1].method) || 'GET' }}
          }});
          throw err;
        }});
      }};
      this._origFetch = origFetch;

      // XHR error capture
      const origXHROpen = XMLHttpRequest.prototype.open;
      const origXHRSend = XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.open = function(method, url) {{
        this._sliplesMethod = method;
        this._sliplesUrl = url;
        return origXHROpen.apply(this, arguments);
      }};
      XMLHttpRequest.prototype.send = function() {{
        const xhr = this;
        xhr.addEventListener('loadend', function() {{
          if (xhr._sliplesUrl && !xhr._sliplesUrl.includes('/recorder/sessions/') && xhr.status >= 400) {{
            self.record('network_error', null, {{
              extra_data: {{ url: xhr._sliplesUrl, status: xhr.status, statusText: xhr.statusText, method: xhr._sliplesMethod }}
            }});
          }}
        }});
        xhr.addEventListener('error', function() {{
          if (xhr._sliplesUrl && !xhr._sliplesUrl.includes('/recorder/sessions/')) {{
            self.record('network_error', null, {{
              extra_data: {{ url: xhr._sliplesUrl, error: 'Network error', method: xhr._sliplesMethod }}
            }});
          }}
        }});
        return origXHRSend.apply(this, arguments);
      }};
      this._origXHROpen = origXHROpen;
      this._origXHRSend = origXHRSend;
    }},

    teardownErrorCapture: function() {{
      window.removeEventListener('error', this._onError);
      window.removeEventListener('unhandledrejection', this._onUnhandledRejection);
      if (this._origFetch) window.fetch = this._origFetch;
      if (this._origXHROpen) XMLHttpRequest.prototype.open = this._origXHROpen;
      if (this._origXHRSend) XMLHttpRequest.prototype.send = this._origXHRSend;
    }},

    start: async function(name) {{
      if (this.isRecording || this._starting) return;
      this._starting = true;
      const sessionName = name || 'Recording ' + new Date().toLocaleString();
      try {{
        const resp = await fetch(CONFIG.endpoint + '/recorder/sessions', {{
          method: 'POST',
          headers: this.getHeaders(),
          body: JSON.stringify({{
            name: sessionName,
            url: window.location.href,
            user_agent: navigator.userAgent,
            viewport_width: window.innerWidth,
            viewport_height: window.innerHeight,
          }}),
        }});
        if (!resp.ok) throw new Error('Failed to start session: ' + resp.status);
        const data = await resp.json();
        if (!data.session_id) {{
          // Ingestion closed on the server: no session, so do not record.
          this._starting = false;
          console.info('[Sliples] ' + (data.message || 'Recording not started.'));
          return;
        }}
        this.sessionId = data.session_id;
        try {{ localStorage.setItem('_sliples_session_id', this.sessionId); }} catch(e) {{}}
        try {{ localStorage.setItem('_sliples_session_name', sessionName); }} catch(e) {{}}
        try {{ localStorage.setItem('_sliples_last_event', String(Date.now())); }} catch(e) {{}}
        this.isRecording = true;
        this.sequence = 0;
        this.events = [];

        document.addEventListener('click', this._handleClick, true);
        document.addEventListener('input', this._handleInput, true);
        document.addEventListener('change', this._handleChange, true);
        document.addEventListener('submit', this._handleSubmit, true);
        document.addEventListener('keydown', this._handleKeydown, true);

        this._navObserver = new MutationObserver(() => {{
          if (this._lastUrl !== window.location.href) {{
            this._lastUrl = window.location.href;
            this.record('navigation', null, {{ url: window.location.href }});
          }}
        }});
        const observeTarget = document.body || document.documentElement;
        if (observeTarget) this._navObserver.observe(observeTarget, {{ childList: true, subtree: true }});
        this._lastUrl = window.location.href;

        this.setupErrorCapture();
        this.setupUnloadFlush();
        this.flushInterval = setInterval(() => this.flush(), 3000);

        this._starting = false;
        console.log('[Sliples] Recording started. Session:', this.sessionId, '(' + sessionName + ')');
      }} catch (e) {{
        this._starting = false;
        console.error('[Sliples] Failed to start recording:', e);
      }}
    }},

    stop: async function() {{
      if (!this.isRecording) return;
      this.isRecording = false;

      document.removeEventListener('click', this._handleClick, true);
      document.removeEventListener('input', this._handleInput, true);
      document.removeEventListener('change', this._handleChange, true);
      document.removeEventListener('submit', this._handleSubmit, true);
      document.removeEventListener('keydown', this._handleKeydown, true);
      if (this._navObserver) this._navObserver.disconnect();
      this.teardownErrorCapture();
      this.teardownUnloadFlush();
      clearInterval(this.flushInterval);

      await this.flush();

      try {{
        const resp = await fetch(CONFIG.endpoint + '/recorder/sessions/' + this.sessionId + '/stop', {{
          method: 'POST',
          headers: this.getHeaders(),
        }});
        if (resp.ok) {{
          const data = await resp.json();
          console.log('[Sliples] Recording stopped. Events:', data.event_count);
        }}
      }} catch (e) {{
        console.error('[Sliples] Failed to stop recording:', e);
      }}
      // Restore the plain submit handler bound in init() (setupUnloadFlush wrapped it)
      this._handleSubmit = this._boundSubmit;
      try {{ localStorage.removeItem('_sliples_session_id'); localStorage.removeItem('_sliples_session_name'); localStorage.removeItem('_sliples_last_event'); }} catch(e) {{}}
      this.sessionId = null;
    }},

    resume: function(sessionId, sessionName) {{
      if (this.isRecording) return;
      this.sessionId = sessionId;
      this.isRecording = true;
      this.sequence = 0;
      this.events = [];

      document.addEventListener('click', this._handleClick, true);
      document.addEventListener('input', this._handleInput, true);
      document.addEventListener('change', this._handleChange, true);
      document.addEventListener('submit', this._handleSubmit, true);
      document.addEventListener('keydown', this._handleKeydown, true);

      this._navObserver = new MutationObserver(() => {{
        if (this._lastUrl !== window.location.href) {{
          this._lastUrl = window.location.href;
          this.record('navigation', null, {{ url: window.location.href }});
        }}
      }});
      const observeTarget = document.body || document.documentElement;
      if (observeTarget) this._navObserver.observe(observeTarget, {{ childList: true, subtree: true }});
      this._lastUrl = window.location.href;

      this.setupErrorCapture();
      this.setupUnloadFlush();
      this.flushInterval = setInterval(() => this.flush(), 3000);

      console.log('[Sliples] Recording resumed. Session:', this.sessionId, '(' + sessionName + ')');
    }},

    init: function(options) {{
      this._handleClick = this.handleClick.bind(this);
      this._handleInput = this.handleInput.bind(this);
      this._handleChange = this.handleChange.bind(this);
      this._handleSubmit = this.handleSubmit.bind(this);
      this._handleKeydown = this.handleKeydown.bind(this);
      this._boundSubmit = this._handleSubmit;
      this._handleCommentHotkey = this.handleCommentHotkey.bind(this);
      // Comment hotkey is bound at init (not gated on recording) so it is ready
      // as soon as the recorder is; beginCommentAuth() itself needs a sessionId.
      document.addEventListener('keydown', this._handleCommentHotkey, true);
      // Restore a cached comment token from a previous page of the same session.
      this._restoreCommentToken();
      if (this.commentToken) this.showCommentIcon();

      // Optional embed config: merge into CONFIG and adopt the given session.
      // Called with no arguments (e.g. the bootstrap below) this is a no-op and
      // the auto-init resume/new-session flow runs unchanged.
      if (options && typeof options === 'object') {{
        if (options.endpoint) CONFIG.endpoint = options.endpoint;
        if (options.apiKey) {{ CONFIG.apiKey = options.apiKey; CONFIG.authMode = 'api_key'; }}
        if (options.projectId) CONFIG.projectId = options.projectId;
        if (options.sessionId) this._pendingSessionId = options.sessionId;
      }}
      return this;
    }},
  }}.init();

  // Guard against double-execution (SPA re-renders, duplicate script tags)
  if (window.SliplesRecorder && (window.SliplesRecorder.isRecording || window.SliplesRecorder._starting)) return;
  window.SliplesRecorder = SliplesRecorder;

  // Auto-init: resume existing session or start new one (defer until DOM ready)
  function autoInit() {{
    const STALE_MS = 15 * 60 * 1000; // 15 minutes

    function detectOS() {{
      const ua = navigator.userAgent;
      if (/Windows/.test(ua)) return 'win';
      if (/Mac/.test(ua)) return 'mac';
      if (/Linux/.test(ua)) return 'linux';
      if (/Android/.test(ua)) return 'android';
      if (/iPhone|iPad/.test(ua)) return 'ios';
      return 'other';
    }}
    function detectBrowser() {{
      const ua = navigator.userAgent;
      if (/Edg\\//.test(ua)) return 'edge';
      if (/Chrome\\//.test(ua)) return 'chrome';
      if (/Firefox\\//.test(ua)) return 'firefox';
      if (/Safari\\//.test(ua)) return 'safari';
      return 'other';
    }}
    function timestamp() {{
      const d = new Date();
      return '' + d.getFullYear() + String(d.getMonth()+1).padStart(2,'0') + String(d.getDate()).padStart(2,'0') + String(d.getHours()).padStart(2,'0') + String(d.getMinutes()).padStart(2,'0');
    }}

    let resumed = false;

    // A sessionId passed to init({...}) wins over the auto resume/start: the
    // caller (e.g. the Start Recording modal embed) already created that
    // session, so events must land under it rather than an auto-named one.
    if (SliplesRecorder._pendingSessionId) {{
      const adoptId = SliplesRecorder._pendingSessionId;
      SliplesRecorder._pendingSessionId = null;
      try {{
        localStorage.setItem('_sliples_session_id', adoptId);
        localStorage.setItem('_sliples_session_name', adoptId);
        localStorage.setItem('_sliples_last_event', String(Date.now()));
      }} catch(e) {{}}
      SliplesRecorder.resume(adoptId, adoptId);
      resumed = true;
    }}

    try {{
      const storedId = localStorage.getItem('_sliples_session_id');
      const storedName = localStorage.getItem('_sliples_session_name');
      const lastEvent = parseInt(localStorage.getItem('_sliples_last_event') || '0', 10);
      // "null"/"undefined": stored by older snippets from a refused start.
      const validId = storedId && storedId !== 'null' && storedId !== 'undefined';
      if (validId && storedName && lastEvent) {{
        const gap = Date.now() - lastEvent;
        if (gap < STALE_MS) {{
          SliplesRecorder.resume(storedId, storedName);
          resumed = true;
        }} else {{
          // Gap too long — clear stale session
          localStorage.removeItem('_sliples_session_id');
          localStorage.removeItem('_sliples_session_name');
          localStorage.removeItem('_sliples_last_event');
        }}
      }}
    }} catch(e) {{}}

    if (!resumed) {{
      const name = detectOS() + '-' + detectBrowser() + '-' + timestamp();
      SliplesRecorder.start(name);
    }}
  }}

  if (document.readyState === 'loading') {{
    document.addEventListener('DOMContentLoaded', autoInit);
  }} else {{
    autoInit();
  }}
}})();
"""
    return snippet


# =============================================================================
# AI Diagnosis
# =============================================================================


class DiagnoseRequest(BaseModel):
    """Request for AI diagnosis of a failed step."""
    step_result_id: Optional[UUID] = None  # For playback step
    test_result_id: Optional[UUID] = None  # For test run result


class DiagnoseResponse(BaseModel):
    """Response from AI diagnosis."""
    diagnosis: str
    suggestions: list[str]
    confidence: Optional[float] = None
    raw_response: Optional[dict] = None


@router.post("/recorder/diagnose", response_model=DiagnoseResponse)
async def diagnose_failure(
    request: DiagnoseRequest,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """
    Send failure diagnostics to AI for analysis.

    Supports both playback step results and test run results.
    Collects console logs, DOM snapshot, screenshot, and error message
    and sends to the imperson.agantis.in service for diagnosis.
    """
    import httpx
    from app.config import get_settings
    from app.models import TestResult

    settings = get_settings()

    # Collect diagnostics based on request type
    diagnostics = {
        "error_message": None,
        "console_logs": None,
        "dom_snapshot": None,
        "page_url": None,
        "screenshot_url": None,
        "event_type": None,
        "selector_used": None,
    }

    if request.step_result_id:
        # Playback step result
        step = db.query(PlaybackStepResult).filter(
            PlaybackStepResult.id == request.step_result_id
        ).first()
        if not step:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Step result not found")

        diagnostics["error_message"] = step.error_message
        diagnostics["console_logs"] = step.console_logs
        diagnostics["page_url"] = step.page_url
        diagnostics["screenshot_url"] = step.screenshot_url
        diagnostics["selector_used"] = step.selector_used

        # Get event type from related event
        if step.event:
            diagnostics["event_type"] = step.event.event_type

        # Load DOM snapshot from S3 if available
        if step.dom_snapshot_url:
            try:
                from app.services.s3_service import S3Service
                s3 = S3Service()
                presigned_url = s3.get_presigned_url(step.dom_snapshot_url, expires_in=300)
                async with httpx.AsyncClient() as client:
                    resp = await client.get(presigned_url)
                    if resp.status_code == 200:
                        diagnostics["dom_snapshot"] = resp.text[:50000]  # Limit DOM size
            except Exception as e:
                diagnostics["dom_snapshot"] = f"[Failed to load: {e}]"

    elif request.test_result_id:
        # Test run result
        result = db.query(TestResult).filter(
            TestResult.id == request.test_result_id
        ).first()
        if not result:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test result not found")

        diagnostics["error_message"] = result.error_message
        diagnostics["console_logs"] = result.console_logs
        diagnostics["page_url"] = result.page_url
        diagnostics["screenshot_url"] = result.screenshot_url

        # Load DOM snapshot from S3 if available
        if result.dom_snapshot_url:
            try:
                from app.services.s3_service import S3Service
                s3 = S3Service()
                presigned_url = s3.get_presigned_url(result.dom_snapshot_url, expires_in=300)
                async with httpx.AsyncClient() as client:
                    resp = await client.get(presigned_url)
                    if resp.status_code == 200:
                        diagnostics["dom_snapshot"] = resp.text[:50000]
            except Exception as e:
                diagnostics["dom_snapshot"] = f"[Failed to load: {e}]"
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Must provide either step_result_id or test_result_id"
        )

    # Build prompt for AI
    prompt_parts = ["Diagnose this UI test failure:\n"]

    if diagnostics["error_message"]:
        prompt_parts.append(f"Error: {diagnostics['error_message']}\n")

    if diagnostics["event_type"]:
        prompt_parts.append(f"Action type: {diagnostics['event_type']}\n")

    if diagnostics["selector_used"]:
        prompt_parts.append(f"Selector used: {diagnostics['selector_used']}\n")

    if diagnostics["page_url"]:
        prompt_parts.append(f"Page URL: {diagnostics['page_url']}\n")

    if diagnostics["console_logs"]:
        prompt_parts.append(f"\nBrowser console logs:\n{diagnostics['console_logs'][:5000]}\n")

    if diagnostics["dom_snapshot"]:
        prompt_parts.append(f"\nDOM snapshot (truncated):\n{diagnostics['dom_snapshot'][:10000]}\n")

    prompt_parts.append("\nProvide a diagnosis of why this test failed and suggest fixes.")

    # Call imperson API
    payload = {
        "prompt": "".join(prompt_parts),
        "context": "UI automation test failure diagnosis",
        "max_tokens": 1000,
    }

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                settings.ai_diagnosis_url,
                json=payload,
                headers={"Content-Type": "application/json"},
            )

            if resp.status_code != 200:
                return DiagnoseResponse(
                    diagnosis=f"AI service returned error: {resp.status_code}",
                    suggestions=["Check if the AI service is available", "Try again later"],
                    raw_response={"status": resp.status_code, "body": resp.text[:500]},
                )

            result = resp.json()

            # Parse response - adjust based on actual imperson API response format
            diagnosis = result.get("response") or result.get("text") or result.get("message") or str(result)
            suggestions = result.get("suggestions", [])

            # If no explicit suggestions, try to extract from diagnosis text
            if not suggestions and "suggest" in diagnosis.lower():
                # Simple extraction of numbered items
                import re
                suggestions = re.findall(r'\d+\.\s*([^\n]+)', diagnosis)

            return DiagnoseResponse(
                diagnosis=diagnosis,
                suggestions=suggestions[:5],
                confidence=result.get("confidence"),
                raw_response=result,
            )

    except httpx.TimeoutException:
        return DiagnoseResponse(
            diagnosis="AI service timed out",
            suggestions=["The AI service took too long to respond", "Try again or diagnose manually"],
        )
    except Exception as e:
        return DiagnoseResponse(
            diagnosis=f"Failed to contact AI service: {str(e)}",
            suggestions=["Check network connectivity", "Verify AI service URL in configuration"],
        )


@router.get("/recorder/playback/{playback_id}/results/{step_id}/diagnostics")
async def get_step_diagnostics(
    playback_id: UUID,
    step_id: UUID,
    db: Session = Depends(get_db),
    _auth = Depends(get_api_key_or_user),
):
    """Get detailed diagnostics for a failed playback step."""
    step = db.query(PlaybackStepResult).filter(
        PlaybackStepResult.id == step_id,
        PlaybackStepResult.playback_run_id == playback_id,
    ).first()

    if not step:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Step result not found")

    # Build diagnostics response
    diagnostics = {
        "id": str(step.id),
        "sequence": step.sequence,
        "status": step.status.value,
        "error_message": step.error_message,
        "selector_used": step.selector_used,
        "page_url": step.page_url,
        "screenshot_url": step.screenshot_url,
        "dom_snapshot_url": step.dom_snapshot_url,
        "console_logs": None,
    }

    # Parse console logs JSON if present
    if step.console_logs:
        try:
            diagnostics["console_logs"] = json.loads(step.console_logs)
        except json.JSONDecodeError:
            diagnostics["console_logs"] = step.console_logs

    return diagnostics


@public_router.options("/recorder/sessions")
@public_router.options("/recorder/sessions/{session_id}/events")
@public_router.options("/recorder/sessions/{session_id}/stop")
@public_router.options("/recorder/snippet.js")
@router.options("/recorder/sessions/{session_id}")
@router.options("/recorder/sessions/{session_id}/events/{event_id}")
async def options_recorder_endpoints(response: Response = None):
    """
    Handle CORS preflight requests for all recorder endpoints.

    This allows browsers to make cross-origin requests to recorder endpoints.
    """
    if response:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key"
        response.headers["Access-Control-Max-Age"] = "86400"
    return {"status": "ok"}
