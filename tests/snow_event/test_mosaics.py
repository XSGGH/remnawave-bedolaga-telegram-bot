import asyncio
from datetime import datetime

import pytest
from conftest import models
from test_event import preview

from app.services import snow_mosaic_context as adapter


@pytest.mark.asyncio
async def test_pair_rewards_replays_and_private_deck(env, monkeypatch):
    path = await preview(env, '2026-12-01')
    tick = [1000000.0]
    monkeypatch.setattr(adapter, 'game_clock', lambda: tick[0])

    async def call(body):
        r = await env.client.post(path + '/mosaics/actions', json=body)
        assert r.status_code == 200, r.text
        return r.json()['result']

    for attempt_number, elapsed in enumerate((100, 60, 25)):
        tick[0] += 200
        game = await call({'action': 'start'})
        assert all(v is None for v in game['cards'])
        state = (await env.client.get(path)).json()
        assert 'mosaics' not in state['progress']
        assert 'cards' not in str(state['mosaics']['chapters'])
        async with env.sessions() as db:
            row = await db.get(models.SnowEventPreview, path.split('/')[-1])
            cards = row.data['progress']['mosaics']['days']['2026-12-01']['attempts'][-1]['cards']
        move = 0
        last = None
        for symbol in sorted(set(cards)):
            for index, value in enumerate(cards):
                if value != symbol:
                    continue
                move += 1
                tick[0] += elapsed / 12
                body = {
                    'action': 'flip',
                    'attempt_id': game['id'],
                    'index': index,
                    'request_id': f'move-{attempt_number}-{move:015}',
                }
                result = await call(body)
                last = body
        assert result['earned'] == 10
        assert result['contribution'] == (attempt_number == 0)
        before = (await env.client.get(path)).json()
        replay = await call(last)
        assert replay == result
        after = (await env.client.get(path)).json()
        assert after['progress']['balance'] == before['progress']['balance'] == (attempt_number + 1) * 10
    state = (await env.client.get(path)).json()
    assert state['mosaics']['best'] == 30
    assert state['mosaics']['personal_contributions'] == 1
    assert state['mosaics']['chapters'][0]['count'] == 1
    assert state['world']['total'] == 0
    assert state['progress']['balance'] == 30
    assert (await env.client.post(path + '/mosaics/actions', json={'action': 'start'})).status_code == 409
    old = await env.client.post(path + '/actions', json={'action': 'start'})
    assert old.status_code == 410


@pytest.mark.asyncio
async def test_subscription_dates_tiles_and_owner(env):
    path = await preview(env, '2026-11-30')
    assert (await env.client.post(path + '/mosaics/actions', json={'action': 'start'})).status_code == 403
    await env.client.patch(path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'none'})
    assert (await env.client.post(path + '/mosaics/actions', json={'action': 'start'})).status_code == 403
    await env.client.patch(
        path, json={'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'mosaic_count': 144}
    )
    assert (await env.client.get(path + '/mosaics/niveya/tiles/0')).status_code == 200
    assert (await env.client.get(path + '/mosaics/domira/tiles/0')).status_code == 404
    assert (await env.client.get(path + '/mosaics/niveya/tiles/36')).status_code == 404
    assert (await env.client.get(path, headers={'X-Test-User': '2'})).status_code == 404
    assert (
        await env.client.post(path + '/mosaics/actions', json={'action': 'start'}, headers={'X-Test-Admin': 'no'})
    ).status_code == 403
    assert (
        await env.client.post(
            '/cabinet/admin/snow-event/mosaics',
            json={'action': 'correct', 'reason': 'test reason', 'mosaic_id': 'niveya', 'delta': 1},
            headers={'X-Test-Admin': 'no'},
        )
    ).status_code == 403
    await env.client.patch(
        path, json={'date': '2026-12-30T12:00:00+03:00', 'subscription': 'active', 'mosaic_count': 264}
    )
    state = (await env.client.get(path)).json()['mosaics']
    assert len(state['chapters'][6]['tiles']) == 48
    assert state['chapters'][6]['story']
    await env.client.patch(path, json={'date': '2026-12-31T12:00:00+03:00', 'subscription': 'active'})
    state = (await env.client.get(path)).json()['mosaics']
    assert len(state['chapters'][6]['tiles']) == 48
    assert state['chapters'][6]['story']


@pytest.mark.asyncio
async def test_ten_real_users_last_piece_and_retries_are_atomic(env, monkeypatch):
    from unittest.mock import AsyncMock

    from conftest import service

    from app.services import snow_mosaics as domain

    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-01T12:00:00+03:00'))
    monkeypatch.setattr(
        service,
        'real_subscriptions',
        AsyncMock(return_value=([{'id': 1, 'daily': False, 'traffic': True, 'name': 'paid'}], True)),
    )
    tick = [1000000.0]
    monkeypatch.setattr(adapter, 'game_clock', lambda: tick[0])
    await env.client.get('/cabinet/snow-event')
    async with env.sessions() as db:
        row = await db.get(models.SnowEventWorld, 1)
        data = dict(row.data)
        world = domain.empty_world()
        world['counts']['niveya'] = 35
        data['mosaics'] = world
        row.data = data
        await db.commit()
    pending = []
    for user in range(1, 11):
        tick[0] = 1000000.0  # All ten games start together.
        headers = {'X-Test-User': str(user)}
        response = await env.client.post(
            '/cabinet/snow-event/mosaics/actions', json={'action': 'start'}, headers=headers
        )
        assert response.status_code == 200, response.text
        attempt = response.json()['result']['id']
        async with env.sessions() as db:
            row = await db.get(models.SnowEventParticipant, user)
            cards = row.data['mosaics']['days']['2026-12-01']['attempts'][0]['cards']
        indices = [i for symbol in sorted(set(cards)) for i, v in enumerate(cards) if v == symbol]
        for step, index in enumerate(indices):
            tick[0] += 1
            body = {
                'action': 'flip',
                'attempt_id': attempt,
                'index': index,
                'request_id': f'user-{user}-move-{step:016}',
            }
            if step == 11:
                pending.append((headers, body))
                continue
            r = await env.client.post('/cabinet/snow-event/mosaics/actions', json=body, headers=headers)
            assert r.status_code == 200, r.text
    tick[0] += 1
    responses = await asyncio.gather(
        *(
            env.client.post('/cabinet/snow-event/mosaics/actions', json=body, headers=headers)
            for headers, body in pending
        )
    )
    for (headers, body), response in zip(pending, responses, strict=True):
        if response.status_code == 409:
            tick[0] += 1
            response = await env.client.post('/cabinet/snow-event/mosaics/actions', json=body, headers=headers)
        assert response.status_code == 200, response.text
        tick[0] += 1
        assert (
            await env.client.post('/cabinet/snow-event/mosaics/actions', json=body, headers=headers)
        ).status_code == 200
    async with env.sessions() as db:
        world = (await db.get(models.SnowEventWorld, 1)).data['mosaics']
        assert world['counts']['niveya'] == 36
        assert world['counts']['solaria'] == 9 and len(world['contributions']) == 10
        for user in range(1, 11):
            assert (await db.get(models.SnowEventParticipant, user)).data['balance'] == 30


@pytest.mark.asyncio
async def test_bonus_art_enable_and_audit(env, monkeypatch, tmp_path):
    import io

    from conftest import service
    from PIL import Image

    monkeypatch.setattr(adapter, 'BONUS_ROOT', tmp_path)
    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-15T12:00:00+03:00'))
    spec = {
        'id': 'bonus-test',
        'title': 'Test',
        'caption': 'Test',
        'story': 'Test',
        'image': 'bonus-test',
        'columns': 6,
        'rows': 4,
        'start': '2026-12-11',
        'finale': '2026-12-11',
        'kind': 'bonus',
        'order': 10,
        'active': False,
    }
    body = {'action': 'bonus', 'reason': 'Test provisioning', 'spec': spec}
    assert (await env.client.post('/cabinet/admin/snow-event/mosaics', json=body)).status_code == 200
    image = Image.new('RGB', (600, 400), 'red')
    stream = io.BytesIO()
    image.save(stream, format='PNG')
    result = await env.client.put(
        '/cabinet/admin/snow-event/mosaics/art/bonus-test?columns=6&rows=4&reason=Test%20art',
        content=stream.getvalue(),
        headers={'Content-Type': 'image/png'},
    )
    assert result.status_code == 200, result.text
    spec['active'] = True
    response = await env.client.post('/cabinet/admin/snow-event/mosaics', json=body)
    assert response.status_code == 200, response.text
    assert (
        await env.client.put(
            '/cabinet/admin/snow-event/mosaics/art/bonus-test?reason=Replace', content=stream.getvalue()
        )
    ).status_code == 409
    stats = (await env.client.get('/cabinet/admin/snow-event/mosaics')).json()
    assert len(stats['audit']) == 3
    assert stats['chapters'][-1]['image_width'] == 600


@pytest.mark.asyncio
async def test_seven_planets_forecast_and_isolated_reserve(env, monkeypatch):
    from conftest import service

    monkeypatch.setattr(service, 'clock', lambda: datetime.fromisoformat('2026-12-01T00:00:00+03:00'))
    before = (await env.client.get('/cabinet/snow-event')).json()
    report = (await env.client.get('/cabinet/admin/snow-event/mosaics')).json()
    assert [c['total'] for c in report['chapters']] == [36] * 6 + [48]
    assert {k: v['date'] for k, v in report['scenarios'].items()} == {
        '5': '2027-01-22',
        '8': '2027-01-02',
        '9': '2026-12-30',
        '10': '2026-12-27',
    }
    assert not report['scenarios']['8']['on_time']
    path = await preview(env, '2026-12-27')
    payload = {
        'date': '2026-12-27T12:00:00+03:00',
        'subscription': 'active',
        'planet': 'domira',
        'mosaic_count': 264,
        'reserve_count': 46,
    }
    assert (await env.client.patch(path, json=payload)).status_code == 200
    state = (await env.client.get(path)).json()
    assert state['preview_planet'] == 'domira'
    assert state['mosaics']['home_lights'] == 9 and not state['mosaics']['epilogue']
    assert sum(len(c['tiles']) for c in state['mosaics']['chapters']) == 264
    payload['subscription'] = 'expired'
    await env.client.patch(path, json=payload)
    assert (await env.client.post(path + '/mosaics/actions', json={'action': 'start'})).status_code == 403
    assert (await env.client.get(path)).json()['mosaics']['home_lights'] == 9
    payload['subscription'] = 'renewed'
    await env.client.patch(path, json=payload)
    assert (await env.client.post(path + '/mosaics/actions', json={'action': 'start'})).status_code == 200
    after = (await env.client.get('/cabinet/snow-event')).json()
    assert after['mosaics']['reserve'] == before['mosaics']['reserve'] == 0
    assert after['progress']['balance'] == before['progress']['balance']
    assert after['mosaics']['today_players'] == before['mosaics']['today_players']


@pytest.mark.asyncio
async def test_final_friend_tiles_stay_private_and_full_image_is_not_public(env):
    path = await preview(env, '2026-12-15')
    payload = {'date': '2026-12-15T12:00:00+03:00', 'subscription': 'active', 'planet': 'domira', 'mosaic_count': 255}
    await env.client.patch(path, json=payload)
    state = (await env.client.get(path)).json()['mosaics']['chapters'][6]
    hidden = [22, 30, 38, 36, 37, 21, 20, 29, 28]
    assert not set(hidden) & set(state['tiles']) and state['story'] is None
    for tile in hidden:
        assert (await env.client.get(path + f'/mosaics/domira/tiles/{tile}')).status_code == 404
    assert (await env.client.get(path + '/mosaics/domira.webp')).status_code == 404
    payload['mosaic_count'] = 264
    await env.client.patch(path, json=payload)
    for tile in hidden:
        response = await env.client.get(path + f'/mosaics/domira/tiles/{tile}')
        assert response.status_code == 200 and response.headers['content-type'] == 'image/webp'
        assert 'no-store' in response.headers['cache-control']
