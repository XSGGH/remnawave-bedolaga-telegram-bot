from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import models, service
from sqlalchemy import func, select
from test_event import preview

from app.services import snow_world


def repo_source(relative):
    from pathlib import Path

    return (Path(__file__).resolve().parents[2] / relative).read_text(encoding='utf-8')


async def action(env, path, body):
    response = await env.client.post(path + '/actions', json=body)
    assert response.status_code == 200, response.text
    return response.json()['result']


async def solve(env, path, game, wall, set_clock):
    kind = game['kind']

    async def hit(card, slot=''):
        return await action(env, path, {'action': 'hit', 'attempt_id': game['id'], 'target_id': card, 'slot': slot})

    cards = game['cards']
    if kind == 'catch':
        for target in game['targets'][:7]:
            set_clock(wall + timedelta(seconds=target['at'] + 0.2))
            await hit(target['id'])
    elif kind == 'find':
        await hit(next(c['id'] for c in cards if c['object'] == 'gift'))
    elif kind == 'pairs':
        faces = {}
        for card in cards:
            result = await hit(card['id'])
            faces.setdefault(result['face'], []).append(card['id'])
        for pair in faces.values():
            await hit(pair[0])
            await hit(pair[1])
    elif kind == 'delivery':
        for index in game['path'][1:]:
            await hit(next(c['id'] for c in cards if c['index'] == index))
    elif kind in ('lights', 'stars', 'parcel'):
        for target in game['order']:
            await hit(target)
    elif kind == 'tree':
        for card in cards:
            await hit(card['id'], str(card['index']))
    else:
        for card in cards[: game['required']]:
            await hit(card['id'])
    set_clock(wall + timedelta(seconds=21))
    return await action(env, path, {'action': 'finish', 'attempt_id': game['id']})


@pytest.mark.asyncio
@pytest.mark.parametrize('day', range(1, 11))
async def test_all_ten_games_require_actual_server_actions(env, monkeypatch, day):
    path = await preview(env, f'2026-12-{day:02}')
    wall = datetime.fromisoformat('2026-12-01T12:00:00+03:00')

    def set_clock(value):
        monkeypatch.setattr(service, 'clock', lambda: value)

    set_clock(wall)
    game = await action(env, path, {'action': 'start'})
    assert game['kind'] == snow_world.GAME_KINDS[day - 1]
    failed = await env.client.post(path + '/actions', json={'action': 'finish', 'attempt_id': game['id']})
    assert failed.status_code == 409
    assert (await solve(env, path, game, wall, set_clock))['earned'] == 15
    assert (await action(env, path, {'action': 'finish', 'attempt_id': game['id']}))['earned'] == 0
    state = (await env.client.get(path)).json()
    assert state['progress']['earned'] == 15
    assert state['world']['total'] == 15


@pytest.mark.asyncio
async def test_choice_pack_orbita_precise_hours_and_no_alternative_replay(env):
    path = await preview(env)
    await env.client.patch(
        path,
        json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'tariff': 'orbita', 'balance_delta': 800},
    )
    body = {
        'action': 'claim',
        'reward_id': 'gift_20',
        'request_id': 'once-orbita-request',
        'subscription_id': 0,
        'option': 'traffic',
    }
    assert (await env.client.post(path + '/actions', json=body)).status_code == 409
    result = await action(env, path, {**body, 'option': 'hours'})
    assert result['option'] == {'kind': 'hours', 'value': 6, 'name': '+6 ч.'}
    await env.client.patch(
        path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'tariff': 'hyperdrive'}
    )
    assert (
        await env.client.post(path + '/actions', json={**body, 'request_id': 'different-second-id'})
    ).status_code == 409
    state = (await env.client.get(path)).json()
    assert state['progress']['balance'] == 780
    assert state['progress']['earned'] == 800
    assert state['world']['total'] == 0  # injected test balance is not a real community counter


@pytest.mark.asyncio
async def test_community_bonus_never_feeds_lifetime_and_late_participant_can_claim(env):
    path = await preview(env)
    await env.client.patch(
        path,
        json={
            'date': '2027-01-01T12:00:00+03:00',
            'subscription': 'active',
            'balance_delta': 100,
            'global_earned': 1000,
        },
    )
    for reward in ['community_600', 'community_1000']:
        await action(env, path, {'action': 'claim', 'reward_id': reward, 'request_id': 'claim-' + reward})
    state = (await env.client.get(path)).json()
    assert state['progress']['balance'] == 130
    assert state['progress']['earned'] == 100
    assert state['world']['total'] == 1000
    assert len(state['world']['events']) == 10
    assert (
        await env.client.post(
            path + '/actions',
            json={'action': 'claim', 'reward_id': 'community_600', 'request_id': 'second-claim-request'},
        )
    ).status_code == 409


@pytest.mark.asyncio
async def test_personal_decorations_votes_privacy_and_real_preview_separation(env):
    path = await preview(env)
    await env.client.patch(
        path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'balance_delta': 500}
    )
    await action(env, path, {'action': 'place', 'threshold': 100, 'decoration': 'star', 'slot': '3'})
    assert (
        await env.client.post(
            path + '/actions', json={'action': 'place', 'threshold': 100, 'decoration': 'gift', 'slot': '4'}
        )
    ).status_code == 409
    await action(env, path, {'action': 'vote', 'choice': 'orbit'})
    assert (await env.client.post(path + '/actions', json={'action': 'vote', 'choice': 'data'})).status_code == 409
    state = (await env.client.get(path)).json()
    assert state['world']['vote']['counts'] == {'plaza': 0, 'data': 0, 'orbit': 1}
    assert state['world']['decorations'][0]['name'] == ''
    assert 'user_id' not in state['world']['decorations'][0]
    async with env.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(models.SnowEventParticipant)) == 0
        assert await db.scalar(select(func.count()).select_from(models.SnowEventEntitlement)) == 0
        assert await db.scalar(select(func.count()).select_from(models.SnowEventWorld)) == 0


async def tariffs(env):
    async with env.sessions() as db:
        db.add_all([models.User(id=1, status='active', balance_kopeks=12345), models.User(id=2, status='active')])
        db.add(
            models.Tariff(
                id=1,
                name='Гипердрайв',
                traffic_limit_gb=150,
                device_limit=3,
                period_prices={'30': 18000},
                allowed_squads=['unlimited', 'special'],
                server_traffic_limits={'unlimited': {'traffic_limit_gb': 0}, 'special': {'traffic_limit_gb': 150}},
            )
        )
        db.add(
            models.Tariff(
                id=2,
                name='Орбита',
                traffic_limit_gb=0,
                period_prices={'30': 9000},
                allowed_squads=['unlimited'],
                server_traffic_limits={'unlimited': {'traffic_limit_gb': 0}},
            )
        )
        await db.flush()
        db.add(
            models.Subscription(
                id=42,
                user_id=1,
                tariff_id=1,
                status='active',
                end_date=datetime.fromisoformat('2027-03-01T10:14:15+00:00'),
                device_limit=3,
                traffic_limit_gb=150,
                remnawave_short_id='quazar-test',
            )
        )
        await db.commit()
    result = await env.client.post('/cabinet/admin/snow-event/quazar', json={'source_tariff_id': 1})
    assert result.status_code == 200, result.text
    return result.json()['tariff_id']


@pytest.mark.asyncio
async def test_quazar_26_unique_days_permanent_hidden_no_subscription_change(env, monkeypatch):
    target = await tariffs(env)
    now = datetime.fromisoformat('2026-12-26T12:00:00+03:00')
    monkeypatch.setattr(service, 'clock', lambda: now)
    monkeypatch.setattr(
        service,
        'real_subscriptions',
        AsyncMock(return_value=([{'id': 42, 'name': 'Гипердрайв', 'daily': False, 'traffic': True}], True)),
    )
    async with env.sessions() as db:
        ctx = await service.context(db, SimpleNamespace(id=1, status='active'))
        ctx.progress['days'] = {f'2026-12-{day:02}': {'game': True} for day in range(1, 26)}
        await ctx.unlock_quazar()
        await ctx.save()
        assert await db.get(models.SnowEventEntitlement, 1) is None
    async with env.sessions() as db:
        ctx = await service.context(db, SimpleNamespace(id=1, status='active'))
        ctx.progress['days']['2026-12-26'] = {'game': True}
        await ctx.unlock_quazar()
        await ctx.save()
    state = (await env.client.get('/cabinet/snow-event')).json()
    assert state['quazar']['earned'] and not state['quazar']['available']
    from app.database.crud.tariff import get_tariff_by_id, get_tariffs_for_user

    async with env.sessions() as db:
        assert not (await get_tariff_by_id(db, target)).is_active
        assert await get_tariff_by_id(db, target, user_id=1) is None
        assert target not in [t.id for t in await get_tariffs_for_user(db, user_id=2)]
        sub = await db.get(models.Subscription, 42)
        assert sub.tariff_id == 1 and sub.end_date == datetime.fromisoformat('2027-03-01T10:14:15+00:00')
        assert (await db.get(models.User, 1)).balance_kopeks == 12345
    now = datetime.fromisoformat('2027-03-31T12:00:00+03:00')
    async with env.sessions() as db:
        assert (await get_tariff_by_id(db, target, user_id=1)).is_active
        assert target in [t.id for t in await get_tariffs_for_user(db, user_id=1)]
        assert await get_tariff_by_id(db, target, user_id=2) is None
    async with env.sessions() as db:
        assert (await db.get(models.Tariff, target)).is_active is False


@pytest.mark.asyncio
async def test_quazar_final_db_guard_rejects_unauthorized_and_early_checkout(env, monkeypatch):
    target = await tariffs(env)
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-31T12:00:00+03:00'))
    async with env.sessions() as db:
        db.add(
            models.Subscription(
                user_id=2,
                tariff_id=target,
                status='active',
                end_date=service.clock() + timedelta(days=30),
                remnawave_short_id='forged',
            )
        )
        with pytest.raises(ValueError, match='Квазар'):
            await db.commit()
        await db.rollback()
        assert await db.scalar(select(func.count()).select_from(models.Subscription)) == 1
    async with env.sessions() as db:
        db.add(models.SnowEventEntitlement(user_id=2, data={'price_kopeks': 18000}))
        await db.commit()
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-30T23:59:59+03:00'))
    async with env.sessions() as db:
        db.add(
            models.Subscription(
                user_id=2,
                tariff_id=target,
                status='active',
                end_date=service.clock() + timedelta(days=30),
                remnawave_short_id='early',
            )
        )
        with pytest.raises(ValueError, match='Квазар'):
            await db.commit()


@pytest.mark.asyncio
async def test_quazar_fixed_price_and_real_preview_switch_math(env, monkeypatch):
    target = await tariffs(env)
    from app.services.pricing_engine import pricing_engine

    async with env.sessions() as db:
        tariff = await db.get(models.Tariff, target)
        price = await pricing_engine.calculate_tariff_purchase_price(
            tariff, 30, device_limit=5, user=SimpleNamespace(promo_offer_discount_percent=100)
        )
        assert price.final_total == 18000 and price.promo_offer_discount == 0
    path = await preview(env, '2026-12-31')
    await env.client.patch(
        path,
        json={'date': '2026-12-31T12:00:00+03:00', 'subscription': 'active', 'tariff': 'orbita', 'completed_days': 26},
    )
    quote = await action(env, path, {'action': 'quazar_preview_quote'})
    assert quote['before_end'] == quote['after_end']
    assert quote['cost_kopeks'] == 18000  # 60 paid days × (180-90)/30
    await action(env, path, {'action': 'quazar_preview_switch'})
    state = (await env.client.get(path)).json()
    assert state['quazar']['preview_subscription']['tariff_id'] == target
    async with env.sessions() as db:
        assert (await db.get(models.Subscription, 42)).tariff_id == 1
        assert (await db.get(models.User, 1)).balance_kopeks == 12345


@pytest.mark.asyncio
async def test_real_six_hour_grant_and_audit_restoration(env, monkeypatch):
    await tariffs(env)
    now = datetime.fromisoformat('2026-12-15T12:00:00+03:00')
    monkeypatch.setattr(service, 'clock', lambda: now)
    async with env.sessions() as db:
        ctx = await service.context(db, await db.get(models.User, 1))
        ctx.credit(100)
        await ctx.save()
    response = await env.client.post(
        '/cabinet/snow-event/actions',
        json={
            'action': 'claim',
            'reward_id': 'gift_20',
            'subscription_id': 42,
            'option': 'hours',
            'request_id': 'six-hour-request-test',
        },
    )
    assert response.status_code == 200, response.text
    async with env.sessions() as db:
        sub = await db.get(models.Subscription, 42)
        assert sub.end_date == datetime.fromisoformat('2027-03-01T16:14:15+00:00')
    response = await env.client.post(
        '/cabinet/admin/snow-event/incidents',
        json={
            'start': '2026-12-14',
            'end': '2026-12-14',
            'reason': 'Подтверждённая недоступность API во время обслуживания',
        },
    )
    assert response.status_code == 200, response.text
    body = {
        'user_id': 1,
        'day': '2026-12-14',
        'incident_id': response.json()['id'],
        'reason': 'Восстановлено после подтверждённой недоступности API',
    }
    for _ in range(2):
        assert (await env.client.post('/cabinet/admin/snow-event/restore-day', json=body)).status_code == 200
    async with env.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(models.SnowEventAudit)) == 1
        assert (await db.get(models.SnowEventParticipant, 1)).earned == 115


@pytest.mark.asyncio
async def test_full_december_economy_exact_720_and_unique_quazar_days(env, monkeypatch):
    path = await preview(env, '2026-12-01')
    for day in range(1, 32):
        wall = datetime.fromisoformat(f'2026-12-{day:02}T12:00:00+03:00')

        def set_clock(value):
            monkeypatch.setattr(service, 'clock', lambda: value)

        set_clock(wall)
        response = await env.client.patch(path, json={'date': wall.isoformat(), 'subscription': 'active'})
        assert response.status_code == 200
        await action(env, path, {'action': 'visit'})
        game = await action(env, path, {'action': 'start'})
        await solve(env, path, game, wall, set_clock)
    state = (await env.client.get(path)).json()
    assert state['progress']['earned'] == 720
    assert state['progress']['balance'] == 720
    assert state['world']['total'] == 720
    assert state['completed_days'] == 31 and state['quazar']['earned']
    assert len(state['progress']['weeks']) == 4
    assert [e['threshold'] for e in state['world']['events']] == [100, 200, 300, 400, 500, 600, 700]
    assert all('completed_at' in value for value in state['progress']['days'].values())


@pytest.mark.asyncio
async def test_real_25_milestones_record_server_dates_and_no_bonus_feedback(env, monkeypatch):
    wall = datetime.fromisoformat('2026-12-15T12:00:00+03:00')
    monkeypatch.setattr(service, 'clock', lambda: wall)
    monkeypatch.setattr(service, 'real_subscriptions', AsyncMock(return_value=([], False)))
    async with env.sessions() as db:
        ctx = await service.context(db, SimpleNamespace(id=1, status='active'))
        for _ in range(1000):
            ctx.credit(5)
        ctx.credit(80, contribution=False)
        await ctx.save()
    async with env.sessions() as db:
        world = (await db.get(models.SnowEventWorld, 1)).data
        assert len(world['events']) == 25
        assert world['total'] == 5000
        assert all(item['at'] == wall.isoformat() for item in world['events'])
        player = await db.get(models.SnowEventParticipant, 1)
        assert player.earned == 5000 and player.data['balance'] == 5080


@pytest.mark.asyncio
async def test_quazar_source_requires_explicit_unlimited_and_mixed_servers(env):
    await tariffs(env)
    result = await env.client.post('/cabinet/admin/snow-event/quazar', json={'source_tariff_id': 2})
    assert result.status_code == 422
    async with env.sessions() as db:
        source = await db.get(models.Tariff, 1)
        source.server_traffic_limits = {}
        await db.commit()
    result = await env.client.post('/cabinet/admin/snow-event/quazar', json={'source_tariff_id': 1})
    assert result.status_code == 422
    async with env.sessions() as db:
        target = (await db.scalars(select(models.Tariff).where(models.Tariff.panel_tag == 'XSG_QUAZAR'))).one()
        assert not target.is_active and target.server_traffic_limits['unlimited']['traffic_limit_gb'] == 0


@pytest.mark.asyncio
async def test_upgrade_legacy_unpublished_rules_preserves_live_user_data(env, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_loader('snow_schema', loader=None)
    schema = importlib.util.module_from_spec(spec)
    exec(compile(repo_source('scripts/xsg-snow-schema.py'), 'xsg-snow-schema.py', 'exec'), schema.__dict__)  # noqa: S102 -- trusted repository source under test
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-11-28T12:00:00+03:00'))
    async with env.sessions() as db:
        old = service.default_config()
        old.pop('version')
        old['goal'] = 10000
        db.add(models.SnowEventConfig(id=1, version=0, data=old))
        await db.commit()
        await schema.upgrade_rules(db)
    async with env.sessions() as db:
        assert (await db.get(models.SnowEventConfig, 1)).data['version'] == 2
        assert (await db.get(models.SnowEventWorld, 1)).data['total'] == 0
        config = await db.get(models.SnowEventConfig, 1)
        config.data = {'starts_at': service.START, 'version': 1}
        db.add(models.SnowEventParticipant(user_id=1, earned=5, version=0, data=service.empty_progress()))
        await db.commit()
        with pytest.raises(RuntimeError, match='explicit economy migration'):
            await schema.upgrade_rules(db)
        await db.rollback()
    async with env.sessions() as db:
        assert (await db.get(models.SnowEventParticipant, 1)).earned == 5
        assert (await db.get(models.SnowEventConfig, 1)).data['version'] == 1


@pytest.mark.asyncio
async def test_two_real_users_share_one_counter_without_lost_visits(env, monkeypatch):
    import asyncio

    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-01T12:00:00+03:00'))
    monkeypatch.setattr(
        service,
        'real_subscriptions',
        AsyncMock(return_value=([{'id': 42, 'name': 'Тариф', 'daily': False, 'traffic': True}], True)),
    )
    async with env.sessions() as db:
        db.add_all([models.User(id=1, status='active'), models.User(id=2, status='active')])
        await db.commit()
    responses = await asyncio.gather(
        *(
            env.client.post('/cabinet/snow-event/actions', json={'action': 'visit'}, headers={'X-Test-User': str(user)})
            for user in [1, 2, 1, 2]
        )
    )
    assert all(r.status_code in (200, 409) for r in responses)
    for user in [1, 2]:
        assert (
            await env.client.post(
                '/cabinet/snow-event/actions', json={'action': 'visit'}, headers={'X-Test-User': str(user)}
            )
        ).status_code == 200
        state = (await env.client.get('/cabinet/snow-event', headers={'X-Test-User': str(user)})).json()
        assert state['progress']['balance'] == 5
    for user in [1, 2]:
        state = (await env.client.get('/cabinet/snow-event', headers={'X-Test-User': str(user)})).json()
        assert state['world']['total'] == state['global_earned'] == 10


@pytest.mark.asyncio
async def test_preview_reset_and_seed_26_use_new_progress_and_scenario_date(env):
    path = await preview(env, '2026-11-27')
    response = await env.client.patch(
        path, json={'date': '2026-12-31T12:00:00+03:00', 'subscription': 'active', 'reset': True, 'completed_days': 26}
    )
    assert response.status_code == 200
    state = (await env.client.get(path)).json()
    assert state['completed_days'] == 26 and state['quazar']['earned']
    assert state['quazar']['earned_at'] == '2026-12-31T12:00:00+03:00'
    await env.client.patch(
        path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'reset': True, 'completed_days': 0}
    )
    state = (await env.client.get(path)).json()
    assert state['completed_days'] == 0 and not state['quazar']['earned']


@pytest.mark.asyncio
async def test_gift_extends_paid_time_without_charge_or_autopay_changes(env, monkeypatch):
    from app.utils.subscription_time import ends_within_days

    await tariffs(env)
    now = datetime.fromisoformat('2026-12-15T12:00:00+03:00')
    monkeypatch.setattr(service, 'clock', lambda: now)
    async with env.sessions() as db:
        sub = await db.get(models.Subscription, 42)
        sub.end_date = (now + timedelta(days=2)).astimezone(service.UTC)
        sub.autopay_enabled = True
        sub.autopay_days_before = 3
        before = sub.end_date
        await db.commit()
        ctx = await service.context(db, await db.get(models.User, 1))
        ctx.credit(300)
        await ctx.save()
    assert ends_within_days(before, 3, now)
    for reward, request in [
        ('gift_20', 'free-six-hours-without-payment'),
        ('gift_190', 'free-five-days-without-payment'),
    ]:
        body = {'action': 'claim', 'reward_id': reward, 'subscription_id': 42, 'option': 'hours', 'request_id': request}
        for _ in range(2):
            response = await env.client.post('/cabinet/snow-event/actions', json=body)
            assert response.status_code == 200, response.text
    async with env.sessions() as db:
        sub = await db.get(models.Subscription, 42)
        assert sub.end_date == before + timedelta(days=5, hours=6)
        assert (await db.get(models.User, 1)).balance_kopeks == 12345
        assert sub.tariff_id == 1 and sub.device_limit == 3
        assert sub.autopay_enabled is True and sub.autopay_days_before == 3
        assert sub.last_daily_charge_at is None
        assert not ends_within_days(sub.end_date, 3, now)
        assert await db.scalar(select(func.count()).select_from(models.Transaction)) == 0
        assert await db.scalar(select(func.count()).select_from(models.SnowEventDelivery)) == 2
        player = await db.get(models.SnowEventParticipant, 1)
        assert player.data['balance'] == 90 and player.earned == 300
        assert 'daily_credits' not in player.data


@pytest.mark.asyncio
async def test_vote_results_absent_before_start_and_last_round_closed_in_january(env):
    path = await preview(env, '2026-11-27')
    assert (await env.client.get(path)).json()['world']['vote']['results'] == []
    await env.client.patch(path, json={'date': '2027-01-01T12:00:00+03:00', 'subscription': 'active'})
    results = (await env.client.get(path)).json()['world']['vote']['results']
    assert [r['week'] for r in results] == [0, 1, 2, 3]
    assert all(r['choice'] == 'plaza' for r in results)
