import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import echo, models, service
from sqlalchemy import func, select


async def preview(env, date='2026-12-15', subscription='active'):
    result = await env.client.post(
        '/cabinet/admin/snow-event/previews', json={'date': f'{date}T12:00:00+03:00', 'subscription': subscription}
    )
    assert result.status_code == 200, result.text
    return '/cabinet/admin/snow-event/previews/' + result.json()['id']


@pytest.mark.parametrize(
    ('date', 'expected'),
    [
        ('2026-11-30T23:59:59+03:00', 'upcoming'),
        ('2026-12-01T00:00:00+03:00', 'active'),
        ('2026-12-31T23:59:59+03:00', 'active'),
        ('2027-01-01T00:00:00+03:00', 'shop_only'),
        ('2027-01-07T23:59:59+03:00', 'shop_only'),
        ('2027-01-08T00:00:00+03:00', 'finished'),
        ('2026-11-30T21:00:00+00:00', 'active'),
    ],
)
def test_phase_boundaries(date, expected):
    assert service.phase(datetime.fromisoformat(date), service.default_config()) == expected


@pytest.mark.asyncio
async def test_preview_auth_and_ownership(env):
    path = await preview(env)
    for suffix, verb, body in [
        ('', 'get', None),
        ('/actions', 'post', {'action': 'checkin'}),
        ('', 'patch', {'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active'}),
    ]:
        result = await env.client.request(verb, path + suffix, json=body, headers={'X-Test-Admin': 'no'})
        assert result.status_code == 403
        result = await env.client.request(verb, path + suffix, json=body, headers={'X-Test-User': '2'})
        assert result.status_code == 404
    result = await env.client.post(
        '/cabinet/admin/snow-event/previews',
        json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active'},
        headers={'X-Test-Admin': 'no'},
    )
    assert result.status_code == 403


@pytest.mark.asyncio
async def test_unauthenticated_user_and_preview_routes_denied(env):
    for route, method, body in [
        ('/cabinet/snow-event', 'GET', None),
        ('/cabinet/snow-event/actions', 'POST', {'action': 'checkin'}),
        ('/cabinet/admin/snow-event', 'GET', None),
    ]:
        result = await env.client.request(method, route, json=body, headers={'X-Test-User': ''})
        assert result.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize('subscription', ['none', 'expired'])
async def test_inactive_cannot_mutate_anything(env, subscription):
    path = await preview(env, subscription=subscription)
    for body in [
        {'action': 'checkin'},
        {'action': 'start'},
        {'action': 'hit'},
        {'action': 'finish'},
        {'action': 'purchase', 'reward_id': 'gift_20', 'request_id': 'request-never-allowed'},
    ]:
        response = await env.client.post(path + '/actions', json=body)
        assert response.status_code == 403
    assert (await env.client.get(path)).json()['progress']['earned'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('date', ['2026-11-27', '2026-11-30', '2027-01-08'])
async def test_dates_deny_games_and_shop(env, date):
    path = await preview(env, date=date)
    for action in ['checkin', 'start', 'finish', 'purchase']:
        response = await env.client.post(
            path + '/actions', json={'action': action, 'reward_id': 'gift_20', 'request_id': 'some-request-identifier'}
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_expiry_renewal_and_reset_preserve_real_isolation(env):
    path = await preview(env)
    assert (await env.client.post(path + '/actions', json={'action': 'checkin'})).status_code == 200
    for subscription in ['expired', 'none', 'renewed', 'active']:
        response = await env.client.patch(
            path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': subscription}
        )
        assert response.status_code == 200
        assert (await env.client.get(path)).json()['progress']['balance'] == 5
    assert (await env.client.post(path + '/actions', json={'action': 'checkin'})).status_code == 200
    assert (await env.client.get(path)).json()['progress']['balance'] == 5
    await env.client.patch(path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'reset': True})
    assert (await env.client.get(path)).json()['progress']['balance'] == 0
    async with env.sessions() as db:
        for model in [models.SnowEventParticipant, models.SnowEventDelivery, models.User, models.Subscription]:
            assert await db.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.asyncio
async def test_concurrent_claim_and_redemption_are_once(env):
    path = await preview(env)
    results = await asyncio.gather(*(env.client.post(path + '/actions', json={'action': 'checkin'}) for _ in range(10)))
    assert all(r.status_code in (200, 409) for r in results)
    assert (await env.client.get(path)).json()['progress']['balance'] == 5
    await env.client.patch(
        path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'balance_delta': 45}
    )
    body = {'action': 'purchase', 'reward_id': 'gift_45', 'request_id': 'purchase-one-request', 'subscription_id': 0, 'option':'hours'}
    results = await asyncio.gather(*(env.client.post(path + '/actions', json=body) for _ in range(8)))
    assert all(r.status_code in (200, 409) for r in results)
    state = (await env.client.get(path)).json()
    assert state['progress']['balance'] == 5
    assert state['progress']['earned'] == 50
    assert len(state['progress']['receipts']) == 1
    assert state['progress']['receipts'][0]['test'] is True
    assert (
        await env.client.post(path + '/actions', json={**body, 'request_id': 'purchase-other-request'})
    ).status_code == 409
    async with env.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(models.SnowEventDelivery)) == 0


@pytest.mark.asyncio
async def test_game_server_timing_replay_and_no_fake_score(env, monkeypatch):
    path = await preview(env,'2026-12-01')
    wall = datetime.fromisoformat('2026-11-27T12:00:00+03:00')
    monkeypatch.setattr(service, 'clock', lambda: wall)
    response = await env.client.post(path + '/actions', json={'action': 'start'})
    game = response.json()['result']
    assert (
        await env.client.post(path + '/actions', json={'action': 'finish', 'attempt_id': game['id']})
    ).status_code == 409
    assert (await env.client.post(path + '/actions', json={'action': 'finish', 'score': 10000})).status_code == 422
    assert (
        await env.client.post(
            path + '/actions', json={'action': 'hit', 'attempt_id': game['id'], 'target_id': game['targets'][0]['id']}
        )
    ).json()['result']['correct'] is False
    base = wall
    for target in game['targets'][:7]:
        wall = base + timedelta(seconds=target['at'] + 0.2)
        body = {'action': 'hit', 'attempt_id': game['id'], 'target_id': target['id']}
        assert (await env.client.post(path + '/actions', json=body)).status_code == 200
        assert (await env.client.post(path + '/actions', json=body)).json()['result']['caught'] <= 7
    wall = base + timedelta(seconds=21)
    body = {'action': 'finish', 'attempt_id': game['id']}
    assert (await env.client.post(path + '/actions', json=body)).json()['result']['earned'] == 15
    assert (await env.client.post(path + '/actions', json=body)).json()['result']['earned'] == 0
    assert (await env.client.get(path)).json()['progress']['earned'] == 15


@pytest.mark.asyncio
async def test_month_maximum_weekly_rewards_and_january_shop(env, monkeypatch):
    path = await preview(env, '2026-12-01')
    for day in range(1, 32):
        await env.client.patch(path, json={'date': f'2026-12-{day:02}T12:00:00+03:00', 'subscription': 'active'})
        await env.client.post(path + '/actions', json={'action': 'checkin'})
        async with env.sessions() as db:
            ctx = await service.context(db, SimpleNamespace(id=1), path.split('/')[-1])
            ctx.progress['attempt'] = {
                'id': 'verified-attempt',
                'day': ctx.day,
                'started': service.clock().timestamp() - 20,
                'hits': ['1', '2', '3', '4', '5', '6', '7'],
                'targets': [], 'kind':'catch', 'required':7,
            }
            await ctx.save()
        response = await env.client.post(path + '/actions', json={'action': 'finish', 'attempt_id': 'verified-attempt'})
        assert response.status_code == 200, response.text
    state = (await env.client.get(path)).json()
    assert state['progress']['earned'] == 720
    assert state['progress']['weeks'] == [0, 1, 2, 3]
    await env.client.patch(path, json={'date': '2027-01-01T12:00:00+03:00', 'subscription': 'active'})
    assert (await env.client.post(path + '/actions', json={'action': 'checkin'})).status_code == 403
    assert (
        await env.client.post(
            path + '/actions', json={'action': 'purchase', 'reward_id': 'gift_20', 'request_id': 'january-shop-request', 'option':'hours', 'subscription_id':0}
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_real_global_excludes_preview_and_no_client_time(env, monkeypatch):
    monkeypatch.setattr(service, 'real_subscriptions', AsyncMock(return_value=([{'id': 42}], True)))
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-01T00:00:00+03:00'))
    assert (await env.client.post('/cabinet/snow-event/actions', json={'action': 'checkin'})).status_code == 200
    path = await preview(env)
    await env.client.patch(
        path,
        json={
            'date': '2026-12-15T12:00:00+03:00',
            'subscription': 'active',
            'balance_delta': 545,
            'global_earned': 10000,
        },
    )
    state = (await env.client.get('/cabinet/snow-event')).json()
    assert state['global_earned'] == 5
    assert state['progress']['balance'] == 5
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-11-30T23:59:59+03:00'))
    response = await env.client.post(
        '/cabinet/snow-event/actions?preview=true&date=2026-12-15', json={'action': 'start'}
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_real_reward_grant_atomic_failure_and_once(env, monkeypatch):
    from app.services import snow_event_rewards

    monkeypatch.setattr(
        service, 'real_subscriptions', AsyncMock(return_value=([{'id': 42, 'daily': False, 'traffic': True}], True))
    )
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-15T12:00:00+03:00'))
    async with env.sessions() as db:
        ctx = await service.context(db, SimpleNamespace(id=1))
        ctx.credit(545)
        await ctx.save()
    failed = AsyncMock(side_effect=RuntimeError('grant failed before commit'))
    monkeypatch.setattr(snow_event_rewards, 'grant_reward', failed)
    async with env.sessions() as db:
        ctx = await service.context(db, SimpleNamespace(id=1))
        with pytest.raises(RuntimeError):
            await ctx.purchase('gift_45', 'failed-request-identifier', 42,'hours')
        await db.rollback()
    assert (await env.client.get('/cabinet/snow-event')).json()['progress']['balance'] == 545
    grant = AsyncMock()
    monkeypatch.setattr(snow_event_rewards, 'grant_reward', grant)
    for _ in range(2):
        response = await env.client.post(
            '/cabinet/snow-event/actions',
            json={
                'action': 'purchase',
                'reward_id': 'gift_45',
                'request_id': 'successful-request-id', 'option':'hours',
                'subscription_id': 42,
            },
        )
        assert response.status_code == 200
    assert grant.await_count == 1
    assert (await env.client.get('/cabinet/snow-event')).json()['progress']['balance'] == 500


@pytest.mark.asyncio
async def test_real_subscription_types_and_grace_filter(env, monkeypatch):
    now = datetime.fromisoformat('2026-12-15T09:00:00+00:00')
    monkeypatch.setattr(service, 'clock', lambda: now)
    async with env.sessions() as db:
        db.add(models.User(id=1, status='active'))
        db.add_all(
            [models.Tariff(id=1, name='Fixed', traffic_limit_gb=300), models.Tariff(id=2, name='Daily', is_daily=True)]
        )
        await db.flush()
        for sub_id, status, end, tariff in [
            (1, 'active', now + timedelta(days=3), 1),
            (2, 'active', now + timedelta(days=1), 2),
            (3, 'expired', now - timedelta(days=1), None),
            (4, 'disabled', now + timedelta(days=3), None),
            (5, 'active', now + timedelta(hours=1), None),
        ]:
            db.add(
                models.Subscription(
                    id=sub_id,
                    user_id=1,
                    tariff_id=tariff,
                    end_date=end,
                    status=status,
                    remnawave_short_id=f'test-{sub_id}',
                    traffic_limit_gb=300,
                )
            )
        await db.commit()

    async def repair(_db, sub):
        return SimpleNamespace(end_at=now - timedelta(days=1)) if sub.id == 5 else None

    monkeypatch.setattr(echo, '_plan', repair)
    state = (await env.client.get('/cabinet/snow-event')).json()
    assert [s['id'] for s in state['subscriptions']] == [1, 2]
    assert state['subscriptions'][1]['daily'] is True
    # Having two subscriptions still gives one daily award.
    for _ in range(2):
        assert (await env.client.post('/cabinet/snow-event/actions', json={'action': 'checkin'})).status_code == 200
    assert (await env.client.get('/cabinet/snow-event')).json()['progress']['earned'] == 5


@pytest.mark.asyncio
async def test_real_adapter_traffic_days_receipts_and_retry(env, monkeypatch):
    import sys
    import types

    from app.services import snow_event_rewards

    now = datetime.fromisoformat('2026-12-15T09:00:00+00:00')
    monkeypatch.setattr(service, 'clock', lambda: now)
    monkeypatch.setattr(echo, '_plan', AsyncMock(return_value=None))
    async with env.sessions() as db:
        db.add(models.User(id=1, status='active', balance_kopeks=12345))
        db.add(models.Tariff(id=1, name='Fixed', traffic_limit_gb=300))
        await db.flush()
        db.add(
            models.Subscription(
                id=42,
                user_id=1,
                tariff_id=1,
                end_date=now + timedelta(days=10),
                status='active',
                remnawave_short_id='real-adapter',
                traffic_limit_gb=300,
            )
        )
        await db.commit()
    async with env.sessions() as db:
        ctx = await service.context(db, SimpleNamespace(id=1, status='active'))
        ctx.credit(545)
        await ctx.save()
    for reward,option in [('gift_80','traffic'),('gift_45','hours')]:
        body = {
            'action': 'purchase',
            'reward_id': reward, 'option':option,
            'request_id': 'real-adapter-' + reward,
            'subscription_id': 42,
        }
        for _ in range(2):
            result = await env.client.post('/cabinet/snow-event/actions', json=body)
            assert result.status_code == 200, result.text
    async with env.sessions() as db:
        sub = await db.get(models.Subscription, 42)
        assert sub.end_date == now + timedelta(days=11)
        assert sub.traffic_limit_gb == 305
        assert sub.purchased_traffic_gb == 5
        assert await db.scalar(select(func.count()).select_from(models.TrafficPurchase)) == 1
        assert (await db.get(models.User, 1)).balance_kopeks == 12345
        assert await db.scalar(select(func.count()).select_from(models.SnowEventDelivery)) == 2
    panel = types.ModuleType('app.services.subscription_service')
    sync = AsyncMock(side_effect=RuntimeError('panel unavailable'))
    panel.SubscriptionService = lambda: SimpleNamespace(update_remnawave_user=sync)
    monkeypatch.setitem(sys.modules, panel.__name__, panel)
    await snow_event_rewards.deliver_pending(env.sessions)
    async with env.sessions() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(models.SnowEventDelivery)
                .where(models.SnowEventDelivery.delivered.is_(True))
            )
            == 0
        )
    sync.side_effect = None
    sync.return_value = SimpleNamespace(id=123)
    await snow_event_rewards.deliver_pending(env.sessions)
    await snow_event_rewards.deliver_pending(env.sessions)
    async with env.sessions() as db:
        sub = await db.get(models.Subscription, 42)
        assert sub.end_date == now + timedelta(days=11)
        assert sub.traffic_limit_gb == 305
        assert (
            await db.scalar(
                select(func.count())
                .select_from(models.SnowEventDelivery)
                .where(models.SnowEventDelivery.delivered.is_(True))
            )
            == 2
        )
    state = (await env.client.get('/cabinet/snow-event')).json()
    assert all(r['status'] == 'granted' for r in state['progress']['receipts'])


@pytest.mark.asyncio
async def test_settings_lock_and_no_forged_date(env, monkeypatch):
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-11-30T23:59:59+03:00'))
    prices = {r['id']: r['cost'] for r in service.REWARDS}
    assert (
        await env.client.patch('/cabinet/admin/snow-event', json={'goal': 1500, 'prices': prices})
    ).status_code == 200
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-01T00:00:00+03:00'))
    assert (
        await env.client.patch('/cabinet/admin/snow-event', json={'goal': 900, 'prices': prices})
    ).status_code == 409
    assert (await env.client.get('/cabinet/admin/snow-event')).json()['config']['goal'] == 1500
