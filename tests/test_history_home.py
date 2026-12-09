import json
import io
import socket
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import netguard
from iptv_stack import check, home
from iptv_stack.history import parse_history, serialize_history, update_history
from iptv_stack.models import StreamEntry
from iptv_stack.pipeline import BuildRefused, build_dataset

NOW = 1_800_000_000
HOUR = 3600


def setUpModule():
    netguard.install()


def tearDownModule():
    netguard.uninstall()


def az(name, url, level, pinned=False, attrs=None, score=100.0):
    item = StreamEntry(name, url, 'fixture', 100, extinf_attrs={'tvg-id': f'{name}.az', **(attrs or {})})
    item.country, item.check_level, item.pinned, item.score = 'az', level, pinned, score
    item.check_error = '' if level >= 3 else 'entry:403'
    return item


def row(cf, ok_age_hours=None, ok_url='', headers=None, runs=None):
    ok = None if ok_age_hours is None else {'t': NOW - int(ok_age_hours * HOUR), 'u': ok_url, 'h': headers or {}}
    return {'cf': cf, 'ok': ok, 'runs': runs or [[NOW - HOUR, 0, 'https://x.test/old', 'entry:403']]}


class HistoryRules(unittest.TestCase):
    def setUp(self):
        self.previous = {
            'az::id:b.az': row(1, 2, 'https://old.test/b', {'http-referrer': 'https://ref.test/'}),
            'az::id:c.az': row(2, 4, 'https://old.test/c'),
            'az::id:d.az': row(0, 30, 'https://old.test/d'),
            'az::id:gone.az': row(5, runs=[[NOW - 200 * HOUR, 0, 'https://x.test/gone', 'x']]),
            'az::id:away.az': row(0, 10, 'https://old.test/away', runs=[[NOW - 10 * HOUR, 3, 'https://old.test/away', '']]),
            'az::id:a.az': row(0, 3, 'https://x.test/a',
                               runs=[[NOW - (9 - i) * HOUR, 3, 'https://x.test/a', ''] for i in range(8)]),
        }

    def entries(self):
        return [az('A', 'https://x.test/a', 3), az('B', 'https://x.test/b', 0), az('C', 'https://x.test/c', 0),
                az('D', 'https://x.test/d', 1), az('P', 'https://x.test/p', 0, pinned=True)]

    def test_publish_grace_and_drop(self):
        a, b, c, d, p = items = self.entries()
        outcome = update_history(items, self.previous, NOW, keep_runs=8, grace_hours=24, max_consecutive_fails=3)
        self.assertEqual(outcome.graced, [b])
        self.assertEqual((b.url, b.extinf_attrs['http-referrer'], b.extinf_attrs['x-grace']),
                         ('https://old.test/b', 'https://ref.test/', '1'))
        self.assertEqual(b.tier(), 'verified')
        self.assertEqual((outcome.dropped_after_fails, outcome.grace_expired), (1, 1))  # C: 3rd fail, D: 30 h old
        self.assertFalse(c.graced or d.graced)
        channels = outcome.channels
        self.assertEqual([channels[k]['cf'] for k in ('az::id:a.az', 'az::id:b.az', 'az::id:c.az', 'az::id:p.az')],
                         [0, 2, 3, 0])
        self.assertEqual(channels['az::id:b.az']['runs'][-1][1:3], [0, 'https://x.test/b'])  # observed, not graced
        self.assertEqual(channels['az::id:p.az']['ok']['u'], 'https://x.test/p')  # pinned counts as verified
        self.assertEqual(len(channels['az::id:a.az']['runs']), 8)
        self.assertEqual(channels['az::id:a.az']['runs'][-1][0], NOW)
        self.assertIn('az::id:away.az', channels)  # absent this run, still recent
        self.assertNotIn('az::id:gone.az', channels)  # pruned after 7 days
        self.assertEqual(parse_history(serialize_history(channels, 8, NOW)), channels)

    def test_home_failure_blocks_grace(self):
        items = self.entries()
        outcome = update_history(items, self.previous, NOW, grace_blocked=lambda url: url == 'https://old.test/b')
        self.assertEqual((outcome.graced, outcome.grace_blocked_by_home), ([], 1))

    def test_invalid_history_is_rejected(self):
        for text in ('{"stats": {}}', '[]', 'not json'):
            with self.assertRaises(ValueError):
                parse_history(text)


class HomeOverride(unittest.TestCase):
    def test_both_directions(self):
        promoted = az('P', 'https://x.test/p', 1)
        demoted = az('Q', 'https://x.test/q', 3)
        switched = az('R', 'https://x.test/r', 3)
        switched.fallback_entries = [az('R', 'https://x.test/r2', 0, attrs={'http-referrer': 'https://r.test/'})]
        original = az('S', 'https://x.test/s-fallback', 0)
        pinned = az('Pin', 'https://x.test/pin', 0, pinned=True)
        results = {'https://x.test/p': {'level': 3, 'error': ''}, 'https://x.test/q': {'level': 0, 'error': 'entry:403'},
                   'https://x.test/r': {'level': 2, 'error': 'segment:403'}, 'https://x.test/r2': {'level': 3, 'error': ''},
                   'https://x.test/s': {'level': 3, 'error': ''}, 'https://x.test/pin': {'level': 0, 'error': 'x'}}
        counts = home.apply_home_results([promoted, demoted, switched, original, pinned], results,
                                         {id(original): ('https://x.test/s', {'tvg-id': 'S.az'})})
        self.assertEqual(counts, {'matched': 4, 'promoted': 2, 'demoted': 1, 'switched': 1})
        self.assertEqual((promoted.check_level, promoted.runner_check_level, promoted.extinf_attrs['x-home']), (3, 1, '1'))
        self.assertEqual((demoted.check_level, demoted.check_error, demoted.tier()), (1, 'home:entry:403', 'candidate'))
        self.assertEqual((switched.url, switched.extinf_attrs['http-referrer']), ('https://x.test/r2', 'https://r.test/'))
        self.assertEqual((original.url, original.check_level), ('https://x.test/s', 3))
        self.assertEqual((pinned.check_level, pinned.home_check_level, pinned.tier()), (0, 0, 'verified'))

    def test_freshness(self):
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        def doc(age_hours, row_age_hours=None):
            stamp = lambda hours: (now - timedelta(hours=hours)).isoformat()
            return json.dumps({'generated_at_utc': stamp(age_hours), 'results': {
                'https://x.test/a': {'level': 3, 'error': '', 'checked_at_utc': stamp(row_age_hours or age_hours)},
                'https://x.test/b': {'level': 'bad'}}})
        results, status = home.load_home_results('u', 12, now, fetch=lambda url, timeout: doc(1))
        self.assertEqual((list(results), status['status']), (['https://x.test/a'], 'fresh'))
        results, status = home.load_home_results('u', 12, now, fetch=lambda url, timeout: doc(13))
        self.assertEqual(results, {})
        self.assertIn('stale', status['status'])
        results, _ = home.load_home_results('u', 12, now, fetch=lambda url, timeout: doc(1, row_age_hours=20))
        self.assertEqual(results, {})
        def missing(url, timeout):
            error = HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))
            error.close()
            raise error
        results, status = home.load_home_results('u', 12, now, fetch=missing)
        self.assertIn('unavailable', status['status'])

    def test_home_check_writes_results_without_private_entries(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            (root / 'channels.json').write_text(json.dumps([
                {'name': 'Pub', 'url': 'https://x.test/pub', 'http_referrer': 'https://ref.test/'},
                {'name': 'Hidden', 'url': 'https://x.test/hidden', 'private': True}]))
            (root / 'cand.m3u').write_text('#EXTM3U\n#EXTINF:-1,Cand\nhttps://x.test/cand\n#EXTINF:-1,Dup\nhttps://x.test/pub\n')
            (root / 'curated.m3u').write_text('#EXTM3U\n#EXTINF:-1,Cur\nhttps://x.test/cur\n'
                                              '#EXTINF:-1 x-private="1",Secret\nhttps://x.test/secret\n')
            seen = {}
            def probe(url, timeout, retries, sleep, item):
                seen[url] = item.extinf_attrs.get('http-referrer', '')
                return (3 if url.endswith('pub') else 1, 200, 5, '' if url.endswith('pub') else 'segment:x')
            with patch.object(check, '_probe_with_retries', side_effect=probe):
                document = home.run_home_check(root, 'channels.json', ['cand.m3u', 'missing.m3u'], 'curated.m3u',
                                               root / 'out' / 'home-verified.json', workers=2)
            saved = json.loads((root / 'out' / 'home-verified.json').read_text())
        self.assertEqual(sorted(saved['results']), ['https://x.test/cand', 'https://x.test/cur', 'https://x.test/pub'])
        self.assertEqual(seen['https://x.test/pub'], 'https://ref.test/')
        self.assertEqual((document['checked'], document['verified'], document['inputs_skipped']), (3, 1, 1))
        self.assertEqual(saved['results']['https://x.test/pub']['level'], 3)
        self.assertIn('checked_at_utc', saved['results']['https://x.test/cand'])

    def test_network_guard_is_active(self):
        with self.assertRaises(OSError):
            socket.create_connection(('example.com', 80), timeout=1)


class PipelineIntegration(unittest.TestCase):
    def build(self, entries, report, profile, files):
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'config').mkdir()
        (root / 'config' / 'sources.json').write_text('{"sources": []}')
        (root / 'config' / 'profile.json').write_text(json.dumps(profile))
        def fetch(url, timeout=0, **kwargs):
            if url not in files:
                error = HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))
                error.close()
                raise error
            return files[url]
        args = (root / 'config' / 'sources.json', root / 'config' / 'profile.json',
                root / 'config' / 'overrides.json', root / 'dist')
        error = None
        with patch('iptv_stack.pipeline.fetch_sources', return_value=(entries, [])), \
             patch('iptv_stack.pipeline.health_check_with_fallback', return_value=report), \
             patch('iptv_stack.pipeline.fetch_text', side_effect=fetch):
            try:
                build_dataset(*args)
            except BuildRefused as exc:
                error = exc
        return root / 'dist', error

    @staticmethod
    def report(levels):
        return {url: {'alive': level > 0, 'status_code': 200, 'latency_ms': 1, 'check_level': level,
                      'error': '' if level >= 3 else 'entry:403'} for url, level in levels.items()}

    def test_history_grace_counts_for_ratio_guard(self):
        stable = StreamEntry('Stable', 'https://x.test/stable', 'f', 100, extinf_attrs={'tvg-id': 'Stable.az'})
        flaky = StreamEntry('Flaky', 'https://x.test/flaky', 'f', 100, extinf_attrs={'tvg-id': 'Flaky.az'})
        old_ok = int(datetime.now(timezone.utc).timestamp()) - 2 * HOUR
        history = serialize_history({'az::id:flaky.az': {'cf': 0, 'ok': {
            't': old_ok, 'u': 'https://old.test/flaky', 'h': {'http-referrer': 'https://ref.test/'}},
            'runs': [[old_ok, 3, 'https://old.test/flaky', '']]}}, 8, old_ok)
        profile = {'history': {'enabled': True, 'previous_url': 'https://pages.test/state/history.json',
                               'keep_runs': 8, 'grace_hours': 24, 'max_consecutive_fails': 3},
                   'safety': {'min_verified_total': 0, 'previous_report_url': 'https://pages.test/build-report.json',
                              'min_ratio_vs_previous': 0.6}}
        files = {'https://pages.test/build-report.json': json.dumps({'stats': {'entries_verified': 3}}),
                 'https://pages.test/state/history.json': history}
        report = self.report({stable.url: 3, flaky.url: 0})
        dist, error = self.build([stable, flaky], report, profile, files)
        self.assertIsNone(error)  # 2 verified incl. graced >= 0.6 x 3
        saved = json.loads((dist / 'build-report.json').read_text())
        self.assertEqual((saved['stats']['entries_verified'], saved['stats']['entries_graced']), (2, 1))
        self.assertEqual(saved['history']['dropped_after_fails'], 0)
        playlist = (dist / 'all.m3u').read_text()
        self.assertIn('x-grace="1"', playlist)
        self.assertIn('https://old.test/flaky', playlist)
        self.assertIn('#EXTVLCOPT:http-referrer=https://ref.test/', playlist)
        state = parse_history((dist / 'state' / 'history.json').read_text())
        self.assertEqual(state['az::id:flaky.az']['cf'], 1)

        stable = StreamEntry('Stable', 'https://x.test/stable', 'f', 100, extinf_attrs={'tvg-id': 'Stable.az'})
        flaky = StreamEntry('Flaky', 'https://x.test/flaky', 'f', 100, extinf_attrs={'tvg-id': 'Flaky.az'})
        del files['https://pages.test/state/history.json']
        dist, error = self.build([stable, flaky], report, profile, files)
        self.assertIsInstance(error, BuildRefused)  # no history -> no grace -> 1 < 1.8
        saved = json.loads((dist / 'build-report.json').read_text())
        self.assertIn('started empty', saved['history']['previous_status'])
        self.assertEqual(saved['stats']['entries_graced'], 0)

    def test_home_results_override_runner(self):
        promote = StreamEntry('Promote', 'https://x.test/promote', 'f', 100, extinf_attrs={'tvg-id': 'Promote.az'})
        demote = StreamEntry('Demote', 'https://x.test/demote', 'f', 100, extinf_attrs={'tvg-id': 'Demote.us'})
        dead = StreamEntry('Dead', 'https://x.test/dead', 'f', 100, extinf_attrs={'tvg-id': 'Dead.az'})
        now = datetime.now(timezone.utc).isoformat()
        home_doc = json.dumps({'generated_at_utc': now, 'results': {
            promote.url: {'level': 3, 'error': '', 'checked_at_utc': now},
            demote.url: {'level': 0, 'error': 'entry:timed out', 'checked_at_utc': now}}})
        profile = {'home_verification': {'enabled': True, 'url': 'https://raw.test/home-verified.json',
                                         'max_age_hours': 12},
                   'safety': {'min_verified_total': 0}}
        report = self.report({promote.url: 1, demote.url: 3, dead.url: 0})
        dist, error = self.build([promote, demote, dead], report, profile,
                                 {'https://raw.test/home-verified.json': home_doc})
        self.assertIsNone(error)
        saved = json.loads((dist / 'build-report.json').read_text())
        self.assertEqual((saved['home_verification']['status'], saved['home_verification']['promoted'],
                          saved['home_verification']['demoted']), ('fresh', 1, 1))
        self.assertEqual((saved['stats']['entries_home_promoted'], saved['stats']['entries_home_demoted']), (1, 1))
        playlist, candidates = (dist / 'all.m3u').read_text(), (dist / 'candidates.m3u').read_text()
        self.assertIn('Promote', playlist)
        self.assertIn('x-home="1"', playlist)
        self.assertNotIn('Demote', playlist)
        self.assertIn('Demote', candidates)
        self.assertIn('https://x.test/dead', (dist / 'state' / 'home-targets.m3u').read_text())


if __name__ == '__main__':
    unittest.main()
