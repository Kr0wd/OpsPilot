"""durable investigation runs: lease, attempts, idempotency key, one active run per incident

Revision ID: 0004
Revises: 0003
"""
from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None

ACTIVE = sa.text("status IN ('pending', 'running')")


def upgrade() -> None:
    op.add_column('investigation', sa.Column('idempotency_key', sa.String(length=128), nullable=True))
    op.add_column('investigation', sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('investigation', sa.Column('claimed_by', sa.String(length=100), nullable=True))
    op.add_column('investigation', sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('investigation', sa.Column('available_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('investigation', sa.Column('window_start', sa.DateTime(timezone=True), nullable=True))
    op.add_column('investigation', sa.Column('error', sa.Text(), nullable=True))
    op.add_column('action_proposal', sa.Column('executing_since', sa.DateTime(timezone=True), nullable=True))
    # Rows from before this migration that never finished (inline runs have no lease) cannot be resumed: close
    # them so the one-active-run index can be created, and say why.
    op.execute(
        "UPDATE investigation SET status = 'failed', completed_at = CURRENT_TIMESTAMP, "
        "summary = 'Abandoned before durable runs existed' WHERE status IN ('pending', 'running')"
    )
    op.create_index('uq_investigation_incident_key', 'investigation', ['incident_id', 'idempotency_key'], unique=True)
    op.create_index(
        'uq_investigation_one_active', 'investigation', ['incident_id'], unique=True,
        postgresql_where=ACTIVE, sqlite_where=ACTIVE,
    )


def downgrade() -> None:
    op.drop_index('uq_investigation_one_active', table_name='investigation')
    op.drop_index('uq_investigation_incident_key', table_name='investigation')
    op.drop_column('action_proposal', 'executing_since')
    for col in ('error', 'window_start', 'available_at', 'lease_expires_at', 'claimed_by', 'attempts', 'idempotency_key'):
        op.drop_column('investigation', col)
