"""Add system_settings table (runtime platform flags, e.g. accept UI logs)

Revision ID: 018_system_settings
Revises: 017_recording_comments
Create Date: 2026-12-21
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID


revision = '018_system_settings'
down_revision = '017_recording_comments'
branch_labels = None
depends_on = None


def upgrade():
    # No rows are seeded: a missing key means "use the code default"
    # (accept_ui_logs defaults to true, so ingestion stays open).
    op.create_table(
        'system_settings',
        sa.Column('key', sa.String(100), primary_key=True),
        sa.Column('value', JSONB, nullable=False),
        sa.Column('updated_at', sa.DateTime, nullable=False),
        sa.Column('updated_by_id', UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
    )


def downgrade():
    op.drop_table('system_settings')
