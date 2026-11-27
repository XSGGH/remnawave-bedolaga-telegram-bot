"""Server-authoritative winter event. No client dates, scores or award amounts.

The same state machine handles real participation and isolated preview documents.
Only the real purchase adapter can touch subscriptions. CAS writes make duplicate
claims and concurrent redemptions safe across processes, including SQLite.
"""

from __future__ import annotations

import copy
import secrets
from datetime import UTC, datetime
from uuid import uuid4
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
REWARDS = [
    {
        'id': 'badge',
        'name': 'Снежный первопроходец',
        'description': 'Памятный значок в вашем профиле',
        'cost': 30,
        'kind': 'badge',
        'value': 1,
    },
    {
        'id': 'decoration',
        'name': 'Зимняя орбита',
        'description': 'Праздничное оформление профиля',
        'cost': 75,
        'kind': 'decoration',
        'value': 1,
    },
    {
        'id': 'traffic',
        'name': '+5 ГБ',
        'description': 'На специальные серверы · на 30 дней',
        'cost': 90,
        'kind': 'traffic',
        'value': 5,
    },
    {
        'id': 'day',
        'name': '+1 день подписки',
        'description': 'К выбранной действующей подписке',
        'cost': 130,
        'kind': 'days',
        'value': 1,
    },
    {
        'id': 'days',
        'name': '+2 дня подписки',
        'description': 'К выбранной действующей подписке',
        'cost': 250,
        'kind': 'days',
        'value': 2,
    },
]


def clock():
    return datetime.now(UTC)


def default_config():
    return {'starts_at': START, 'shop_at': SHOP, 'ends_at': END, 'goal': 10000, 'rewards': copy.deepcopy(REWARDS)}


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


class SnowContext:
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

    async def save(self):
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
        await self.db.commit()

    def credit(self, amount):
        self.progress['balance'] += amount
        self.progress['earned'] += amount
        if self.preview:
            self.data['global'] = self.data.get('global', 0) + amount

    async def state(self):
        progress = {k: copy.deepcopy(v) for k, v in self.progress.items() if k != 'attempt'}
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
            self.data.get('global', 0)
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
            'goal': self.config['goal'],
            'rewards': self.config['rewards'],
            'preview': self.preview,
            'preview_id': self.row.id if self.preview else None,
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
            deny('already_played', 'Сегодня вы уже получили награду. Возвращайтесь завтра!')
        # One active challenge per account. A lost round can be restarted after 30s.
        attempt = self.progress.get('attempt')
        if attempt and clock().timestamp() - attempt['started'] < 30:
            deny('attempt_active', 'Предыдущая игра ещё идёт. Попробуйте через полминуты.')
        attempt = {
            'id': str(uuid4()),
            'started': clock().timestamp(),
            'day': self.day,
            'hits': [],
            'targets': [
                {'id': secrets.token_urlsafe(12), 'lane': secrets.randbelow(5), 'at': 1 + i * 1.8} for i in range(10)
            ],
        }
        self.progress['attempt'] = attempt
        await self.save()
        return {'id': attempt['id'], 'targets': attempt['targets'], 'duration': 20, 'required': 7}

    async def hit(self, attempt_id, target_id):
        self.require_access(games=True)
        attempt = self.progress.get('attempt')
        if not attempt or attempt['id'] != attempt_id or attempt['day'] != self.day:
            deny('invalid_attempt', 'Игра устарела. Начните заново.')
        elapsed = clock().timestamp() - attempt['started']
        target = next((t for t in attempt['targets'] if t['id'] == target_id), None)
        # Timing is measured on the server, not supplied by the client. Generous
        # 2.5s hit window includes network latency and accessible keyboard input.
        if not target or not target['at'] - 0.5 <= elapsed <= target['at'] + 2.5:
            deny('invalid_hit', 'Снежинка уже пролетела. Ловите следующую.')
        if target_id not in attempt['hits']:
            attempt['hits'].append(target_id)
        await self.save()
        return {'caught': len(attempt['hits'])}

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
            deny('expired_attempt', 'Игра устарела. Начните снова — сегодняшняя награда ещё доступна.')
        if elapsed < 18 or len(attempt['hits']) < 7:
            deny('incomplete_game', 'Поймайте хотя бы 7 снежинок и дождитесь конца игры.')
        day['game'] = True
        self.progress['attempt'] = None
        amount = 10
        day_number = int(self.day[-2:])
        week = (day_number - 1) // 7
        if week < 4 and week not in self.progress['weeks']:
            count = sum(
                bool(self.progress['days'].get(f'2026-12-{n:02}', {}).get('game'))
                for n in range(week * 7 + 1, week * 7 + 8)
            )
            if count >= 5:
                self.progress['weeks'].append(week)
                amount += 20
        self.credit(amount)
        await self.save()
        return amount

    async def purchase(self, reward_id, request_id, subscription_id=None):
        self.require_access()
        receipt = next((r for r in self.progress['receipts'] if r['request_id'] == request_id), None)
        if receipt:
            if receipt['reward_id'] != reward_id:
                deny('idempotency_mismatch', 'Этот запрос уже использован для другой награды.')
            return receipt
        reward = next((r for r in self.config['rewards'] if r['id'] == reward_id), None)
        if not reward:
            deny('unknown_reward', 'Награда не найдена.', 404)
        if any(r['reward_id'] == reward_id for r in self.progress['receipts']):
            deny('reward_limit', 'Эта награда уже получена.')
        if self.progress['balance'] < reward['cost']:
            deny('insufficient_snow', 'Пока недостаточно снежинок.')
        receipt = {
            'id': str(uuid4()),
            'request_id': request_id,
            'reward_id': reward_id,
            'name': reward['name'],
            'cost': reward['cost'],
            'at': self.now.isoformat(),
            'test': self.preview,
        }
        if reward['kind'] in ('badge', 'decoration'):
            self.progress['cosmetics'].append(reward_id)
        elif self.preview:
            # No production adapter is called from a preview, even if a real
            # subscription ID was submitted in the request.
            receipt['status'] = 'test_granted'
        else:
            eligible = next((s for s in self.subscriptions if s['id'] == subscription_id), None)
            if not eligible:
                deny('select_subscription', 'Выберите действующую подписку.')
            if eligible['daily'] and reward['kind'] == 'days':
                deny('daily_tariff', 'Дни можно добавить к подписке с фиксированным сроком. Выберите другую.')
            if not eligible['traffic'] and reward['kind'] == 'traffic':
                deny('unlimited_tariff', 'На этой подписке уже безлимитный трафик. Выберите другую.')
            from app.services.snow_event_rewards import grant_reward

            await grant_reward(self.db, self.row.user_id, subscription_id, reward, receipt['id'], self.now)
            receipt['status'] = 'sync_pending'
        self.progress['balance'] -= reward['cost']
        self.progress['receipts'].append(receipt)
        await self.save()
        return receipt


async def context(db: AsyncSession, user, preview_id=None, *, create=True):
    config = copy.deepcopy((await config_row(db)).data)
    if preview_id:
        row = await db.get(SnowEventPreview, preview_id)
        if not row or row.owner_id != user.id:
            deny('preview_not_found', 'Тестовая сессия не найдена.', 404)
        now = datetime.fromisoformat(row.data['date'])
        subscriptions = [{'id': 0, 'name': 'Тестовая подписка', 'daily': False, 'traffic': True}]
        return SnowContext(db, row, config, now, row.data['subscription'], subscriptions, True)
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
    return SnowContext(
        db, row, config, now, 'active' if subscriptions else 'expired' if existed else 'none', subscriptions
    )
