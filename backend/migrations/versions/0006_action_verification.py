"""post-action verification: independent health check of executed recovery actions

Revision ID: 0006
Revises: 0005
"""
from alembic import op
import sqlalchemy as sa


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'action_verification',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('action_id', sa.Uuid(), sa.ForeignKey('action_proposal.id'), nullable=False),
        sa.Column('status', sa.Enum('running', 'completed', native_enum=False, length=32), nullable=False),
        sa.Column('outcome', sa.Enum('recovered', 'partially_recovered', 'unresolved', 'inconclusive',
                                     native_enum=False, length=32), nullable=True),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('config', sa.JSON(), nullable=False),
        sa.Column('baseline', sa.JSON(), nullable=False),
        sa.Column('scope_services', sa.JSON(), nullable=False),
        sa.Column('attempts', sa.JSON(), nullable=False),
        sa.Column('next_step', sa.JSON(), nullable=True),
        sa.Column('healthy_streak', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('regressed', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('deadline_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('next_poll_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_action_verification_action_id', 'action_verification', ['action_id'], unique=True)


def downgrade() -> None:
    op.drop_index('ix_action_verification_action_id', table_name='action_verification')
    op.drop_table('action_verification')
