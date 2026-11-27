"""User event API and explicitly authenticated, owner-scoped admin preview API."""

import copy
import logging
from datetime import datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.cabinet.dependencies import (
    get_cabinet_db,
    get_current_admin_user,
    get_current_cabinet_user,
    require_permission,
)
from app.database.models import SnowEventParticipant, SnowEventPreview
from app.services import snow_event as event_service
from app.services.snow_event import config_row, context, deny, empty_progress, insert_once, phase


router = APIRouter(tags=['Snow event'])
logger = logging.getLogger(__name__)


async def admin_dependency(
    admin=Depends(get_current_admin_user),
    _permission=Depends(require_permission('wheel:edit')),
):
    return admin


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Action(StrictBody):
    action: Literal[
        'checkin',
        'visit',
        'start',
        'hit',
        'finish',
        'purchase',
        'claim',
        'place',
        'vote',
        'quazar_preview_quote',
        'quazar_preview_switch',
    ]
    attempt_id: str = Field(default='', max_length=36)
    target_id: str = Field(default='', max_length=32)
    reward_id: str = Field(default='', max_length=24)
    request_id: str = Field(default='', max_length=36)
    subscription_id: int | None = None
    option: Literal['', 'traffic', 'hours'] = ''
    slot: str = Field(default='', max_length=8)
    threshold: int = 0
    decoration: str = Field(default='', max_length=16)
    consent: bool = False
    choice: str = Field(default='', max_length=16)


async def perform(ctx, body):
    result = None
    if body.action in ('quazar_preview_quote', 'quazar_preview_switch'):
        from app.services.snow_quazar import preview_switch

        result = await preview_switch(ctx, body.action == 'quazar_preview_switch')
    elif body.action == 'checkin':
        await ctx.checkin()
    elif body.action == 'visit':
        result = await ctx.visit()
    elif body.action == 'place':
        result = await ctx.place(
            body.threshold,
            body.decoration,
            int(body.slot) if body.slot.isdigit() else -1,
            body.consent,
            getattr(ctx, 'display_name', ''),
        )
    elif body.action == 'vote':
        result = await ctx.vote(body.choice)
    elif body.action == 'start':
        result = await ctx.start_game()
    elif body.action == 'hit':
        result = await ctx.hit(body.attempt_id, body.target_id, body.slot)
    elif body.action == 'finish':
        result = {'earned': await ctx.finish_game(body.attempt_id)}
    else:
        if len(body.request_id) < 16:
            deny('request_id_required', 'Для покупки нужен уникальный идентификатор запроса.', 422)
        result = await ctx.purchase(body.reward_id, body.request_id, body.subscription_id, body.option)
    return {'result': result}


@router.get('/snow-event')
async def get_event(user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    ctx = await context(db, user, create=False)
    data = await ctx.state()
    await db.commit()
    return data


@router.get('/snow-event/version')
async def public_version():
    return {'version': 2, 'event': 'snow-2026', 'starts_at': event_service.START}


@router.post('/snow-event/actions')
async def event_action(body: Action, user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    try:
        return await perform(await context(db, user), body)
    except Exception as error:
        from fastapi import HTTPException

        if not isinstance(error, HTTPException) or error.status_code >= 500:
            logger.exception(
                'snow_event_action_failed',
                extra={
                    'snow_user_id': user.id,
                    'snow_action': body.action,
                    'snow_day': event_service.clock().astimezone(event_service.MSK).date().isoformat(),
                },
            )
        raise


class Scenario(StrictBody):
    subscription: Literal['active', 'none', 'expired', 'renewed'] = 'active'
    date: datetime
    tariff: Literal['orbita', 'hyperdrive'] = 'hyperdrive'


def scenario_data(body):
    if body.date.tzinfo is None or not datetime.fromisoformat(
        '2026-11-01T00:00:00+03:00'
    ) <= body.date <= datetime.fromisoformat('2027-01-31T23:59:59+03:00'):
        deny('invalid_date', 'Выберите дату ноября, декабря 2026 или января 2027 с часовым поясом.', 422)
    return {'date': body.date.isoformat(), 'subscription': body.subscription, 'tariff': body.tariff}


@router.post('/admin/snow-event/previews')
async def create_preview(body: Scenario, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    # Reuse one persistent session per administrator. Repeated opens never make
    # unbounded test accounts, and a scenario change preserves test progress.
    row = (
        await db.execute(select(SnowEventPreview).where(SnowEventPreview.owner_id == admin.id).limit(1))
    ).scalar_one_or_none()
    if row:
        ctx = await context(db, admin, row.id)
        if ctx.data.get('tariff', 'hyperdrive') != body.tariff:
            ctx.data.pop('preview_subscription', None)
        ctx.data.update(scenario_data(body))
        await ctx.save()
        return {'id': row.id}
    await insert_once(
        db,
        SnowEventPreview,
        {
            'id': str(uuid4()),
            'owner_id': admin.id,
            'version': 0,
            'data': {**scenario_data(body), 'progress': empty_progress(), 'global': 0},
        },
    )
    row = (await db.execute(select(SnowEventPreview).where(SnowEventPreview.owner_id == admin.id))).scalar_one()
    await db.commit()
    return {'id': row.id}


@router.get('/admin/snow-event/previews/{preview_id}')
async def get_preview(preview_id: str, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    ctx = await context(db, admin, preview_id)
    result = await ctx.state()
    await db.commit()
    return result


@router.post('/admin/snow-event/previews/{preview_id}/actions')
async def preview_action(preview_id: str, body: Action, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    return await perform(await context(db, admin, preview_id), body)


class PreviewUpdate(Scenario):
    reset: bool = False
    balance_delta: int = Field(default=0, ge=-10000, le=10000)
    global_earned: int | None = Field(default=None, ge=0, le=100000000)
    completed_days: int | None = Field(default=None, ge=0, le=31)


@router.patch('/admin/snow-event/previews/{preview_id}')
async def update_preview(
    preview_id: str, body: PreviewUpdate, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)
):
    ctx = await context(db, admin, preview_id)
    if ctx.data.get('tariff', 'hyperdrive') != body.tariff:
        ctx.data.pop('preview_subscription', None)
    ctx.data.update(scenario_data(body))
    ctx.now = body.date
    ctx.day = body.date.astimezone(event_service.MSK).date().isoformat()
    ctx.subscription = body.subscription
    ctx.current_phase = phase(body.date, ctx.config)
    if body.reset:
        ctx.data['progress'] = empty_progress()
        ctx.data.pop('preview_subscription', None)
        ctx.data['global'] = 0
        from app.services.snow_world import world_empty

        ctx.world = ctx.data['world'] = world_empty()
    ctx.progress = ctx.data['progress']
    progress = ctx.progress
    if progress['balance'] + body.balance_delta < 0:
        deny('negative_balance', 'Тестовый баланс не может быть отрицательным.')
    progress['balance'] += body.balance_delta
    if body.balance_delta > 0:
        progress['earned'] += body.balance_delta
    if body.global_earned is not None:
        ctx.data['global'] = body.global_earned
        ctx.world['total'] = body.global_earned
        from app.services.snow_world import STAGES

        ctx.world['events'] = [
            {'id': k, 'threshold': t, 'zone': z, 'name': n, 'at': body.date.isoformat()}
            for t, k, z, n in STAGES
            if t <= body.global_earned
        ]
    if body.completed_days is not None:
        from app.services.snow_world import GAME, VISIT, WEEK

        count = body.completed_days
        progress['days'] = {
            f'2026-12-{i:02}': {'game': True, 'checkin': True, 'completed_at': body.date.isoformat()}
            for i in range(1, count + 1)
        }
        progress['weeks'] = [i for i in range(4) if min(7, max(0, count - i * 7)) >= 5]
        progress['earned'] = count * (GAME + VISIT) + len(progress['weeks']) * WEEK
        progress['balance'] = max(0, progress['earned'] - sum(r['cost'] for r in progress['receipts']))
        progress.pop('quazar', None)
        await ctx.unlock_quazar()
    await ctx.save()
    return {'ok': True}


@router.get('/admin/snow-event')
async def admin_event(admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    config = await config_row(db)
    count, earned = (
        await db.execute(
            select(func.count(SnowEventParticipant.user_id), func.coalesce(func.sum(SnowEventParticipant.earned), 0))
        )
    ).one()
    from app.database.models import SnowEventAudit, SnowEventEntitlement, Tariff
    from app.services.snow_world import budget

    participants = list((await db.scalars(select(SnowEventParticipant))).all())
    today = event_service.clock().astimezone(event_service.MSK).date().isoformat()
    completed = [sum(bool(x.get('game')) for x in p.data.get('days', {}).values()) for p in participants]
    receipts = [r for p in participants for r in p.data.get('receipts', [])]
    result = {
        'config': copy.deepcopy(config.data),
        'participants': count,
        'earned': earned,
        'locked': phase(event_service.clock(), config.data) != 'upcoming',
        'stats': {
            'active_today': sum(bool(p.data.get('days', {}).get(today)) for p in participants),
            'quazar_completed': sum(n >= 26 for n in completed),
            'quazar_candidates': sum(n + max(0, 31 - int(today[-2:])) >= 26 for n in completed)
            if today.startswith('2026-12-')
            else len(participants)
            if today < '2026-12-01'
            else sum(n >= 26 for n in completed),
            'spent': sum(r['cost'] for r in receipts),
            'hours_granted': sum(
                (r.get('option') or {}).get('value', 0)
                for r in receipts
                if (r.get('option') or {}).get('kind') == 'hours'
            ),
            'traffic_granted': sum(
                (r.get('option') or {}).get('value', 0)
                for r in receipts
                if (r.get('option') or {}).get('kind') == 'traffic'
            ),
            'quazar_accounts': await db.scalar(select(func.count(SnowEventEntitlement.user_id))),
        },
        'budget': budget(),
        'sources': [
            {'id': t.id, 'name': t.name, 'traffic': t.traffic_limit_gb, 'devices': t.device_limit}
            for t in (await db.scalars(select(Tariff).where(Tariff.is_active.is_(True)))).all()
        ],
        'audit': [
            {'id': a.id, 'user_id': a.user_id, **a.data}
            for a in (await db.scalars(select(SnowEventAudit).limit(100))).all()
        ],
    }
    await db.commit()
    return result


class ConfigUpdate(StrictBody):
    goal: int = Field(ge=1, le=100000000)
    prices: dict[str, int]


@router.patch('/admin/snow-event')
async def update_config(body: ConfigUpdate, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    row = await config_row(db)
    if phase(event_service.clock(), row.data) != 'upcoming':
        deny('config_locked', 'После начала события цель и цены зафиксированы.')
    data = copy.deepcopy(row.data)
    from app.services.snow_world import GOAL, SHOP_REWARDS

    if body.goal != GOAL or body.prices != {r['id']: r['cost'] for r in SHOP_REWARDS}:
        deny(
            'published_rules', 'Цель 1 500 и опубликованные цены фиксированы. Скрытое изменение условий запрещено.', 409
        )
    if set(body.prices) != {r['id'] for r in data['rewards']} or any(
        not 1 <= cost <= 720 for cost in body.prices.values()
    ):
        deny('invalid_prices', 'Укажите цену от 1 до 720 для каждой награды.', 422)
    data['goal'] = body.goal
    for reward in data['rewards']:
        reward['cost'] = body.prices[reward['id']]
    row.data = data
    await db.commit()
    return {'ok': True}


class QuazarSetup(StrictBody):
    source_tariff_id: int


@router.post('/admin/snow-event/quazar')
async def setup_quazar(body: QuazarSetup, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    from app.database.models import SnowEventConfig
    from app.services.snow_quazar import configure

    await config_row(db)
    row = (
        await db.execute(
            select(SnowEventConfig)
            .where(SnowEventConfig.id == 1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    result = await configure(db, row, body.source_tariff_id)
    await db.commit()
    return result


class Incident(StrictBody):
    start: str = Field(pattern=r'^2026-12-\d{2}$')
    end: str = Field(pattern=r'^2026-12-\d{2}$')
    reason: str = Field(min_length=12, max_length=500)


@router.post('/admin/snow-event/incidents')
async def incident(body: Incident, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    from app.database.models import SnowEventWorld
    from app.services.snow_world import world_empty

    now = event_service.clock()
    if not '2026-12-01' <= body.start <= body.end <= '2026-12-31':
        deny('invalid_incident', 'Неверный период инцидента.', 422)
    if body.end > now.astimezone(event_service.MSK).date().isoformat():
        deny('future_incident', 'Нельзя подтверждать ещё не произошедший инцидент.', 422)
    await insert_once(db, SnowEventWorld, {'id': 1, 'version': 0, 'data': world_empty()})
    row = (await db.execute(select(SnowEventWorld).where(SnowEventWorld.id == 1).with_for_update())).scalar_one()
    data = copy.deepcopy(row.data)
    entry = {
        'id': str(uuid4()),
        'start': body.start,
        'end': body.end,
        'reason': body.reason,
        'admin': admin.id,
        'at': now.isoformat(),
    }
    data.setdefault('incidents', []).append(entry)
    row.data = data
    row.version += 1
    await db.commit()
    return entry


class Restore(StrictBody):
    user_id: int
    day: str = Field(pattern=r'^2026-12-\d{2}$')
    incident_id: str
    reason: str = Field(min_length=12, max_length=500)


@router.post('/admin/snow-event/restore-day')
async def restore(body: Restore, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    from app.database.models import SnowEventAudit, User
    from app.services.snow_world import GAME, WEEK

    user = await db.get(User, body.user_id)
    if not user:
        deny('unknown_user', 'Пользователь не найден.', 404)
    ctx = await context(db, user)
    incident = next((i for i in ctx.world.get('incidents', []) if i['id'] == body.incident_id), None)
    if not incident or not incident['start'] <= body.day <= incident['end'] or body.day > ctx.day:
        deny('unconfirmed_incident', 'Нужен подтверждённый инцидент, охватывающий прошедший игровой день.', 422)
    day = ctx.progress['days'].setdefault(body.day, {})
    if day.get('game'):
        return {'ok': True, 'already_completed': True}
    day.update(game=True, restored=True, completed_at=ctx.now.isoformat())
    amount = GAME
    week = (int(body.day[-2:]) - 1) // 7
    if (
        week < 4
        and week not in ctx.progress['weeks']
        and sum(
            bool(ctx.progress['days'].get(f'2026-12-{d:02}', {}).get('game')) for d in range(week * 7 + 1, week * 7 + 8)
        )
        >= 5
    ):
        ctx.progress['weeks'].append(week)
        amount += WEEK
    ctx.credit(amount)
    await ctx.unlock_quazar()
    db.add(
        SnowEventAudit(
            id=str(uuid4()),
            admin_id=admin.id,
            user_id=user.id,
            data={
                'day': body.day,
                'incident': body.incident_id,
                'reason': body.reason,
                'at': ctx.now.isoformat(),
                'credited': amount,
            },
        )
    )
    await ctx.save()
    return {'ok': True, 'credited': amount}
