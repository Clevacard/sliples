"""Platform-wide runtime settings, editable from the admin UI."""

from datetime import datetime

from sqlalchemy import Column, String, DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID

from app.database import Base


class SystemSetting(Base):
    """One key/value setting shared by every backend pod (admin and ingest).

    Kept in the database rather than in env vars so admins can change it from
    the UI without a redeploy and both deployments see the same value.
    """

    __tablename__ = "system_settings"

    key = Column(String(100), primary_key=True)
    value = Column(JSONB, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    updated_by_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
