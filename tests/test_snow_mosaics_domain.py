"""Domain tests do not import production configuration or connect to a database."""

import importlib.util
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path


spec = importlib.util.spec_from_file_location('mosaics', Path(__file__).parents[1] / 'app/services/snow_mosaics.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class MosaicsTest(unittest.TestCase):
    def test_moscow_midnight(self):
        self.assertEqual(m.day_at(datetime(2026, 11, 30, 21, tzinfo=UTC)), '2026-12-01')
        with self.assertRaises(m.MosaicError):
            m.day_at(datetime(2026, 12, 1))

    def test_exact_grids(self):
        self.assertEqual([m.capacity(c) for c in m.MAIN], [72, 72, 80])
        for c in m.MAIN:
            order = m.tile_order(c['columns'], c['rows'])
            self.assertEqual(sorted(order), list(range(m.capacity(c))))
            self.assertIn(order[0] % 8, (3, 4))

    def test_unique_daily_contribution(self):
        w = m.empty_world()
        self.assertTrue(m.contribute(w, 1, '2026-12-01'))
        self.assertFalse(m.contribute(w, 1, '2026-12-01'))
        self.assertTrue(m.contribute(w, 1, '2026-12-02'))
        self.assertEqual(w['counts']['meeting'], 2)

    def test_activity_simulations(self):
        for users in (5, 8, 10, 25, 100):
            w = m.empty_world()
            completions = {}
            for day in range(1, 32):
                date = f'2026-12-{day:02}'
                for user in range(users):
                    m.contribute(w, user, date)
                for chapter in m.MAIN:
                    if w['counts'].get(chapter['id'], 0) == m.capacity(chapter):
                        completions.setdefault(chapter['id'], day)
            if users >= 8:
                self.assertEqual(len(completions), 3)
                self.assertLessEqual(completions['family'], 30)
            else:
                self.assertNotEqual(w['counts'].get('family'), 80)
            self.assertEqual(len(w['contributions']), users * 31)
            self.assertEqual(sum(w['counts'].values()) + len(w['reserve']), users * 31)
            self.assertTrue(all(w['counts'].get(c['id'], 0) <= m.capacity(c) for c in m.MAIN))

    def test_dates_and_finale(self):
        w = m.empty_world()
        for i in range(100):
            m.contribute(w, i, '2026-12-01')
        self.assertEqual(w['counts'], {'meeting': 72})
        self.assertEqual(len(w['reserve']), 28)
        self.assertFalse(m.public_world(w, 1, '2026-12-01')['chapters'][1]['unlocked'])
        w['counts']['family'] = 80
        self.assertIsNone(m.public_world(w, 1, '2026-12-30')['chapters'][2]['story'])
        self.assertIsNotNone(m.public_world(w, 1, '2026-12-31')['chapters'][2]['story'])

    def test_bonus_and_reserve(self):
        w = m.empty_world()
        for i in range(100):
            m.contribute(w, i, '2026-12-01')
        bonus = dict(
            id='first-snow',
            title='Первый снег',
            caption='Вместе',
            story='Снег!',
            image='private/first-snow.webp',
            kind='bonus',
            columns=6,
            rows=4,
            active=True,
            start='2026-12-02',
            finale='2026-12-02',
            order=10,
        )
        m.configure_bonus(w, bonus, '2026-12-01', 'admin', 'Добавлена готовая история')
        self.assertEqual(m.apply_reserve(w, '2026-12-01', 'admin', 'Резерв'), 0)
        self.assertEqual(m.apply_reserve(w, '2026-12-02', 'admin', 'Резерв'), 24)
        self.assertEqual(m.apply_reserve(w, '2026-12-02', 'admin', 'Повтор'), 0)
        self.assertEqual(len(w['reserve']), 4)
        with self.assertRaises(m.MosaicError):
            m.configure_bonus(w, bonus, '2026-12-02', 'admin', 'Изменить опубликованную')

    def test_audited_correction(self):
        w = m.empty_world()
        for delta, day, reason in (
            (1, '2026-11-30', 'x'),
            (73, '2026-12-01', 'x'),
            (-1, '2026-12-01', 'x'),
            (1, '2026-12-01', ''),
        ):
            with self.assertRaises(m.MosaicError):
                m.correct(w, 'meeting', delta, day, 'admin', reason)
        m.correct(w, 'meeting', 2, '2026-12-01', 'admin', 'Исправление инцидента')
        self.assertEqual(w['counts']['meeting'], 2)
        self.assertEqual(len(w['contributions']), 0)
        self.assertEqual(w['audit'][-1]['reason'], 'Исправление инцидента')

    def complete(self, p, w, now, errors=0):
        public = m.start(p, now, seed=3)
        self.assertTrue(all(v is None for v in public['cards']))
        attempt = p['days'][m.day_at(now)]['attempts'][-1]
        attempt['errors'] = errors
        elapsed = 0
        result = None
        for symbol in m.SYMBOLS:
            for index, value in enumerate(attempt['cards']):
                if value == symbol:
                    elapsed += 1
                    result = m.flip(
                        p,
                        w,
                        1,
                        now + timedelta(seconds=elapsed),
                        public['id'],
                        index,
                        f'request-{elapsed:08}-{len(p["days"][m.day_at(now)]["attempts"])}',
                    )
        return result

    def test_best_not_sum(self):
        p = m.empty_player()
        w = m.empty_world()
        now = datetime(2026, 12, 1, tzinfo=m.MSK)
        first = self.complete(p, w, now, errors=8)
        second = self.complete(p, w, now + timedelta(minutes=5), errors=4)
        third = self.complete(p, w, now + timedelta(minutes=10))
        self.assertEqual([first['earned'], second['earned'], third['earned']], [10, 10, 10])
        self.assertEqual([first['contribution'], second['contribution'], third['contribution']], [True, False, False])
        self.assertEqual(p['days']['2026-12-01']['best'], 30)
        with self.assertRaises(m.MosaicError):
            m.start(p, now + timedelta(minutes=20))

    def test_resume_duplicate_move_and_invalid_index(self):
        p = m.empty_player()
        w = m.empty_world()
        now = datetime(2026, 12, 1, tzinfo=m.MSK)
        a = m.start(p, now, seed=1)
        self.assertEqual(m.start(p, now)['id'], a['id'])
        request = 'same-request-12345678'
        one = m.flip(p, w, 1, now + timedelta(seconds=1), a['id'], 0, request)
        self.assertEqual(m.flip(p, w, 1, now + timedelta(seconds=2), a['id'], 0, request), one)
        for index in (-1, 12, True):
            with self.assertRaises(m.MosaicError):
                m.flip(p, w, 1, now + timedelta(seconds=3), a['id'], index, 'other-request-123456')
        with self.assertRaises(m.MosaicError):
            m.flip(p, w, 1, now + timedelta(seconds=3), a['id'], 1, request)


if __name__ == '__main__':
    unittest.main()
