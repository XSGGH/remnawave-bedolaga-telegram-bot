"""Shared real/preview community actions; every mutation is committed with participant CAS."""

import copy
from datetime import datetime, timedelta
from uuid import uuid4

from app.services import snow_world as rules


class WorldActions:
    def credit(self, amount, *, contribution=True):
        self.progress['balance'] += amount
        if contribution:
            self.progress['earned'] += amount
            before = self.world['total']
            self.world['total'] += amount
            for threshold, key, zone, name in rules.STAGES:
                if before < threshold <= self.world['total']:
                    self.world['events'].append(
                        {'id': key, 'threshold': threshold, 'zone': zone, 'name': name, 'at': self.now.isoformat()}
                    )

    async def unlock_quazar(self):
        if self.completed_days() < 26:
            return
        self.progress.setdefault('quazar', {'earned_at': self.now.isoformat(), 'price_kopeks': 18000})
        if not self.preview:
            from app.database.models import SnowEventEntitlement
            from app.services.snow_event import insert_once

            await insert_once(
                self.db,
                SnowEventEntitlement,
                {'user_id': self.row.user_id, 'event': 'snow-2026', 'data': copy.deepcopy(self.progress['quazar'])},
            )

    def completed_days(self):
        return sum(
            bool(value.get('game'))
            for day, value in self.progress['days'].items()
            if '2026-12-01' <= day <= '2026-12-31'
        )

    async def world_state(self):
        from app.services.snow_quazar import entitlement_state

        week = rules.vote_week(self.day) if self.day.startswith('2026-12-') else 0 if self.day < '2026-12-01' else 3
        closed_weeks = 4 if self.day > '2026-12-31' else week
        votes = self.world['votes'].get(str(week), {})
        _, counts = rules.vote_result(votes)
        mine = str(self.row.owner_id if self.preview else self.row.user_id)
        decorations = [
            {**{k: v for k, v in item.items() if k != 'user_id'}, 'own': item['user_id'] == mine}
            for item in self.world['decorations']
        ]
        results = []
        for index in range(closed_weeks):
            choice, tally = rules.vote_result(self.world['votes'].get(str(index), {}))
            results.append({'week': index, 'choice': choice, 'counts': tally})
        return {
            'preview_tariff': self.data.get('tariff') if self.preview else None,
            'rules': {
                'visit': rules.VISIT,
                'game': rules.GAME,
                'week': rules.WEEK,
                'base_max': 720,
                'goal': rules.GOAL,
                'stretch_goal': rules.STRETCH,
            },
            'world': {
                'total': self.world['total'],
                'stages': [{'threshold': t, 'id': k, 'zone': z, 'name': n} for t, k, z, n in rules.STAGES],
                'events': copy.deepcopy(self.world['events']),
                'decorations': decorations,
                'new_events': self.world['events'][self.progress.get('seen', 0) :],
                'vote': {
                    'week': week,
                    'counts': counts,
                    'own': votes.get(mine),
                    'results': results,
                    'tie_rule': 'При равенстве или отсутствии голосов: площадь, дата-центр, орбита.',
                },
            },
            'personal_rewards': copy.deepcopy(rules.PERSONAL_REWARDS),
            'community_rewards': copy.deepcopy(rules.COMMUNITY_REWARDS),
            'game': rules.day_game(self.day) if self.current_phase == 'active' else None,
            'quazar': await entitlement_state(self),
            'completed_days': self.completed_days(),
            'last_visit': self.progress.get('last_visit'),
            'day_ends_at': f'{self.day}T23:59:59+03:00',
            'incidents': [
                {'id': i['id'], 'start': i['start'], 'end': i['end'], 'reason': i['reason']}
                for i in self.world.get('incidents', [])
            ],
        }

    async def visit(self):
        self.progress['seen'] = len(self.world['events'])
        self.progress['last_visit'] = self.now.isoformat()
        if self.subscription in ('active', 'renewed') and self.current_phase == 'active':
            day = self.progress['days'].setdefault(self.day, {})
            if not day.get('checkin'):
                day['checkin'] = True
                self.credit(rules.VISIT)
        await self.save()
        return {'ok': True}

    async def place(self, threshold, kind, slot, consent=False, display_name=''):
        from app.services.snow_event import deny

        self.require_access(games=True)
        if threshold not in (100, 300, 500) or self.progress['earned'] < threshold:
            deny('decoration_locked', 'Украшение ещё не заработано.')
        if kind not in rules.DECORATIONS or not 0 <= slot < 64:
            deny('invalid_decoration', 'Выберите предмет и предусмотренное место.', 422)
        mine = str(self.row.owner_id if self.preview else self.row.user_id)
        if any(d['user_id'] == mine and d['threshold'] == threshold for d in self.world['decorations']):
            deny('decoration_used', 'Это украшение уже размещено.')
        if any(d['slot'] == slot for d in self.world['decorations']):
            deny('slot_taken', 'Это место уже занято. Выберите соседнее.')
        self.world['decorations'].append(
            {
                'id': str(uuid4()),
                'user_id': mine,
                'threshold': threshold,
                'kind': kind,
                'slot': slot,
                'name': display_name[:40] if consent else '',
                'at': self.now.isoformat(),
            }
        )
        await self.save()
        return {'ok': True}

    async def vote(self, choice):
        from app.services.snow_event import deny

        self.require_access(games=True)
        if choice not in rules.VOTE_CHOICES:
            deny('invalid_vote', 'Выберите один из трёх вариантов.', 422)
        mine = str(self.row.owner_id if self.preview else self.row.user_id)
        votes = self.world['votes'].setdefault(str(rules.vote_week(self.day)), {})
        if mine in votes:
            deny('already_voted', 'Голос уже сохранён.')
        votes[mine] = choice
        await self.save()
        return {'ok': True}

    async def claim_bundle(self, reward_id, request_id, subscription_id=None, option=''):
        from app.services.snow_event import deny

        self.require_access()
        previous = next((r for r in self.progress['receipts'] if r['request_id'] == request_id), None)
        if previous:
            if previous['reward_id'] != reward_id:
                deny('idempotency_mismatch', 'Запрос уже использован для другого подарка.')
            return previous
        if any(r['reward_id'] == reward_id for r in self.progress['receipts']):
            deny('reward_limit', 'Подарок уже получен.')
        rewards = self.config['rewards'] + rules.PERSONAL_REWARDS + rules.COMMUNITY_REWARDS
        reward = next((r for r in rewards if r['id'] == reward_id), None)
        if not reward:
            deny('unknown_reward', 'Подарок не найден.', 404)
        threshold = reward.get('threshold', 0)
        if reward_id.startswith('days_') and self.completed_days() < threshold:
            deny('personal_locked', 'Недостаточно выполненных игровых дней.')
        if reward_id.startswith('community_') and (self.world['total'] < threshold or self.progress['earned'] < 100):
            deny('community_locked', 'Нужно открытое достижение станции и 100 личных снежинок.')
        if self.progress['balance'] < reward['cost']:
            deny('insufficient_snow', 'Пока не хватает снежинок.')
        selected = None
        if reward.get('options'):
            selected = next((o for o in reward['options'] if o['kind'] == option), None)
            if not selected:
                deny('choose_option', 'Выберите один вариант подарка.', 422)
            sub = next((s for s in self.subscriptions if s['id'] == subscription_id), None)
            if not sub:
                deny('select_subscription', 'Выберите свою действующую подписку.')
            if selected['kind'] == 'traffic' and not sub['traffic']:
                deny('unsupported_traffic', 'На этой подписке нет специальных серверов с лимитом. Выберите время.')
            if selected['kind'] == 'hours' and sub['daily']:
                deny('unsupported_time', 'Нужен тариф с оплатой периода. Снежинки не списаны.')
        receipt = {
            'id': str(uuid4()),
            'request_id': request_id,
            'reward_id': reward_id,
            'name': reward['name'],
            'cost': reward['cost'],
            'at': self.now.isoformat(),
            'test': self.preview,
            'option': copy.deepcopy(selected),
            'snow': reward.get('snow', 0),
            'status': 'test_granted' if self.preview else 'granted',
        }
        if selected and self.preview:
            virtual = self.data.setdefault(
                'preview_subscription',
                {
                    'tariff_id': self.config.get('quazar_source_id')
                    if self.data.get('tariff') == 'hyperdrive'
                    else None,
                    'end_date': (self.now + timedelta(days=60)).isoformat(),
                    'balance_kopeks': 100000,
                    'devices': [],
                    'traffic_purchases': [],
                },
            )
            if selected['kind'] == 'hours':
                virtual['end_date'] = (
                    datetime.fromisoformat(virtual['end_date']) + timedelta(hours=selected['value'])
                ).isoformat()
                receipt['after_end'] = virtual['end_date']
            else:
                virtual.setdefault('traffic_purchases', []).append(
                    {'gb': selected['value'], 'expires_at': (self.now + timedelta(days=30)).isoformat()}
                )
        if selected and not self.preview:
            from app.services.snow_event_rewards import grant_reward

            await grant_reward(self.db, self.row.user_id, subscription_id, selected, receipt['id'], self.now)
            receipt['status'] = 'sync_pending'
        self.progress['balance'] -= reward['cost']
        self.credit(reward.get('snow', 0), contribution=False)
        self.progress['receipts'].append(receipt)
        await self.save()
        return receipt
