"""Additive, isolated storage for the 2026 winter event.

Progress is a bounded JSON document (31 days, four weeks, limited receipts).
Every write uses an optimistic version check in the same transaction as rewards.
Preview documents live in a different table and never reference a participant.
"""

from sqlalchemy import JSON, Boolean, Column, ForeignKey, Integer, String

from app.database.models import Base


class SnowEventConfig(Base):
    __tablename__ = 'snow_event_config'
    id = Column(Integer, primary_key=True)
    version = Column(Integer, nullable=False, default=0)
    data = Column(JSON, nullable=False)


class SnowEventParticipant(Base):
    __tablename__ = 'snow_event_participants'
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    version = Column(Integer, nullable=False, default=0)
    earned = Column(Integer, nullable=False, default=0)
    data = Column(JSON, nullable=False)


class SnowEventPreview(Base):
    __tablename__ = 'snow_event_previews'
    id = Column(String(36), primary_key=True)
    owner_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True, unique=True)
    version = Column(Integer, nullable=False, default=0)
    data = Column(JSON, nullable=False)


class SnowEventDelivery(Base):
    """Durable retry of an absolute panel sync; never reapplies a reward."""

    __tablename__ = 'snow_event_deliveries'
    id = Column(String(36), primary_key=True)
    subscription_id = Column(Integer, ForeignKey('subscriptions.id', ondelete='CASCADE'), nullable=False)
    delivered = Column(Boolean, nullable=False, default=False, index=True)
