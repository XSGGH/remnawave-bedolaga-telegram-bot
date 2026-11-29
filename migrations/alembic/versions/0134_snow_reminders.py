"""Durable winter game reminder reservations."""

import sqlalchemy as sa
from alembic import op

revision = '0134'
down_revision = '0133'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'snow_event_reminders',
        sa.Column('id', sa.String(80), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('day', sa.String(10), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        if_not_exists=True,
    )
    op.create_index('ix_snow_event_reminders_user_id', 'snow_event_reminders', ['user_id'], if_not_exists=True)


def downgrade():
    op.drop_table('snow_event_reminders')
