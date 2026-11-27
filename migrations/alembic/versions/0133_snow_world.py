"""Community winter station and permanent account entitlement.

Revision ID: 0133
Revises: 0132
"""

import sqlalchemy as sa
from alembic import op

revision = '0133'
down_revision = '0132'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'snow_event_world',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        'snow_event_entitlements',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('event', sa.String(32), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        'snow_event_audit',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('admin_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    raise RuntimeError(
        'Permanent entitlements and audit cannot be dropped automatically. Roll back application images, preserve event data.'
    )
