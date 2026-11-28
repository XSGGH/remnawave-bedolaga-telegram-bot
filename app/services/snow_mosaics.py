"""Three Little Stories: deterministic domain engine, independent of legacy station data.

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


MSK = ZoneInfo('Europe/Moscow')
VERSION = 1
SYMBOLS = ('scarf', 'mitten', 'ornament', 'snowflake', 'cocoa', 'star')
MAIN = (
    dict(
        id='meeting',
        title='Когда мы встретились',
        caption='Иногда дружба начинается с половинки шарфа.',
        start='2026-12-01',
        finale='2026-12-01',
        columns=8,
        rows=9,
        kind='main',
        order=0,
        story='Под фонарём замерзал маленький Снежок. Уголёк остановился рядом и поделился красным шарфом. С этого началась их дружба.',
    ),
    dict(
        id='home',
        title='Наш маленький дом',
        caption='Дом — это место, где для тебя оставили стул.',
        start='2026-12-11',
        finale='2026-12-11',
        columns=8,
        rows=9,
        kind='main',
        order=1,
        story='Теперь они жили вместе: две чашки, мягкие пледы и снег за окном. Третий стул ждал того, кому однажды понадобится дом.',
    ),
    dict(
        id='family',
        title='Место для ещё одного',
        caption='Для тепла всегда найдётся ещё одно место.',
        start='2026-12-21',
        finale='2026-12-31',
        columns=8,
        rows=10,
        kind='main',
        order=2,
        story='В снегопад они нашли рыжего котёнка. Снежок принёс плед, Уголёк поставил третью чашку. В новогоднюю ночь они уснули втроём, а рядом лежал красный шарф, с которого всё началось. С Новым годом! Пусть у каждого будет место, где его ждут.',
    ),
)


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


def tile_order(columns, rows):
    # Reveal characters and the central gesture first, expanding to the setting.
    return sorted(
        range(columns * rows),
        key=lambda n: (
            (n % columns - (columns - 1) / 2) ** 2 + (n // columns - (rows - 1) / 2) ** 2,
            n // columns,
            n % columns,
        ),
    )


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


def start(player, now, *, seed=None, tick=None):
    tick = now.timestamp() if tick is None else tick
    day = day_at(now)
    if not '2026-12-01' <= day <= '2026-12-31':
        raise MosaicError('Ежедневные игры доступны только в декабре.')
    state = player['days'].setdefault(day, dict(attempts=[], best=0))
    attempts = state['attempts']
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


def flip(player, world, user_id, now, attempt_id, index, request_id, *, tick=None):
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
    elapsed = tick - attempt['started']
    if attempt['finished'] or not 0 <= elapsed <= 180:
        raise MosaicError('Попытка закончилась. Обновите состояние.')
    if tick - attempt['last_move'] < 0.25:
        raise MosaicError('Подождите перед следующим ходом.')
    if index in attempt['matched'] or index == attempt['open']:
        raise MosaicError('Эта карточка уже открыта.')
    attempt['last_move'] = tick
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
    result.update(attempt=public_attempt(attempt), best=state['best'])
    result['attempt']['elapsed'] = elapsed
    attempt['moves'][request_id] = dict(index=index, result=copy.deepcopy(result))
    return result


def public_world(world, user_id, day):
    chapters = []
    for item in catalog(world):
        total = capacity(item)
        count = min(total, world['counts'].get(item['id'], 0))
        unlocked = item['active'] and day >= item['start']
        story_open = unlocked and count == total and day >= item['finale']
        chapters.append(
            dict(
                id=item['id'],
                title=item['title'],
                caption=item.get('caption', ''),
                start=item['start'],
                finale=item['finale'],
                kind=item['kind'],
                columns=item['columns'],
                rows=item['rows'],
                count=count if unlocked else 0,
                total=total,
                unlocked=unlocked,
                tiles=tile_order(item['columns'], item['rows'])[
                    : min(count, total - 8) if item['id'] == 'family' and day < '2026-12-31' else count
                ]
                if unlocked
                else [],
                image_width=world.get('art', {}).get(item['id'], {}).get('width', 1182),
                image_height=world.get('art', {}).get(item['id'], {}).get('height', 1330),
                story=item['story'] if story_open else None,
            )
        )
    entries = list(world['contributions'].values())
    return dict(
        chapters=chapters,
        reserve=len(world['reserve']),
        unique_players=len({v['user'] for v in entries}),
        today_players=len({v['user'] for v in entries if v['day'] == day}),
        personal_contributions=sum(v['user'] == str(user_id) for v in entries),
        personal_reserve=sum(v['user'] == str(user_id) and v['mosaic'] is None for v in entries),
        personal_chapters={
            chapter['id']: sum(v['user'] == str(user_id) and v['mosaic'] == chapter['id'] for v in entries)
            for chapter in chapters
        },
    )
