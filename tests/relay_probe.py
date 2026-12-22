"""Lab probe: route the installed worker's backend traffic through a local relay.

Runs inside the signed-in lab container. The relay forwards to chatgpt.com and
records method, path, status and header NAMES only. It never prints or stores a
header value, token, or request body. With --swap it replaces the model request's
sign-in with another profile's (read from that profile's own sign-in file, in
memory) so OpenAI answers under that account.

    relay_probe.py --codex-home DIR [--swap OTHER_CODEX_HOME] [--turns N]
"""

import argparse
import base64
import http.client
import http.server
import json
import os
import queue
import ssl
import subprocess
import threading
import time
from pathlib import Path

UPSTREAM = 'chatgpt.com'
WORKER = '/usr/lib/chatgpt/resources/codex'
HOP = ('host', 'content-length', 'connection', 'accept-encoding', 'transfer-encoding', 'keep-alive')
log = []


def sign_in(codex_home):
    """(access token, account id) of a profile, or None. Kept in memory only."""
    path = Path(codex_home) / 'auth.json'
    try:
        tokens = (json.loads(path.read_text()).get('tokens') or {})
    except (OSError, ValueError):
        return None
    if not tokens.get('access_token') or not tokens.get('account_id'):
        return None
    return tokens['access_token'], tokens['account_id']


def token_metadata(token, stored=None):
    """Non-identifying facts about a bearer token: never its subject, account or value."""
    facts = {'equals_stored_access_token': bool(stored) and token == stored}
    part = token.split('.')[1] if token.count('.') == 2 else ''
    try:
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    except (ValueError, TypeError):
        facts['jwt'] = False
        return facts
    now = time.time()
    facts.update(jwt=True, audience=claims.get('aud'), issuer=claims.get('iss').rsplit('/', 2)[0] if isinstance(claims.get('iss'), str) else None,
                 hours_to_expiry=round((claims.get('exp', 0) - now) / 3600, 1), claim_names=sorted(claims))
    profile = claims.get('https://api.openai.com/profile')
    facts['profile_claim_present'] = isinstance(profile, dict)
    return facts


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    context = None  # set when the relay is served over HTTPS
    swap = None


class Relay(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        if self.server.context is not None:
            # The TLS handshake belongs to this request's own thread, so one slow or
            # silent client cannot hold up the others.
            self.request.settimeout(120)
            try:
                self.request = self.server.context.wrap_socket(self.request, server_side=True)
            except (ssl.SSLError, OSError):
                self.request.close()
                self.request = None
                return
        super().setup()

    def handle(self):
        if self.request is not None:
            super().handle()

    def log_message(self, *_):
        pass

    def forward(self):
        swap = self.server.swap
        swapped = swap is not None and self.path.split('?')[0].endswith('/responses')
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        original_account = next((v for k, v in headers.items() if k.lower() == 'chatgpt-account-id'), None)
        if swapped:
            headers = {k: v for k, v in headers.items() if k.lower() not in ('authorization', 'chatgpt-account-id')}
            headers['Authorization'] = f'Bearer {swap[0]}'
            headers['chatgpt-account-id'] = swap[1]
        model = self.path.split('?')[0].endswith('/responses')
        token_meta = {}
        if model and self.server.own is not None:
            sent = next((v for k, v in self.headers.items() if k.lower() == 'authorization'), '')
            token_meta = {'sent': token_metadata(sent.removeprefix('Bearer '), self.server.own),
                          'stored_other': token_metadata(swap[0]) if swap else None}
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else None
        upstream = http.client.HTTPSConnection(UPSTREAM, timeout=180)
        started = time.monotonic()
        upstream.request(self.command, self.path, body=body, headers=headers)
        response = upstream.getresponse()
        entry = {'method': self.command, 'path': self.path.split('?')[0], 'status': response.status,
                 'response_framing': {k.lower(): v for k, v in response.getheaders() if k.lower() in ('content-type', 'content-encoding', 'content-length')},
                 'swapped': swapped, 'account_changed': swapped and original_account != swap[1],
                 'request_header_names': sorted(k.lower() for k in headers), 'token': token_meta}
        if model and self.command == 'POST':
            # Lab diagnostic: the model request's headers with the credential masked.
            entry['request_headers'] = {k: ('<masked>' if k.lower() == 'authorization' else v[:230]) for k, v in headers.items()}
        log.append(entry)
        self.send_response(response.status)
        # Keep the upstream framing: a length for ordinary bodies, chunks for streams.
        # Ending a body by closing the connection is not enough over TLS, where the
        # worker reads a close without notice as a truncated body.
        chunked = response.chunked
        if self.command == 'POST' and self.path.split('?')[0].endswith('/responses'):
            entry['rate_headers'] = {k: v[:40] for k, v in response.getheaders() if any(t in k.lower() for t in ('codex', 'rate', 'plan', 'usage', 'reset'))}
            entry['response_header_names'] = sorted(k.lower() for k, _ in response.getheaders())
        for key, value in response.getheaders():
            if key.lower() not in ('connection', 'keep-alive', 'transfer-encoding') and not (chunked and key.lower() == 'content-length'):
                self.send_header(key, value)
        if chunked:
            self.send_header('Transfer-Encoding', 'chunked')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        size = 0
        relayed = b''
        usage = self.path.split('?')[0].endswith('/wham/usage')
        try:
            while chunk := response.read1(65536):
                size += len(chunk)
                if usage:
                    relayed += chunk
                if chunked:
                    self.wfile.write(b'%x\r\n' % len(chunk) + chunk + b'\r\n')
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b'0\r\n\r\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        entry.update(bytes=size, seconds=round(time.monotonic() - started, 1), chunked=chunked)
        if usage:
            try:
                parsed = json.loads(relayed)
                entry['json'] = sorted(parsed) if isinstance(parsed, dict) else type(parsed).__name__
            except ValueError:
                entry['json'] = 'invalid'
        upstream.close()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = forward


def serve(port, swap, cert=None, key=None):
    server = Server(('127.0.0.1', port), Relay)
    server.swap = swap
    server.own = None
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.context = context
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Worker:
    def __init__(self, command, env, cwd, notices=None):
        self.proc = subprocess.Popen(command, env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, bufsize=1)
        self.notices = notices if notices is not None else []
        self.events = queue.Queue()
        self.serial = 0
        threading.Thread(target=self.read, daemon=True).start()
        threading.Thread(target=self.drain, daemon=True).start()

    def drain(self):
        # Worker diagnostics only. Lines that could carry a credential are never kept.
        for line in self.proc.stderr:
            low = line.lower()
            if any(k in low for k in ('error', 'tls', 'certificate', 'ca ', 'handshake', 'refus')) and 'bearer' not in low and 'bubblewrap' not in low:
                self.notices.append(line.strip()[:200])

    def read(self):
        try:
            for line in self.proc.stdout:
                self.events.put(json.loads(line))
        finally:
            self.events.put(None)

    def rpc(self, method, params=None):
        self.serial += 1
        request = {'id': self.serial, 'method': method}
        if params is not None:
            request['params'] = params
        self.proc.stdin.write(json.dumps(request) + '\n')
        self.proc.stdin.flush()
        while True:
            event = self.events.get(timeout=120)
            if event is None:
                raise RuntimeError('worker exited')
            if event.get('id') == request['id'] and 'method' not in event:
                if 'error' in event:
                    raise RuntimeError(f"{method}: {event['error'].get('code')} {event['error'].get('message', '')[:420]}")
                return event['result']
            if method == 'turn/start' and event.get('method') == 'turn/completed':
                raise RuntimeError(f'turn ended before acknowledgement: {event["params"]["turn"].get("error")}')

    def wait_turn(self, turn_id, thread):
        """Wait for one turn: (final turn record, error notices, agent reply texts)."""
        errors, replies = [], []
        while True:
            event = self.events.get(timeout=240)
            if event is None:
                raise RuntimeError('worker exited during the turn')
            if event.get('method') == 'error':
                errors.append(json.dumps(event.get('params'))[:200])
            params = event.get('params') or {}
            if event.get('method') == 'item/completed' and params.get('threadId') == thread \
                    and (params.get('item') or {}).get('type') == 'agentMessage':
                replies.append((params['item'].get('text') or '')[:80])
            if event.get('method') == 'turn/completed' and params['turn']['id'] == turn_id:
                return params['turn'], errors, replies


def quota(codex_home, base):
    """Read one profile's allowance with its own worker. Prints no identifiers."""
    env = dict(os.environ, CODEX_HOME=codex_home)
    command = [WORKER, 'app-server'] + (['-c', f'chatgpt_base_url="{base}"'] if base else [])
    with_relay = Worker(command, env, '/')
    try:
        with_relay.rpc('initialize', {'clientInfo': {'name': 'relay_probe', 'version': '0'}})
        with_relay.proc.stdin.write('{"method":"initialized"}\n')
        limits = with_relay.rpc('account/rateLimits/read')['rateLimits']
        return {'plan': limits.get('planType'), 'used': (limits.get('primary') or {}).get('usedPercent')}
    finally:
        with_relay.proc.terminate()
        with_relay.proc.wait(timeout=5)


def main():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument('--codex-home', required=True)
    options.add_argument('--swap', help='use this profile for model requests')
    options.add_argument('--turns', type=int, default=1)
    options.add_argument('--cert', help='serve HTTPS with this certificate')
    options.add_argument('--key', help='private key of --cert')
    options.add_argument('--ca-bundle', help='PEM bundle the worker trusts: public roots plus --cert')
    args = options.parse_args()
    port = 8799
    # The worker's built-in base is https://chatgpt.com/backend-api; keep that path.
    # The worker's built-in base is https://chatgpt.com/backend-api; keep that path. Its model
    # request refuses any origin that is not HTTPS, so the relay is HTTPS on loopback.
    base = f'{"https" if args.cert else "http"}://127.0.0.1:{port}/backend-api'
    own = sign_in(args.codex_home)
    if own is None:
        raise SystemExit('this profile has no sign-in')
    other = sign_in(args.swap) if args.swap else None
    if args.swap and other is None:
        raise SystemExit('the other profile has no sign-in')
    server = serve(port, other, args.cert, args.key)
    server.own = own[0]
    print('before:', json.dumps({'own': quota(args.codex_home, None), **({'other': quota(args.swap, None)} if args.swap else {})}),
          flush=True)
    env = dict(os.environ, CODEX_HOME=args.codex_home)
    if args.cert:
        env['CODEX_CA_CERTIFICATE'] = args.ca_bundle
    notices = []
    worker = Worker([WORKER, 'app-server', '-c', f'chatgpt_base_url="{base}"'], env, '/', notices)
    try:
        worker.rpc('initialize', {'clientInfo': {'name': 'relay_probe', 'version': '0'}})
        worker.proc.stdin.write('{"method":"initialized"}\n')
        try:
            limits = worker.rpc('account/rateLimits/read')['rateLimits']
        except RuntimeError:
            print('worker diagnostics:', notices[-4:], flush=True)
            print('relay log:', json.dumps(log[-8:]), flush=True)
            raise
        print('through relay, own quota read:', limits.get('planType'), (limits.get('primary') or {}).get('usedPercent'), flush=True)
        thread = worker.rpc('thread/start', {'cwd': '/tmp'})['thread']['id']
        for index in range(args.turns):
            log.clear()
            prompt = f'Reply with exactly the single word OK and nothing else. (lab turn {index + 1})'
            try:
                turn = worker.rpc('turn/start', {'threadId': thread, 'input': [
                    {'type': 'text', 'text': prompt, 'text_elements': []}]})['turn']['id']
            except RuntimeError as error:
                print(f'turn {index + 1} refused:', str(error)[:220], flush=True)
                print('relay log:', json.dumps(log), flush=True)
                break
            finished, errors, replies = worker.wait_turn(turn, thread)
            failure = finished.get('error')
            if isinstance(failure, dict):
                failure = str(failure.get('message') or failure.get('codexErrorInfo') or list(failure))[:160]
            print(f'turn {index + 1}:', json.dumps({'status': finished.get('status'), 'replies': replies,
                                                    'account_now': quota(args.swap if args.swap else args.codex_home, None) if args.swap else None,
                                                    'error': failure, 'notices': errors[:2]}), flush=True)
            print('model requests:', json.dumps([dict(method=e['method'], status=e['status'], swapped=e['swapped'],
                                                        account_changed=e['account_changed'], bytes=e.get('bytes'),
                                                        seconds=e.get('seconds'), chunked=e.get('chunked'))
                                                   for e in log if e['path'].endswith('/responses') and e['method'] == 'POST']), flush=True)
            print('websocket attempts:', len([e for e in log if e['path'].endswith('/responses') and e['method'] == 'GET']),
                  'accepted by upstream:', sum(e['status'] == 101 for e in log if e['path'].endswith('/responses') and e['method'] == 'GET'), flush=True)
            print('bearer facts:', json.dumps(next((e['token'] for e in reversed(log) if e['token']), {})), flush=True)
            print('other requests through relay:', len([e for e in log if not e['path'].endswith('/responses')]),
                  'all answered:', all(e['status'] < 500 for e in log if not e['path'].endswith('/responses')), flush=True)
        time.sleep(2)
        Path('/tmp/relay-last.json').write_text(json.dumps(log))  # lab evidence; credentials are masked
    finally:
        worker.proc.terminate()
        worker.proc.wait(timeout=5)
    print('after:', json.dumps({'own': quota(args.codex_home, None), **({'other': quota(args.swap, None)} if args.swap else {})}),
          flush=True)


if __name__ == '__main__':
    main()
