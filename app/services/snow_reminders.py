"""December 20:00 Moscow reminders, run by the existing winter worker.

Reserve before sending. Telegram has no idempotency key: retrying an ambiguous
timeout could deliver twice, so every external call is single-shot. A crash after
reservation can lose a message but never produces a restart broadcast.
"""

import asyncio
import logging

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from sqlalchemy import exists, select, text

from app.config import settings
from app.database.models import SnowEventParticipant, User
from app.database.snow_event_models import SnowEventReminder
from app.services.snow_event import MSK, clock, config_row, phase, real_subscriptions
from app.services.snow_mosaics import attempts_used
from app.services.snow_reminder_texts import MESSAGES
from app.utils.miniapp_buttons import build_cabinet_url


logger = logging.getLogger(__name__)


def reminder_day(now):
    local = now.astimezone(MSK)
    # Dispatch from 20:00; one-hour recovery window for restarts/rate limits.
    return local.date().isoformat() if local.year == 2026 and local.month == 12 and local.hour == 20 else None


async def eligible(db, user, now, day):
    if user.status != 'active' or not user.telegram_id or not settings.is_notifications_enabled():
        return False
    if not (user.notification_settings or {}).get('snow_game_reminders_enabled', True):
        return False
    config = await config_row(db)
    if phase(now, config.data) != 'active':
        return False
    player = await db.get(SnowEventParticipant, user.id)
    today = (player.data if player else {}).get('mosaics', {}).get('days', {}).get(day, {})
    if attempts_used(today):
        return False
    subscriptions, _ = await real_subscriptions(db, user, now)
    return bool(subscriptions)


async def run_pass(session_factory, bot):
    if not reminder_day(clock()):
        return
    # One dispatcher across API processes also keeps this job's send rate bounded.
    # The transaction lock is released by the database on cancellation/crash.
    async with session_factory() as leader:
        if leader.bind.dialect.name == 'postgresql':
            if not await leader.scalar(text('SELECT pg_try_advisory_xact_lock(20261201, 20)')):
                return
        await dispatch(session_factory, bot, leader)


async def dispatch(session_factory, bot, leader):
    day = reminder_day(clock())
    url = build_cabinet_url('snow-event?tab=play')
    if not day or not url:
        return
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text='🎮 Сыграть и заработать снежинки', web_app=WebAppInfo(url=url)),
            ]
        ]
    )
    after = 0
    while reminder_day(clock()) == day:
        async with session_factory() as db:
            ids = list(
                await db.scalars(
                    select(User.id)
                    .where(
                        User.id > after,
                        User.telegram_id.is_not(None),
                        User.status == 'active',
                        ~exists().where(SnowEventReminder.user_id == User.id, SnowEventReminder.day == day),
                    )
                    .order_by(User.id)
                    .limit(100)
                )
            )
        if not ids:
            return
        for user_id in ids:
            await leader.execute(text('SELECT 1'))
            after = user_id
            if reminder_day(clock()) != day:
                return
            async with session_factory() as db:
                reservation = f'snow-game:{day}:{user_id}'
                try:
                    if await db.get(SnowEventReminder, reservation):
                        continue
                    user = await db.get(User, user_id)
                    if not user or not await eligible(db, user, clock(), day):
                        continue
                    if db.bind.dialect.name == 'postgresql':
                        from sqlalchemy.dialects.postgresql import insert
                    else:
                        from sqlalchemy.dialects.sqlite import insert
                    won = await db.scalar(
                        insert(SnowEventReminder)
                        .values(
                            id=reservation,
                            user_id=user_id,
                            day=day,
                            status='reserved',
                        )
                        .on_conflict_do_nothing()
                        .returning(SnowEventReminder.id)
                    )
                    await db.commit()
                    if not won:
                        continue
                    db.expire_all()
                    user = await db.get(User, user_id)
                    if not user or reminder_day(clock()) != day or not await eligible(db, user, clock(), day):
                        outcome = 'skipped'
                    else:
                        outcome = 'failed'
                        try:
                            await asyncio.wait_for(
                                bot.send_message(
                                    user.telegram_id, MESSAGES[int(day[-2:])], reply_markup=markup, parse_mode=None
                                ),
                                timeout=20,
                            )
                            outcome = 'sent'
                        except TelegramForbiddenError:
                            outcome = 'blocked'
                            logger.info('Winter reminder bot blocked; user=%s', user_id)
                        except TelegramRetryAfter as exc:
                            logger.warning('Winter reminder rate limited; user=%s', user_id)
                            await asyncio.sleep(max(exc.retry_after, 1))
                        except Exception as exc:
                            logger.warning('Winter reminder failed; user=%s error=%s', user_id, type(exc).__name__)
                    row = await db.get(SnowEventReminder, reservation)
                    row.status = outcome
                    await db.commit()
                except Exception:
                    await db.rollback()
                    logger.exception('Winter reminder candidate failed; user=%s', user_id)
            await asyncio.sleep(0.08)
