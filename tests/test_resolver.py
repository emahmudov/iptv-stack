import base64
import gzip
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
import zlib
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import netguard
from iptv_stack import resolver
from iptv_stack.m3u import parse_m3u
from iptv_stack.resolver import HomeApp, ResolveError, host_allowed, load_resolvers, make_server, parse_player_token

UA = 'UA-Test/1'


def setUpModule():
    netguard.install()


def tearDownModule():
    netguard.uninstall()


def make_token(exp, n=0):
    payload = base64.urlsafe_b64encode(json.dumps({'v': 2, 'site': 'x', 'exp': exp, 'n': n}).encode()).decode().rstrip('=')
    return f'{payload}.sig{n}'


def get(url, headers=None):
    """Loopback client without proxies; returns (status, headers, body)."""
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(Request(url, headers=headers or {}), timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except HTTPError as exc:
        with exc:
            return exc.code, exc.headers, exc.read()


class FakeUpstream:
    """Loopback stand-in for the yodaplayer page, bundle.js and a Flussonic-like HLS origin."""

    def __init__(self):
        self.requests, self.tokens, self.revoked, self.exp = [], [], set(), 4_000_000_000
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                upstream.requests.append((parts.path, {k.lower(): v for k, v in self.headers.items()}))
                token = parse_qs(parts.query).get('token', [''])[0]
                base = f'http://127.0.0.1:{upstream.port}'
                if parts.path == '/player/index.php':
                    upstream.tokens.append(make_token(upstream.exp, len(upstream.tokens)))
                    return self.send(200, 'text/html', (
                        f'<div class="player" data-token="{upstream.tokens[-1]}" data-token-exp="{upstream.exp}">'
                        '</div><script src="bundle.js?v=7"></script>').encode())
                if parts.path == '/player/bundle.js':
                    return self.send(200, 'text/javascript',
                                     f'var hls={{}};!function(t){{}}({{stream:"{base}/live/index.m3u8",accent:"#000"}});'.encode())
                if parts.path == '/evilplayer/index.php':
                    return self.send(200, 'text/html', (
                        f'<div data-token="{make_token(upstream.exp)}"></div>'
                        '<script src="file:///etc/bundle.js"></script>').encode())
                if parts.path == '/open/page.html':
                    return self.send(200, 'text/html', b'<script>alert(1)</script>')
                if parts.path == '/open/seg%201.ts':
                    return self.send(200, 'video/mp2t', b'\x47' + b'\x00' * 187 + b'\x47')
                if parts.path == '/redirect-out':
                    self.send_response(302)
                    self.send_header('Location', 'http://evil.example.com/steal')
                    self.end_headers()
                    return
                if token not in upstream.tokens or token in upstream.revoked:
                    return self.send(403, 'text/plain', b'bad token')
                if parts.path == '/live/index.m3u8':
                    return self.send(200, 'application/vnd.apple.mpegurl',
                                     f'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\ntracks/mono.m3u8?token={token}\n'.encode())
                if parts.path == '/live/tracks/mono.m3u8':
                    return self.send(200, 'application/vnd.apple.mpegurl', (
                        '#EXTM3U\n#EXT-X-TARGETDURATION:6\n'
                        f'#EXT-X-KEY:METHOD=AES-128,URI="key.bin?token={token}"\n'
                        f'#EXT-X-MAP:URI="init.mp4?token={token}"\n'
                        f'#EXTINF:6,\nseg1.ts?token={token}\n#EXTINF:6,\nseg2.ts?token={token}\n').encode())
                if parts.path == '/live/tracks/seg2.ts':
                    return self.send(200, 'video/mp2t', b'\x47' + b'\x00' * 187 + b'\x47' + b'\x00' * 187)
                return self.send(404, 'text/plain', b'missing')

            def send(self, status, ctype, body):
                self.send_response(status)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ResolverConfig(unittest.TestCase):
    def write(self, channels):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'resolvers.json'
        path.write_text(json.dumps({'channels': channels, '_examples': [{'id': 'BAD ID'}]}))
        return path

    def test_seed_config(self):
        channels = load_resolvers(Path('config/resolvers.json'))
        self.assertEqual([(c.id, c.tvg_id, c.group_title) for c in channels],
                         [('naxcivan-tv', 'NaxcivanTV.az', 'Azerbaijan'), ('kanal-35', 'Kanal35.az', 'Azerbaijan'),
                          ('qafqaz-tv', 'QafqazTV.az', 'Azerbaijan')])
        self.assertTrue(all(c.type == 'yodaplayer' and c.proxied() for c in channels))
        self.assertEqual(channels[1].channel_key, 'kanal35')

    def test_validation(self):
        yoda = {'id': 'a', 'name': 'A', 'type': 'yodaplayer', 'page_url': 'https://p.test/', 'allow_hosts': ['cdn.test']}
        static = {'id': 's', 'name': 'S', 'type': 'static', 'url': 'https://Media.Test/live.m3u8', 'referrer': 'https://r/'}
        loaded = load_resolvers(self.write([yoda, static, dict(yoda, id='off', enabled=False)]))
        self.assertEqual([c.id for c in loaded], ['a', 's'])
        self.assertEqual(loaded[1].allow_hosts, ['media.test'])
        for bad in ([yoda, yoda], [dict(yoda, type='ftp')], [dict(yoda, page_url='')], [dict(yoda, allow_hosts=[])],
                    [dict(yoda, typo=1)], [dict(yoda, id='Bad Id')], [dict(static, url='file:///etc/passwd')],
                    [dict(yoda, channel_key='x')]):
            with self.assertRaises(ValueError):
                load_resolvers(self.write(bad))

    def test_token_parsing_from_fixture_html(self):
        page = ('<!DOCTYPE html><html><body><div class="player" data-token="' + make_token(1796834281) +
                '" data-token-exp="1796834281"><video></video></div><script src="bundle.js?v=1"></script></body></html>')
        self.assertEqual(parse_player_token(page), (make_token(1796834281), 1796834281))
        live = '<div class="player-container" data-token="' + make_token(1796854125) + '"></div>'
        self.assertEqual(parse_player_token(live)[1], 1796854125)  # exp from the token payload
        self.assertEqual(parse_player_token('<i token="abc.def">')[0], 'abc.def')
        with self.assertRaises(ResolveError):
            parse_player_token('<meta name="csrf-token" content="x">')

    def test_stream_rules(self):
        bundle = 'x.loader=1;!function({stream:t}){}({stream:"https://str.cdn.test/ntv/index.m3u8",accent:"#d"})'
        self.assertEqual(resolver.stream_from_bundle(bundle), 'https://str.cdn.test/ntv/index.m3u8')
        config = ('const channel_config = [{ channelID: "ntv", channelSource: "https://s/ntv/video.m3u8" },'
                  '{ channelID: "kanal35", channelName: "Kanal 35", channelSource: "https://s/kanal35/video.m3u8" }];')
        self.assertEqual(resolver.stream_from_channel_config(config, 'kanal35'), 'https://s/kanal35/video.m3u8')
        with self.assertRaises(ResolveError):
            resolver.stream_from_channel_config(config, 'radio')
        self.assertEqual(resolver.set_token('https://s/a.m3u8', 'a.b'), 'https://s/a.m3u8?token=a.b')
        self.assertEqual(resolver.set_token('https://s/a.ts?token=old&x=1', 'new'), 'https://s/a.ts?token=new&x=1')
        self.assertEqual(resolver.set_token('https://s/a.ts?x=1&token=old#f', 'n'), 'https://s/a.ts?x=1&token=n')
        self.assertEqual(resolver.set_token('https://s/a.ts?mytoken=1', 'n'), 'https://s/a.ts?mytoken=1&token=n')
        self.assertFalse(resolver.has_token('http://u:&token=1@s/a.ts'))

    def test_bounded_decompression(self):
        self.assertEqual(resolver._decode_body(gzip.compress(b'#EXTM3U\n'), 'gzip', 100), b'#EXTM3U\n')
        self.assertEqual(resolver._decode_body(zlib.compress(b'abc'), 'deflate', 10), b'abc')
        raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        self.assertEqual(resolver._decode_body(raw.compress(b'abc') + raw.flush(), 'deflate', 10), b'abc')
        for body, encoding in ((gzip.compress(b'0' * 1_000_000), 'gzip'), (b'x', 'br'), (b'not gzip', 'gzip')):
            with self.assertRaises(ResolveError):
                resolver._decode_body(body, encoding, 1000)

    def test_playlist_uri_rewriting(self):
        playlist = ('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="../keys/k1.bin?t=1",IV=0x1\n'
                    '#EXT-X-MAP:URI="init.mp4"\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="https://other.test/a.m3u8"\n'
                    '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://key"\n\n#EXTINF:6,\nseg 1.ts?token=x\n'
                    '#EXTINF:6,\nhttps://cdn.test/abs/seg2.ts\n#EXTINF:6,\n/root/seg3.ts\n')
        make = lambda url: 'P(' + url + ')'
        lines = resolver.rewrite_playlist(playlist, 'https://cdn.test/live/v1/mono.m3u8?token=x', make).splitlines()
        self.assertIn('#EXT-X-KEY:METHOD=AES-128,URI="P(https://cdn.test/live/keys/k1.bin?t=1)",IV=0x1', lines)
        self.assertIn('#EXT-X-MAP:URI="P(https://cdn.test/live/v1/init.mp4)"', lines)
        self.assertIn('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="P(https://other.test/a.m3u8)"', lines)
        self.assertIn('#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://key"', lines)
        self.assertIn('P(https://cdn.test/live/v1/seg 1.ts?token=x)', lines)
        self.assertIn('P(https://cdn.test/abs/seg2.ts)', lines)
        self.assertIn('P(https://cdn.test/root/seg3.ts)', lines)
        self.assertIn('#EXTINF:6,', lines)

    def test_host_allowlist(self):
        allow = ['yodacdn.net', '127.0.0.1']
        self.assertTrue(host_allowed('https://str2.yodacdn.net/a.ts', allow))
        self.assertTrue(host_allowed('http://127.0.0.1:8080/x', allow))
        for url in ('https://evilyodacdn.net/x', 'https://yodacdn.net.evil.com/x', 'http://yodacdn.net@evil.com/',
                    'http://evil:&token=1@yodacdn.net/', 'http://a@yodacdn.net/', 'http://yodacdn.net/a b',
                    'http://yodacdn.net/a\nb',
                    'file:///etc/passwd', 'ftp://yodacdn.net/x', 'http://yodacdn.net:99999/x', 'http:///x'):
            self.assertFalse(host_allowed(url, allow), url)


class ServerFixture:
    """Fake upstream + resolver server on loopback (mixed into the TestCases below)."""

    def setUp(self):
        env = patch.dict(os.environ, {'no_proxy': '127.0.0.1,localhost', 'NO_PROXY': '127.0.0.1,localhost'})
        env.start()
        self.addCleanup(env.stop)
        self.upstream = FakeUpstream()
        self.addCleanup(self.upstream.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for folder in ('config', 'dist', 'private'):
            (self.root / folder).mkdir()
        up = f'http://127.0.0.1:{self.upstream.port}'
        channels = [
            {'id': 'fake', 'name': 'Fake TV', 'type': 'yodaplayer', 'page_url': f'{up}/player/index.php',
             'referrer': 'https://site.test/', 'user_agent': UA, 'allow_hosts': ['127.0.0.1'],
             'tvg_id': 'Fake.az', 'logo': 'https://logo.test/f.png'},
            {'id': 'yt', 'name': 'Tube', 'type': 'youtube', 'url': 'https://www.youtube.com/@x/live'},
            {'id': 'plain', 'name': 'Plain', 'type': 'static', 'url': 'https://plain.test/live.m3u8'},
        ]
        (self.root / 'config' / 'resolvers.json').write_text(json.dumps({'channels': channels}))
        (self.root / 'dist' / 'all.m3u').write_text(
            '#EXTM3U\n#EXTINF:-1 tvg-id="Pub.az" group-title="Azerbaijan | News",Pub One\nhttps://pub.test/1.m3u8\n'
            '#EXTINF:-1 group-title="English | General",Pub Two\n#EXTVLCOPT:http-referrer=https://r.test/\n'
            'https://pub.test/2.m3u8\n')
        (self.root / 'private' / 'all.m3u').write_text(
            '#EXTM3U\n#EXTINF:-1 tvg-id="IdmanTV.az" group-title="Azerbaijan" x-private="1",Idman TV\n'
            'https://priv.test/idman.m3u8\n')
        self.server = make_server(self.root, port=0, ytdlp='/fake/yt-dlp')
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.app.port}'

    def uris(self, body):
        return [line for line in body.decode().splitlines() if line and not line.startswith('#')]


class ResolverServer(ServerFixture, unittest.TestCase):

    def test_home_playlist_composition(self):
        status, headers, body = get(self.base + '/home.m3u', {'Host': '192.168.1.50:8089'})
        self.assertEqual(status, 200)
        entries = parse_m3u(body.decode(), 'home', 0, [])
        self.assertEqual([e.name for e in entries], ['Fake TV', 'Tube', 'Plain', 'Idman TV', 'Pub One', 'Pub Two'])
        self.assertEqual([e.url for e in entries[:3]], ['http://192.168.1.50:8089/play/fake',
                                                       'http://192.168.1.50:8089/play/yt',
                                                       'http://192.168.1.50:8089/play/plain'])
        self.assertEqual((entries[0].extinf_attrs['tvg-id'], entries[0].group_title), ('Fake.az', 'Azerbaijan'))
        self.assertEqual(entries[5].extinf_attrs['http-referrer'], 'https://r.test/')
        for host in ('bad host', 'rebind.attacker.example:8089', 'tv-mac.lan:8089'):
            self.assertEqual(get(self.base + '/home.m3u', {'Host': host})[0], 421, host)
        self.server.app.host_names.add('tv-mac.lan')  # serve-home --allow-host tv-mac.lan
        status, _, body = get(self.base + '/home.m3u', {'Host': 'tv-mac.lan:8089'})
        self.assertEqual(status, 200)
        self.assertIn('http://tv-mac.lan:8089/play/fake', body.decode())
        status, _, body = get(self.base + '/home.m3u', {'Host': f'localhost:{self.server.app.port}'})
        self.assertIn(f'http://localhost:{self.server.app.port}/play/fake', body.decode())

    def test_yodaplayer_proxy_end_to_end(self):
        status, headers, body = get(self.base + '/play/fake')
        self.assertEqual((status, headers['Content-Type']), (200, 'application/vnd.apple.mpegurl'))
        variant = self.uris(body)
        self.assertEqual(len(variant), 1)
        self.assertTrue(variant[0].startswith(self.base + '/proxy/fake?u=http%3A%2F%2F127.0.0.1'))
        status, _, body = get(variant[0])
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertIn(f'URI="{self.base}/proxy/fake?u=', text.split('#EXT-X-KEY')[1].splitlines()[0])
        self.assertIn(f'#EXT-X-MAP:URI="{self.base}/proxy/fake?u=', text)
        segments = self.uris(body)
        status, headers, body = get(segments[-1])
        self.assertEqual((status, headers['Content-Type'], body[0], body[188]), (200, 'video/mp2t', 0x47, 0x47))
        paths = [path for path, _ in self.upstream.requests]
        self.assertEqual(paths, ['/player/index.php', '/player/bundle.js', '/live/index.m3u8',
                                 '/live/tracks/mono.m3u8', '/live/tracks/seg2.ts'])
        self.assertTrue(all(h['user-agent'] == UA for _, h in self.upstream.requests))
        self.assertEqual(self.upstream.requests[0][1]['referer'], 'https://site.test/')
        port = self.upstream.port
        self.assertEqual(self.upstream.requests[2][1]['referer'], f'http://127.0.0.1:{port}/')
        self.assertEqual(self.upstream.requests[2][1]['origin'], f'http://127.0.0.1:{port}')

    def test_expired_token_is_refreshed(self):
        status, _, body = get(self.base + '/play/fake')
        variant = self.uris(body)[0]
        self.upstream.revoked.add(self.upstream.tokens[-1])
        status, _, body = get(variant)
        self.assertEqual(status, 200)
        self.assertEqual(len(self.upstream.tokens), 2)
        self.assertIn('token=' + quote(self.upstream.tokens[-1], safe=''), body.decode().replace('%3D', '='))
        app = self.server.app
        session = app.sessions['fake']
        session.clock = lambda: self.upstream.exp - 59  # within a minute of exp
        session.current()
        self.assertEqual(len(self.upstream.tokens), 3)

    def test_proxy_refuses_foreign_hosts(self):
        before = len(self.upstream.requests)
        status, _, body = get(self.base + '/proxy/fake?u=' + quote('http://evil.example.com/x.m3u8', safe=''))
        self.assertEqual(status, 403)
        self.assertIn(b'not allowed', body)
        self.assertEqual(len(self.upstream.requests), before)
        for path in ('/proxy/fake?u=' + quote('file:///etc/passwd', safe=''), '/proxy/fake', '/proxy/yt?u=x',
                     '/proxy/nope?u=x', '/elsewhere'):
            self.assertIn(get(self.base + path)[0], {400, 403, 404}, path)
        target = quote(f'http://127.0.0.1:{self.upstream.port}/redirect-out', safe='')
        status, _, body = get(self.base + '/proxy/fake?u=' + target)
        self.assertEqual(status, 403)
        self.assertIn(b'evil.example.com', body)

    def test_youtube_and_static(self):
        manifest = 'https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/4000000000/id/x/index.m3u8'
        done = subprocess.CompletedProcess([], 0, stdout=manifest + '\n', stderr='')
        with patch.object(resolver.subprocess, 'run', return_value=done) as run:
            for _ in range(2):
                opener = build_opener(ProxyHandler({}), NoRedirect)
                with self.assertRaises(HTTPError) as caught:
                    opener.open(self.base + '/play/yt', timeout=10)
                self.assertEqual((caught.exception.code, caught.exception.headers['Location']), (302, manifest))
                caught.exception.close()
        self.assertEqual(run.call_count, 1)  # cached
        self.assertEqual(run.call_args.args[0][:3], ['/fake/yt-dlp', '-g', '--no-warnings'])
        self.server.app.yt_cache.clear()
        offline = subprocess.CompletedProcess([], 1, stdout='', stderr='ERROR: The channel is not currently live\n')
        with patch.object(resolver.subprocess, 'run', return_value=offline):
            status, _, body = get(self.base + '/play/yt')
        self.assertEqual(status, 503)
        self.assertIn(b'not live', body)
        opener = build_opener(ProxyHandler({}), NoRedirect)
        with self.assertRaises(HTTPError) as caught:
            opener.open(self.base + '/play/plain', timeout=10)
        self.assertEqual(caught.exception.headers['Location'], 'https://plain.test/live.m3u8')
        caught.exception.close()


class ResolverHardening(ServerFixture, unittest.TestCase):
    def test_proxy_refuses_injection_and_leaks_nothing(self):
        port = self.upstream.port
        before = len(self.upstream.requests)
        status, _, _ = get(self.base + '/proxy/fake?u=' + quote(
            f'http://evil:&token=1@127.0.0.1:{port}/live/index.m3u8', safe=''))
        self.assertEqual(status, 403)
        self.assertEqual(get(self.base + '/proxy/fake?u=' + quote(f'http://127.0.0.1:{port}/a\nb', safe=''))[0], 400)
        self.assertEqual(len(self.upstream.requests), before)
        status, _, body = get(self.base + '/proxy/fake?u=' + quote('http://127.0.0.1:1/x.ts?token=SECRET', safe=''))
        self.assertEqual(status, 502)
        self.assertNotIn(b'token', body)
        self.assertNotIn(b'SECRET', body)
        self.assertNotIn(self.upstream.tokens[-1].encode(), body)

    def test_spaces_html_and_nosniff(self):
        port = self.upstream.port
        status, headers, body = get(self.base + '/proxy/fake?u=' + quote(f'http://127.0.0.1:{port}/open/seg 1.ts', safe=''))
        self.assertEqual((status, body[0]), (200, 0x47))
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        status, headers, _ = get(self.base + '/proxy/fake?u=' + quote(f'http://127.0.0.1:{port}/open/page.html', safe=''))
        self.assertEqual((status, headers['Content-Type']), (200, 'application/octet-stream'))

    def test_bundle_must_come_from_the_player_host(self):
        channels = [{'id': 'evil', 'name': 'Evil', 'type': 'yodaplayer', 'allow_hosts': ['127.0.0.1'],
                     'page_url': f'http://127.0.0.1:{self.upstream.port}/evilplayer/index.php'}]
        path = self.root / 'config' / 'evil.json'
        path.write_text(json.dumps({'channels': channels}))
        with self.assertRaises(ResolveError) as caught:
            HomeApp(self.root, 0, resolvers_path=path, ytdlp='').play('evil', 'http://127.0.0.1:1')
        self.assertIn("not on the player's host", str(caught.exception))

    def test_malformed_requests_get_an_answer(self):
        import socket
        port = self.server.app.port
        for raw in (b'GET http://[::1/ HTTP/1.0\r\n\r\n', b'GET /' + b'a' * 70000 + b' HTTP/1.0\r\n\r\n'):
            with socket.create_connection(('127.0.0.1', port), timeout=5) as conn:
                conn.sendall(raw)
                self.assertTrue(conn.recv(64).startswith(b'HTTP/1.'), raw[:20])
        self.assertEqual(get(self.base + '/home.m3u')[0], 200)  # server still serves

    def test_forced_refresh_is_throttled(self):
        session = self.server.app.sessions['fake']
        session.current()
        issued = len(self.upstream.tokens)
        session.current(force=True)
        session.current(force=True)
        self.assertEqual(len(self.upstream.tokens), issued + 1)


class NoRedirect(resolver.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


if __name__ == '__main__':
    unittest.main()
