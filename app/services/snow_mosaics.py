"""Seven Planets: deterministic domain engine, independent of legacy station data.

All mutations belong in the existing participant/world CAS transaction. No financial
operations, wall-clock calls, browser scores or station totals are used here.
"""

from __future__ import annotations

import copy
import random
import re
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from app.services.snow_planets import chapters


MSK = ZoneInfo('Europe/Moscow')
VERSION = 2
GAME_SECONDS = 180
SESSION_SECONDS = 10
SYMBOLS = ('scarf', 'mitten', 'ornament', 'snowflake', 'cocoa', 'star')


MAIN = tuple(chapters())


class MosaicError(ValueError):
    pass


def day_at(now: datetime) -> str:
    if now.tzinfo is None:
        raise MosaicError('Требуется серверное время с часовым поясом.')
    return now.astimezone(MSK).date().isoformat()


def empty_world():
    return dict(version=VERSION, counts={}, contributions={}, reserve=[], allocations=[], bonuses=[], audit=[])


def empty_player():
    return dict(days={})


def catalog(world):
    return [dict(item, active=True) for item in MAIN] + copy.deepcopy(world.get('bonuses', []))


def capacity(mosaic):
    return mosaic['columns'] * mosaic['rows']


def tile_order(columns, rows, chapter_id=None):
    # Authored dramatic areas. A dispersed, fixed environmental sequence comes
    # before the clue/hero; the missing friend occupies the last Domira cells.
    endings = {
        'niveya': [14, 15, 20, 21, 26, 27],
        'solaria': [15, 16, 21, 22, 27, 28],
        'orida': [13, 14, 19, 20, 25, 26],
        'marena': [15, 16, 21, 22, 27, 28],
        'lioris': [25, 26, 19, 13, 7, 8, 14, 20],
        'efiria': [14, 15, 20, 21, 26, 27],
        'domira': [22, 30, 38, 36, 37, 21, 20, 29, 28],
    }
    total = columns * rows
    final = [n for n in endings.get(chapter_id, []) if n < total]
    seed = sum(map(ord, chapter_id or 'bonus'))
    environment = [n for n in range(total) if n not in final]
    environment.sort(
        key=lambda n: (1 <= n % columns < columns - 1 and 1 <= n // columns < rows - 1, (n * 17 + seed) % total)
    )
    return environment + final


def needs_upgrade(world):
    # An old image can write its three chapter ids after an operational rollback.
    return world.get('version') != VERSION or bool({'meeting', 'home', 'family'} & world.get('counts', {}).keys())


def upgrade_world(previous):
    if not needs_upgrade(previous):
        return previous
    result = empty_world()
    result['bonuses'] = copy.deepcopy(previous.get('bonuses', []))
    result['art'] = copy.deepcopy(previous.get('art', {}))
    bonus_ids = {b['id'] for b in result['bonuses']}
    for key, entry in sorted(previous.get('contributions', {}).items(), key=lambda item: (item[1]['day'], item[0])):
        if entry.get('mosaic') in bonus_ids:
            result['contributions'][key] = copy.deepcopy(entry)
        else:
            contribute(result, entry['user'], entry['day'])
    for bonus_id in bonus_ids:
        result['counts'][bonus_id] = previous.get('counts', {}).get(bonus_id, 0)
    result['allocations'] = copy.deepcopy(previous.get('allocations', []))
    old_total = (
        sum(previous.get('counts', {}).values())
        + len(previous.get('reserve', []))
        + previous.get('migration_reserve', 0)
    )
    delta = old_total - sum(result['counts'].values()) - len(result['reserve'])
    remaining = delta
    for chapter in MAIN if remaining >= 0 else reversed(MAIN):
        current = result['counts'].get(chapter['id'], 0)
        change = min(remaining, capacity(chapter) - current) if remaining >= 0 else max(remaining, -current)
        result['counts'][chapter['id']] = current + change
        remaining -= change
    if remaining > 0:
        result['migration_reserve'] = remaining
    result['audit'] = copy.deepcopy(previous.get('audit', [])) + [
        dict(
            action='migration',
            reason='Переход к семи планетам: личные награды сохранены, прежний мир архивирован',
            from_version=previous.get('version', 1),
            legacy_total=old_total,
            manual_delta=delta,
        )
    ]
    return result


def active_target(world, day, *, bonus_only=False):
    for item in sorted(catalog(world), key=lambda m: (m['kind'] != 'main', m['order'], m['id'])):
        if bonus_only and item['kind'] != 'bonus':
            continue
        if item['active'] and item['start'] <= day and world['counts'].get(item['id'], 0) < capacity(item):
            return item
    return None


def contribute(world, user_id, day):
    if not '2026-12-01' <= day <= '2026-12-31':
        raise MosaicError('Вклады доступны только в декабре.')
    key = f'{user_id}:{day}'
    if key in world['contributions']:
        return False
    target = active_target(world, day)
    world['contributions'][key] = dict(user=str(user_id), day=day, mosaic=target['id'] if target else None)
    if target:
        world['counts'][target['id']] = world['counts'].get(target['id'], 0) + 1
    else:
        world['reserve'].append(key)
    return True


def apply_reserve(world, day, admin, reason):
    if not reason.strip():
        raise MosaicError('Укажите причину применения резерва.')
    applied = []
    while world['reserve']:
        target = active_target(world, day, bonus_only=True)
        if target is None:
            break
        key = world['reserve'].pop(0)
        world['counts'][target['id']] = world['counts'].get(target['id'], 0) + 1
        world['contributions'][key]['mosaic'] = target['id']
        applied.append(dict(contribution=key, mosaic=target['id']))
    world['allocations'].extend(applied)
    world['audit'].append(dict(action='reserve', admin=str(admin), day=day, reason=reason, count=len(applied)))
    return len(applied)


def configure_bonus(world, spec, day, admin, reason):
    if not reason.strip() or spec.get('kind') != 'bonus':
        raise MosaicError('Нужны причина и дополнительная мозаика.')
    if any(m['id'] == spec['id'] for m in MAIN):
        raise MosaicError('Основные главы неизменяемы.')
    if type(spec.get('active')) is not bool or type(spec.get('order')) is not int:
        raise MosaicError('Статус должен быть true/false, порядок — целым числом.')
    if not isinstance(spec.get('id'), str):
        raise MosaicError('Неверный идентификатор мозаики.')
    for key, limit in (('title', 120), ('caption', 300), ('story', 4000), ('image', 200)):
        if not isinstance(spec.get(key), str) or not spec[key].strip() or len(spec[key]) > limit:
            raise MosaicError('Неверные тексты дополнительной истории.')
    if not re.fullmatch(r'[a-z0-9-]{1,40}', spec.get('id', '')):
        raise MosaicError('Неверный идентификатор мозаики.')
    for field in ('start', 'finale'):
        try:
            datetime.strptime(spec[field], '%Y-%m-%d')
        except (ValueError, KeyError, TypeError):
            raise MosaicError('Неверная дата мозаики.')
    if spec['finale'] < spec['start']:
        raise MosaicError('История не может открыться раньше мозаики.')
    if any(type(spec.get(k)) is not int or spec[k] < 1 for k in ('columns', 'rows')):
        raise MosaicError('Неверная сетка мозаики.')
    if spec['columns'] * spec['rows'] not in (24, 32, 40):
        raise MosaicError('Дополнительная мозаика: 24, 32 или 40 фрагментов.')
    if not spec.get('image') or not spec.get('title') or not spec.get('story'):
        raise MosaicError('Нужны художественный исходник, название и история.')
    previous = next((m for m in world['bonuses'] if m['id'] == spec['id']), None)
    if previous and (previous['active'] or world['counts'].get(spec['id'], 0)):
        raise MosaicError('Опубликованную цель нельзя незаметно изменить.')
    world['bonuses'] = [m for m in world['bonuses'] if m['id'] != spec['id']] + [copy.deepcopy(spec)]
    world['audit'].append(dict(action='bonus', admin=str(admin), day=day, reason=reason, spec=copy.deepcopy(spec)))


def correct(world, mosaic_id, delta, day, admin, reason):
    if not reason.strip() or not isinstance(delta, int):
        raise MosaicError('Укажите причину и целое изменение.')
    item = next((m for m in catalog(world) if m['id'] == mosaic_id), None)
    if item is None or not item['active'] or day < item['start']:
        raise MosaicError('Мозаика ещё недоступна.')
    before = world['counts'].get(mosaic_id, 0)
    if not 0 <= before + delta <= capacity(item):
        raise MosaicError('Корректировка выходит за границы мозаики.')
    world['counts'][mosaic_id] = before + delta
    world['audit'].append(
        dict(
            action='correction',
            admin=str(admin),
            day=day,
            reason=reason,
            mosaic=mosaic_id,
            before=before,
            after=before + delta,
        )
    )


def start(player, now, *, seed=None, tick=None, session=None, used=None):
    tick = now.timestamp() if tick is None else tick
    day = day_at(now)
    if not '2026-12-01' <= day <= '2026-12-31':
        raise MosaicError('Ежедневные игры доступны только в декабре.')
    state = player['days'].setdefault(day, dict(attempts=[], best=0))
    attempts = state['attempts']
    if session:
        if attempts_used(state) != used:
            raise MosaicError('Список попыток обновился. Проверьте состояние игры.')
        if attempts and session_attempt(attempts[-1], tick)['status'] in ('ready', 'paused', 'active'):
            current = attempts[-1]
            if current.get('session') != session:
                raise MosaicError('На сегодня уже сохранена партия. Продолжите её.')
            return session_attempt(current, tick)
    elif attempts and 'session_revision' in attempts[-1] and not attempts[-1]['finished']:
        raise MosaicError('Для продолжения сохранённой партии обновите страницу.')
    if attempts and not attempts[-1]['finished'] and tick - attempts[-1]['started'] <= 180:
        return public_attempt(attempts[-1])
    if len(attempts) >= 3:
        raise MosaicError('Три попытки на сегодня использованы.')
    cards = list(SYMBOLS) * 2
    random.Random(seed if seed is not None else secrets.randbits(128)).shuffle(cards)
    attempt = dict(
        id=secrets.token_hex(16),
        started=tick,
        cards=cards,
        matched=[],
        open=None,
        errors=0,
        moves={},
        finished=False,
        last_move=0,
    )
    attempts.append(attempt)
    if session:
        attempt.update(session=session, session_revision=1, active_seconds=0, charged=False, lease_until=0)
        return session_attempt(attempt, tick)
    return public_attempt(attempt)


def public_attempt(attempt):
    visible = set(attempt['matched'])
    if attempt['open'] is not None:
        visible.add(attempt['open'])
    return dict(
        id=attempt['id'],
        matched=list(attempt['matched']),
        errors=attempt['errors'],
        finished=attempt['finished'],
        cards=[v if i in visible else None for i, v in enumerate(attempt['cards'])],
    )


def attempts_used(state):
    return sum(a.get('charged', True) for a in state.get('attempts', []))


def confirmed_seconds(attempt):
    if 'active_seconds' in attempt:
        return attempt['active_seconds']
    end = attempt.get('last_move') or attempt['started']
    return min(GAME_SECONDS, max(0, end - attempt['started']))


def session_attempt(attempt, tick):
    active = attempt.get('lease_until', 0) > tick
    elapsed = confirmed_seconds(attempt)
    status = (
        attempt.get('terminal', 'completed') if attempt['finished']
        else 'active' if active
        else 'paused' if attempt.get('charged', True)
        else 'ready'
    )
    return dict(
        public_attempt(attempt),
        elapsed=elapsed,
        status=status,
        session_revision=attempt.get('session_revision', 0),
    )


def advance_session(attempt, tick, *, keep_active):
    if attempt.get('lease_until', 0) > tick:
        attempt['active_seconds'] += max(0, tick - attempt['confirmed_at'])
    if attempt['active_seconds'] > GAME_SECONDS:
        attempt.update(active_seconds=GAME_SECONDS, finished=True, terminal='timeout')
    attempt['confirmed_at'] = tick
    attempt['lease_until'] = tick + SESSION_SECONDS if keep_active and not attempt['finished'] else 0


def session_action(player, now, action, attempt_id, session, revision, request_id, *, tick):
    attempts = player['days'].get(day_at(now), {}).get('attempts', [])
    attempt = attempts[-1] if attempts else None
    if attempt is None or attempt['id'] != attempt_id:
        raise MosaicError('Партия обновилась. Проверьте состояние игры.')
    current_revision = attempt.get('session_revision', 0)
    if attempt.get('last_control') == [request_id, action, session, revision] and attempt.get('session') == session:
        return session_attempt(attempt, tick)
    if attempt['finished']:
        return session_attempt(attempt, tick)
    if action == 'resume':
        if current_revision != revision:
            raise MosaicError('Партия уже открыта в другом сеансе. Обновите её состояние.')
        if 'active_seconds' in attempt:
            advance_session(attempt, tick, keep_active=False)
        elapsed = confirmed_seconds(attempt)
        attempt.update(
            session=session, session_revision=current_revision + 1, active_seconds=elapsed,
            charged=attempt.get('charged', True), confirmed_at=tick, lease_until=0,
        )
        # Resume only starts the clock for an already-played deck.
        if attempt['charged'] and not attempt['finished']:
            attempt['lease_until'] = tick + SESSION_SECONDS
    elif attempt.get('session') == session and current_revision == revision:
        # A late heartbeat must not restart a paused or disconnected session.
        if attempt.get('lease_until', 0) > tick:
            advance_session(attempt, tick, keep_active=action == 'heartbeat')
    else:
        raise MosaicError('Партия открыта в другом сеансе.')
    attempt['last_control'] = [request_id, action, session, revision]
    return session_attempt(attempt, tick)


def flip(player, world, user_id, now, attempt_id, index, request_id, *, tick=None, session=None, revision=None):
    tick = now.timestamp() if tick is None else tick
    day = day_at(now)
    state = player['days'].get(day)
    attempt = next((a for a in (state or {}).get('attempts', []) if a['id'] == attempt_id), None)
    if attempt is None or not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < 12:
        raise MosaicError('Карточка или попытка не найдена.')
    if not isinstance(request_id, str) or not 16 <= len(request_id) <= 64:
        raise MosaicError('Нужен уникальный идентификатор хода.')
    if request_id in attempt['moves']:
        previous = attempt['moves'][request_id]
        if previous['index'] != index:
            raise MosaicError('Идентификатор хода уже использован.')
        return copy.deepcopy(previous['result'])
    if attempt['finished']:
        raise MosaicError('Попытка закончилась. Обновите состояние.')
    if 'session_revision' in attempt:
        if not session:
            raise MosaicError('Для продолжения сохранённой партии обновите страницу.')
        if attempt.get('session') != session or attempt['session_revision'] != revision:
            raise MosaicError('Партия открыта в другом сеансе.')
        if attempt['charged'] and attempt.get('lease_until', 0) <= tick:
            raise MosaicError('Игра на паузе. Продолжите сохранённую партию.')
        advance_session(attempt, tick, keep_active=True)
        if attempt['finished']:
            return dict(attempt=session_attempt(attempt, tick), best=state['best'], earned=0, contribution=False)
        elapsed = attempt['active_seconds']
    else:
        if session:
            raise MosaicError('Продолжите сохранённую партию перед ходом.')
        elapsed = tick - attempt['started']
    if attempt['finished'] or not 0 <= elapsed <= 180:
        raise MosaicError('Попытка закончилась. Обновите состояние.')
    if tick - attempt['last_move'] < 0.25:
        raise MosaicError('Подождите перед следующим ходом.')
    if index in attempt['matched'] or index == attempt['open']:
        raise MosaicError('Эта карточка уже открыта.')
    attempt['last_move'] = tick
    if session:
        attempt['charged'] = True
    first = attempt['open']
    result = dict(index=index, symbol=attempt['cards'][index], match=False, earned=0, contribution=False)
    if first is None:
        attempt['open'] = index
    else:
        result['first'] = first
        if attempt['cards'][first] == attempt['cards'][index]:
            attempt['matched'].extend([first, index])
            result['match'] = True
        else:
            attempt['errors'] += 1
        attempt['open'] = None
    if len(attempt['matched']) == 12:
        attempt['finished'] = True
        award = (
            30 if elapsed <= 40 and attempt['errors'] <= 2 else 20 if elapsed <= 75 and attempt['errors'] <= 6 else 10
        )
        result['earned'] = max(0, award - state['best'])
        state['best'] = max(state['best'], award)
        result['contribution'] = contribute(world, user_id, day)
        if result['contribution']:
            target = world['contributions'][f'{user_id}:{day}']['mosaic']
            result['destination'] = (
                {'kind': 'reserve'} if target is None
                else {'kind': 'main' if any(p['id'] == target for p in MAIN) else 'bonus', 'mosaic_id': target}
            )
    result.update(attempt=session_attempt(attempt, tick) if session else public_attempt(attempt), best=state['best'])
    result['attempt']['elapsed'] = elapsed
    attempt['moves'][request_id] = dict(index=index, result=copy.deepcopy(result))
    return result


def public_world(world, user_id, day):
    chapter_list = []
    previous_complete = True
    for item in catalog(world):
        if not item['active'] or (item['kind'] != 'main' and day < item['start']):
            continue
        total = capacity(item)
        count = min(total, world['counts'].get(item['id'], 0))
        unlocked = item['active'] and day >= item['start'] and (previous_complete or item['kind'] != 'main')
        if item['kind'] == 'main':
            previous_complete = previous_complete and count == total
        complete = unlocked and count == total
        spoiler = not unlocked or (item['id'] == 'domira' and not complete)
        chapter_list.append(
            dict(
                id=item['id'],
                planet=item.get('planet', item['title']),
                title=(item.get('planet', 'Дополнительная история') if unlocked else '') if spoiler else item['title'],
                caption='' if spoiler else item.get('caption', ''),
                climate='' if spoiler else item.get('climate', 'Дополнительная история'),
                colors=['#b398cf', '#e5c387'] if spoiler else item.get('colors', ['#b398cf', '#e5c387']),
                start=item['start'],
                finale=item['finale'],
                kind=item['kind'],
                columns=item['columns'],
                rows=item['rows'],
                count=count if unlocked else 0,
                total=total,
                unlocked=unlocked,
                tiles=tile_order(item['columns'], item['rows'], item['id'])[:count] if unlocked else [],
                image_width=world.get('art', {}).get(item['id'], {}).get('width', 1536),
                image_height=world.get('art', {}).get(item['id'], {}).get('height', 1024),
                story=item['story'] if complete else None,
            )
        )
    chapters = chapter_list
    entries = list(world['contributions'].values())
    target = active_target(world, day)
    return dict(
        target_id=target['id'] if target else None,
        chapters=chapters,
        reserve=len(world['reserve']) + world.get('migration_reserve', 0) + world.get('preview_reserve', 0),
        home_lights=(
            sum(e['mosaic'] not in {m['id'] for m in MAIN} for e in entries)
            + world.get('migration_reserve', 0)
            + world.get('preview_reserve', 0)
        )
        // 5
        if all(world['counts'].get(m['id'], 0) == capacity(m) for m in MAIN)
        else 0,
        epilogue=day >= '2026-12-31' and all(world['counts'].get(m['id'], 0) == capacity(m) for m in MAIN),
        unique_players=len({v['user'] for v in entries}),
        today_players=len({v['user'] for v in entries if v['day'] == day}),
        personal_contributions=sum(v['user'] == str(user_id) for v in entries),
        personal_reserve=sum(v['user'] == str(user_id) and v['mosaic'] is None for v in entries),
        personal_chapters={
            chapter['id']: sum(v['user'] == str(user_id) and v['mosaic'] == chapter['id'] for v in entries)
            for chapter in chapters
        },
    )
