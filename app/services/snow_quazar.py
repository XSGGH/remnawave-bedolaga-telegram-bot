"""Permanent, non-public tariff entitlement. Unlocking never mutates subscriptions."""

import copy
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value

from app.services.snow_world import QUAZAR_RELEASE, QUAZAR_TAG


async def allowed(db, user_id, now):
    from app.database.models import SnowEventEntitlement

    if not user_id or now < datetime.fromisoformat(QUAZAR_RELEASE):
        return False
    return await db.get(SnowEventEntitlement, user_id) is not None


async def entitlement_state(ctx):
    from app.database.models import SnowEventEntitlement

    earned = ctx.progress.get('quazar')
    if not ctx.preview:
        record = await ctx.db.get(SnowEventEntitlement, ctx.row.user_id)
        earned = record.data if record else None
    configured = bool(ctx.config.get('quazar_tariff_id'))
    return {
        'earned': bool(earned),
        'available': bool(earned) and ctx.now >= datetime.fromisoformat(QUAZAR_RELEASE) and configured,
        'configured': configured,
        'release_at': QUAZAR_RELEASE,
        'price_kopeks': 18000,
        'devices': 5,
        'special_traffic_gb': 250,
        'tariff_id': ctx.config.get('quazar_tariff_id') if earned else None,
        'earned_at': earned.get('earned_at') if earned else None,
        'preview_subscription': ctx.data.get('preview_subscription') if ctx.preview else None,
        'active_subscription_unchanged': True,
    }


async def configure(db, config, source_id):
    from app.database.models import Tariff
    from app.services.snow_event import deny

    source = await db.get(Tariff, source_id)
    if not source or not source.is_active or source.is_daily or source.panel_tag == QUAZAR_TAG:
        deny('invalid_source', 'Выберите действующий помесячный «Гипердрайв».', 422)
    squads = source.allowed_squads or []
    limits = source.server_traffic_limits or {}
    if not squads or source.traffic_limit_gb <= 0:
        deny('invalid_source', 'У исходного тарифа должны быть специальные серверы с лимитом.', 422)
    unlimited = [s for s in squads if s in limits and limits[s].get('traffic_limit_gb') == 0]
    limited = [s for s in squads if s not in unlimited]
    if not unlimited or not limited:
        deny(
            'ambiguous_limits',
            'Нельзя подтвердить разделение безлимитных и специальных серверов. Укажите явный нулевой лимит безлимитных сквадов в исходном тарифе.',
            422,
        )
    existing = (await db.execute(select(Tariff).where(Tariff.panel_tag == QUAZAR_TAG))).scalars().all()
    if len(existing) > 1:
        deny('duplicate_quazar', 'Найдено несколько тарифов с меткой Квазара. Нужна проверка оператора.')
    target = existing[0] if existing else Tariff()
    if existing:
        from app.database.models import Subscription

        live = (
            await db.execute(select(Subscription.id).where(Subscription.tariff_id == target.id).limit(1))
        ).scalar_one_or_none()
        if live:
            deny(
                'source_frozen',
                'Квазар уже оформлен пользователем. Его серверные условия нельзя менять через повторную настройку.',
                409,
            )
    # Preserve routing, access and special-server capabilities from the verified source.
    for column in Tariff.__table__.columns:
        if column.name not in {'id', 'created_at', 'updated_at'}:
            setattr(target, column.name, copy.deepcopy(getattr(source, column.name)))
    target.name = 'XSG Квазар'
    target.description = (
        'Награда зимнего события: безлимитные серверы и 250 ГБ на специальных. 5 устройств. 180 ₽ за 30 дней.'
    )
    target.panel_tag = QUAZAR_TAG
    target.is_active = False  # Generic/public/guest checkout always fails closed.
    target.is_trial_available = False
    target.show_in_gift = False
    target.device_limit = 5
    target.device_price_kopeks = None
    target.max_device_limit = 5
    target.traffic_limit_gb = 250
    target.traffic_reset_mode = 'MONTH'
    target.period_prices = {'30': 18000}
    target.custom_days_enabled = False
    target.custom_traffic_enabled = False
    target.lava_product_id = None
    target.server_traffic_limits = {
        s: {**copy.deepcopy(limits.get(s, {})), 'traffic_limit_gb': 0 if s in unlimited else 250} for s in squads
    }
    db.add(target)
    await db.flush()
    data = copy.deepcopy(config.data)
    data['quazar_source_id'] = source_id
    data['quazar_tariff_id'] = target.id
    data['quazar_verified'] = {'unlimited_squads': unlimited, 'special_squads': limited, 'source_name': source.name}
    config.data = data
    return data['quazar_verified'] | {'tariff_id': target.id}


async def for_user(db, tariff, user_id, now):
    if getattr(tariff, 'panel_tag', None) != QUAZAR_TAG:
        return tariff
    if not await allowed(db, user_id, now):
        return None
    # Session-local visibility, never an UPDATE of public is_active.
    set_committed_value(tariff, 'is_active', True)
    return tariff


async def preview_switch(ctx, apply=False):
    from app.database.models import Tariff
    from app.services.pricing_engine import pricing_engine
    from app.services.snow_event import deny

    if not ctx.preview:
        deny('preview_only', 'Эта операция доступна только в изолированном предпросмотре.', 403)
    state = await entitlement_state(ctx)
    if not state['available']:
        deny('quazar_locked', 'Нужно 26 игровых дней, 31 декабря и проверенный тариф-источник.', 403)
    target = await ctx.db.get(Tariff, ctx.config['quazar_tariff_id'])
    source_id = ctx.config.get('quazar_source_id')
    if ctx.data.get('tariff') == 'orbita':
        source = (
            (
                await ctx.db.execute(
                    select(Tariff).where(Tariff.name.ilike('%Орбита%'), Tariff.is_active.is_(True)).limit(1)
                )
            )
            .scalars()
            .first()
        )
    else:
        source = await ctx.db.get(Tariff, source_id)
    if not source or not target:
        deny('source_missing', 'Для проверки перехода выберите существующие исходные тарифы.', 422)
    subscription = ctx.data.setdefault(
        'preview_subscription',
        {
            'tariff_id': source.id,
            'end_date': (ctx.now + timedelta(days=60)).isoformat(),
            'balance_kopeks': 100000,
            'devices': [],
        },
    )
    if not subscription.get('tariff_id'):
        subscription['tariff_id'] = source.id
    current = await ctx.db.get(Tariff, subscription['tariff_id'])
    if current.id == target.id:
        return {'already_switched': True, **subscription}
    end = datetime.fromisoformat(subscription['end_date'])
    remaining = max(0, (end - ctx.now).days)
    quote = pricing_engine.calculate_tariff_switch_cost(current, target, remaining, user=None)
    new_purchase = ctx.subscription not in {'active', 'renewed'}
    cost = 18000 if new_purchase else quote.upgrade_cost
    result = {
        'cost_kopeks': cost,
        'before_end': end.isoformat(),
        'after_end': (ctx.now + timedelta(days=30)).isoformat()
        if new_purchase
        else (ctx.now + timedelta(days=quote.new_period_days)).isoformat()
        if quote.new_period_days
        else end.isoformat(),
        'price_kopeks': 18000,
        'test': True,
    }
    if apply:
        if new_purchase:
            ctx.data['subscription'] = 'renewed'
        if subscription['balance_kopeks'] < cost:
            deny('insufficient_funds', 'Недостаточно тестового баланса.')
        subscription.update(
            tariff_id=target.id,
            end_date=result['after_end'],
            balance_kopeks=subscription['balance_kopeks'] - cost,
            device_limit=5,
            special_traffic_gb=250,
        )
        await ctx.save()
    return result
