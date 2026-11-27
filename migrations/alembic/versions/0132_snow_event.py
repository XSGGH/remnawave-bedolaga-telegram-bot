"""Isolated winter event and admin previews.

Revision ID: 0132
Revises: 0131
"""

import sqlalchemy as sa
from alembic import op

revision = '0132'
down_revision = '0131'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'snow_event_config',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        'snow_event_participants',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('earned', sa.Integer(), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        'snow_event_previews',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('owner_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False),
        if_not_exists=True,
    )
    op.create_index(
        'ix_snow_event_previews_owner_id', 'snow_event_previews', ['owner_id'], unique=True, if_not_exists=True
    )
    op.create_table(
        'snow_event_deliveries',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column(
            'subscription_id', sa.Integer(), sa.ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False
        ),
        sa.Column('delivered', sa.Boolean(), nullable=False),
        if_not_exists=True,
    )
    op.create_index('ix_snow_event_deliveries_delivered', 'snow_event_deliveries', ['delivered'], if_not_exists=True)


def downgrade():
    for table in ('snow_event_deliveries', 'snow_event_previews', 'snow_event_participants', 'snow_event_config'):
        op.drop_table(table)
