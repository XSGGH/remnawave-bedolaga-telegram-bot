"""Server-authoritative winter event. No client dates, scores or award amounts.

The same state machine handles real participation and isolated preview documents.
Only the real purchase adapter can touch subscriptions. CAS writes make duplicate
claims and concurrent redemptions safe across processes, including SQLite.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database.models import SnowEventConfig, SnowEventParticipant, SnowEventPreview


MSK = ZoneInfo('Europe/Moscow')
EVENT = 'snow-2026'
START = '2026-12-01T00:00:00+03:00'
SHOP = '2027-01-01T00:00:00+03:00'
END = '2027-01-08T00:00:00+03:00'
from app.services import snow_games, snow_world
from app.services.snow_world_actions import WorldActions


REWARDS = snow_world.SHOP_REWARDS


def clock():
    return datetime.now(UTC)


def default_config():
    return {
        'starts_at': START,
        'shop_at': SHOP,
        'ends_at': END,
        'version': 2,
        'goal': snow_world.GOAL,
        'rewards': copy.deepcopy(REWARDS),
    }


def empty_progress():
    return {'balance': 0, 'earned': 0, 'days': {}, 'weeks': [], 'receipts': [], 'attempt': None, 'cosmetics': []}


def phase(now, config):
    if now < datetime.fromisoformat(config['starts_at']):
        return 'upcoming'
    if now < datetime.fromisoformat(config['shop_at']):
        return 'active'
    return 'shop_only' if now < datetime.fromisoformat(config['ends_at']) else 'finished'


def deny(code, message, status=409):
    raise HTTPException(status, detail={'code': code, 'message': message})


async def insert_once(db, model, values):
    if db.bind.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    await db.execute(insert(model).values(**values).on_conflict_do_nothing())


async def config_row(db):
    existing = await db.get(SnowEventConfig, 1)
    if existing:
        return existing
    await insert_once(db, SnowEventConfig, {'id': 1, 'version': 0, 'data': default_config()})
    return (await db.execute(select(SnowEventConfig).where(SnowEventConfig.id == 1))).scalar_one()


async def real_subscriptions(db, user, now):
    from app.database.models import Subscription
    from app.services.grace_access_echo import _plan
    from app.services.panel_sync.liveness import is_subscription_live

    rows = (
        (
            await db.execute(
                select(Subscription)
                .options(selectinload(Subscription.tariff))
                .where(Subscription.user_id == user.id)
                .order_by(Subscription.id)
            )
        )
        .scalars()
        .all()
    )
    active = []
    for sub in rows:
        if not is_subscription_live(user, sub, now=now) or sub.is_daily_paused:
            continue
        # Read-only repair plan: an imported grace overlay must not count as a renewal.
        repair = await _plan(db, sub)
        if repair and repair.end_at and repair.end_at <= now:
            continue
        active.append(
            {
                'id': sub.id,
                'name': sub.tariff.name if sub.tariff else f'Подписка №{sub.id}',
                'daily': bool(sub.is_daily_tariff),
                'traffic': bool(sub.traffic_limit_gb > 0 and sub.tariff and sub.tariff.traffic_limit_gb > 0),
            }
        )
    return active, bool(rows)


class SnowContext(WorldActions):
    def __init__(self, db, row, config, now, subscription, subscriptions, preview=False):
        self.db, self.row, self.config, self.now = db, row, config, now
        self.subscription, self.subscriptions, self.preview = subscription, subscriptions, preview
        self.data = copy.deepcopy(row.data)
        self.progress = self.data['progress'] if preview else self.data
        self.current_phase = phase(now, config)
        self.day = now.astimezone(MSK).date().isoformat()

    def require_access(self, games=False):
        if self.subscription not in ('active', 'renewed'):
            deny('subscription_required', 'Для участия нужна действующая подписка.', 403)
        allowed = ('active',) if games else ('active', 'shop_only')
        if self.current_phase not in allowed:
            deny('event_closed', 'Это действие недоступно в текущий период события.', 403)

    async def save(self, *, save_world=True):
        row, model = self.row, type(self.row)
        values = {'data': self.data, 'version': row.version + 1}
        if not self.preview:
            values['earned'] = self.progress['earned']
        key = model.id == row.id if self.preview else model.user_id == row.user_id
        result = await self.db.execute(
            update(model)
            .where(key, model.version == row.version)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            await self.db.rollback()
            deny('concurrent_change', 'Данные уже обновились. Повторите действие.')
        if not self.preview and save_world:
            from app.database.models import SnowEventWorld

            result = await self.db.execute(
                update(SnowEventWorld)
                .where(SnowEventWorld.id == 1, SnowEventWorld.version == self.world_row.version)
                .values(data=self.world, version=self.world_row.version + 1)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await self.db.rollback()
                deny('concurrent_change', 'Общий прогресс обновился. Повторите действие.')
        await self.db.commit()

    async def state(self, *, sessions=False):
        progress = {k: copy.deepcopy(v) for k, v in self.progress.items() if k not in ('attempt', 'mosaics')}
        if not self.preview:
            from app.database.models import SnowEventDelivery

            pending = [r['id'] for r in progress['receipts'] if r.get('status') == 'sync_pending']
            if pending:
                delivered = set(
                    (
                        await self.db.scalars(
                            select(SnowEventDelivery.id).where(
                                SnowEventDelivery.id.in_(pending), SnowEventDelivery.delivered.is_(True)
                            )
                        )
                    ).all()
                )
                for receipt in progress['receipts']:
                    if receipt['id'] in delivered:
                        receipt['status'] = 'granted'
        total = (
            self.world['total']
            if self.preview
            else (await self.db.scalar(select(func.coalesce(func.sum(SnowEventParticipant.earned), 0))))
        )
        return {
            'event': EVENT,
            'server_now': self.now.isoformat(),
            'phase': self.current_phase,
            'starts_at': self.config['starts_at'],
            'shop_at': self.config['shop_at'],
            'ends_at': self.config['ends_at'],
            'subscription': self.subscription,
            'subscriptions': self.subscriptions,
            'progress': progress,
            'today': self.day,
            'global_earned': total,
            'goal': snow_world.GOAL,
            'rewards': self.config['rewards'],
            'preview': self.preview,
            'preview_id': self.row.id if self.preview else None,
            'preview_revision': self.data.get('scenario_revision') if self.preview else None,
            'preview_planet': self.data.get('planet') if self.preview else None,
            **await self.world_state(),
            'mosaics': __import__('app.services.snow_mosaic_context', fromlist=['state']).state(self, sessions=sessions),
        }

    async def checkin(self):
        self.require_access(games=True)
        day = self.progress['days'].setdefault(self.day, {})
        if not day.get('checkin'):
            day['checkin'] = True
            self.credit(5)
        await self.save()

    async def start_game(self):
        self.require_access(games=True)
        if self.progress['days'].get(self.day, {}).get('game'):
            deny('already_played', 'Сегодняшняя игра уже выполнена.')
        attempt = self.progress.get('attempt')
        if attempt and clock().timestamp() - attempt['started'] < 30:
            deny('attempt_active', 'Предыдущая попытка ещё идёт. Повторите через полминуты.')
        self.progress['attempt'] = snow_games.create(self.day, clock().timestamp())
        await self.save()
        return snow_games.public(self.progress['attempt'])

    async def hit(self, attempt_id, target_id, slot=''):
        self.require_access(games=True)
        attempt = self.progress.get('attempt')
        if not attempt or attempt['id'] != attempt_id or attempt['day'] != self.day:
            deny('invalid_attempt', 'Игра устарела. Начните заново.')
        elapsed = clock().timestamp() - attempt['started']
        if elapsed > 120:
            deny('expired_attempt', 'Время попытки истекло. Попробуйте ещё раз.')
        result = snow_games.move(attempt, target_id, elapsed, slot)
        await self.save()
        return result

    async def finish_game(self, attempt_id):
        self.require_access(games=True)
        day = self.progress['days'].setdefault(self.day, {})
        if day.get('game'):
            return 0
        attempt = self.progress.get('attempt')
        if not attempt or attempt['id'] != attempt_id or attempt['day'] != self.day:
            deny('invalid_attempt', 'Игра устарела. Начните заново.')
        elapsed = clock().timestamp() - attempt['started']
        if elapsed > 120:
            deny('expired_attempt', 'Попытка устарела — сегодняшняя награда ещё доступна.')
        if elapsed < (20 if attempt['kind'] == 'catch' else 15) or not snow_games.complete(attempt):
            deny('incomplete_game', 'Завершите задание и дождитесь конца раунда.')
        day['game'] = True
        day['game_kind'] = attempt['kind']
        day['completed_at'] = self.now.isoformat()
        self.progress['attempt'] = None
        amount = snow_world.GAME
        week = (int(self.day[-2:]) - 1) // 7
        if week < 4 and week not in self.progress['weeks']:
            count = sum(
                bool(self.progress['days'].get(f'2026-12-{n:02}', {}).get('game'))
                for n in range(week * 7 + 1, week * 7 + 8)
            )
            if count >= 5:
                self.progress['weeks'].append(week)
                amount += snow_world.WEEK
        self.credit(amount)
        await self.unlock_quazar()
        await self.save()
        return amount

    async def purchase(self, reward_id, request_id, subscription_id=None, option=''):
        return await self.claim_bundle(reward_id, request_id, subscription_id, option)


async def context(db: AsyncSession, user, preview_id=None, *, create=True):
    config = copy.deepcopy((await config_row(db)).data)
    if preview_id:
        row = await db.get(SnowEventPreview, preview_id)
        if not row or row.owner_id != user.id:
            deny('preview_not_found', 'Тестовая сессия не найдена.', 404)
        now = datetime.fromisoformat(row.data['date'])
        tariff = row.data.get('tariff', 'hyperdrive')
        subscriptions = [
            {
                'id': 0,
                'name': {'orbita': 'Орбита', 'hyperdrive': 'Гипердрайв'}[tariff],
                'daily': False,
                'traffic': tariff == 'hyperdrive',
            }
        ]
        ctx = SnowContext(db, row, config, now, row.data['subscription'], subscriptions, True)
        ctx.display_name = getattr(user, 'first_name', '') or ''
        ctx.world = ctx.data.setdefault('world', snow_world.world_empty(ctx.data.get('global', 0)))
        return ctx
    now = clock()
    row = await db.get(SnowEventParticipant, user.id)
    if row is None and create:
        await insert_once(
            db, SnowEventParticipant, {'user_id': user.id, 'version': 0, 'earned': 0, 'data': empty_progress()}
        )
        row = await db.get(SnowEventParticipant, user.id)
    if row is None:
        row = SnowEventParticipant(user_id=user.id, version=0, earned=0, data=empty_progress())
    subscriptions, existed = await real_subscriptions(db, user, now)
    ctx = SnowContext(
        db, row, config, now, 'active' if subscriptions else 'expired' if existed else 'none', subscriptions
    )
    from app.database.models import SnowEventWorld

    await insert_once(db, SnowEventWorld, {'id': 1, 'version': 0, 'data': snow_world.world_empty()})
    statement = select(SnowEventWorld).where(SnowEventWorld.id == 1)
    if create:
        statement = statement.with_for_update()
    ctx.display_name = getattr(user, 'first_name', '') or ''
    ctx.world_row = (await db.execute(statement)).scalar_one()
    ctx.world = copy.deepcopy(ctx.world_row.data)
    return ctx
