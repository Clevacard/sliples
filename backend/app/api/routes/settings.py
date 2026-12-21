"""Settings API routes."""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import get_settings, Settings
from app.core.security import get_current_active_user, get_current_admin_user
from app.database import get_db
from app.models import User
from app.services import system_settings

router = APIRouter(prefix="/settings", tags=["Settings"])


class EmailConfig(BaseModel):
    """Email configuration (read-only view)."""
    configured: bool
    host: str | None
    port: int | None
    from_address: str | None
    tls_enabled: bool


class StorageConfig(BaseModel):
    """Storage configuration (read-only view)."""
    configured: bool
    endpoint: str | None
    bucket: str | None
    access_key: str | None  # Masked
    region: str | None


class RetentionConfig(BaseModel):
    """Data retention configuration."""
    default_days: int
    cleanup_schedule: str
    last_cleanup: str | None


class SystemConfig(BaseModel):
    """System configuration response."""
    email: EmailConfig
    storage: StorageConfig
    retention: RetentionConfig


def mask_value(value: str | None, show_chars: int = 4) -> str | None:
    """Mask a sensitive value, showing only first/last few characters."""
    if not value:
        return None
    if len(value) <= show_chars * 2:
        return "*" * len(value)
    return value[:show_chars] + "*" * 8 + value[-show_chars:]


@router.get("/system", response_model=SystemConfig)
async def get_system_config(
    settings: Settings = Depends(get_settings),
) -> SystemConfig:
    """Get system configuration (read-only, for display in Settings UI)."""

    # Email config
    email_configured = bool(settings.smtp_host and settings.smtp_host != "smtp.example.com")
    email = EmailConfig(
        configured=email_configured,
        host=settings.smtp_host if email_configured else None,
        port=settings.smtp_port if email_configured else None,
        from_address=settings.email_from if email_configured else None,
        tls_enabled=settings.smtp_port == 587 or settings.smtp_port == 465,
    )

    # Storage config
    storage_configured = bool(settings.s3_endpoint and settings.s3_bucket)
    storage = StorageConfig(
        configured=storage_configured,
        endpoint=settings.s3_endpoint if storage_configured else None,
        bucket=settings.s3_bucket if storage_configured else None,
        access_key=mask_value(settings.s3_access_key) if storage_configured else None,
        region="us-east-1",  # Default, could be made configurable
    )

    # Retention config
    retention = RetentionConfig(
        default_days=settings.retention_days,
        cleanup_schedule="Daily at midnight",
        last_cleanup=None,  # Would be populated from a tracking table
    )

    return SystemConfig(
        email=email,
        storage=storage,
        retention=retention,
    )


# =============================================================================
# UI log ingestion (global kill switch for recorder events)
# =============================================================================


class IngestionStatus(BaseModel):
    """Whether recorder snippets' UI events are being stored."""
    accept_ui_logs: bool
    updated_at: datetime | None = None
    updated_by: str | None = None


class IngestionUpdate(BaseModel):
    accept_ui_logs: bool


def _ingestion_status(db: Session) -> IngestionStatus:
    row = system_settings.get_setting_row(db, system_settings.ACCEPT_UI_LOGS)
    if row is None:
        return IngestionStatus(accept_ui_logs=system_settings.DEFAULTS[system_settings.ACCEPT_UI_LOGS])
    updated_by = None
    if row.updated_by_id:
        user = db.get(User, row.updated_by_id)
        updated_by = (user.name or user.email) if user else None
    return IngestionStatus(accept_ui_logs=bool(row.value), updated_at=row.updated_at, updated_by=updated_by)


@router.get("/ingestion", response_model=IngestionStatus)
async def get_ingestion(
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_active_user),
) -> IngestionStatus:
    """Current state of UI log ingestion."""
    return _ingestion_status(db)


@router.put("/ingestion", response_model=IngestionStatus)
async def update_ingestion(
    body: IngestionUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin_user),
) -> IngestionStatus:
    """Open or close UI log ingestion (admin only).

    Closed: POST /recorder/sessions/{id}/events discards batches and answers
    200 with accepted=false. Every backend pod picks the change up within
    system_settings.CACHE_TTL_SECONDS.
    """
    system_settings.set_setting(db, system_settings.ACCEPT_UI_LOGS, body.accept_ui_logs, admin.id)
    return _ingestion_status(db)
