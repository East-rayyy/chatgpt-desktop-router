"""Behavior checks for the relay's decisions, its HTTPS front end and the worker stand-in.

No OpenAI service, real sign-in or app profile is used: sign-ins are invented,
and "OpenAI" is a local stand-in that records which sign-in reached it.

    python3 -I tests/test_relay.py
"""
import base64
import http.client
import http.server
import importlib.machinery
import importlib.util
import io
import json
import contextlib
import os
import shutil
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


relay = load('codex_relay', HERE.parent / 'codex-relay')
worker = load('codex_worker', HERE.parent / 'codex-worker')
FAKE_WORKER = str(HERE / 'fake-worker.py')

REPLY_HEADERS = {'x-codex-plan-type': 'pro', 'x-codex-primary-used-percent': '40', 'x-codex-primary-reset-at': '1797896216',
                 'x-codex-credits-has-credits': 'False', 'x-codex-credits-balance': '0'}.items()
STREAM = (b'event: response.created\ndata: {"type":"response.created"}\n\n'
          b'event: response.completed\ndata: {"type":"response.completed"}\n\n')
LIMITED = json.dumps({'error': {'code': 'usage_limit_reached', 'plan_type': 'pro'}}).encode()
BAD = json.dumps({'error': {'code': 'bad_request', 'message': 'unsupported model'}}).encode()
REFUSED = json.dumps({'error': {'code': 'invalid_api_key', 'message': 'Incorrect API key provided'}}).encode()
SECRETS = ('acct-one', 'acct-two', 'acct-session', 'Bearer', 'invented')


def token(hours, subject):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
    return part({'alg': 'none'}) + '.' + part({'exp': int(time.time() + hours * 3600), 'sub': subject}) + '.signature'


def sign_in(home, subject, hours=240):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    made = token(hours, subject)
    (home / 'auth.json').write_text(json.dumps({'tokens': {'access_token': made, 'account_id': subject,
                                                           'refresh_token': 'invented', 'id_token': 'invented'}}))
    return made


def open_files():
    return len(os.listdir('/proc/self/fd'))


class Upstream(http.server.BaseHTTPRequestHandler):
    """Stand-in for OpenAI's backend: records the sign-in of each request."""
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def account(self):
        return self.headers.get('chatgpt-account-id')

    def do_GET(self):
        self.received(b'')
        if self.path.endswith(relay.USAGE_PATH):
            # The app's question about an allowance: answered with the asking account's own.
            if self.account() in self.server.refusing:
                self.answer(LIMITED, 429)
            else:
                self.answer(json.dumps({'account': self.account(),
                                        'used_percent': self.server.used.get(self.account(), 40)}).encode(), 200)
            return
        self.answer(b'{"ok": true}', 200)

    def do_POST(self):
        self.received(self.rfile.read(int(self.headers.get('Content-Length') or 0)))
        if not self.path.endswith('/responses'):
            self.answer(b'{"ok": true}', 200)
        elif self.account() in self.server.rejecting:
            self.answer(REFUSED, 401, chunked=self.server.chunk_errors)
        elif self.server.bad_request:
            self.answer(BAD, 400, chunked=self.server.chunk_errors)
        elif self.account() in self.server.refusing:
            self.answer(LIMITED, 429, chunked=self.server.chunk_errors)
        else:
            self.answer(STREAM, 200, stream=True)

    do_PUT = do_POST  # so a check can tell a method that was passed on from one that was not

    def received(self, body):
        self.server.seen.append({'path': self.path, 'method': self.command, 'account': self.account(),
                                 'bearer': self.headers.get('Authorization'), 'body': body,
                                 'headers': self.headers.raw_items()})

    def answer(self, body, status, stream=False, chunked=False):
        self.send_response(status)
        self.send_header('x-codex-plan-type', 'pro')
        self.send_header('x-codex-primary-used-percent', str(self.server.used.get(self.account(), 40)))
        self.send_header('x-codex-credits-has-credits', 'False')
        self.send_header('x-request-id', 'invented-request-id')
        pieces = STREAM.split(b'\n\n')[:-1] if stream else ([body[:5], body[5:]] if chunked else [])
        if stream or chunked:
            self.send_header('Content-Type', 'text/event-stream' if stream else 'application/json')
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            for piece in pieces:
                chunk = piece + b'\n\n' if stream else piece
                self.wfile.write(b'%x\r\n' % len(chunk) + chunk + b'\r\n')
                self.wfile.flush()
                time.sleep(0.01)
            self.wfile.write(b'0\r\n\r\n')
        else:
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def serve_upstream():
    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
    server = Server(('127.0.0.1', 0), Upstream)
    server.seen, server.refusing, server.rejecting, server.used = [], set(), set(), {}
    server.bad_request = server.chunk_errors = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def echo_websocket(seen, refuse=None):
    """Stand-in that carries a proper WebSocket upgrade, and echoes bytes afterwards."""
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(8)

    def run():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            with connection:
                head = b''
                while b'\r\n\r\n' not in head:
                    head += connection.recv(4096)
                seen.append(head)
                lines = dict((k.strip().lower(), v.strip()) for k, _, v in
                             (line.decode('latin-1').partition(':') for line in head.split(b'\r\n')[1:] if b':' in line))
                account = lines.get('chatgpt-account-id')
                proper = lines.get('upgrade', '').lower() == 'websocket' and 'upgrade' in lines.get('connection', '').lower()
                if not proper or lines.get('x-refuse') == 'request':
                    # Far more than one packet, and no close: only the length says where it ends.
                    body = b'{"detail": "expected an upgrade", "padding": "' + b'x' * 300000 + b'"}'
                    connection.sendall(b'HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: '
                                       + str(len(body)).encode() + b'\r\n\r\n' + body)
                    continue
                if refuse and refuse(account):
                    connection.sendall(b'HTTP/1.1 429 Too Many Requests\r\nContent-Type: application/json\r\n'
                                       b'x-codex-primary-used-percent: 100\r\nContent-Length: '
                                       + str(len(LIMITED)).encode() + b'\r\n\r\n' + LIMITED)
                    continue
                connection.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n')
                try:
                    while chunk := connection.recv(4096):
                        connection.sendall(chunk)
                except OSError:
                    pass
    threading.Thread(target=run, daemon=True).start()
    return listener


def carried(seen):
    """For each upgrade the stand-in received: its account, its header names and the raw text."""
    out = []
    for head in seen:
        lines = head.decode('latin-1').split('\r\n')
        names = [line.partition(':')[0].strip().lower() for line in lines[1:] if ':' in line]
        account = next(line.split(':', 1)[1].strip() for line in lines if line.lower().startswith('chatgpt-account-id:'))
        out.append({'account': account, 'names': names, 'text': head.decode('latin-1')})
    return out


class Lab(unittest.TestCase):
    def setUp(self):
        saved = os.environ.get('CHATGPT_ROUTER_HOME')
        if saved is None:
            self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_HOME', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'CHATGPT_ROUTER_HOME', saved)
        self.root = Path(tempfile.mkdtemp(prefix='codex-relay-test-'))
        os.environ['CHATGPT_ROUTER_HOME'] = str(self.root)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.one = sign_in(self.root / 'profiles' / 'one' / 'codex', 'acct-one')
        self.two = sign_in(self.root / 'profiles' / 'two' / 'codex', 'acct-two')
        self.session = sign_in(self.root / 'session', 'acct-session')
        self.upstream = serve_upstream()
        for cleanup in (self.upstream.server_close, self.upstream.shutdown):
            self.addCleanup(cleanup)
        self.addCleanup(setattr, relay, 'probe', relay.probe)
        relay.probe = self.fake_probe
        self.headers_seen = {}
        self.config = {'order': ['one', 'two', 'main'], 'session_home': str(self.root / 'session'), 'caps': {}, 'port': 0,
                       'upstream_host': '127.0.0.1', 'upstream_port': self.upstream.server_address[1],
                       'upstream_tls': False, 'refresh_margin_hours': 12}

    def fake_probe(self, home):
        """What the stand-in backend would say about an account's allowance."""
        account = 'acct-' + Path(home).parent.name
        if account not in ('acct-one', 'acct-two'):
            return None
        return {'used_pct': float(self.upstream.used.get(account, 40)), 'resets_at': 1797896216, 'plan': 'pro',
                'credits': False, 'limit_reached': False, 'updated_at': time.time()}

    def stop(self):
        """End the relay once its background readings are over, so the folder can be removed."""
        router = self.server.router
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (router.probing or router.refreshing):
            time.sleep(0.02)
        self.server.shutdown()
        self.server.server_close()
        self.server.log.close()

    def start(self, **changes):
        self.server, info = relay.build(dict(self.config, probe_seconds=0, **changes))
        self.server.router.refresh_all()  # what the relay does as soon as it listens
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop)
        (self.root / '.session.pid').write_text(f'{os.getpid()}\n')  # as if the launcher had started the app
        return info

    def tunneled(self, info):
        plain = socket.create_connection(('127.0.0.1', info['port']), timeout=20)
        return ssl.create_default_context(cafile=info['ca']).wrap_socket(plain, server_hostname='127.0.0.1')

    def model(self, info, bearer=None, method='POST', path='/backend-api/codex/responses', chunked=False):
        connection = http.client.HTTPSConnection('127.0.0.1', info['port'], timeout=20,
                                                 context=ssl.create_default_context(cafile=info['ca']))
        headers = {'Authorization': f'Bearer {bearer or self.session}', 'chatgpt-account-id': 'acct-session',
                   'Content-Type': 'application/json'}
        if chunked:
            connection.request(method, path, body=iter([b'{"input": ', b'"chunked body"}']), headers=headers,
                               encode_chunked=True)
        else:
            connection.request(method, path, body=b'{"input": "x"}' if method == 'POST' else None, headers=headers)
        response = connection.getresponse()
        body = response.read()
        self.headers_seen = {key.lower(): value for key, value in response.getheaders()}
        connection.close()
        return response.status, body

    def upgrade_request(self, bearer=None, proper=True, lowercase=False, extra=''):
        names = ('upgrade', 'connection') if lowercase else ('Upgrade', 'Connection')
        return (f'GET /backend-api/codex/responses HTTP/1.1\r\nHost: 127.0.0.1\r\n{names[0]}: websocket\r\n'
                + (f'{names[1]}: keep-alive, Upgrade\r\n' if proper else '')
                + 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n'
                + extra + f'Authorization: Bearer {bearer or self.session}\r\nchatgpt-account-id: acct-session\r\n\r\n')

    @staticmethod
    def ask(connection, request):
        """(status line, what had followed the head when it arrived) of one request sent raw."""
        connection.sendall(request.encode())
        response = b''
        while b'\r\n\r\n' not in response:
            chunk = connection.recv(65536)
            if not chunk:
                break
            response += chunk
        head, _, rest = response.partition(b'\r\n\r\n')
        return head.split(b'\r\n')[0].decode(), rest

    def upgrade(self, info, **options):
        """(status line, what followed the head) of an upgrade request sent through the relay."""
        with self.tunneled(info) as connection:
            line, rest = self.ask(connection, self.upgrade_request(**options))
            if line.startswith('HTTP/1.1 101'):
                connection.sendall(b'payload after the upgrade')
                return line, connection.recv(64)
            while chunk := connection.recv(65536):  # a refusal: the relay closes once it handed it all over
                rest += chunk
            return line, rest

    def raw(self, info, request):
        """Everything the relay answers to a request written out by hand."""
        with self.tunneled(info) as connection:
            connection.sendall(request.encode())
            response = b''
            while chunk := connection.recv(65536):
                response += chunk
            return response

    def websocket_stand_in(self, refuse=None):
        seen = []
        listener = echo_websocket(seen, refuse=refuse)
        self.addCleanup(listener.close)
        return seen, listener.getsockname()[1]

    def accounts_seen(self):
        return [entry['account'] for entry in self.upstream.seen]

    def state(self):
        return json.loads((self.root / 'relay-state.json').read_text())

    def log(self):
        return [json.loads(line) for line in (self.root / 'relay.jsonl').read_text().splitlines()]

    def written(self):
        """Everything the relay wrote down about its work."""
        return ''.join(path.read_text() for path in (self.root / 'relay.jsonl', self.root / 'relay-state.json'))


class Decisions(unittest.TestCase):
    def test_hours_left_reads_a_jwt_expiry_and_nothing_else(self):
        self.assertAlmostEqual(relay.hours_left(token(240, 'a')), 240, delta=1)
        self.assertIsNone(relay.hours_left('not-a-jwt'))
        self.assertIsNone(relay.hours_left('a.b.c'))

    def test_sign_in_is_usable_only_with_room_before_expiry(self):
        self.assertFalse(relay.sign_in_usable(None, 12))
        self.assertFalse(relay.sign_in_usable({'hours_left': 3}, 12))
        self.assertTrue(relay.sign_in_usable({'hours_left': 300}, 12))
        self.assertTrue(relay.sign_in_usable({'hours_left': None}, 12))

    def test_allowance_from_recorded_headers(self):
        allowance = relay.allowance_from_headers(REPLY_HEADERS, 1000)
        self.assertEqual((allowance['used_pct'], allowance['resets_at'], allowance['plan'], allowance['credits']),
                         (40.0, 1797896216, 'pro', False))
        self.assertIsNone(relay.allowance_from_headers({'content-type': 'text/event-stream'}.items(), 1000))
        fuller = dict(REPLY_HEADERS, **{'x-codex-secondary-used-percent': '80', 'x-codex-secondary-reset-at': '1797600000'})
        allowance = relay.allowance_from_headers(fuller.items(), 1000)
        self.assertEqual((allowance['used_pct'], allowance['resets_at']), (80.0, 1797600000),
                         'a second, fuller window on the reply counts')
        lighter = dict(REPLY_HEADERS, **{'x-codex-secondary-used-percent': '10', 'x-codex-secondary-reset-at': '1797600000'})
        self.assertEqual(relay.allowance_from_headers(lighter.items(), 1000)['used_pct'], 40.0)

    def test_only_a_quota_refusal_counts_as_a_limit(self):
        self.assertTrue(relay.is_limit_refusal(429, LIMITED, []))
        self.assertTrue(relay.is_limit_refusal(429, b'', [('x-codex-limit-reached', 'true')]))
        self.assertFalse(relay.is_limit_refusal(429, json.dumps({'error': {'code': 'other'}}).encode(), []))
        self.assertFalse(relay.is_limit_refusal(401, LIMITED, []))
        self.assertFalse(relay.is_limit_refusal(200, LIMITED, []))

    def test_logged_paths_keep_route_words_and_replace_every_other_segment(self):
        self.assertEqual(relay.masked_path('/backend-api/codex/threads/0123abcd-12ef-89ab-cdef-0123456789ab/responses'),
                         '/backend-api/codex/threads/<id>/responses')
        self.assertEqual(relay.masked_path('/backend-api/wham/rate-limit-reset-credits'),
                         '/backend-api/wham/rate-limit-reset-credits')
        self.assertEqual(relay.masked_path('/backend-api/files/someone@example.com/file-7XkQB3LmZ'),
                         '/backend-api/files/<id>/<id>')
        self.assertEqual(relay.masked_path('/backend-api/sess_abcDEF/workspace.draft'), '/backend-api/<id>/<id>')
        self.assertEqual(relay.masked_path('/backend-api/a/b?token=abc'), '/backend-api/a/b')


class Readings(unittest.TestCase):
    def router(self, home):
        return relay.Router({'order': ['one']}, Path(home) / 'state.json', prober=lambda _home: None)

    def test_an_account_with_no_recent_reading_is_not_used(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home)
            self.assertFalse(router.eligible('one'), 'never read: not used')
            router.remember('one', {'used_pct': 40.0, 'limit_reached': False, 'updated_at': time.time()})
            self.assertTrue(router.eligible('one'))
            router.remember('one', {'used_pct': 40.0, 'limit_reached': False, 'updated_at': time.time() - 3600})
            self.assertFalse(router.eligible('one'), 'an hour-old reading: not used')

    def test_an_account_whose_sign_in_was_refused_is_left_alone_for_a_while(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home)
            router.remember('one', {'used_pct': 40.0, 'limit_reached': False, 'updated_at': time.time()})
            self.assertTrue(router.eligible('one'))
            self.assertTrue(router.after_answer('one', 401, REFUSED, []), 'the request moves on')
            self.assertFalse(router.eligible('one'), 'not asked again right away')
            router.state['accounts']['one']['refused_at'] -= 601
            self.assertTrue(router.eligible('one'), 'asked again after the pause')

    def test_a_refusal_on_record_does_not_stand_in_for_a_reading(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home)
            router.after_answer('one', 401, REFUSED, [])
            router.state['accounts']['one']['refused_at'] -= 3600
            self.assertFalse(router.eligible('one'), 'nothing is known about its allowance')

    def use_fake_worker(self, mode):
        self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_TEST_WORKER', None)
        self.addCleanup(setattr, relay, 'CODEX', relay.CODEX)
        relay.CODEX = FAKE_WORKER
        os.environ['CHATGPT_ROUTER_TEST_WORKER'] = mode

    def test_probe_reads_the_allowance_from_the_accounts_own_worker(self):
        self.use_fake_worker('ok')
        self.addCleanup(setattr, relay, 'ask_worker', relay.ask_worker)
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            home = Path(home)
            (home / 'auth.json').write_text('{}')
            reading = relay.probe(home)
            self.assertLess(abs(reading.pop('updated_at') - time.time()), 5)
            self.assertEqual(reading, {'used_pct': 40.0, 'resets_at': 1797896216, 'plan': 'pro', 'credits': False,
                                       'reset_credits': 0, 'limit_reached': False})
            for mode in ('request-first', 'signed-out', 'other-error'):
                os.environ['CHATGPT_ROUTER_TEST_WORKER'] = mode
                self.assertEqual(relay.probe(home)['used_pct'] if mode == 'request-first' else relay.probe(home),
                                 40.0 if mode == 'request-first' else None, mode)
            os.environ['CHATGPT_ROUTER_TEST_WORKER'] = 'two-windows'
            reading = relay.probe(home)
            reading.pop('updated_at')
            self.assertEqual(reading, {'used_pct': 100.0, 'resets_at': 1797600000, 'plan': 'pro', 'credits': False,
                                       'reset_credits': 2, 'limit_reached': True},
                             'the fullest window decides, and its reset time is the one that matters')
            (home / 'auth.json').unlink()
            relay.ask_worker = lambda *_args, **_options: self.fail('no worker may start without a sign-in')
            self.assertIsNone(relay.probe(home))

    def test_questioning_a_worker_leaves_nothing_open(self):
        self.use_fake_worker('ok')
        before = open_files()
        relay.ask_worker('/nonexistent', 'account/rateLimits/read', {})
        relay.ask_worker('/nonexistent', 'account/rateLimits/read', {})
        self.assertEqual(open_files(), before, 'a relay asks for weeks: one leaked pipe per question adds up')

    def test_a_worker_that_never_answers_is_given_up_on(self):
        self.use_fake_worker('stall')
        started = time.monotonic()
        self.assertIsNone(relay.ask_worker('/nonexistent', 'account/read', {'refreshToken': True}, seconds=1))
        self.assertLess(time.monotonic() - started, 8)

    def test_a_silent_worker_is_gone_after_the_question(self):
        self.use_fake_worker('ok')
        relay.ask_worker('/nonexistent', 'account/rateLimits/read', {})

        def alive():
            running = []
            for path in Path('/proc').glob('[0-9]*'):
                try:
                    if b'fake-worker.py\x00app-server' in (path / 'cmdline').read_bytes():
                        running.append(path.name)
                except OSError:
                    pass  # a process that left while being looked at
            return running
        deadline = time.monotonic() + 5
        while alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(alive(), [])


class HandNotes(unittest.TestCase):
    """A reading noted by hand in seed.json, applied once like any other reading."""

    def setUp(self):
        saved = os.environ.get('CHATGPT_ROUTER_HOME')
        if saved is None:
            self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_HOME', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'CHATGPT_ROUTER_HOME', saved)
        self.root = Path(tempfile.mkdtemp(prefix='codex-relay-test-'))
        os.environ['CHATGPT_ROUTER_HOME'] = str(self.root)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.notes = []

    def router(self, state='state.json', **config):
        router = relay.Router(dict({'order': ['one', 'two', 'main']}, **config), self.root / state,
                              prober=lambda _home: None)
        router.tell = self.notes.append
        return router

    def note(self, **fields):
        (self.root / 'seed.json').write_text(json.dumps(fields))

    def account(self, router, name):
        return router.state['accounts'].get(name) or {}

    def test_a_valid_note_becomes_the_accounts_reading_once(self):
        router = self.router()
        self.note(name='one', used_pct=55, resets_at=1797896216)
        router.reload_config()
        account = self.account(router, 'one')
        self.assertEqual((account['used_pct'], account['resets_at'], account['limit_reached'], account['seeded']),
                         (55.0, 1797896216, False, True))
        self.assertLess(abs(account['updated_at'] - time.time()), 5)
        self.assertTrue(router.eligible('one'), 'a fresh reading, from anywhere, makes an account usable')
        self.assertEqual(self.notes, ['reading noted by hand: one 55% used'], 'one line in the log')
        self.assertFalse((self.root / 'seed.json').exists())
        self.assertTrue((self.root / 'seed.done.json').exists())
        saved = json.loads((self.root / 'state.json').read_text())['accounts']['one']
        self.assertEqual(saved['seeded'], True, 'kept like any other reading')
        router.reload_config()
        self.assertEqual(self.notes, ['reading noted by hand: one 55% used'], 'applied once, not again')
        self.assertEqual(self.account(router, 'one')['used_pct'], 55.0)

    def test_a_note_keeps_what_was_already_known_about_the_account(self):
        router = self.router()
        router.remember('one', {'used_pct': 40.0, 'resets_at': None, 'plan': 'pro', 'credits': False,
                                'reset_credits': 2, 'limit_reached': False, 'updated_at': time.time()})
        self.note(name='one', used_pct=100, resets_at=None)
        router.reload_config()
        account = self.account(router, 'one')
        self.assertEqual((account['plan'], account['credits'], account['reset_credits']), ('pro', False, 2))
        self.assertEqual((account['used_pct'], account['limit_reached']), (100.0, True))
        self.assertFalse(router.eligible('one'), 'nothing is sent to an account at its limit')
        self.assertEqual(self.notes, ['reading noted by hand: one 100% used'])

    def test_a_note_that_cannot_be_used_is_put_aside_and_reported(self):
        router = self.router()
        for text, why in (('{not finished json', 'not valid JSON'),
                          ('[1, 2]', 'not a JSON object'),
                          ('{"used_pct": 40}', 'no account named in it'),
                          ('{"name": "one", "used_pct": 101}', 'used_pct must be a number from 0 to 100'),
                          ('{"name": "one", "used_pct": "55"}', 'used_pct must be a number from 0 to 100'),
                          ('{"name": "one", "used_pct": true}', 'used_pct must be a number from 0 to 100'),
                          ('{"name": "one", "used_pct": 55, "resets_at": "soon"}',
                           'resets_at must be a number of seconds or null')):
            with self.subTest(why=why):
                (self.root / 'seed.json').write_text(text)
                router.reload_config()
                self.assertEqual(router.state['accounts'], {}, 'nothing is applied')
                self.assertFalse((self.root / 'seed.json').exists())
                self.assertTrue((self.root / 'seed.invalid.json').exists())
                self.assertEqual(self.notes[-1], f'hand reading ignored: {why}')
                self.notes.clear()

    def test_a_note_for_an_unknown_account_is_ignored(self):
        router = self.router(order=['one', 'two'])
        self.note(name='three', used_pct=40, resets_at=None)
        router.reload_config()
        self.assertEqual(router.state['accounts'], {})
        self.assertTrue((self.root / 'seed.invalid.json').exists())
        self.assertEqual(self.notes, ['hand reading ignored: three is not in the order'])

    def test_main_may_be_named_only_with_probe_main_or_a_reading_already_on_record(self):
        self.note(name='main', used_pct=40, resets_at=None)
        plain = self.router(state='plain.json')
        plain.reload_config()
        self.assertEqual(plain.state['accounts'], {}, 'without probe_main the name is unknown')
        self.assertEqual(self.notes, ['hand reading ignored: main needs probe_main, or a reading already on record'])
        self.note(name='main', used_pct=40, resets_at=None)
        asking = self.router(state='asking.json', probe_main=True)
        asking.reload_config()
        self.assertEqual(self.account(asking, 'main')['seeded'], True)
        self.assertEqual(self.notes[-1], 'reading noted by hand: main 40% used')
        self.note(name='main', used_pct=40, resets_at=None)
        already = self.router(state='already.json')
        already.remember('main', {'used_pct': 70.0, 'limit_reached': False, 'updated_at': time.time()})
        already.reload_config()
        self.assertEqual(self.account(already, 'main')['used_pct'], 40.0, 'a reading on record lets a note in')

    def test_a_noted_reading_grows_stale_and_is_replaced_by_the_accounts_own(self):
        router = self.router()
        self.note(name='one', used_pct=55, resets_at=None)
        router.reload_config()
        self.assertTrue(router.eligible('one'))
        router.state['accounts']['one']['updated_at'] = time.time() - 3600
        self.assertFalse(router.eligible('one'), 'an hour-old reading is not used, wherever it came from')
        router.prober = lambda _home: {'used_pct': 40.0, 'resets_at': 1797896216, 'plan': 'pro', 'credits': False,
                                       'reset_credits': 0, 'limit_reached': False, 'updated_at': time.time()}
        router.refresh_one('one')
        account = self.account(router, 'one')
        self.assertEqual(account['used_pct'], 40.0)
        self.assertNotIn('seeded', account, 'the account itself replaces the noted reading')
        self.assertTrue(router.eligible('one'))

    class Halt(Exception):
        pass

    def test_a_note_that_appears_during_the_wait_between_cycles_is_seen_at_once(self):
        router = self.router()
        steps = []

        def pausing(seconds):
            steps.append(seconds)
            if len(steps) == 1:
                self.note(name='one', used_pct=55, resets_at=None)  # the note appears mid-wait
            else:
                raise self.Halt()
        with self.assertRaises(self.Halt):
            router.wait_between_refreshes(240, pause=pausing)
        self.assertEqual(steps, [2, 2], 'the wait goes in short steps, not one long one')
        self.assertEqual(self.account(router, 'one')['seeded'], True,
                         'applied during the wait, well before the interval is over')
        self.assertEqual(self.notes, ['reading noted by hand: one 55% used'])
        self.assertTrue((self.root / 'seed.done.json').exists())
        taken = []
        router.wait_between_refreshes(5, pause=taken.append)
        self.assertEqual(taken, [2, 2, 1], 'the whole interval is still waited out')


class WorkerStandIn(unittest.TestCase):
    INFO = {'base_url': 'https://127.0.0.1:8797/backend-api', 'ca': '/x/bundle.pem', 'pid': 1}

    def test_only_the_app_server_subcommand_is_routed(self):
        routed = worker.routed(['-c', 'features.code_mode_host=true', 'app-server', '--analytics-default-enabled'], self.INFO)
        self.assertEqual(routed[:5], ['-c', 'features.code_mode_host=true', 'app-server', '-c',
                                      'chatgpt_base_url="https://127.0.0.1:8797/backend-api"'])
        self.assertEqual(routed[5:], ['--analytics-default-enabled'])
        for argv in (['--version'], ['app-server', 'daemon', 'version'], ['app-server', 'proxy'], ['exec-server', '--remote'],
                     ['app-server', 'generate-json-schema', '--out', '/x'], ['exec', 'app-server'], ['-c', 'app-server'],
                     ['app-server', 'help']):
            self.assertIsNone(worker.routed(argv, self.INFO), argv)
        self.assertIsNone(worker.routed(['app-server'], None))

    def test_no_relay_no_routing(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            saved = os.environ.get('CHATGPT_ROUTER_HOME')
            self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_HOME', None) if saved is None \
                else self.addCleanup(os.environ.__setitem__, 'CHATGPT_ROUTER_HOME', saved)
            os.environ['CHATGPT_ROUTER_HOME'] = home
            self.assertIsNone(worker.relay(), 'no relay file')
            (Path(home) / 'relay.json').write_text(json.dumps(dict(self.INFO, pid=os.getpid())))
            self.assertIsNone(worker.relay(), 'a live process id that is not the relay is ignored')

    def test_routing_needs_the_router_launched_app_unless_asked_for(self):
        self.addCleanup(os.environ.pop, 'CODEX_WORKER_ROUTE', None)
        os.environ.pop('CODEX_WORKER_ROUTE', None)
        self.assertFalse(worker.app_started_by_router(), 'this test was not started by the router')
        os.environ['CODEX_WORKER_ROUTE'] = '1'
        self.assertTrue(worker.app_started_by_router())

    def test_the_pinned_key_is_found_in_either_shape_of_the_app_command_line(self):
        pin, flag = 'PIN', '--ignore-certificate-errors-spki-list='
        self.assertTrue(worker.pinned(f'/usr/lib/chatgpt/ChatGPT\0{flag}{pin}\0'.encode()), 'the arguments as they were given')
        self.assertTrue(worker.pinned(f'/usr/lib/chatgpt/ChatGPT\0--type=utility\0{flag}other,{pin}\0'.encode(), pin),
                        'one of the keys the flag names, as the app passes it to a process it starts')
        self.assertTrue(worker.pinned(f'/usr/lib/chatgpt/ChatGPT {flag}{pin}\0'.encode(), pin),
                        'one line with spaces, as the desktop app rewrites it')
        self.assertTrue(worker.pinned(f'/usr/lib/chatgpt/ChatGPT {flag}{pin} --new-window\0'.encode(), pin))
        inside = f'/usr/lib/chatgpt/ChatGPT\0--note=relay pin {flag}{pin}\0'.encode()
        for other in (b'/usr/lib/chatgpt/ChatGPT\0', f'/usr/lib/chatgpt/ChatGPT\0--x={flag}{pin}\0'.encode(),
                      b'/usr/lib/chatgpt/ChatGPT --ignore-certificate-errors-spki-listX=PIN\0',
                      f'/usr/lib/chatgpt/ChatGPT {flag}ANOTHER-KEY\0'.encode(), inside,
                      f'/usr/lib/chatgpt/ChatGPT\0--other\0--note=relay pin {flag}{pin}\0'.encode()):
            self.assertFalse(worker.pinned(other, pin), other)
        self.assertFalse(worker.pinned(inside), 'the flag text inside another argument is not a flag, whichever key it names')
        self.assertTrue(worker.pinned(f'/usr/lib/chatgpt/ChatGPT --other=1 {flag}{pin}\0'.encode(), pin),
                        'one line with spaces and another flag before it')

    def test_a_process_that_is_gone_while_looked_at_ends_the_walk_quietly(self):
        self.assertEqual(worker.parent(2 ** 22 + 5), 0, 'nothing above it can be read; that is not an error')

    def test_the_real_worker_is_not_given_the_name_the_app_was_pointed_at(self):
        seen = []
        real = (os.execve, worker.relay, worker.app_started_by_router)
        had = os.environ.pop('CODEX_CLI_PATH', None)
        os.execve = lambda path, arguments, environment: seen.append((path, arguments, environment))
        worker.relay = lambda: dict(self.INFO)
        worker.app_started_by_router = lambda pin=None: True
        try:
            os.environ['CODEX_CLI_PATH'] = '/where/the/app/points'
            worker.main(['app-server'])
        finally:
            os.execve, worker.relay, worker.app_started_by_router = real
            os.environ.pop('CODEX_CLI_PATH', None)
            if had is not None:
                os.environ['CODEX_CLI_PATH'] = had
        path, arguments, environment = seen[0]
        self.assertEqual(path, worker.REAL)
        self.assertEqual(environment.get('CODEX_CA_CERTIFICATE'), self.INFO['ca'])
        self.assertIn('chatgpt_base_url=', ' '.join(arguments))
        self.assertNotIn('CODEX_CLI_PATH', environment,
                         'the worker writes that name into its own config, and there it must name the real worker')


class AppBuildWatch(unittest.TestCase):
    """The relay has the launcher test the next app build offline, over and over,
    but asks nothing in its first minutes, and no check outlives it."""

    class Halt(Exception):
        pass

    class Finished:
        """A launcher child whose check is already over, with what it said."""

        def __init__(self, stdout=''):
            self.stdout = io.StringIO(stdout)

        def poll(self):
            return 0

    class Running:
        """A launcher child that stays running until it is ended."""

        def __init__(self):
            self.stdout = io.StringIO('')
            self.ended = threading.Event()
            self.signals = []

        def poll(self):
            return 0 if self.ended.is_set() else None

        def terminate(self):
            self.signals.append('term')
            self.ended.set()

        def kill(self):
            self.signals.append('kill')
            self.ended.set()

        def wait(self, timeout=None):
            return self.poll()

    def router(self, home, **config):
        return relay.Router(dict({'order': ['one']}, **config), Path(home) / 'state.json', prober=lambda _home: None)

    def launcher(self, home):
        path = Path(home) / 'chatgpt-router'
        path.write_text('#!/bin/sh\n')
        return path

    def watch(self, router, home, run, config=True, until=2):
        """The watch run in this thread until its `until`th pause.

        Everything it did on the way: the waits, and the launcher asking in between.
        """
        asked, waits = [], []

        def starting(command, **_options):
            asked.append(command)
            return run(command)
        def pausing(seconds):
            asked.append(('wait', seconds))
            waits.append(seconds)
            if len(waits) == until:
                raise self.Halt()
        with self.assertRaises(self.Halt):
            relay.watch_app_builds(router, 30, launcher=self.launcher(home) if config else Path(home) / 'absent',
                                   child=relay.LauncherChild(start=starting), pause=pausing)
        return asked

    def test_the_launchers_verdict_is_read_from_its_own_line(self):
        verdict = {'ok': True, 'tested': True, 'offered': '2.0', 'why': ''}
        self.assertEqual(relay.verdict_line('noise\nUPDATE_CHECK ' + json.dumps(verdict) + '\ntrailing\n'), verdict)
        self.assertEqual(relay.verdict_line('UPDATE_CHECK {not json}\n')['ok'], None)
        missing = relay.verdict_line('nothing here')
        self.assertEqual((missing['ok'], missing['tested'], missing['offered']), (None, False, None))

    def test_what_is_noted_about_the_next_build(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router, notes = self.router(home), []
            router.tell = notes.append
            router.note_app_update({'ok': True, 'tested': True, 'offered': '2.0', 'why': ''})
            self.assertEqual((router.state['app_update']['offered'], router.state['app_update']['ok']), ('2.0', True))
            self.assertEqual(notes, ['next app build 2.0: ok for routing'], 'named once, in the log')
            router.note_app_update({'ok': None, 'tested': False, 'offered': None, 'why': 'no other build on offer'})
            self.assertIsNone(router.state['app_update']['offered'])
            router.note_app_update({'ok': False, 'tested': True, 'offered': '3.0', 'why': 'the app no longer starts the worker it is given'})
            self.assertEqual(notes[-1], 'next app build 3.0: the app no longer starts the worker it is given')

    def test_the_watch_asks_the_launcher_quietly_after_a_first_pause(self):
        verdict = {'ok': True, 'tested': True, 'offered': '2.0', 'installed': '1.0', 'why': ''}
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home)
            asked = self.watch(router, home, lambda command: self.Finished('UPDATE_CHECK ' + json.dumps(verdict)))
            self.assertEqual([step for step in asked if isinstance(step, tuple)],
                             [('wait', 300), ('wait', 1800)], 'five quiet minutes first, half an hour between checks')
            asking = asked[1]
            self.assertEqual(asking[3:], ['update', 'check', '--candidate', '--quiet'])
            self.assertTrue(asking[2].endswith('/chatgpt-router'), str(asking))
            self.assertEqual(router.state['app_update']['offered'], '2.0')

    def test_the_first_pause_honors_update_watch_first_minutes(self):
        self.assertEqual(relay.DEFAULTS['update_watch_first_minutes'], 5)
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home, update_watch_first_minutes=1)
            asked = self.watch(router, home, lambda command: self.Finished())
            self.assertEqual([step for step in asked if isinstance(step, tuple)], [('wait', 60), ('wait', 1800)])

    def test_the_watch_can_be_turned_off_shortened_or_have_nothing_to_ask(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home, update_watch=False)
            self.assertEqual(self.watch(router, home, lambda command: self.fail('the launcher must not be asked')),
                             [('wait', 300), ('wait', 1800)])
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home, update_watch_minutes=7)
            self.assertEqual(self.watch(router, home, lambda command: self.fail('no launcher, no asking'), config=False),
                             [('wait', 300), ('wait', 420)], 'a shorter interval, and nothing asked where there is no launcher')
            self.assertNotIn('app_update', router.state)

    def test_a_check_that_cannot_run_is_noted_as_not_run(self):
        def failing(command):
            raise OSError('no launcher today')
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router = self.router(home)
            self.watch(router, home, failing)
            update = router.state['app_update']
            self.assertEqual((update['offered'], update['ok'], update['why']), (None, None, 'the check could not run (OSError)'))

    def test_a_check_that_outlives_its_time_is_killed_and_noted_as_not_run(self):
        running = self.Running()
        holder = relay.LauncherChild(start=lambda command, **_options: running)
        holder.CHECK_SECONDS, holder.STEP = 0.05, 0.01
        self.assertEqual(holder.check(['chatgpt-router']),
                         {'ok': None, 'tested': False, 'offered': None,
                          'why': 'the check could not run (TimeoutExpired)'})
        self.assertEqual(running.signals, ['kill'])

    def test_a_relay_that_stops_inside_the_first_pause_asks_nothing_and_starts_nothing(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router, asked = self.router(home), []
            inside, released = threading.Event(), threading.Event()

            def starting(command, **_options):
                self.fail('the launcher must not be asked')

            def pausing(seconds):
                asked.append(('wait', seconds))
                inside.set()
                released.wait(10)  # the relay's whole short life passes inside this pause

            holder = relay.LauncherChild(start=starting)
            watcher = threading.Thread(target=relay.watch_app_builds, args=(router, 30),
                                      kwargs={'launcher': self.launcher(home), 'child': holder, 'pause': pausing},
                                      daemon=True)
            watcher.start()
            self.assertTrue(inside.wait(10), 'the watch is inside its first pause')
            holder.end()  # the relay stops
            released.set()
            watcher.join(10)
            self.assertFalse(watcher.is_alive(), 'the watch leaves with the relay')
            self.assertEqual(asked, [('wait', 300)], 'nothing asked, nothing started')
            self.assertNotIn('app_update', router.state)

    def test_a_child_still_running_when_the_relay_stops_is_ended_with_it(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router, asked = self.router(home), []
            running, started = self.Running(), threading.Event()

            def starting(command, **_options):
                asked.append(command)
                started.set()
                return running

            holder = relay.LauncherChild(start=starting)
            watcher = threading.Thread(target=relay.watch_app_builds, args=(router, 30),
                                      kwargs={'launcher': self.launcher(home), 'child': holder,
                                              'pause': lambda _seconds: None},
                                      daemon=True)
            watcher.start()
            self.assertTrue(started.wait(10), 'a check is running')
            holder.end()  # the relay stops, mid-check
            self.assertEqual(running.signals, ['term'], 'the child was ended with it')
            watcher.join(10)
            self.assertFalse(watcher.is_alive(), 'the watch leaves with the relay')
            self.assertNotIn('app_update', router.state, 'an ended check notes nothing')
            self.assertEqual(asked[0][3:], ['update', 'check', '--candidate', '--quiet'])

    def test_the_watch_settings_change_with_the_file_while_the_relay_runs(self):
        saved = os.environ.get('CHATGPT_ROUTER_HOME')
        self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_HOME', None) if saved is None \
            else self.addCleanup(os.environ.__setitem__, 'CHATGPT_ROUTER_HOME', saved)
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            os.environ['CHATGPT_ROUTER_HOME'] = home
            (Path(home) / 'config.json').write_text(json.dumps(
                {'order': ['one'], 'update_watch': False, 'update_watch_minutes': 9, 'update_watch_first_minutes': 2}))
            router = self.router(home, update_watch=True, update_watch_minutes=7, update_watch_first_minutes=1)
            router.reload_config()
            self.assertFalse(router.config['update_watch'], 'a real true or false is taken as it is')
            self.assertEqual((router.config['update_watch_minutes'], router.config['update_watch_first_minutes']), (9, 2))
            (Path(home) / 'config.json').write_text(json.dumps(
                {'order': ['one'], 'update_watch': 'yes', 'update_watch_minutes': True,
                 'update_watch_first_minutes': 'two'}))
            fresh = self.router(home)
            fresh.reload_config()
            self.assertEqual((fresh.config['update_watch'], fresh.config['update_watch_minutes'],
                              fresh.config['update_watch_first_minutes']),
                             (relay.DEFAULTS['update_watch'], relay.DEFAULTS['update_watch_minutes'],
                              relay.DEFAULTS['update_watch_first_minutes']),
                             'a value of the wrong shape goes back to its default')

    def test_the_same_finding_is_not_named_again_while_the_state_still_says_when_it_ran(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router, notes = self.router(home), []
            router.tell = notes.append
            verdict = {'ok': True, 'tested': True, 'offered': '2.0', 'why': ''}
            router.note_app_update(verdict)
            noted_at = router.state['app_update']['at']
            router.note_app_update(verdict)  # the next cycle finds the same again
            self.assertEqual(notes, ['next app build 2.0: ok for routing'], 'a finding is named once, not per cycle')
            self.assertGreater(router.state['app_update']['at'], noted_at, 'the state still says when the check ran')
            router.note_app_update(dict(verdict, ok=False, why='the app no longer starts the worker it is given'))
            self.assertEqual(notes[-1], 'next app build 2.0: the app no longer starts the worker it is given')

    def test_a_cycle_that_fails_is_named_in_the_log_and_the_watch_carries_on(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router, notes = self.router(home), []
            router.tell = notes.append
            (Path(home) / 'state.tmp').mkdir()  # the state cannot be written, cycle after cycle
            asked = self.watch(router, home, lambda command: self.Finished(), until=3)
            self.assertEqual([step for step in asked if isinstance(step, tuple)],
                             [('wait', 300), ('wait', 1800), ('wait', 1800)])
            self.assertEqual(len([step for step in asked if not isinstance(step, tuple)]), 2,
                             'the watch asked again after a failed cycle')
            self.assertEqual(len(notes), 2, 'one line per failed cycle')
            self.assertTrue(all(line.startswith('the next app build check failed (') for line in notes))

    def test_a_build_name_that_goes_on_and_on_is_capped(self):
        with tempfile.TemporaryDirectory(prefix='codex-relay-test-') as home:
            router, notes = self.router(home), []
            router.tell = notes.append
            router.note_app_update({'ok': True, 'tested': True, 'offered': 'x' * 200, 'why': ''})
            self.assertEqual(router.state['app_update']['offered'], 'x' * 60)
            self.assertEqual(notes, ['next app build ' + 'x' * 60 + ': ok for routing'])


class Commands(unittest.TestCase):
    """Each command when config.json cannot be read: stop, log and restart need no settings at all."""

    def setUp(self):
        saved = os.environ.get('CHATGPT_ROUTER_HOME')
        if saved is None:
            self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_HOME', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'CHATGPT_ROUTER_HOME', saved)
        self.root = Path(tempfile.mkdtemp(prefix='codex-relay-test-'))
        os.environ['CHATGPT_ROUTER_HOME'] = str(self.root)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def broken(self, text):
        (self.root / 'config.json').write_text(text)

    def through(self, *argv):
        """(exit code, printed lines) of running one of the relay's commands here."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = relay.main(list(argv))
        return code, out.getvalue()

    def test_stop_needs_no_settings_and_clears_a_leftover_file(self):
        self.broken('{not finished json')
        (self.root / 'relay.json').write_text(json.dumps({'pid': os.getpid(), 'port': 8797}))
        code, shown = self.through('stop')
        self.assertEqual((code, shown.strip()), (1, 'codex-relay is not running'))
        self.assertFalse((self.root / 'relay.json').exists(), 'a leftover file is cleared')

    def test_log_prints_its_lines_without_any_settings(self):
        self.broken('{"session_home": 42}')
        (self.root / 'relay.jsonl').write_text('{"note": "a line that is not a setting"}\n')
        self.assertEqual(self.through('log'), (0, '{"note": "a line that is not a setting"}\n'))

    def test_restart_runs_both_of_its_halves_without_any_settings(self):
        self.broken('{not finished json')
        code, shown = self.through('restart')
        self.assertEqual(code, 1, 'nothing could be started, but nothing crashed either')
        self.assertIn('codex-relay is not running', shown, 'its stop half ran')
        self.assertIn(f'{self.root}/config.json could not be read (JSONDecodeError)', shown, 'then its start half')
        self.assertIsNone(relay.running(), 'nothing was started')

    def test_status_names_the_accounts_on_record_when_the_config_cannot_be_read(self):
        self.broken('{"session_home": 42}')
        (self.root / 'relay-state.json').write_text(json.dumps(
            {'accounts': {'one': {'used_pct': 40.0, 'resets_at': 1797896216, 'plan': 'pro', 'credits': False,
                                  'reset_credits': 0, 'limit_reached': False, 'updated_at': time.time()}},
             'requests': 7, 'last': {'account': 'one'}}))
        (self.root / 'relay.json').write_text(json.dumps({'pid': os.getpid(), 'port': 8797}))
        self.addCleanup(setattr, relay, 'is_relay', relay.is_relay)
        relay.is_relay = lambda _pid: True  # this test process stands in for the running relay
        code, shown = self.through('status')
        self.assertEqual(code, 0)
        self.assertIn('one      40% used, plan pro, limit reached: False', shown)
        self.assertIn('model requests carried: 7, last: one', shown)

    def test_start_and_run_fail_in_one_line_naming_the_file(self):
        for text, kind in (('{not finished json', 'JSONDecodeError'), ('{"session_home": 42}', 'TypeError')):
            with self.subTest(kind=kind):
                self.broken(text)
                for command in ('run', 'start'):
                    code, shown = self.through(command)
                    self.assertEqual(code, 1)
                    self.assertEqual(shown.strip(), f'{self.root}/config.json could not be read ({kind})')
                self.assertIsNone(relay.running(), 'nothing was started')


@unittest.skipUnless(shutil.which('openssl'), 'openssl is needed for the relay certificate')
class Routing(Lab):
    def test_first_request_is_served_by_the_first_account_and_its_allowance_is_kept(self):
        info = self.start()
        status, body = self.model(info)
        self.assertEqual((status, body), (200, STREAM))
        served = self.upstream.seen[-1]
        sent = {name.lower(): value for name, value in served['headers']}
        self.assertEqual((served['account'], served['bearer'], served['body']),
                         ('acct-one', f'Bearer {self.one}', b'{"input": "x"}'))
        self.assertEqual((sent['chatgpt-account-id'], sent['host'], sent['content-length']),
                         ('acct-one', '127.0.0.1', '14'), 'the chosen account, and the request as it came')
        state = self.state()
        self.assertEqual((state['accounts']['one']['used_pct'], state['last']['account'], state['requests']),
                         (40.0, 'one', 1))
        self.assertEqual((self.log()[-1]['account'], self.log()[-1]['status']), ('one', 200))

    def test_a_quota_refusal_moves_the_same_request_to_the_next_account(self):
        self.upstream.refusing.add('acct-one')
        self.upstream.used['acct-two'] = 55
        info = self.start()
        status, body = self.model(info)
        self.assertEqual((status, body), (200, STREAM))
        self.assertEqual(self.accounts_seen(), ['acct-one', 'acct-two'])
        first, second = self.upstream.seen
        self.assertEqual((first['body'], second['body'], second['bearer']),
                         (b'{"input": "x"}', b'{"input": "x"}', f'Bearer {self.two}'))
        accounts = self.state()['accounts']
        self.assertEqual((accounts['one']['limit_reached'], accounts['one']['used_pct'], accounts['two']['used_pct']),
                         (True, 100.0, 55.0))

    def test_an_exhausted_account_is_not_asked_again(self):
        self.upstream.refusing.add('acct-one')
        info = self.start()
        self.model(info)
        self.upstream.seen.clear()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-two'])

    def test_an_account_is_used_again_only_after_a_fresh_reading_says_so(self):
        self.upstream.refusing.add('acct-one')
        info = self.start()
        self.model(info)
        self.assertTrue(self.state()['accounts']['one']['limit_reached'])
        self.upstream.refusing.clear()
        router = relay.Router(dict(self.config), self.root / 'relay-state.json', prober=self.fake_probe)
        router.state['accounts']['one']['resets_at'] = int(time.time()) - 1
        router.save()
        self.assertFalse(router.eligible('one'), 'a passed reset time alone is not a reading')
        router.refresh_one('one')
        self.assertTrue(router.eligible('one'), 'the account itself says it has allowance again')

    def test_a_cap_keeps_an_account_in_reserve(self):
        info = self.start(caps={'one': 45})
        self.upstream.used['acct-one'] = 60
        self.model(info)
        self.upstream.seen.clear()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-two'])

    def test_an_account_whose_sign_in_runs_out_soon_is_skipped_and_renewed(self):
        sign_in(self.root / 'profiles' / 'two' / 'codex', 'acct-two', hours=2)
        self.upstream.refusing.add('acct-one')
        refreshed = []
        info = self.start()
        self.server.router.refreshed = lambda home: refreshed.append(Path(home).name)
        status, _ = self.model(info)
        self.assertEqual((status, self.accounts_seen()), (200, ['acct-one', 'acct-session']))
        self.assertEqual([(line['account'], line['status'], line['note']) for line in self.log()][1],
                         ('two', 0, 'no sign-in that can be used now'))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not refreshed:
            time.sleep(0.05)
        self.assertEqual(refreshed, ['codex'], 'its own worker is asked to renew the sign-in')

    def test_when_no_account_can_help_the_session_sign_in_is_used(self):
        self.upstream.refusing.update({'acct-one', 'acct-two'})
        info = self.start()
        started = time.monotonic()
        status, body = self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-one', 'acct-two', 'acct-session'])
        self.assertEqual(self.upstream.seen[-1]['bearer'], f'Bearer {self.session}')
        self.assertEqual((status, body), (200, STREAM))
        self.assertLess(time.monotonic() - started, 3, 'nothing is waited for on behalf of an exhausted account')

    def test_when_even_the_session_is_at_its_limit_the_app_sees_openais_own_answer(self):
        self.upstream.refusing.update({'acct-one', 'acct-two', 'acct-session'})
        info = self.start()
        status, body = self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-one', 'acct-two', 'acct-session'])
        self.assertEqual((status, body, self.headers_seen['x-request-id']), (429, LIMITED, 'invented-request-id'))
        accounts = self.state()['accounts']
        self.assertEqual([accounts[name]['limit_reached'] for name in ('one', 'two', 'main')], [True, True, True])
        self.upstream.seen.clear()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-session'], 'an exhausted account is not asked again')

    def test_an_error_about_the_request_itself_is_given_to_the_app_as_it_came(self):
        self.upstream.bad_request = True
        info = self.start()
        status, body = self.model(info)
        self.assertEqual((status, body, self.headers_seen['x-request-id']), (400, BAD, 'invented-request-id'))
        self.assertEqual(self.accounts_seen(), ['acct-one'], 'another account would answer the same')

    def test_the_sessions_own_error_is_given_to_the_app_as_it_came(self):
        self.upstream.rejecting.update({'acct-one', 'acct-two'})
        self.upstream.bad_request = True
        info = self.start()
        status, body = self.model(info)
        self.assertEqual((status, self.accounts_seen()), (400, ['acct-one', 'acct-two', 'acct-session']))
        self.assertEqual(body, BAD)

    def test_a_refused_sign_in_moves_on_once_and_is_remembered(self):
        self.upstream.rejecting.add('acct-one')
        refreshed = []
        info = self.start()
        self.server.router.refreshed = lambda home: refreshed.append(Path(home).name)
        status, _ = self.model(info)
        self.assertEqual((status, self.accounts_seen()), (200, ['acct-one', 'acct-two']))
        self.assertTrue(self.state()['accounts']['one']['refused_at'])
        self.assertFalse(self.state()['accounts']['one'].get('limit_reached'), 'a refused sign-in is not a spent allowance')
        self.upstream.seen.clear()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-two'], 'not asked again while paused')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not refreshed:
            time.sleep(0.05)
        self.assertEqual(refreshed, ['codex'], 'its own worker is asked to renew the sign-in')

    def test_a_request_that_is_not_the_session_is_passed_through_untouched(self):
        info = self.start()
        status, body = self.model(info, bearer='some-other-credential')
        self.assertEqual((status, body), (200, STREAM), 'the stand-in answers it like any model request')
        self.assertEqual((self.upstream.seen[-1]['account'], self.upstream.seen[-1]['bearer']),
                         ('acct-session', 'Bearer some-other-credential'))
        self.assertEqual(self.state()['requests'], 0, 'not a model request of the session: nothing to count')

    def test_requests_outside_the_model_path_keep_the_session_sign_in(self):
        info = self.start()
        status, _ = self.model(info, method='GET', path='/backend-api/settings/user')
        self.assertEqual((status, self.upstream.seen[-1]['bearer']), (200, f'Bearer {self.session}'))
        self.assertEqual((self.log()[-1]['account'], self.log()[-1]['note']), (None, 'GET /backend-api/settings/user'))
        self.assertEqual(self.state()['requests'], 0, 'other requests are not counted as model requests')

    def test_the_allowance_question_is_answered_by_the_account_in_use(self):
        info = self.start()
        status, body = self.model(info, method='GET', path=relay.USAGE_PATH)
        self.assertEqual((status, json.loads(body)), (200, {'account': 'acct-one', 'used_percent': 40}),
                         'the app is shown the allowance of the account that serves it')
        self.assertEqual(self.upstream.seen[-1]['bearer'], f'Bearer {self.one}')
        self.assertEqual((self.log()[-1]['account'], self.log()[-1]['status'], self.log()[-1]['note']),
                         ('one', 200, 'allowance shown to the app'))
        self.assertEqual(self.state()['requests'], 0, 'not a model request: nothing to count')

    def test_when_no_account_has_allowance_the_app_sees_its_own_accounts_allowance(self):
        self.upstream.refusing.update({'acct-one', 'acct-two'})
        info = self.start()
        status, body = self.model(info, method='GET', path=relay.USAGE_PATH)
        self.assertEqual((status, self.accounts_seen(), json.loads(body)['account']),
                         (200, ['acct-one', 'acct-two', 'acct-session'], 'acct-session'),
                         'each account that cannot help is left out, then the session answers for itself')
        self.assertEqual(self.upstream.seen[-1]['bearer'], f'Bearer {self.session}')

    def test_an_allowance_question_with_another_sign_in_is_passed_through_untouched(self):
        info = self.start()
        status, _ = self.model(info, method='GET', path=relay.USAGE_PATH, bearer='some-other-credential')
        self.assertEqual((status, self.upstream.seen[-1]['bearer']), (200, 'Bearer some-other-credential'))

    APPS_REQUEST = ('POST /backend-api/ps/mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n'
                    'Content-Length: 2\r\n\r\n{}')

    def test_apps_requests_that_arrive_without_a_sign_in_go_out_with_the_sessions_own(self):
        info = self.start()
        answer = self.raw(info, self.APPS_REQUEST).split(b'\r\n')[0]
        self.assertIn(b' 200 ', answer, 'the stand-in answers a signed request like any other')
        self.assertEqual((self.upstream.seen[-1]['account'], self.upstream.seen[-1]['bearer']),
                         ('acct-session', f'Bearer {self.session}'),
                         'the worker signs them only for OpenAI\'s own address, so the relay does it here')
        self.assertEqual((self.log()[-1]['account'], self.log()[-1]['note']),
                         (None, 'POST /backend-api/ps/mcp, signed for the app'))

    def test_apps_requests_with_a_sign_in_of_their_own_are_left_alone(self):
        info = self.start()
        self.raw(info, self.APPS_REQUEST.replace('Content-Type', 'Authorization: Bearer some-other-credential\r\nContent-Type'))
        self.assertEqual(self.upstream.seen[-1]['bearer'], 'Bearer some-other-credential')

    def test_no_other_request_is_given_a_sign_in(self):
        info = self.start()
        self.raw(info, 'GET /backend-api/settings/user HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n')
        self.assertIsNone(self.upstream.seen[-1]['bearer'], 'anything that is not an Apps request stays as it came')

    def test_a_path_that_only_begins_like_the_apps_one_is_not_signed(self):
        info = self.start()
        self.raw(info, self.APPS_REQUEST.replace('/backend-api/ps/mcp ', '/backend-api/ps/mcp-other '))
        self.assertIsNone(self.upstream.seen[-1]['bearer'], 'the Apps address or a path under it, nothing that merely begins the same')

    def test_apps_requests_are_signed_only_while_the_session_app_runs(self):
        info = self.start()
        (self.root / '.session.pid').write_text('not running any more\n')
        self.raw(info, self.APPS_REQUEST)
        self.assertIsNone(self.upstream.seen[-1]['bearer'], 'no app the router started: nothing is signed for it')
        (self.root / '.session.pid').write_text(f'{os.getpid()}\n')
        self.raw(info, self.APPS_REQUEST)
        self.assertEqual(self.upstream.seen[-1]['bearer'], f'Bearer {self.session}')

    def test_only_the_methods_the_worker_uses_are_signed(self):
        info = self.start()
        self.raw(info, self.APPS_REQUEST.replace('POST', 'PUT', 1))
        self.assertIsNone(self.upstream.seen[-1]['bearer'])

    def test_an_apps_upgrade_is_not_signed(self):
        seen, port = self.websocket_stand_in()
        info = self.start(upstream_port=port)
        with self.tunneled(info) as connection:
            self.ask(connection, 'GET /backend-api/ps/mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n'
                                 'Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n'
                                 'Sec-WebSocket-Version: 13\r\n\r\n')
        self.assertEqual(len(seen), 1)
        self.assertNotIn(b'authorization', seen[0].lower(), 'an upgrade goes out exactly as it came')

    def test_an_allowance_answer_refreshes_the_accounts_reading(self):
        self.upstream.refusing.add('acct-one')
        self.upstream.used['acct-two'] = 98
        info = self.start()
        status, body = self.model(info, method='GET', path=relay.USAGE_PATH)
        self.assertEqual((status, json.loads(body)['account']), (200, 'acct-two'))
        self.assertEqual(self.state()['accounts']['two']['used_pct'], 98.0, 'what the answer itself said is kept')
        self.assertEqual(self.state()['requests'], 0, 'still not a model request')

    def test_a_repeated_request_header_is_sent_on_once(self):
        info = self.start()
        self.raw(info, 'GET /backend-api/wham/usage HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Dup: first\r\nx-dup: second\r\n'
                      'Authorization: Bearer invented\r\n\r\n')
        self.assertEqual([(name.lower(), value) for name, value in self.upstream.seen[-1]['headers']
                          if name.lower() == 'x-dup'], [('x-dup', 'first')])

    def test_a_chunked_request_body_is_carried_whole(self):
        info = self.start()
        status, _ = self.model(info, chunked=True)
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.seen[-1]['body'], b'{"input": "chunked body"}')

    def test_a_chunked_error_body_reaches_the_app_whole(self):
        self.upstream.bad_request = self.upstream.chunk_errors = True
        info = self.start()
        status, body = self.model(info)
        self.assertEqual((status, body), (400, BAD))

    def test_nothing_secret_is_written_to_the_log_or_the_state(self):
        self.upstream.refusing.add('acct-one')
        info = self.start()
        self.model(info)
        self.model(info, method='GET', path='/backend-api/wham/usage')
        self.model(info, bearer='some-other-credential', path='/backend-api/files/invented@example.com')
        for secret in (self.one, self.two, self.session) + SECRETS:
            self.assertNotIn(secret, self.written())

    def test_nothing_secret_is_written_about_a_websocket_either(self):
        seen, port = self.websocket_stand_in(refuse=lambda account: account == 'acct-one')
        info = self.start(upstream_port=port)
        self.upgrade(info)
        for secret in (self.one, self.two, self.session) + SECRETS:
            self.assertNotIn(secret, self.written())

    def test_websocket_traffic_is_carried_through_with_the_chosen_sign_in(self):
        seen, port = self.websocket_stand_in()
        info = self.start(upstream_port=port)
        line, echoed = self.upgrade(info)
        self.assertEqual((line, echoed), ('HTTP/1.1 101 Switching Protocols', b'payload after the upgrade'))
        sent = carried(seen)[0]
        self.assertEqual(sent['account'], 'acct-one')
        self.assertEqual({name: sent['names'].count(name) for name in
                          ('authorization', 'chatgpt-account-id', 'upgrade', 'connection', 'host')},
                         {'authorization': 1, 'chatgpt-account-id': 1, 'upgrade': 1, 'connection': 1, 'host': 1})
        self.assertIn(f'Authorization: Bearer {self.one}\r\n', sent['text'])
        self.assertNotIn(self.session, sent['text'])
        state = self.state()
        self.assertEqual((state['requests'], state['last']['account'], state['last']['status']), (1, 'one', 101))

    def test_an_upgrade_keeps_the_header_casing_it_came_with_without_doubling(self):
        seen, port = self.websocket_stand_in()
        info = self.start(upstream_port=port)
        line, _ = self.upgrade(info, lowercase=True)
        self.assertEqual(line, 'HTTP/1.1 101 Switching Protocols')
        sent = carried(seen)[0]
        self.assertEqual((sent['names'].count('upgrade'), sent['names'].count('connection')), (1, 1))
        self.assertIn('connection: keep-alive, Upgrade\r\n', sent['text'])

    def test_a_refused_upgrade_moves_to_the_next_account_before_anything_reaches_the_app(self):
        seen, port = self.websocket_stand_in(refuse=lambda account: account == 'acct-one')
        info = self.start(upstream_port=port)
        line, echoed = self.upgrade(info)
        self.assertEqual((line, echoed), ('HTTP/1.1 101 Switching Protocols', b'payload after the upgrade'))
        self.assertEqual([sent['account'] for sent in carried(seen)], ['acct-one', 'acct-two'])
        self.assertEqual(self.state()['accounts']['one']['limit_reached'], True)
        self.assertEqual([(line['account'], line['status'], line['note']) for line in self.log()],
                         [('one', 429, 'upgrade refused: limit'), ('two', 101, 'websocket')])

    def test_an_upgrade_whose_refusal_is_about_the_request_is_given_to_the_app_whole(self):
        seen, port = self.websocket_stand_in()
        info = self.start(upstream_port=port)
        line, body = self.upgrade(info, extra='X-Refuse: request\r\n')
        self.assertEqual(line, 'HTTP/1.1 400 Bad Request')
        self.assertEqual(json.loads(body), {'detail': 'expected an upgrade', 'padding': 'x' * 300000})
        self.assertEqual(len(seen), 1, 'another account would answer the same')

    def test_a_refused_upgrade_from_the_session_itself_is_given_to_the_app_as_it_came(self):
        seen, port = self.websocket_stand_in(refuse=lambda account: True)
        info = self.start(upstream_port=port)
        line, body = self.upgrade(info)
        self.assertEqual((line, body), ('HTTP/1.1 429 Too Many Requests', LIMITED))
        self.assertEqual([sent['account'] for sent in carried(seen)], ['acct-one', 'acct-two', 'acct-session'])

    def test_a_websocket_from_another_credential_is_left_alone(self):
        seen, port = self.websocket_stand_in()
        info = self.start(upstream_port=port)
        line, _ = self.upgrade(info, bearer='some-other-credential')
        self.assertEqual(line, 'HTTP/1.1 101 Switching Protocols')
        sent = carried(seen)[0]
        self.assertIn('Authorization: Bearer some-other-credential\r\n', sent['text'])
        self.assertNotIn(self.one, sent['text'])
        self.assertNotIn(self.two, sent['text'])

    def test_a_stream_is_left_alone_while_its_account_is_still_chosen(self):
        self.addCleanup(setattr, relay.Relay, 'QUIET_SECONDS', relay.Relay.QUIET_SECONDS)
        relay.Relay.QUIET_SECONDS = 1  # the same rule, checked faster
        seen, port = self.websocket_stand_in()
        info = self.start(upstream_port=port)
        with self.tunneled(info) as connection:
            line, _ = self.ask(connection, self.upgrade_request())
            self.assertEqual(line, 'HTTP/1.1 101 Switching Protocols')
            time.sleep(2.5)  # longer than the relay's quiet spell, with nothing flowing
            connection.sendall(b'still here')
            self.assertEqual(connection.recv(64), b'still here')
            self.assertEqual(self.state()['accounts']['one']['limit_reached'], False)

    def test_a_stream_is_ended_once_its_account_is_no_longer_chosen_and_the_next_one_is_routed_anew(self):
        self.addCleanup(setattr, relay.Relay, 'QUIET_SECONDS', relay.Relay.QUIET_SECONDS)
        relay.Relay.QUIET_SECONDS = 1
        seen, port = self.websocket_stand_in()
        info = self.start(upstream_port=port)
        with self.tunneled(info) as connection:
            line, _ = self.ask(connection, self.upgrade_request())
            self.assertEqual(line, 'HTTP/1.1 101 Switching Protocols')
            # A later reading says the account has nothing left (the same goes for a new cap).
            self.server.router.remember('one', dict(self.fake_probe(self.root / 'profiles' / 'one' / 'codex'),
                                                    used_pct=100.0, limit_reached=True))
            connection.settimeout(15)
            self.assertEqual(connection.recv(64), b'', 'the relay ends the stream at its next quiet moment')
        line, echoed = self.upgrade(info)
        self.assertEqual((line, echoed), ('HTTP/1.1 101 Switching Protocols', b'payload after the upgrade'))
        self.assertEqual([sent['account'] for sent in carried(seen)], ['acct-one', 'acct-two'])
        self.assertEqual(self.log()[-2]['note'], 'stream ended: its account is no longer chosen')

    def test_a_changed_cap_applies_from_the_next_request_on(self):
        self.upstream.used['acct-one'] = 60
        info = self.start()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-one'])
        live = {'order': self.config['order'], 'caps': {'one': 45}}
        (self.root / 'config.json').write_text(json.dumps(live))
        self.upstream.seen.clear()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-two'], 'one is 60% used and now capped at 45')
        (self.root / 'config.json').write_text('{not finished json')
        self.upstream.seen.clear()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-two'], 'a half written file changes nothing')
        (self.root / 'config.json').write_text(json.dumps(dict(live, caps={})))
        self.upstream.seen.clear()
        self.model(info)
        self.assertEqual(self.accounts_seen(), ['acct-one'], 'a cap taken out of the file is taken out for real')

    def test_a_reading_noted_by_hand_is_honored_on_the_next_request(self):
        info = self.start()
        (self.root / 'seed.json').write_text(json.dumps({'name': 'one', 'used_pct': 100, 'resets_at': None}))
        status, _ = self.model(info)
        self.assertEqual(status, 200)
        self.assertEqual(self.accounts_seen(), ['acct-two'], 'the first account is at its limit, as noted by hand')
        account = self.state()['accounts']['one']
        self.assertEqual((account['used_pct'], account['limit_reached'], account['seeded']), (100.0, True, True))
        self.assertEqual((self.log()[0]['account'], self.log()[0]['note']),
                         (None, 'reading noted by hand: one 100% used'))
        self.assertFalse((self.root / 'seed.json').exists(), 'applied once')

    def test_a_request_waits_a_moment_for_a_reading_that_is_due(self):
        info = self.start()
        router = self.server.router
        for name in ('one', 'two'):  # as after the machine slept: every reading is old
            router.state['accounts'][name]['updated_at'] = time.time() - 3600
        router.save()

        def slow(home):
            time.sleep(1.2)
            return self.fake_probe(home)
        router.prober = slow
        started = time.monotonic()
        status, _ = self.model(info)
        self.assertEqual(status, 200)
        self.assertGreaterEqual(time.monotonic() - started, 1.2, 'the request waited for the reading')
        self.assertEqual(self.accounts_seen(), ['acct-one'], 'and was then served by the first account, not the session')

    def test_the_sessions_own_allowance_is_read_only_when_asked_for(self):
        def prober(home):
            if Path(home).name == 'session':  # the session's Codex home itself
                return {'used_pct': 55.0, 'resets_at': 1798151985, 'plan': 'pro', 'credits': False,
                        'limit_reached': False, 'updated_at': time.time()}
            return self.fake_probe(home)
        for asked in (False, True):
            router = relay.Router(dict(self.config, probe_main=asked, order=['one', 'main']),
                                  self.root / f'state-{asked}.json', prober=prober)
            router.refresh_all()
            reading = (router.state['accounts'].get('main') or {}).get('used_pct')
            self.assertEqual(reading, 55.0 if asked else None, f'probe_main {asked}')
            self.assertEqual(router.next_delay(240), 240)
            router.state['accounts']['one']['updated_at'] = time.time() - 3600
            self.assertEqual(router.next_delay(240), 30, 'a signed-in profile without a current reading is overdue')

    def test_the_build_note_goes_into_the_log_as_one_line(self):
        info = self.start()
        self.server.router.note_app_update({'ok': True, 'tested': True, 'offered': '9.9', 'why': ''})
        self.assertEqual((self.log()[-1]['account'], self.log()[-1]['note']), (None, 'next app build 9.9: ok for routing'))

    def test_status_names_the_next_build(self):
        (self.root / 'config.json').write_text(json.dumps({'order': self.config['order']}))
        info = self.start()
        self.server.router.note_app_update({'ok': False, 'tested': True, 'offered': '9.9',
                                            'why': 'the app no longer starts the worker it is given'})
        (self.root / 'relay.json').write_text(json.dumps({'pid': os.getpid(), 'port': info['port']}))
        self.addCleanup(setattr, relay, 'is_relay', relay.is_relay)
        relay.is_relay = lambda _pid: True
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(relay.main(['status']), 0)
        self.assertIn('next app build 9.9: the app no longer starts the worker it is given', out.getvalue())

    def test_an_unreachable_openai_is_reported_as_such(self):
        with socket.socket() as spare:
            spare.bind(('127.0.0.1', 0))
            closed = spare.getsockname()[1]
        info = self.start(upstream_port=closed)
        status, body = self.model(info)
        self.assertEqual((status, json.loads(body)['error']['code']), (502, 'relay_upstream_error'))

    def test_stop_ignores_a_process_that_is_not_the_relay(self):
        (self.root / 'relay.json').write_text(json.dumps({'pid': os.getpid(), 'port': 8797}))
        self.assertIsNone(relay.running())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = relay.main(['stop'])
        self.assertEqual((code, out.getvalue().strip()), (1, 'codex-relay is not running'))
        self.assertFalse((self.root / 'relay.json').exists(), 'a leftover file is cleared')

    def test_log_prints_the_last_lines_and_changes_nothing(self):
        info = self.start()
        self.model(info)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(relay.main(['log']), 0)
        self.assertIn('"account": "one"', out.getvalue())
        self.assertNotIn(self.one, out.getvalue())

    def test_status_names_an_account_that_was_only_refused(self):
        (self.root / 'config.json').write_text(json.dumps({'order': self.config['order']}))
        info = self.start()
        router = self.server.router
        router.state['accounts'].pop('two')
        router.save()
        router.after_answer('two', 401, REFUSED, [])
        (self.root / 'relay.json').write_text(json.dumps({'pid': os.getpid(), 'port': info['port']}))
        self.addCleanup(setattr, relay, 'is_relay', relay.is_relay)
        relay.is_relay = lambda _pid: True  # this test process stands in for the running relay
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(relay.main(['status']), 0)
        self.assertIn('one      40% used, plan pro, limit reached: False', out.getvalue())
        self.assertIn('two      no reading yet, sign-in refused lately', out.getvalue())
        self.assertIn('main     no reading yet', out.getvalue())
        self.assertNotIn(self.two, out.getvalue())


if __name__ == '__main__':
    unittest.main()
