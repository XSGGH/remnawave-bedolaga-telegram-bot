"""Atomic local grants and a durable, idempotent absolute-state panel sync."""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.database.models import SnowEventDelivery


logger = logging.getLogger(__name__)
_worker = None
_reminder_worker = None


async def grant_reward(db, user_id, subscription_id, reward, receipt_id, now):
    from app.database.crud.subscription import reconcile_tariff_traffic_limit
    from app.database.models import Subscription, TrafficPurchase
    from app.services.grace_access_echo import undo_grace_overlay_echo
    from app.services.panel_sync.liveness import is_subscription_live
    from app.services.snow_event import deny

    sub = (
        await db.execute(
            select(Subscription)
            .options(selectinload(Subscription.tariff))
            .where(Subscription.id == subscription_id, Subscription.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if not sub or not is_subscription_live(None, sub, now=now) or sub.is_daily_paused:
        deny('subscription_required', 'Подписка уже закончилась. Обновите страницу.', 403)
    await undo_grace_overlay_echo(db, sub)
    if not is_subscription_live(None, sub, now=now):
        deny('subscription_required', 'Льготный доступ не является действующей подпиской.', 403)
    if reward['kind'] in ('days', 'hours'):
        sub.end_date += (
            timedelta(hours=reward['value']) if reward['kind'] == 'hours' else timedelta(days=reward['value'])
        )
        if sub.is_daily_tariff:
            deny(
                'unsupported_time',
                'Подарочное время рассчитано на тариф с оплатой периода. Обмен не выполнен; снежинки сохранены.',
            )
        await reconcile_tariff_traffic_limit(db, sub)
    else:
        if sub.traffic_limit_gb <= 0 or not sub.tariff or sub.tariff.traffic_limit_gb <= 0:
            deny('unsupported_traffic', 'Бонусный трафик доступен для тарифа с лимитом на специальные серверы.')
        # Same purchase model, 30-day lifetime and tariff reconciliation as
        # add_subscription_traffic; that legacy helper commits internally and
        # therefore cannot be used inside an atomic snowflake redemption.
        expires = now + timedelta(days=30)
        db.add(TrafficPurchase(subscription_id=sub.id, traffic_gb=reward['value'], expires_at=expires))
        sub.add_traffic(reward['value'])
        sub.purchased_traffic_gb = (sub.purchased_traffic_gb or 0) + reward['value']
        sub.traffic_reset_at = min(sub.traffic_reset_at, expires) if sub.traffic_reset_at else expires
        await db.flush()
        await reconcile_tariff_traffic_limit(db, sub)
    sub.updated_at = datetime.now(UTC)
    db.add(SnowEventDelivery(id=receipt_id, subscription_id=sub.id, delivered=False))
    # No commit or external call here: caller commits grant + debit + receipt.
    await db.flush()


async def deliver_pending(session_factory):
    from app.database.models import Subscription
    from app.services.subscription_service import SubscriptionService

    async with session_factory() as db:
        ids = list(
            (
                await db.scalars(select(SnowEventDelivery.id).where(SnowEventDelivery.delivered.is_(False)).limit(50))
            ).all()
        )
    for delivery_id in ids:
        async with session_factory() as db:
            delivery = (
                await db.execute(
                    select(SnowEventDelivery)
                    .where(SnowEventDelivery.id == delivery_id, SnowEventDelivery.delivered.is_(False))
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if not delivery:
                continue
            try:
                sub = (
                    await db.execute(
                        select(Subscription).where(Subscription.id == delivery.subscription_id).with_for_update()
                    )
                ).scalar_one()
                # Absolute sync is safe to repeat after a crash. This never
                # extends a subscription or increments traffic a second time.
                result = await SubscriptionService().update_remnawave_user(db, sub)
                if result is not None:
                    delivery.delivered = True
                    await db.commit()
            except Exception:
                await db.rollback()
                logger.exception('Winter reward panel sync will be retried', extra={'delivery_id': delivery_id})


async def _run():
    from app.database.database import AsyncSessionLocal

    while True:
        try:
            await deliver_pending(AsyncSessionLocal)
        except Exception:
            logger.exception('Winter delivery worker iteration failed')
        await asyncio.sleep(30)


async def _run_reminders():
    from app.database.database import AsyncSessionLocal
    from app.services.snow_reminders import run_pass
    from app.services.monitoring_service import monitoring_service

    while True:
        try:
            if monitoring_service.bot:
                await run_pass(AsyncSessionLocal, monitoring_service.bot)
        except Exception:
            logger.exception('Winter reminder iteration failed')
        await asyncio.sleep(30)


async def start_worker():
    global _worker, _reminder_worker
    _worker = asyncio.create_task(_run(), name='snow-event-delivery')
    _reminder_worker = asyncio.create_task(_run_reminders(), name='snow-game-reminders')


async def stop_worker():
    for task in (_worker, _reminder_worker):
        if task:
            task.cancel()
    for task in (_worker, _reminder_worker):
        if task:
            with suppress(asyncio.CancelledError):
                await task
