"""Published 2026 event rules. Currency rewards never feed community progress."""

from __future__ import annotations


VERSION = 2
VISIT = 5
GAME = 15
WEEK = 25
GOAL = 1500
STRETCH = 5000
QUAZAR_RELEASE = '2026-12-31T00:00:00+03:00'
QUAZAR_TAG = 'XSG_QUAZAR'
STAGES = [
    (100, 'lantern', 'data', 'Первый большой фонарь'),
    (200, 'windows', 'data', 'Свет в окнах серверной'),
    (300, 'path', 'plaza', 'Освещённая дорожка'),
    (400, 'entrance', 'data', 'Праздничный въезд'),
    (500, 'sign', 'data', 'Сияющая надпись XSG'),
    (600, 'crates', 'workshop', 'Ящики с украшениями'),
    (700, 'tree', 'plaza', 'Большая ёлка на площади'),
    (800, 'baubles', 'plaza', 'Первые ёлочные игрушки'),
    (900, 'garlands', 'data', 'Гирлянды на деревьях и фонарях'),
    (1000, 'tree_lights', 'plaza', 'Огни большой ёлки'),
    (1100, 'facade', 'data', 'Подсветка фасада'),
    (1200, 'gifts', 'plaza', 'Подарки под ёлкой'),
    (1300, 'helpers', 'workshop', 'Коты-помощники'),
    (1400, 'sky', 'orbit', 'Звёздные украшения'),
    (1500, 'celebration', 'plaza', 'Большое включение огней'),
    (1750, 'aurora', 'orbit', 'Первое северное сияние'),
    (2000, 'photo', 'plaza', 'Праздничная фотозона'),
    (2250, 'arch', 'plaza', 'Световая арка'),
    (2500, 'ice', 'plaza', 'Большая ледяная скульптура'),
    (2750, 'sleigh', 'workshop', 'Праздничные сани'),
    (3000, 'guests', 'workshop', 'Коты-гости на станции'),
    (3500, 'satellites', 'orbit', 'Нарядные спутники'),
    (4000, 'constellation', 'orbit', 'Большое созвездие'),
    (4500, 'bright_aurora', 'orbit', 'Яркое северное сияние'),
    (5000, 'finale', 'orbit', 'Небесное представление'),
]
VOTE_CHOICES = ['plaza', 'data', 'orbit']  # Published tie/no-vote priority.
VOTE_LABELS = {'plaza': 'Центральная площадь', 'data': 'Дата-центр', 'orbit': 'Звёздная орбита'}
DECORATIONS = ['lantern', 'bauble', 'star', 'gift', 'crystal']
GAME_KINDS = ['catch', 'find', 'lights', 'tree', 'help', 'stars', 'pairs', 'parcel', 'delivery', 'clean']
GAME_NAMES = [
    'Лови снежинки',
    'Найди подарок',
    'Почини гирлянду',
    'Укрась ёлку',
    'Помоги коту',
    'Зажги созвездие',
    'Найди пару',
    'Собери посылку',
    'Доставь подарок',
    'Снежная уборка',
]


def gift(key, name, cost=0, *, gb=0, hours=0, snow=0, threshold=0):
    options = []
    if gb:
        options.append({'kind': 'traffic', 'value': gb, 'name': f'+{gb} ГБ', 'expires_days': 30})
    if hours:
        options.append(
            {'kind': 'hours', 'value': hours, 'name': f'+{hours // 24} дн.' if hours % 24 == 0 else f'+{hours} ч.'}
        )
    return {
        'id': key,
        'name': name,
        'cost': cost,
        'kind': 'bundle',
        'value': 0,
        'options': options,
        'snow': snow,
        'threshold': threshold,
        'description': 'Один вариант на выбор. Трафик специальных серверов — на 30 дней; время — к сроку подписки.',
    }


SHOP_REWARDS = [
    gift(f'gift_{cost}', f'Зимний набор · {cost} ❄', cost, gb=gb, hours=hours)
    for cost, gb, hours in [
        (20, 1, 6),
        (35, 2, 12),
        (45, 3, 24),
        (80, 5, 48),
        (115, 10, 72),
        (190, 20, 120),
        (275, 30, 168),
        (490, 50, 336),
        (720, 75, 504),
    ]
]
PERSONAL_REWARDS = [
    gift('days_7', 'Спасибо за 7 приключений', gb=3, hours=24, threshold=7),
    gift('days_14', 'Две недели вместе', hours=48, threshold=14),
    gift('days_21', 'Три недели на орбите', gb=5, hours=48, threshold=21),
    gift('days_31', 'Весь декабрь с котом', hours=120, threshold=31),
]
COMMUNITY_REWARDS = [
    gift('community_600', 'Первые украшения', snow=10, threshold=600),
    gift('community_1000', 'Ёлка зажглась', snow=20, threshold=1000),
    gift('community_1500', 'Мы построили праздник', snow=30, hours=24, threshold=1500),
    gift('community_2500', 'Ледяная сказка', snow=20, threshold=2500),
    gift('community_3500', 'Подарок с орбиты', gb=5, hours=48, threshold=3500),
    gift('community_5000', 'Вся станция сияет', hours=24, threshold=5000),
]


def world_empty(total=0):
    return {'total': total, 'events': [], 'decorations': [], 'votes': {}, 'incidents': []}


def day_game(day):
    index = (int(day[-2:]) - 1) % 10
    return {'kind': GAME_KINDS[index], 'name': GAME_NAMES[index], 'final': day.endswith('-31')}


def vote_week(day):
    return min(3, max(0, (int(day[-2:]) - 1) // 7))


def vote_result(votes):
    counts = {choice: list(votes.values()).count(choice) for choice in VOTE_CHOICES}
    return max(VOTE_CHOICES, key=lambda choice: counts[choice]), counts


def budget():
    # Upper bounds independent of the unknown real cost per GB/device-day.
    # Coins: 720 base + 80 community; buying any subset of the nine gifts once.
    def maximum(field):
        dp = [0] * 801
        for reward in SHOP_REWARDS:
            value = next((x['value'] for x in reward['options'] if x['kind'] == field), 0)
            for coins in range(800, reward['cost'] - 1, -1):
                dp[coins] = max(dp[coins], dp[coins - reward['cost']] + value)
        return max(dp)

    # Alternatives are separate worst cases, not promises of simultaneous choices.
    hours = maximum('hours') + 24 + 48 + 48 + 120 + 24 + 48 + 24
    gb = maximum('traffic') + 3 + 5 + 5
    return {
        'max_coins': 800,
        'per_user_hours_upper': hours,
        'per_user_gb_upper': gb,
        'scenarios': [
            {'participants': n, 'hours_upper': n * hours, 'gb_upper': n * gb, 'quazar_accounts_upper': n}
            for n in [5, 10, 20]
        ],
        'note': 'Верхние оценки времени и ГБ — альтернативные сценарии. Себестоимость задаёт оператор; 180 ₽ — цена, а не себестоимость.',
    }
