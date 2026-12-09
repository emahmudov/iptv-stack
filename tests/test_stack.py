import gzip
import io
import json
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import netguard
from iptv_stack import check, fetch
from iptv_stack.classify import classify_entries
from iptv_stack.m3u import parse_m3u, render_m3u
from iptv_stack.models import Source, StreamEntry
from iptv_stack.pipeline import BuildRefused, dedupe_with_fallbacks, build_dataset


def setUpModule():
    netguard.install()


def tearDownModule():
    netguard.uninstall()


def entry(name='A', url='https://example.test/a', attrs=None):
    return StreamEntry(name, url, 'fixture', 100, extinf_attrs=attrs or {})


class Response:
    def __init__(self, url, body, ctype='application/vnd.apple.mpegurl', status=200, encoding=''):
        self.url, self.body, self.status = url, body, status
        self.headers = {'Content-Type': ctype, 'Content-Encoding': encoding}
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, size): return self.body[:size]
    def getcode(self): return self.status
    def geturl(self): return self.url


class StackTests(unittest.TestCase):
    def test_m3u_quote_and_headers_roundtrip(self):
        text = '#EXTM3U\n#EXTINF:-1 tvg-id="A.az@SD" http-user-agent="Mozilla (KHTML, like Gecko)" group-title="News",A TV\n#EXTVLCOPT:http-referrer=https://x.test/path\n#EXTVLCOPT:http-user-agent=VLC custom\nhttps://x.test/a\n'
        parsed = parse_m3u(text, 'x', 1, [])
        self.assertEqual(parsed[0].name, 'A TV')
        self.assertEqual(parsed[0].extinf_attrs['http-user-agent'], 'VLC custom')
        parsed[0].extinf_attrs['tvg-name'] = 'A "quoted" TV'
        rendered = render_m3u(parsed)
        self.assertIn('#EXTVLCOPT:http-referrer=', rendered)
        self.assertEqual(parse_m3u(rendered, 'x', 1, [])[0].extinf_attrs['tvg-name'], 'A "quoted" TV')

    def test_country_words_and_id(self):
        from iptv_stack.pipeline import load_json
        profile = load_json(Path('config/profile.json'))
        countries = profile['groups']['countries']
        cases = [('West Azerbaijan TV', 'WestAzerbaijanTV.ir@SD', 'other'),
                 ('Tom And Jerry', '', 'other'), ('atv', '', 'tr'),
                 ('Some TV', 'SomeTV.az@SD', 'az'), ('Some TV', 'SomeTV.ca@HD', 'en')]
        entries = [entry(name, attrs={'tvg-id': tvg}) for name, tvg, _ in cases]
        classify_entries(entries, countries, [], {}, profile['tvg_country_map'])
        self.assertEqual([e.country for e in entries], [want for _, _, want in cases])

    def test_dedupe_identity(self):
        entries = [entry('EbS'), entry('EbS+', 'https://e.test/plus'),
                   entry('AzTV (720p)', 'https://e.test/1', {'tvg-id':'AzTV.az@SD'}),
                   entry('Az TV', 'https://e.test/2', {'tvg-id':'AzTV.az@HD'}),
                   entry('Xəzər HD', 'https://e.test/3'), entry('Xezər', 'https://e.test/4')]
        for item in entries: item.country = 'az'; item.score = 100
        winners = dedupe_with_fallbacks(entries)
        self.assertEqual(len(winners), 4)
        self.assertEqual(len([x for x in winners if x.fallback_entries]), 2)

    def test_probe_redirect_gzip_and_media(self):
        manifest = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant.m3u8\n'
        media = b'#EXTM3U\n#EXTINF:4,\na.ts\n#EXTINF:4,\nb.ts\n#EXTINF:4,\nc.ts\n'
        calls = []
        def fake(req, **kwargs):
            url = req.full_url; calls.append((url, dict(req.header_items())))
            if url == 'https://old.test/entry': return Response('https://new.test/path/main.m3u8', gzip.compress(manifest), encoding='gzip')
            if url == 'https://new.test/path/variant.m3u8': return Response('https://cdn.test/v/playlist.m3u8', media)
            if url == 'https://cdn.test/v/b.ts': return Response(url, b'\x47' + b'x'*187 + b'\x47', 'video/mp2t')
            raise AssertionError(url)
        with patch.object(check, 'urlopen', fake):
            self.assertEqual(check._probe_url_tiered('https://old.test/entry', 1)[0], 3)
        self.assertEqual(calls[-1][0], 'https://cdn.test/v/b.ts')
        self.assertTrue(any(k.lower() == 'range' for k in calls[-1][1]))
        self.assertFalse(any(k.lower() == 'range' for k in calls[0][1]))

    def test_probe_failures_and_retry_reason(self):
        with patch.object(check, 'urlopen', return_value=Response('https://x.test/a', b'', status=204)):
            self.assertEqual(check._probe_url_tiered('https://x.test/a', 1)[0], 0)
        media = b'#EXTM3U\n#EXTINF:1,\ns.ts\n'
        def html(req, **kwargs):
            return Response(req.full_url, media if req.full_url.endswith('a') else b'<html>oops</html>',
                            'application/vnd.apple.mpegurl' if req.full_url.endswith('a') else 'text/html')
        with patch.object(check, 'urlopen', html):
            probe = check._probe_url_tiered('https://x.test/a', 1)
            self.assertEqual(probe[0], 2)
            self.assertIn('segment:', probe[3])
        encrypted = b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF:1,\ns.ts\n'
        def aes(req, **kwargs):
            if req.full_url.endswith('key'):
                raise HTTPError(req.full_url, 403, 'Forbidden', {}, io.BytesIO(b''))
            return Response(req.full_url, encrypted if req.full_url.endswith('a') else b'cipher',
                            'application/vnd.apple.mpegurl' if req.full_url.endswith('a') else 'video/mp2t')
        with patch.object(check, 'urlopen', aes):
            self.assertEqual(check._probe_url_tiered('https://x.test/a', 1)[0], 2)
        with patch.object(check, '_probe_url_tiered', side_effect=[(0, 404, 1, 'entry:404'), (0, 403, 1, 'entry:403')]):
            self.assertNotEqual(check._probe_with_retries('https://x.test/a', 1, 2, 0)[3], 'unknown')

    def test_fallback_switches_headers(self):
        primary = entry('A', attrs={'http-referrer':'https://old.test/'})
        backup = entry('A', 'https://x.test/b', {'http-referrer':'https://new.test/'})
        primary.fallback_entries = [backup]
        primary.fallback_urls = [backup.url]
        def report(items, *args):
            return {x.url:{'check_level': 1 if x.url.endswith('/a') else 3, 'alive':True} for x in items}
        with patch.object(check, 'health_check_entries', side_effect=report):
            check.health_check_with_fallback([primary])
        self.assertEqual(primary.url, backup.url)
        self.assertEqual(primary.extinf_attrs['http-referrer'], 'https://new.test/')

    def test_api_selection(self):
        channels = [{'id':'Good.az','name':'Good','country':'AZ','categories':['news']},
                    {'id':'NSFW.az','name':'NSFW','country':'AZ','is_nsfw':True},
                    {'id':'Closed.az','name':'Closed','country':'AZ','closed':'2020'},
                    {'id':'Blocked.az','name':'Blocked','country':'AZ'},
                    {'id':'Sport.ir','name':'Sport','country':'IR','categories':['sports']}]
        streams = [{'channel':x['id'],'url':'https://x.test/'+x['id'], 'feed':'f', 'referrer':'https://ref.test/', 'user_agent':'Agent'} for x in channels]
        streams.append({'channel':'Orphan.az','url':'https://x.test/orphan','title':'Orphan'})
        streams.append({'channel':'Stray.ir','url':'https://x.test/stray','title':'Stray'})
        streams.append({'channel':None,'url':'https://x.test/null','title':'NullChannel'})
        files = {'channels.json':channels,'streams.json':streams,'feeds.json':[{'id':'f','languages':['eng']}],
                 'blocklist.json':[{'channel':'Blocked.az'}]}
        source = Source('api','',type='iptv-org-api',select={'countries':['AZ'],'languages':['eng'],'categories':['sports'],'keep_orphans':True})
        with patch.object(fetch, 'fetch_text', side_effect=lambda url, timeout, **kwargs: json.dumps(files[url.rsplit('/',1)[-1]])):
            rows = fetch.fetch_source(source).entries
        # Orphans are kept only when their id carries a selected country suffix (Orphan.az yes; Stray.ir, null no).
        self.assertEqual({r.name for r in rows}, {'Good','Sport','Orphan'})
        self.assertEqual(rows[0].extinf_attrs['http-referrer'], 'https://ref.test/')
        self.assertEqual(rows[0].extinf_attrs['http-user-agent'], 'Agent')
        source.select['keep_orphans'] = False
        with patch.object(fetch, 'fetch_text', side_effect=lambda url, timeout, **kwargs: json.dumps(files[url.rsplit('/',1)[-1]])):
            self.assertNotIn('Orphan', {r.name for r in fetch.fetch_source(source).entries})

    def test_headers_range_retry_and_local_source(self):
        seen = []
        media = b'#EXTM3U\n#EXTINF:1,\ns.ts\n'
        def fake(req, **kwargs):
            headers = dict(req.header_items())
            seen.append((req.full_url, {k.lower(): v for k, v in headers.items()}))
            if req.full_url.endswith('s.ts') and 'range' in seen[-1][1]:
                raise HTTPError(req.full_url, 403, 'Range denied', {}, io.BytesIO(b''))
            return Response(req.full_url, media if req.full_url.endswith('/a') else b'ID3data',
                            'application/vnd.apple.mpegurl' if req.full_url.endswith('/a') else 'audio/aac')
        item = entry(attrs={'http-referrer':'https://ref.test/page', 'http-user-agent':'Special UA'})
        with patch.object(check, 'urlopen', fake):
            self.assertEqual(check._probe_url_tiered(item.url, 1, item)[0], 3)
        self.assertEqual([row[1].get('range') for row in seen], [None, 'bytes=0-4095', None])
        self.assertEqual(seen[0][1]['referer'], 'https://ref.test/page')
        self.assertFalse(any('origin' in headers for _, headers in seen))  # TV players send no Origin
        self.assertEqual(seen[0][1]['user-agent'], 'Special UA')
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            path = Path(tmp) / 'local.m3u'
            path.write_text('#EXTM3U\n#EXTINF:-1 group-title="Azerbaijan",A\nhttps://x.test/a\n#EXTINF:-1 group-title="Azerbaijan",B\nhttps://youtube.com/watch?v=x\n#EXTINF:-1 group-title="Other",C\nhttps://youtu.be/elsewhere\n')
            source = Source('local', str(path), include_groups=['Azerbaijan'], group_country_map={'Azerbaijan':'az'})
            result = fetch.fetch_source(source)
            self.assertEqual(result.skipped_non_stream, 1)
            self.assertEqual(result.entries[0].source_country, 'az')
        self.assertTrue(fetch.fetch_source(Source('curated', 'config/az-curated.m3u')).ok)

    def test_pinned_and_private_outputs(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp); (root/'config').mkdir()
            (root/'config'/'sources.json').write_text(json.dumps({'sources':[{'name':'local','url':'local.m3u','pinned':True}]}))
            profile = json.loads(Path('config/profile.json').read_text())
            profile['safety'] = {'min_verified_total': 0}
            profile['history']['previous_url'] = ''  # no network: the history starts empty
            (root/'config'/'profile.json').write_text(json.dumps(profile))
            (root/'config'/'overrides.json').write_text('{}')
            (root/'config'/'blocklist.json').write_text('{"hosts":["blocked.test"]}')
            public = entry('Public', 'https://x.test/public'); public.pinned=True
            private = entry('Private', 'https://x.test/private'); private.private=True
            candidate = entry('Candidate', 'https://x.test/candidate')
            blocked = entry('Blocked', 'https://blocked.test/stream')
            checked = []
            def check_stub(entries, **kwargs):
                checked.extend(e.url for e in entries)
                return {public.url:{'alive':False,'status_code':403,'latency_ms':1,'error':'entry:403','check_level':0},
                        candidate.url:{'alive':True,'status_code':200,'latency_ms':1,'error':'segment:invalid','check_level':2}}
            with patch('iptv_stack.pipeline.fetch_sources', return_value=([public,private,candidate,blocked],[])), \
                 patch('iptv_stack.pipeline.health_check_with_fallback', side_effect=check_stub):
                build_dataset(root/'config'/'sources.json',root/'config'/'profile.json',root/'config'/'overrides.json',root/'dist')
            self.assertIn('Public', (root/'dist'/'all.m3u').read_text())
            self.assertNotIn('Private', (root/'dist'/'all.m3u').read_text())
            self.assertNotIn('Candidate', (root/'dist'/'all.m3u').read_text())
            self.assertIn('Candidate', (root/'dist'/'candidates.m3u').read_text())
            self.assertNotIn(blocked.url, checked)
            self.assertIn('Private', (root/'private'/'all.m3u').read_text())
            self.assertEqual(json.loads((root/'dist'/'reports'/'pinned-status.json').read_text())[0]['runner_check_level'], 0)

    def test_source_retry_third_attempt(self):
        calls = []
        def flaky(req, **kwargs):
            calls.append(req.full_url)
            if len(calls) < 3:
                raise URLError(ConnectionResetError(54, 'Connection reset by peer'))
            return Response(req.full_url, b'#EXTM3U\n')
        with patch.object(fetch, 'urlopen', flaky), patch.object(fetch.time, 'sleep') as sleep:
            entries, report = fetch.fetch_sources([Source('retry', 'https://x.test/list.m3u')], 1, 1)
        self.assertEqual(entries, [])
        self.assertTrue(report[0]['ok'])
        self.assertEqual(report[0]['attempts'], 3)
        self.assertEqual(sleep.call_args_list[0].args, (2,))
        self.assertEqual(sleep.call_args_list[1].args, (5,))

    def test_api_retries_each_json_separately(self):
        files = {'channels.json': [], 'streams.json': [], 'feeds.json': [], 'blocklist.json': []}
        counts = {name: 0 for name in files}
        def flaky(req, **kwargs):
            name = req.full_url.rsplit('/', 1)[-1]
            counts[name] += 1
            if name == 'streams.json' and counts[name] == 1:
                raise HTTPError(req.full_url, 503, 'temporary', {}, io.BytesIO(b''))
            return Response(req.full_url, json.dumps(files[name]).encode())
        with patch.object(fetch, 'urlopen', flaky), patch.object(fetch.time, 'sleep'):
            result = fetch.fetch_source(Source('api', '', type='iptv-org-api'))
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(counts, {'channels.json': 1, 'streams.json': 2, 'feeds.json': 1, 'blocklist.json': 1})

    def test_required_source_failure_refuses_after_report(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp); (root/'config').mkdir()
            (root/'config'/'sources.json').write_text(json.dumps({'sources': [
                {'name': 'required-api', 'type': 'iptv-org-api', 'required': True}]}))
            (root/'config'/'profile.json').write_text(json.dumps({'healthcheck': {'enabled': False},
                                                                   'safety': {'min_verified_total': 0}}))
            report = [{'source': 'required-api', 'url': '', 'ok': False, 'count': 0,
                       'error': 'reset', 'attempts': 3}]
            with patch('iptv_stack.pipeline.fetch_sources', return_value=([], report)):
                with self.assertRaises(BuildRefused):
                    build_dataset(root/'config'/'sources.json', root/'config'/'profile.json',
                                  root/'config'/'overrides.json', root/'dist')
            saved = json.loads((root/'dist'/'build-report.json').read_text())
            self.assertIn('required source failed', saved['safety']['refusal_reasons'][0])
            self.assertEqual(saved['source_report'][0]['attempts'], 3)
            self.assertTrue((root/'dist'/'reports'/'verification-report.json').exists())

    def test_ratio_guard_and_unavailable_previous_report(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp); (root/'config').mkdir()
            (root/'config'/'sources.json').write_text('{"sources": []}')
            (root/'config'/'profile.json').write_text(json.dumps({
                'healthcheck': {'enabled': False},
                'safety': {'min_verified_total': 0, 'previous_report_url': 'https://old.test/build-report.json',
                           'min_ratio_vs_previous': 0.6}}))
            pinned = entry('Pinned'); pinned.pinned = True
            args = (root/'config'/'sources.json', root/'config'/'profile.json',
                    root/'config'/'overrides.json', root/'dist')
            with patch('iptv_stack.pipeline.fetch_sources', return_value=([pinned], [])), \
                 patch('iptv_stack.pipeline.fetch_text', return_value=json.dumps({'stats': {'entries_verified': 10}})):
                with self.assertRaises(BuildRefused):
                    build_dataset(*args)
            saved = json.loads((root/'dist'/'build-report.json').read_text())
            self.assertEqual(saved['stats']['entries_verified'], 1)
            self.assertEqual(saved['safety']['previous_verified_total'], 10)
            with patch('iptv_stack.pipeline.fetch_sources', return_value=([pinned], [])), \
                 patch('iptv_stack.pipeline.fetch_text', side_effect=URLError('offline')):
                build_dataset(*args)
            saved = json.loads((root/'dist'/'build-report.json').read_text())
            self.assertIn('unavailable', saved['safety']['previous_check'])
            self.assertEqual(saved['safety']['refusal_reasons'], [])
            with patch('iptv_stack.pipeline.fetch_sources', return_value=([pinned], [])), \
                 patch('iptv_stack.pipeline.fetch_text', return_value=json.dumps({'stats': {'entries_strict': 10}})):
                build_dataset(*args)
            saved = json.loads((root/'dist'/'build-report.json').read_text())
            self.assertIn('no comparable', saved['safety']['previous_check'])
            profile = json.loads((root/'config'/'profile.json').read_text())
            profile['safety']['min_verified_total'] = 2
            (root/'config'/'profile.json').write_text(json.dumps(profile))
            with patch('iptv_stack.pipeline.fetch_sources', return_value=([pinned], [])), \
                 patch('iptv_stack.pipeline.fetch_text', side_effect=URLError('offline')):
                with self.assertRaises(BuildRefused):
                    build_dataset(*args)
            saved = json.loads((root/'dist'/'build-report.json').read_text())
            self.assertIn('below minimum 2', saved['safety']['refusal_reasons'][0])

    def test_refused_build_exits_nonzero(self):
        from iptv_stack import __main__
        args = SimpleNamespace(func=lambda unused: (_ for _ in ()).throw(BuildRefused('refused')))
        with patch.object(__main__, 'parse_args', return_value=args):
            with self.assertRaises(SystemExit) as caught:
                __main__.main()
        self.assertEqual(caught.exception.code, 1)

if __name__ == '__main__': unittest.main()
