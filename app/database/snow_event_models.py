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


class SnowEventReminder(Base):
    """A durable at-most-once send reservation, including uncertain outcomes."""
    __tablename__ = 'snow_event_reminders'
    id = Column(String(80), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    day = Column(String(10), nullable=False)
    status = Column(String(20), nullable=False, default='reserved')


class SnowEventWorld(Base):
    __tablename__ = 'snow_event_world'
    id = Column(Integer, primary_key=True)
    version = Column(Integer, nullable=False, default=0)
    data = Column(JSON, nullable=False)


class SnowEventEntitlement(Base):
    """Permanent account privilege; never changes the active subscription."""

    __tablename__ = 'snow_event_entitlements'
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    event = Column(String(32), nullable=False, default='snow-2026')
    data = Column(JSON, nullable=False)


class SnowEventAudit(Base):
    __tablename__ = 'snow_event_audit'
    id = Column(String(36), primary_key=True)
    admin_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    data = Column(JSON, nullable=False)


# A final database-session guard also protects legacy checkout paths that do not
# use the cabinet catalogue. Unlocking a right alone never invokes this hook.
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session


@event.listens_for(Session, 'before_flush')
def protect_exclusive_tariff(session, _flush_context, _instances):
    from datetime import datetime

    from app.database.models import Subscription, Tariff
    from app.services.snow_world import QUAZAR_RELEASE, QUAZAR_TAG

    for item in list(session.new) + list(session.dirty):
        if isinstance(item, Tariff):
            previous = inspect(item).attrs.panel_tag.history.deleted
            if item.panel_tag == QUAZAR_TAG or QUAZAR_TAG in previous:
                item.panel_tag = QUAZAR_TAG
                item.is_active = False
                item.is_trial_available = False
                item.show_in_gift = False
                item.period_prices = {'30': 18000}
                item.device_limit = 5
                item.traffic_limit_gb = 250
        if not isinstance(item, Subscription) or not item.tariff_id:
            continue
        if item not in session.new and not inspect(item).attrs.tariff_id.history.has_changes():
            continue
        marker = (
            session.connection()
            .execute(select(Tariff.panel_tag).where(Tariff.id == item.tariff_id))
            .scalar_one_or_none()
        )
        if marker != QUAZAR_TAG:
            continue
        from app.services.snow_event import clock

        owned = (
            session.connection()
            .execute(select(SnowEventEntitlement.user_id).where(SnowEventEntitlement.user_id == item.user_id))
            .scalar_one_or_none()
        )
        if owned is None or clock() < datetime.fromisoformat(QUAZAR_RELEASE):
            raise ValueError('Квазар доступен только заслужившему его аккаунту с 31 декабря')
