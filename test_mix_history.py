import unittest

from mix_eval import frames
from mix_history import observations


class MixReplay(unittest.TestCase):
    def test_strict_past_only_including_live_play_and_session_break(self):
        plays = [dict(track_id=1, played_at=10), dict(track_id=2, played_at=50, play_id='b'),
                 dict(track_id=1, played_at=1900)]
        listens = [dict(track_id=1, ended_at=40, start=0, source='manual', seconds=40, skipped=0, fraction=.9),
                   dict(track_id=2, ended_at=60, start=40, source='mix', seconds=20, skipped=1,
                        fraction=.1, play_id='b')]
        a, b, c = frames(plays, listens)
        self.assertEqual(a['stats'], {})
        self.assertTrue(a['first'])
        self.assertEqual(b['at'], 40)
        self.assertEqual(b['recent'], [1])
        self.assertEqual(b['updates'], [])  # feedback timestamp coincides with prediction
        self.assertNotIn(2, b['stats'])
        self.assertEqual(b['stats'][1]['playCount'], 1)
        self.assertEqual(c['stats'][2]['skippedUntil'], 3660)
        self.assertEqual(c['recent'], [])
        self.assertTrue(c['first'])

    def test_legacy_plays_are_separate_from_observed_reactions(self):
        groups, pairs = observations([], [dict(track_id=tid, played_at=i) for i, tid in enumerate([1, 2, 1, 2])])
        self.assertEqual(groups, {})
        self.assertEqual(pairs[1, 'unknown', 2, 'unknown'], 2)

    def test_reactions_and_directed_pairs_respect_sources_breaks_and_auto_repeats(self):
        def event(tid, at, source='manual', repeat='none'):
            return dict(track_id=tid, start=at, end=at+10, source=source,
                        repeat_kind=repeat, skipped=0, fraction=.91)
        groups, pairs = observations([event(1, 0), event(2, 20), event(1, 2000), event(2, 2020),
                                      event(3, 2050, 'mix'), event(3, 2070, 'mix', 'auto'),
                                      event(4, 2100), event(3, 2200, 'mix')])
        self.assertEqual(groups['firstMix'], dict(total=1, completed=1, earlySkips=0))
        self.assertEqual(pairs[1, 'manual', 2, 'manual'], 2)
        self.assertEqual(pairs[2, 'manual', 3, 'mix'], 1)
        self.assertEqual(sum(pairs.values()), 4)
