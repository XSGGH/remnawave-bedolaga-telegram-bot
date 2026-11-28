"""Domain tests do not import production configuration or connect to a database."""

import importlib.util
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parents[1]))

spec = importlib.util.spec_from_file_location('mosaics', Path(__file__).parents[1] / 'app/services/snow_mosaics.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class MosaicsTest(unittest.TestCase):
    def test_moscow_midnight(self):
        self.assertEqual(m.day_at(datetime(2026, 11, 30, 21, tzinfo=UTC)), '2026-12-01')
        with self.assertRaises(m.MosaicError):
            m.day_at(datetime(2026, 12, 1))

    def test_exact_grids(self):
        self.assertEqual([m.capacity(c) for c in m.MAIN], [36] * 6 + [48])
        for c in m.MAIN:
            order = m.tile_order(c['columns'], c['rows'])
            self.assertEqual(sorted(order), list(range(m.capacity(c))))
            self.assertEqual(len(order), len(set(order)))

    def test_unique_daily_contribution(self):
        w = m.empty_world()
        self.assertTrue(m.contribute(w, 1, '2026-12-01'))
        self.assertFalse(m.contribute(w, 1, '2026-12-01'))
        self.assertTrue(m.contribute(w, 1, '2026-12-02'))
        self.assertEqual(w['counts']['niveya'], 2)

    def test_activity_simulations(self):
        for users in (5, 8, 9, 10, 25, 100):
            w = m.empty_world()
            completions = {}
            for day in range(1, 32):
                date = f'2026-12-{day:02}'
                for user in range(users):
                    m.contribute(w, user, date)
                for chapter in m.MAIN:
                    if w['counts'].get(chapter['id'], 0) == m.capacity(chapter):
                        completions.setdefault(chapter['id'], day)
            if users >= 9:
                self.assertEqual(len(completions), 7)
                self.assertLessEqual(completions['domira'], 30)
            else:
                self.assertNotEqual(w['counts'].get('domira'), 48)
            self.assertEqual(len(w['contributions']), users * 31)
            self.assertEqual(sum(w['counts'].values()) + len(w['reserve']), users * 31)
            self.assertTrue(all(w['counts'].get(c['id'], 0) <= m.capacity(c) for c in m.MAIN))

    def test_dates_and_finale(self):
        w = m.empty_world()
        self.assertFalse(m.public_world(w, 1, '2026-11-30')['chapters'][0]['unlocked'])
        for i in range(35):
            m.contribute(w, i, '2026-12-01')
        self.assertFalse(m.public_world(w, 1, '2026-12-01')['chapters'][1]['unlocked'])
        m.contribute(w, 35, '2026-12-01')
        self.assertTrue(m.public_world(w, 1, '2026-12-01')['chapters'][1]['unlocked'])
        for i in range(36, 264):
            m.contribute(w, i, '2026-12-01')
        state = m.public_world(w, 1, '2026-12-01')
        self.assertEqual(len(state['chapters'][6]['tiles']), 48)
        self.assertTrue(state['chapters'][6]['story'])
        self.assertFalse(state['epilogue'])
        self.assertTrue(m.public_world(w, 1, '2026-12-31')['epilogue'])
        self.assertEqual(m.tile_order(8, 6, 'domira')[-9:], [22, 30, 38, 36, 37, 21, 20, 29, 28])

    def test_migration_preserves_unique_real_contributions(self):
        old = {
            'version': 1,
            'counts': {'meeting': 72, 'home': 72, 'family': 80},
            'contributions': {
                f'{i}:2026-12-01': {'user': str(i), 'day': '2026-12-01', 'mosaic': 'meeting'} for i in range(230)
            },
            'reserve': [str(i) for i in range(6)],
            'bonuses': [],
            'audit': [],
        }
        new = m.upgrade_world(old)
        self.assertEqual(sum(new['counts'].values()), 230)
        self.assertEqual(len(new['contributions']), 230)
        self.assertFalse(m.contribute(new, 1, '2026-12-01'))
        self.assertEqual(old['counts']['meeting'], 72)
        self.assertEqual(new['version'], 2)

    def test_redeploy_after_old_image_and_bonus_progress(self):
        old = m.empty_world()
        old['counts'] = {'niveya': 36, 'meeting': 2, 'bonus-test': 3}
        old['bonuses'] = [{'id': 'bonus-test'}]
        old['contributions'] = {'7:2026-12-01': {'user': '7', 'day': '2026-12-01', 'mosaic': 'bonus-test'}}
        upgraded = m.upgrade_world(old)
        self.assertEqual(upgraded['counts']['bonus-test'], 3)
        self.assertEqual(sum(upgraded['counts'].values()), 41)
        self.assertEqual(upgraded['counts']['solaria'], 2)
        self.assertEqual(upgraded['contributions']['7:2026-12-01']['mosaic'], 'bonus-test')
        self.assertIs(m.upgrade_world(upgraded), upgraded)

    def test_bonus_and_reserve(self):
        w = m.empty_world()
        for i in range(292):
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
        self.assertEqual(m.public_world(w, 1, '2026-12-02')['home_lights'], 5)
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
                m.correct(w, 'niveya', delta, day, 'admin', reason)
        m.correct(w, 'niveya', 2, '2026-12-01', 'admin', 'Исправление инцидента')
        self.assertEqual(w['counts']['niveya'], 2)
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
