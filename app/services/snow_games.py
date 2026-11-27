"""Ten server-validated challenge protocols. The client never submits a score."""

import secrets
from uuid import uuid4

from app.services.snow_world import day_game


def create(day, timestamp):
    game = day_game(day)
    kind = game['kind']
    cards = [{'id': secrets.token_urlsafe(10), 'index': i} for i in range(16)]
    attempt = {
        **game,
        'id': str(uuid4()),
        'started': timestamp,
        'day': day,
        'hits': [],
        'cards': cards,
        'matched': [],
        'flipped': None,
        'steps': 0,
        'position': 0,
    }
    if kind == 'catch':
        attempt['targets'] = [
            {'id': c['id'], 'lane': secrets.randbelow(5), 'at': 1 + i * 1.8} for i, c in enumerate(cards[:10])
        ]
        attempt['required'] = 7
    elif kind == 'find':
        attempt['cards'] = cards[:12]
        attempt['answer'] = secrets.randbelow(12)
        attempt['required'] = 1
    elif kind == 'pairs':
        values = [i // 2 for i in range(12)]
        secrets.SystemRandom().shuffle(values)
        attempt['cards'] = cards[:12]
        attempt['faces'] = dict(zip([c['id'] for c in attempt['cards']], values, strict=True))
        attempt['required'] = 6
    elif kind == 'delivery':
        attempt['cards'] = cards[:15]
        # Three valid corridors; obstacles never make the challenge impossible.
        attempt['path'] = [0, 1, 2, 3, 4, 9, 14]
        attempt['required'] = 6
    elif kind == 'clean':
        attempt['required'] = 12
    else:
        length = {'lights': 5, 'tree': 5, 'help': 6, 'stars': 6, 'parcel': 5}[kind]
        attempt['cards'] = cards[: length if kind != 'parcel' else 9]
        attempt['order'] = [c['id'] for c in attempt['cards'][:length]]
        if kind in ('lights', 'parcel'):
            secrets.SystemRandom().shuffle(attempt['order'])
        attempt['required'] = length
    return attempt


def public(attempt):
    kind = attempt['kind']
    cards = [dict(c) for c in attempt['cards']]
    if kind == 'find':
        for c in cards:
            c['object'] = 'gift' if c['index'] == attempt['answer'] else ['glove', 'bell', 'star'][c['index'] % 3]
    if kind == 'tree':
        for c in cards:
            c['colour'] = ['violet', 'gold', 'ice', 'mint', 'rose'][c['index']]
    return {k: attempt[k] for k in ['id', 'kind', 'name', 'final', 'required']} | {
        'duration': 20,
        'min_seconds': 15,
        'cards': cards,
        'targets': attempt.get('targets', []),
        'order': attempt.get('order', []),
        'path': attempt.get('path', []),
    }


def move(attempt, target_id, elapsed, slot=''):
    kind = attempt['kind']
    cards = {c['id']: c for c in attempt['cards']}
    result = {'correct': True}
    if kind == 'catch':
        target = next((t for t in attempt['targets'] if t['id'] == target_id), None)
        correct = bool(target and target['at'] - 0.5 <= elapsed <= target['at'] + 2.5)
        if correct and target_id not in attempt['hits']:
            attempt['hits'].append(target_id)
        result['correct'] = correct
    elif target_id not in cards:
        result['correct'] = False
    elif kind == 'find':
        result['correct'] = cards[target_id]['index'] == attempt['answer']
        if result['correct']:
            attempt['hits'] = [target_id]
    elif kind == 'pairs':
        if target_id not in attempt['matched']:
            first = attempt['flipped']
            result['face'] = attempt['faces'][target_id]
            if first and first != target_id:
                result['pair'] = attempt['faces'][first] == attempt['faces'][target_id]
                result['previous'] = first
                if result['pair']:
                    attempt['matched'].extend([first, target_id])
                attempt['flipped'] = None
            else:
                attempt['flipped'] = target_id
        result['matched'] = attempt['matched']
    elif kind == 'delivery':
        position = cards[target_id]['index']
        old = attempt['position']
        adjacent = abs(position - old) == 5 or (position // 5 == old // 5 and abs(position - old) == 1)
        result['correct'] = adjacent and position in attempt['path']
        if result['correct']:
            attempt['position'] = position
        result['position'] = attempt['position']
    elif kind in ('lights', 'stars', 'parcel'):
        steps = attempt['steps']
        if steps < len(attempt['order']) and target_id == attempt['order'][steps]:
            attempt['steps'] += 1
        else:
            result['correct'] = False
            if kind == 'lights':
                attempt['steps'] = 0
    elif kind == 'tree':
        result['correct'] = slot == str(cards[target_id]['index'])
        if result['correct'] and target_id not in attempt['hits']:
            attempt['hits'].append(target_id)
    elif target_id not in attempt['hits']:
        attempt['hits'].append(target_id)
    progress = (
        len(attempt['matched']) // 2
        if kind == 'pairs'
        else (6 if attempt['position'] == 14 else 0)
        if kind == 'delivery'
        else attempt['steps']
        if kind in ('lights', 'stars', 'parcel')
        else len(attempt['hits'])
    )
    return {**result, 'caught': progress, 'required': attempt['required'], 'complete': progress >= attempt['required']}


def complete(attempt):
    kind = attempt['kind']
    return (
        len(attempt['matched']) // 2 >= 6
        if kind == 'pairs'
        else attempt['position'] == 14
        if kind == 'delivery'
        else attempt['steps'] >= attempt['required']
        if kind in ('lights', 'stars', 'parcel')
        else len(attempt['hits']) >= attempt['required']
    )
