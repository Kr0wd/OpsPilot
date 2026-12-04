"""incident-scoped evidence: the incident's telemetry tag, and the investigation's structured gaps

Revision ID: 0005
Revises: 0004
"""
from alembic import op
import sqlalchemy as sa


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('incident', sa.Column('telemetry_ref', sa.String(length=128), nullable=True))
    op.add_column('investigation', sa.Column('gaps', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('investigation', 'gaps')
    op.drop_column('incident', 'telemetry_ref')
