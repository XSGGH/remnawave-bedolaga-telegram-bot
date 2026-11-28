"""User event API and explicitly authenticated, owner-scoped admin preview API."""

import copy
import logging
from datetime import datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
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
    preview_revision: str | None = Field(default=None, max_length=36)


async def perform(ctx, body):
    check_preview_revision(ctx, body.preview_revision)
    result = None
    if body.action in ('checkin', 'visit', 'start', 'hit', 'finish', 'place', 'vote'):
        deny('replaced_activity', 'Откройте новую игру «Найди пару».', 410)
    if body.reward_id.startswith('community_'):
        deny('retired_reward', 'Эта награда относится к завершённой механике станции.', 410)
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
async def get_event(sessions: bool = False, user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    ctx = await context(db, user, create=False)
    data = await ctx.state(sessions=sessions)
    await db.commit()
    return data


@router.get('/snow-event/version')
async def public_version():
    return {'version': 5, 'event': 'snow-2026', 'starts_at': event_service.START}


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
    return {
        'date': body.date.isoformat(), 'subscription': body.subscription,
        'tariff': body.tariff, 'scenario_revision': str(uuid4()),
    }


def check_preview_revision(ctx, revision):
    if ctx.preview and revision is not None and revision != (ctx.data.get('scenario_revision') or ''):
        deny('preview_changed', 'Тестовый сценарий изменился. Обновите его состояние.')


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
async def get_preview(preview_id: str, sessions: bool = False, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    ctx = await context(db, admin, preview_id)
    result = await ctx.state(sessions=sessions)
    await db.commit()
    return result


@router.post('/admin/snow-event/previews/{preview_id}/actions')
async def preview_action(preview_id: str, body: Action, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    return await perform(await context(db, admin, preview_id), body)


class PreviewUpdate(Scenario):
    reserve_count: int | None = Field(default=None, ge=0, le=10000)
    planet: str | None = Field(default=None, max_length=40)
    mosaic_count: int | None = Field(default=None, ge=0, le=264)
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
    if body.planet is not None:
        from app.services.snow_planets import PLANETS

        if body.planet not in {p['id'] for p in PLANETS}:
            deny('invalid_planet', 'Неизвестная планета.', 422)
        ctx.data['planet'] = body.planet
    if body.mosaic_count is not None:
        from app.services import snow_mosaic_context as mosaic_ctx, snow_mosaics as domain

        _, world = mosaic_ctx.documents(ctx)
        remaining = body.mosaic_count
        for chapter in domain.MAIN:
            world['counts'][chapter['id']] = min(domain.capacity(chapter), remaining)
            remaining = max(0, remaining - domain.capacity(chapter))
    if body.reserve_count is not None:
        from app.services import snow_mosaic_context as mosaic_ctx

        _, world = mosaic_ctx.documents(ctx)
        world['preview_reserve'] = body.reserve_count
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


# Seven planets: the same transaction and owner checks in real and preview.
from fastapi.responses import FileResponse

from app.services import snow_mosaic_context as mosaics, snow_mosaics as mosaic_domain


class MosaicMove(StrictBody):
    action: Literal['start', 'flip', 'resume', 'pause', 'heartbeat']
    attempt_id: str = Field(default='', max_length=36)
    index: int = Field(default=0, ge=0, le=11)
    request_id: str = Field(default='', max_length=64)
    session: str | None = Field(default=None, min_length=16, max_length=64)
    revision: int = Field(default=0, ge=0)
    used: int | None = Field(default=None, ge=0, le=3)
    day: str | None = Field(default=None, max_length=10)
    preview_revision: str | None = Field(default=None, max_length=36)


async def mosaic_action(ctx, body):
    check_preview_revision(ctx, body.preview_revision)
    if body.session and ctx.preview and body.preview_revision is None:
        deny('preview_changed', 'Обновите тестовый сценарий.')
    if body.session and body.day != ctx.day:
        deny('game_day_changed', 'Наступил новый игровой день. Обновите состояние.')
    try:
        if body.action == 'start':
            result = await mosaics.start(ctx, body.session, body.used)
        elif body.action == 'flip':
            result = await mosaics.flip(ctx, body.attempt_id, body.index, body.request_id, body.session, body.revision)
        else:
            if not body.session or len(body.request_id) < 16:
                deny('session_required', 'Не указан сеанс игры.', 422)
            result = await mosaics.session_action(
                ctx, body.action, body.attempt_id, body.session, body.revision, body.request_id
            )
        return {'result': result}
    except mosaic_domain.MosaicError as error:
        deny('mosaic_action', str(error))


@router.post('/snow-event/mosaics/actions')
async def mosaic_real_action(body: MosaicMove, user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    return await mosaic_action(await context(db, user), body)


@router.post('/admin/snow-event/previews/{preview_id}/mosaics/actions')
async def mosaic_preview_action(
    preview_id: str, body: MosaicMove, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)
):
    return await mosaic_action(await context(db, admin, preview_id), body)


async def mosaic_tile(ctx, mosaic_id, index):
    try:
        path = mosaics.tile_path(ctx, mosaic_id, index)
    except mosaic_domain.MosaicError:
        deny('tile_unavailable', 'Фрагмент ещё недоступен.', 404)
    return FileResponse(
        path,
        media_type='image/webp',
        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'},
    )


@router.get('/snow-event/mosaics/{mosaic_id}/tiles/{index}')
async def real_mosaic_tile(
    mosaic_id: str, index: int, user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)
):
    return await mosaic_tile(await context(db, user, create=False), mosaic_id, index)


@router.get('/admin/snow-event/previews/{preview_id}/mosaics/{mosaic_id}/tiles/{index}')
async def preview_mosaic_tile(
    preview_id: str, mosaic_id: str, index: int, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)
):
    return await mosaic_tile(await context(db, admin, preview_id), mosaic_id, index)


class MosaicAdmin(StrictBody):
    action: Literal['correct', 'bonus', 'reserve']
    reason: str = Field(min_length=5, max_length=500)
    mosaic_id: str = Field(default='', max_length=40)
    delta: int = Field(default=0, ge=-10000, le=10000)
    spec: dict = Field(default_factory=dict)


@router.get('/admin/snow-event/mosaics')
async def mosaic_admin_state(admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    ctx = await context(db, admin)
    _, world = mosaics.documents(ctx)
    data = mosaics.state(ctx)
    entries = list(world['contributions'].values())
    by_day = {d: sum(e['day'] == d for e in entries) for d in sorted({e['day'] for e in entries})}
    from datetime import timedelta

    day = datetime.fromisoformat(ctx.day).date()
    span = min(7, max(0, (day - datetime(2026, 12, 1).date()).days + 1))
    average = sum(by_day.get((day - timedelta(days=i)).isoformat(), 0) for i in range(span)) / span if span else 0
    from math import ceil

    forecast = {}
    remaining_total = 0
    base = max(day, datetime(2026, 12, 1).date())
    for chapter in mosaic_domain.MAIN:
        left = max(0, mosaic_domain.capacity(chapter) - world['counts'].get(chapter['id'], 0))
        remaining_total += left
        forecast[chapter['id']] = (
            (base + timedelta(days=max(0, ceil(remaining_total / average) - 1))).isoformat() if average > 0 else None
        )
    scenarios = {
        str(rate): {
            'date': (base + timedelta(days=max(0, ceil(remaining_total / rate) - 1))).isoformat(),
            'remaining': remaining_total,
            'daily': rate,
            'on_time': (base + timedelta(days=max(0, ceil(remaining_total / rate) - 1))).isoformat() <= '2026-12-31',
        }
        for rate in (5, 8, 9, 10)
    }
    data.update(
        daily=by_day,
        average_daily=average,
        forecast=forecast,
        scenarios=scenarios,
        audit=world['audit'][-100:],
        catalog=mosaic_domain.catalog(world),
    )
    return data


@router.post('/admin/snow-event/mosaics')
async def mosaic_admin_action(body: MosaicAdmin, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    ctx = await context(db, admin)
    _, world = mosaics.documents(ctx)
    if len(body.reason.strip()) < 5:
        deny('reason_required', 'Опишите причину операции.', 422)
    try:
        if body.action == 'correct':
            mosaic_domain.correct(world, body.mosaic_id, body.delta, ctx.day, admin.id, body.reason)
        elif body.action == 'reserve':
            mosaic_domain.apply_reserve(world, ctx.day, admin.id, body.reason)
        else:
            mosaic_domain.configure_bonus(world, body.spec, ctx.day, admin.id, body.reason)
            # Never publish a goal without its prepared private artwork.
            metadata = world.get('art', {}).get(body.spec['id'], {})
            if body.spec.get('active') and (
                metadata.get('columns') != body.spec['columns'] or metadata.get('rows') != body.spec['rows']
            ):
                deny('art_grid', 'Сетка исходника не соответствует параметрам истории.', 422)
            if body.spec.get('active') and not all(
                (mosaics.BONUS_ROOT / body.spec['id'] / f'{i}.webp').is_file()
                for i in range(mosaic_domain.capacity(body.spec))
            ):
                deny('missing_art', 'Сначала подготовьте все художественные фрагменты.', 422)
    except (mosaic_domain.MosaicError, KeyError, TypeError) as error:
        deny('invalid_mosaic', str(error), 422)
    await ctx.save()
    return {'ok': True}


@router.put('/admin/snow-event/mosaics/art/{mosaic_id}')
async def upload_bonus_art(
    mosaic_id: str,
    request: Request,
    columns: int = 6,
    rows: int = 4,
    reason: str = '',
    admin=Depends(admin_dependency),
    db=Depends(get_cabinet_db),
):
    import io
    import re

    from PIL import Image, ImageOps, UnidentifiedImageError

    if not re.fullmatch(r'[a-z0-9-]{1,40}', mosaic_id) or mosaic_id in {m['id'] for m in mosaic_domain.MAIN}:
        deny('invalid_art_id', 'Неверный идентификатор дополнительной истории.', 422)
    if columns < 1 or rows < 1 or columns * rows not in (24, 32, 40) or len(reason.strip()) < 5:
        deny('invalid_art_grid', 'Нужны сетка 24/32/40 и причина.', 422)
    ctx = await context(db, admin)
    _, world = mosaics.documents(ctx)
    previous = next((m for m in world['bonuses'] if m['id'] == mosaic_id), None)
    if previous and (previous['active'] or world['counts'].get(mosaic_id, 0)):
        deny('published_art', 'Опубликованный художественный исходник неизменяем.', 409)
    content = await request.body()
    if len(content) > 12 * 1024 * 1024:
        deny('art_too_large', 'Максимум 12 МБ.', 413)
    try:
        image = Image.open(io.BytesIO(content))
        if image.width * image.height > 16000000 or image.width < columns * 24 or image.height < rows * 24:
            deny('art_size', 'Изображение слишком маленькое или больше 16 мегапикселей.', 422)
        image = ImageOps.exif_transpose(image).convert('RGB')
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        deny('invalid_art', 'Не удалось прочитать изображение.', 422)
    folder = mosaics.BONUS_ROOT / mosaic_id
    folder.mkdir(parents=True, exist_ok=True)
    # Files remain private and unreachable until the audited bonus is published.
    for i in range(columns * rows):
        x, y = i % columns, i // columns
        tile = image.crop(
            (
                round(x * image.width / columns),
                round(y * image.height / rows),
                round((x + 1) * image.width / columns),
                round((y + 1) * image.height / rows),
            )
        )
        temporary = folder / f'{i}.webp.tmp'
        tile.save(temporary, format='WEBP', quality=94)
        temporary.replace(folder / f'{i}.webp')
    world.setdefault('art', {})[mosaic_id] = {
        'width': image.width,
        'height': image.height,
        'columns': columns,
        'rows': rows,
    }
    world['audit'].append(
        {
            'action': 'art',
            'admin': str(admin.id),
            'day': ctx.day,
            'mosaic': mosaic_id,
            'reason': reason,
            'columns': columns,
            'rows': rows,
        }
    )
    await ctx.save()
    return {'ok': True, 'tiles': columns * rows}
