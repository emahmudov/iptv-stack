"""Regression tests for the independent review findings (one class per finding)."""
import contextlib
import io
import json
import sys
import tempfile
import tracemalloc
import unittest
import zlib
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import netguard
from iptv_stack import check, fetch, pipeline, resolver
from iptv_stack.history import parse_history, serialize_history, update_history
from iptv_stack.m3u import parse_m3u
from iptv_stack.models import Source, StreamEntry
from iptv_stack.pipeline import BuildRefused, build_dataset

HOUR = 3600
NOW = 1_800_000_000


def setUpModule():
    netguard.install()


def tearDownModule():
    netguard.uninstall()


def stream(name, url, tvg_id, weight=100, pinned=False, source='fixture', **attrs):
    return StreamEntry(name, url, source, weight, extinf_attrs={'tvg-id': tvg_id, **attrs}, pinned=pinned)


class Response:
    def __init__(self, url, body, ctype='video/mp2t', encoding=''):
        self.url, self.body = url, body
        self.headers = {'Content-Type': ctype, 'Content-Encoding': encoding}
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, size): return self.body[:size]
    def getcode(self): return 200
    def geturl(self): return self.url


class Build:
    """Run build_dataset in a temp root with stubbed fetches; returns (root, build-report, refusal)."""

    def build(self, entries, profile, source_report=None, files=None, report=None, sources=None,
              blocklist=None, patch_fetch_sources=True):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'config').mkdir()
        (root / 'config' / 'sources.json').write_text(json.dumps({'sources': sources or []}))
        (root / 'config' / 'profile.json').write_text(json.dumps(profile))
        if blocklist:
            (root / 'config' / 'blocklist.json').write_text(json.dumps({'hosts': blocklist}))
        files = files or {}
        def fake_fetch(url, timeout=0, **kwargs):
            if url in files:
                return files[url]
            raise OSError(f'offline in tests: {url}')
        error = None
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(pipeline, 'fetch_text', side_effect=fake_fetch))
            if patch_fetch_sources:
                stack.enter_context(patch.object(pipeline, 'fetch_sources', return_value=(entries, source_report or [])))
            if report is not None:
                stack.enter_context(patch.object(pipeline, 'health_check_with_fallback', return_value=report))
            try:
                build_dataset(root / 'config' / 'sources.json', root / 'config' / 'profile.json',
                              root / 'config' / 'overrides.json', root / 'dist')
            except BuildRefused as exc:
                error = exc
        return root, json.loads((root / 'dist' / 'build-report.json').read_text()), error


class PinnedEntryKeepsCuratedUrl(Build, unittest.TestCase):  # fix 1
    def test_fallback_never_replaces_a_pinned_url(self):
        pinned = stream('CBC Sport', 'https://curated.test/cbc.m3u8', 'CBCSport.az', pinned=True,
                        **{'http-referrer': 'https://cbc.test/'})
        alt = stream('CBC Sport', 'https://mirror.test/cbc.m3u8', 'CBCSport.az', **{'http-referrer': 'https://other.test/'})
        plain, plain_fb = stream('X', 'https://a.test/x', 'X.us'), stream('X', 'https://b.test/x', 'X.us')
        pinned.fallback_entries, plain.fallback_entries = [alt], [plain_fb]
        levels = {pinned.url: 0, alt.url: 2, plain.url: 0, plain_fb.url: 2}
        probed = []
        def report(items, *args):
            probed.extend(item.url for item in items)
            return {item.url: {'check_level': levels[item.url], 'alive': levels[item.url] > 0} for item in items}
        with patch.object(check, 'health_check_entries', side_effect=report):
            result = check.health_check_with_fallback([pinned, plain])
        self.assertEqual((pinned.url, pinned.extinf_attrs['http-referrer']),
                         ('https://curated.test/cbc.m3u8', 'https://cbc.test/'))
        self.assertEqual(result[pinned.url]['check_level'], 0)
        self.assertNotIn(alt.url, probed)
        self.assertEqual(plain.url, plain_fb.url)  # non-pinned entries still take the best fallback

    def test_curated_url_reaches_the_playlist(self):
        pinned = stream('CBC Sport', 'https://curated.test/cbc.m3u8', 'CBCSport.az', weight=120, pinned=True,
                        source='az-curated', **{'tvg-logo': 'x', 'tvg-name': 'CBC Sport'})
        freetv = stream('CBC Sport', 'https://mirror.test/cbc.m3u8', 'CBCSport.az', weight=95, source='free-tv')
        levels = {pinned.url: (0, 403, 5, 'entry:HTTP Error 403: Forbidden'),
                  freetv.url: (2, 200, 5, 'segment:HTTP Error 403: Forbidden')}
        profile = {'healthcheck': {'retries': 1, 'retry_sleep_seconds': 0}, 'safety': {'min_verified_total': 0}}
        with patch.object(check, '_probe_url_tiered', side_effect=lambda url, timeout, entry=None: levels[url]):
            root, saved, error = self.build([pinned, freetv], profile)
        self.assertIsNone(error)
        playlist = (root / 'dist' / 'all.m3u').read_text()
        self.assertIn(pinned.url, playlist)
        self.assertNotIn(freetv.url, playlist)
        status = json.loads((root / 'dist' / 'reports' / 'pinned-status.json').read_text())
        self.assertEqual([(row['url'], row['runner_check_level'], row['tier']) for row in status],
                         [(pinned.url, 0, 'verified')])


class FailSafeGuards(Build, unittest.TestCase):  # fix 2
    SOURCES = [{'name': 'api', 'type': 'iptv-org-api', 'required': True},
               {'name': 'extra', 'url': 'https://x.test/extra.m3u'}]

    def pinned(self, country, count):
        return [stream(f'{country}{i}', f'https://{country}.test/{i}', f'{country.upper()}{i}.{country}', pinned=True)
                for i in range(count)]

    def run_guard(self, api_count, previous):
        profile = {'healthcheck': {'enabled': False},
                   'safety': {'min_verified_total': 0, 'previous_report_url': 'https://pages.test/build-report.json',
                              'min_ratio_vs_previous': 0.6}}
        report = [{'source': 'api', 'ok': True, 'count': api_count}, {'source': 'extra', 'ok': True, 'count': 5}]
        files = {} if previous is None else {'https://pages.test/build-report.json': json.dumps(previous)}
        return self.build(self.pinned('az', 3), profile, report, files, sources=self.SOURCES)

    def test_required_source_collapse(self):
        previous = {'stats': {'entries_verified': 3},
                    'source_report': [{'source': 'api', 'ok': True, 'count': 1000},
                                      {'source': 'extra', 'ok': True, 'count': 1000}]}
        _, saved, error = self.run_guard(400, previous)
        self.assertIsInstance(error, BuildRefused)
        self.assertEqual(saved['safety']['refusal_reasons'],
                         ['required source api: 400 entries below 0.5 × previous 1000'])  # 'extra' is not required
        _, saved, error = self.run_guard(600, previous)
        self.assertIsNone(error)
        self.assertEqual(saved['safety']['required_source_check'], 'compared 1 required source(s)')
        _, saved, error = self.run_guard(0, None)  # answers ok with no rows, no previous report to compare
        self.assertEqual(saved['safety']['refusal_reasons'], ['required source returned no entries: api'])
        _, saved, error = self.run_guard(400, {'stats': {'entries_verified': 3}})  # previous without source_report
        self.assertIsNone(error)
        self.assertIn('skipped', saved['safety']['required_source_check'])

    def test_country_collapse(self):
        profile = {'healthcheck': {'enabled': False},
                   'safety': {'min_verified_total': 0, 'previous_report_url': 'https://pages.test/build-report.json',
                              'min_ratio_vs_previous': 0.6}}
        entries = self.pinned('az', 2) + self.pinned('tr', 40) + self.pinned('ru', 30) + self.pinned('us', 10)
        previous = {'stats': {'entries_verified': 82,
                              'verified_by_country': {'az': 10, 'tr': 100, 'ru': 50, 'en': 20}}}
        files = {'https://pages.test/build-report.json': json.dumps(previous)}
        _, saved, error = self.build(entries, profile, files=files)
        self.assertEqual(saved['stats']['verified_by_country'], {'az': 2, 'en': 10, 'ru': 30, 'tr': 40})
        # tr 40 < 50; az skipped (previous 10 < 20); ru 30 >= 25; en 10 = 0.5 x 20
        self.assertEqual(saved['safety']['refusal_reasons'], ['verified tr 40 below 0.5 × previous 100'])
        self.assertIsInstance(error, BuildRefused)
        files = {'https://pages.test/build-report.json': json.dumps({'stats': {'entries_verified': 82}})}
        _, saved, error = self.build(entries, profile, files=files)
        self.assertIsNone(error)  # today's live report has no verified_by_country: skipped
        self.assertIn('skipped', saved['safety']['country_check'])


class FeedLookupPerChannel(unittest.TestCase):  # fix 3
    def test_feed_ids_are_scoped_to_their_channel(self):
        channels = [{'id': 'A.de', 'name': 'A', 'country': 'DE'}, {'id': 'C.cz', 'name': 'C', 'country': 'CZ'},
                    {'id': 'D.fr', 'name': 'D', 'country': 'FR'}, {'id': 'B.de', 'name': 'B', 'country': 'DE'}]
        feeds = [{'channel': 'A.de', 'id': 'SD', 'is_main': True, 'broadcast_area': ['c/DE', 'c/TR'], 'languages': ['tur']},
                 {'channel': 'C.cz', 'id': 'SD', 'is_main': True, 'broadcast_area': ['c/RU'], 'languages': ['rus']},
                 {'channel': 'D.fr', 'id': 'HD', 'is_main': False, 'broadcast_area': ['c/RU'], 'languages': ['rus']},
                 {'channel': 'D.fr', 'id': 'SD', 'is_main': True, 'broadcast_area': ['c/FR'], 'languages': ['fra']},
                 # the last "SD" row: a map keyed by bare feed id used this one for every channel
                 {'channel': 'B.de', 'id': 'SD', 'is_main': True, 'broadcast_area': ['c/DE'], 'languages': ['deu']}]
        streams = [{'channel': 'A.de', 'feed': 'SD', 'url': 'https://x.test/a'},
                   {'channel': 'B.de', 'feed': 'SD', 'url': 'https://x.test/b'},
                   {'channel': 'C.cz', 'feed': None, 'url': 'https://x.test/c'},   # no feed -> main feed
                   {'channel': 'D.fr', 'feed': 'SD', 'url': 'https://x.test/d-sd'},
                   {'channel': 'D.fr', 'feed': 'HD', 'url': 'https://x.test/d-hd'}]
        files = {'channels.json': channels, 'streams.json': streams, 'feeds.json': feeds, 'blocklist.json': []}
        source = Source('api', '', type='iptv-org-api', select={
            'countries': ['AZ', 'TR', 'RU'], 'languages': ['aze'], 'broadcast_areas': ['c/AZ', 'c/TR', 'c/RU']})
        with patch.object(fetch, 'fetch_text', side_effect=lambda url, timeout, **kw: json.dumps(files[url.rsplit('/', 1)[-1]])):
            result = fetch.fetch_source(source)
        self.assertTrue(result.ok, result.error)
        self.assertEqual({e.url: e.source_country for e in result.entries},
                         {'https://x.test/a': 'tr', 'https://x.test/c': 'ru', 'https://x.test/d-hd': 'ru'})


class PrivateEntriesOutOfTrackedFiles(Build, unittest.TestCase):  # fix 4
    def test_tracked_config_has_no_private_entries(self):
        curated = parse_m3u((ROOT / 'config' / 'az-curated.m3u').read_text(encoding='utf-8'), 'c', 0, [])
        self.assertTrue(curated)
        self.assertEqual([e.name for e in curated if e.extinf_attrs.get('x-private') == '1'], [])
        self.assertIn('config/private.m3u', (ROOT / '.gitignore').read_text().splitlines())
        sources = json.loads((ROOT / 'config' / 'sources.json').read_text())['sources']
        local = next(s for s in sources if s['name'] == 'private-local')
        self.assertEqual((local['type'], local['url'], local['private'], local['optional'], local.get('required', False)),
                         ('m3u', 'config/private.m3u', True, True, False))

    def test_optional_source_missing_is_skipped_silently(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            path = Path(tmp) / 'private.m3u'
            source = Source('private-local', str(path), private=True, optional=True)
            result = fetch.fetch_source(source)
            self.assertEqual((result.ok, result.entries, result.error), (True, [], ''))
            self.assertFalse(fetch.fetch_source(Source('curated', str(path))).ok)  # a non-optional file must exist
            path.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="Secret.az",Secret\nhttps://x.test/secret\n')
            entries = fetch.fetch_source(source).entries
            self.assertEqual([(e.name, e.private) for e in entries], [('Secret', True)])
            sources = [{'name': 'private-local', 'url': str(Path(tmp) / 'gone.m3u'), 'private': True,
                        'optional': True, 'required': True}]
            _, saved, error = self.build([], {'healthcheck': {'enabled': False}, 'safety': {'min_verified_total': 0}},
                                         sources=sources, patch_fetch_sources=False)
        self.assertIsNone(error)  # optional is never required
        self.assertEqual([(r['source'], r['ok'], r['count']) for r in saved['source_report']], [('private-local', True, 0)])

    def test_serve_home_includes_config_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ('config', 'dist', 'private'):
                (root / folder).mkdir()
            (root / 'config' / 'resolvers.json').write_text('{"channels": []}')
            secret = '#EXTINF:-1 tvg-id="Secret.az" x-private="1",Secret TV\nhttps://priv.test/secret.m3u8\n'
            (root / 'config' / 'private.m3u').write_text('#EXTM3U\n' + secret + '#EXTINF:-1,Only Config\nhttps://priv.test/new\n')
            (root / 'private' / 'all.m3u').write_text('#EXTM3U\n' + secret + '#EXTINF:-1,Old Private\nhttps://priv.test/old\n')
            (root / 'dist' / 'all.m3u').write_text('#EXTM3U\n#EXTINF:-1,Pub\nhttps://pub.test/1.m3u8\n')
            app = resolver.HomeApp(root, port=8089, ytdlp='/fake/yt-dlp')
            entries = parse_m3u(app.home_playlist('http://127.0.0.1:8089'), 'home', 0, [])
        # config/private.m3u first; the copy of the same entry in the last local build is not repeated
        self.assertEqual([e.name for e in entries], ['Secret TV', 'Only Config', 'Old Private', 'Pub'])


class MalformedStreamUrl(unittest.TestCase):  # fix 5
    def test_one_bad_url_skips_only_its_entry(self):
        m3u = ('#EXTM3U\n#EXTINF:-1 group-title="USA",Good A\nhttps://a.test/1.m3u8\n'
               '#EXTINF:-1 group-title="USA",Typo\nhttp://[2001:db8::1/live.m3u8\n'
               '#EXTINF:-1 group-title="USA",Good B\nhttps://b.test/2.m3u8\n')
        with patch.object(fetch, 'fetch_text', return_value=m3u):
            result = fetch.fetch_source(Source('free-tv', 'https://x.test/p.m3u', include_groups=['USA']))
        self.assertEqual((result.ok, [e.name for e in result.entries], result.skipped_non_stream),
                         (True, ['Good A', 'Good B'], 1))
        api = {'channels.json': [{'id': 'A.az', 'name': 'A', 'country': 'AZ'}], 'feeds.json': [], 'blocklist.json': [],
               'streams.json': [{'channel': 'A.az', 'url': 'https://a.test/ok.m3u8'},
                                {'channel': 'A.az', 'url': 'http://[bad]/x.m3u8'}, {'channel': 'A.az', 'url': 5}]}
        with patch.object(fetch, 'fetch_text', side_effect=lambda url, timeout, **kw: json.dumps(api[url.rsplit('/', 1)[-1]])):
            result = fetch.fetch_source(Source('api', '', type='iptv-org-api', select={'countries': ['AZ']}))
        self.assertEqual((result.ok, [e.url for e in result.entries]), (True, ['https://a.test/ok.m3u8']))


class GraceRespectsBlocklistAndPrivate(Build, unittest.TestCase):  # fix 6
    def test_forbidden_ok_url_is_dropped(self):
        bad, secret = 'https://bad.test/live.m3u8', 'https://priv.test/secret.m3u8'
        previous = {
            'az::id:chan.az': {'cf': 0, 'ok': {'t': NOW - 3 * HOUR, 'u': bad, 'h': {}},
                               'runs': [[NOW - 3 * HOUR, 3, bad, '']]},
            'az::id:secret.az': {'cf': 0, 'ok': {'t': NOW - 2 * HOUR, 'u': secret, 'h': {}},
                                 'runs': [[NOW - 3 * HOUR, 0, 'https://pub.test/s', 'entry:403'],
                                          [NOW - 2 * HOUR, 3, secret, '']]}}
        current = stream('Chan', 'https://good.test/live.m3u8', 'Chan.az')
        current.country, current.check_level, current.check_error = 'az', 0, 'entry:403'
        outcome = update_history([current], previous, NOW,
                                 forbidden=lambda url: url.startswith('https://bad.test/') or url == secret)
        self.assertEqual((outcome.graced, current.url, current.graced), ([], 'https://good.test/live.m3u8', False))
        self.assertEqual(outcome.dropped_blocked_or_private, 2)
        document = serialize_history(outcome.channels, 8, NOW)
        self.assertNotIn('bad.test', document)
        self.assertNotIn(secret, document)
        self.assertEqual(outcome.channels['az::id:secret.az']['runs'], [[NOW - 3 * HOUR, 0, 'https://pub.test/s', 'entry:403']])

    def test_blocked_host_is_not_republished(self):
        now = int(datetime.now(timezone.utc).timestamp())
        history = serialize_history({'az::id:chan.az': {'cf': 0, 'ok': {'t': now - 3 * HOUR, 'u': 'https://bad.test/live.m3u8', 'h': {}},
                                                        'runs': [[now - 3 * HOUR, 3, 'https://bad.test/live.m3u8', '']]}}, 8, now - 3 * HOUR)
        current = stream('Chan', 'https://good.test/live.m3u8', 'Chan.az')
        profile = {'history': {'enabled': True, 'previous_url': 'https://pages.test/state/history.json'},
                   'safety': {'min_verified_total': 0}}
        report = {current.url: {'alive': False, 'status_code': 403, 'latency_ms': 1, 'check_level': 0, 'error': 'entry:403'}}
        root, saved, error = self.build([current], profile, files={'https://pages.test/state/history.json': history},
                                        report=report, blocklist=['bad.test'])
        self.assertIsNone(error)
        self.assertNotIn('bad.test', (root / 'dist' / 'all.m3u').read_text())
        self.assertNotIn('bad.test', (root / 'dist' / 'state' / 'history.json').read_text())
        self.assertEqual((saved['stats']['entries_graced'], saved['history']['dropped_blocked_or_private']), (0, 1))


class HistoryRowValidation(unittest.TestCase):  # fix 7
    def test_one_bad_row_does_not_empty_the_history(self):
        good = {'cf': 1, 'ok': {'t': NOW, 'u': 'https://x.test/a'}, 'runs': [[NOW, 3, 'https://x.test/a', '']]}
        document = {'v': 1, 'channels': {'az::id:a.az': good, 'az::id:b.az': {'cf': 0, 'runs': 5},
                                         'az::id:c.az': {'cf': 0, 'runs': {'x': 1}}, 'az::id:d.az': 'junk'}}
        channels = parse_history(json.dumps(document))
        self.assertEqual(list(channels), ['az::id:a.az'])
        self.assertEqual(channels['az::id:a.az']['ok']['u'], 'https://x.test/a')


class BoundedProbeInflate(unittest.TestCase):  # fix 8
    @staticmethod
    def bomb(wbits, megabytes):
        co = zlib.compressobj(9, zlib.DEFLATED, wbits)
        chunk = b'\0' * 1_000_000
        return b''.join(co.compress(chunk) for _ in range(megabytes)) + co.flush()

    def test_gzip_and_deflate_bombs_stay_small(self):
        for encoding, wbits, megabytes in (('gzip', 16 + zlib.MAX_WBITS, 32), ('deflate', zlib.MAX_WBITS, 16),
                                           ('deflate', -zlib.MAX_WBITS, 16)):
            body = self.bomb(wbits, megabytes)
            with patch.object(check, 'urlopen', return_value=Response('https://x.test/a', body, encoding=encoding)):
                tracemalloc.start()
                try:
                    ok, _, _, sample, _, _ = check._fetch_sample('https://x.test/a', 1)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
            self.assertTrue(ok, encoding)
            self.assertEqual(sample, b'\0' * 8192)
            self.assertLess(peak, 4_000_000, f'{encoding} {wbits}: inflate not bounded')


class ProbeSendsNoOrigin(unittest.TestCase):  # fix 9
    def test_referer_without_origin(self):
        item = stream('Xezer', 'https://xezer.test/index.m3u8', 'XezerTV.az', **{'http-referrer': 'https://www.ref.test/'})
        headers = check._headers(item)
        self.assertEqual(headers['Referer'], 'https://www.ref.test/')
        self.assertNotIn('Origin', headers)


class RegionGate(Build, unittest.TestCase):  # fix 10
    def test_region_gated_hosts_publish_marked(self):
        cases = {  # name: (host, level, status, error, pinned, published as region-gated)
            'G1': ('jmp2.uk', 1, 401, 'variant:HTTP Error 401: Unauthorized', False, True),
            'G2': ('jmp2.uk', 2, 403, 'segment:HTTP Error 403: Forbidden', False, True),
            'G3': ('jmp2.uk', 2, 451, 'segment:HTTP Error 451: Unavailable For Legal Reasons', False, True),
            'N1': ('jmp2.uk', 0, 401, 'entry:HTTP Error 401: Unauthorized', False, False),
            'N2': ('jmp2.uk', 2, 404, 'segment:HTTP Error 404: Not Found', False, False),
            'N3': ('other.test', 1, 401, 'variant:HTTP Error 401: Unauthorized', False, False),
            'N4': ('jmp2.uk', 2, 403, 'key:HTTP Error 403: Forbidden', False, False),
            'N5': ('jmp2.uk', 1, 429, 'variant:HTTP Error 429: Too Many Requests', False, False),
            'P1': ('jmp2.uk', 1, 401, 'variant:HTTP Error 401: Unauthorized', True, False),
        }
        entries = [stream(name, f'https://{host}/{name}.m3u8', f'{name}.us', pinned=pinned)
                   for name, (host, _, _, _, pinned, _) in cases.items()]
        report = {f'https://{host}/{name}.m3u8': {'alive': level > 0, 'status_code': status, 'latency_ms': 1,
                                                  'check_level': level, 'error': error}
                  for name, (host, level, status, error, _, _) in cases.items()}
        root, saved, error = self.build(entries, {'safety': {'min_verified_total': 0}}, report=report)
        self.assertIsNone(error)
        rows = {row['name']: row for row in json.loads((root / 'dist' / 'channels.json').read_text())}
        self.assertEqual(sorted(name for name, row in rows.items() if row['region_gated']), ['G1', 'G2', 'G3'])
        self.assertEqual(sorted(rows), ['G1', 'G2', 'G3', 'P1'])  # P1 is published because it is pinned
        playlist = parse_m3u((root / 'dist' / 'all.m3u').read_text(), 'p', 0, [])
        self.assertEqual(sorted(e.name for e in playlist if e.extinf_attrs.get('x-region-gated') == '1'), ['G1', 'G2', 'G3'])
        self.assertEqual(saved['stats']['entries_region_gated'], 3)
        candidates = (root / 'dist' / 'candidates.m3u').read_text()
        for name in ('N2', 'N3', 'N4', 'N5'):
            self.assertIn(name, candidates)

    def test_never_for_private_blocked_or_home_failed(self):
        def gated(**changes):
            item = stream('G', 'https://jmp2.uk/g.m3u8', 'G.us')
            item.check_level, item.status_code, item.check_error = 1, 401, 'variant:HTTP Error 401: Unauthorized'
            for key, value in changes.items():
                setattr(item, key, value)
            return pipeline._region_gated(item, {'jmp2.uk'}, blocked)
        blocked = set()
        self.assertTrue(gated())
        self.assertFalse(gated(private=True))
        self.assertFalse(gated(pinned=True))
        self.assertFalse(gated(home_check_level=0))  # a fresh home result says it fails in Baku
        blocked = {'jmp2.uk'}
        self.assertFalse(gated())
        profile = json.loads((ROOT / 'config' / 'profile.json').read_text())
        self.assertEqual(profile['healthcheck']['region_gated_hosts'], ['jmp2.uk'])


class DeployRunsUnitTests(unittest.TestCase):  # fix 11
    def test_unit_tests_run_before_the_build(self):
        text = (ROOT / '.github' / 'workflows' / 'build-and-deploy.yml').read_text()
        step = 'run: python -m unittest discover -s tests'
        self.assertIn(step, text)
        self.assertLess(text.index(step), text.index('./scripts/build.sh'))


if __name__ == '__main__':
    unittest.main()
