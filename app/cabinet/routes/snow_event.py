"""User event API and explicitly authenticated, owner-scoped admin preview API."""

import copy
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


async def admin_dependency(
    admin=Depends(get_current_admin_user),
    _permission=Depends(require_permission('wheel:edit')),
):
    return admin


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Action(StrictBody):
    action: Literal['checkin', 'start', 'hit', 'finish', 'purchase']
    attempt_id: str = Field(default='', max_length=36)
    target_id: str = Field(default='', max_length=32)
    reward_id: str = Field(default='', max_length=24)
    request_id: str = Field(default='', max_length=36)
    subscription_id: int | None = None


async def perform(ctx, body):
    result = None
    if body.action == 'checkin':
        await ctx.checkin()
    elif body.action == 'start':
        result = await ctx.start_game()
    elif body.action == 'hit':
        result = await ctx.hit(body.attempt_id, body.target_id)
    elif body.action == 'finish':
        result = {'earned': await ctx.finish_game(body.attempt_id)}
    else:
        if len(body.request_id) < 16:
            deny('request_id_required', 'Для покупки нужен уникальный идентификатор запроса.', 422)
        result = await ctx.purchase(body.reward_id, body.request_id, body.subscription_id)
    return {'result': result}


@router.get('/snow-event')
async def get_event(user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    ctx = await context(db, user, create=False)
    data = await ctx.state()
    await db.commit()
    return data


@router.post('/snow-event/actions')
async def event_action(body: Action, user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    return await perform(await context(db, user), body)


class Scenario(StrictBody):
    subscription: Literal['active', 'none', 'expired', 'renewed'] = 'active'
    date: datetime


def scenario_data(body):
    if body.date.tzinfo is None or not datetime.fromisoformat(
        '2026-11-01T00:00:00+03:00'
    ) <= body.date <= datetime.fromisoformat('2027-01-31T23:59:59+03:00'):
        deny('invalid_date', 'Выберите дату ноября, декабря 2026 или января 2027 с часовым поясом.', 422)
    return {'date': body.date.isoformat(), 'subscription': body.subscription}


@router.post('/admin/snow-event/previews')
async def create_preview(body: Scenario, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)):
    # Reuse one persistent session per administrator. Repeated opens never make
    # unbounded test accounts, and a scenario change preserves test progress.
    row = (
        await db.execute(select(SnowEventPreview).where(SnowEventPreview.owner_id == admin.id).limit(1))
    ).scalar_one_or_none()
    if row:
        ctx = await context(db, admin, row.id)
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


@router.patch('/admin/snow-event/previews/{preview_id}')
async def update_preview(
    preview_id: str, body: PreviewUpdate, admin=Depends(admin_dependency), db=Depends(get_cabinet_db)
):
    ctx = await context(db, admin, preview_id)
    ctx.data.update(scenario_data(body))
    if body.reset:
        ctx.data['progress'] = empty_progress()
        ctx.data['global'] = 0
    progress = ctx.data['progress']
    if progress['balance'] + body.balance_delta < 0:
        deny('negative_balance', 'Тестовый баланс не может быть отрицательным.')
    progress['balance'] += body.balance_delta
    if body.balance_delta > 0:
        progress['earned'] += body.balance_delta
    if body.global_earned is not None:
        ctx.data['global'] = body.global_earned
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
    result = {
        'config': copy.deepcopy(config.data),
        'participants': count,
        'earned': earned,
        'locked': phase(event_service.clock(), config.data) != 'upcoming',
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
    if set(body.prices) != {r['id'] for r in data['rewards']} or any(
        not 1 <= cost <= 545 for cost in body.prices.values()
    ):
        deny('invalid_prices', 'Укажите цену от 1 до 545 для каждой награды.', 422)
    data['goal'] = body.goal
    for reward in data['rewards']:
        reward['cost'] = body.prices[reward['id']]
    row.data = data
    await db.commit()
    return {'ok': True}
