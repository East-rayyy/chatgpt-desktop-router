"""Offline check of one desktop build for the two things the router depends on.

The router works through two details of the installed app, and an app update may
change either:
  1. the app starts the worker it is told to start (CODEX_CLI_PATH);
  2. the worker sends its backend traffic to the HTTPS address it is given
     (chatgpt_base_url), trusting the certificate it is given (CODEX_CA_CERTIFICATE).

This runs the build at /usr/lib/chatgpt inside the offline lab image with
--network none, as user lab, under xvfb-run. No real sign-in is used: the worker
gets an invented one, and its traffic can only reach a stand-in on the loopback
of the container. Prints one JSON line with what was found; nothing else leaves
the container.

    docker run --rm --network none --security-opt no-new-privileges \\
        -v /usr/lib/chatgpt:/usr/lib/chatgpt:ro -v <repo>/codex-relay:/probe/codex-relay:ro \\
        -v <repo>/tests/update_probe.py:/probe/update_probe.py:ro \\
        --entrypoint /usr/bin/xvfb-run chatgpt-desktop-lab:offline \\
        -a -s "-screen 0 1280x800x24 -nolisten tcp" /usr/bin/python3 -I /probe/update_probe.py
"""
import base64
import http.server
import importlib.machinery
import importlib.util
import json
import os
import queue
import re
import signal
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

APP = Path('/usr/lib/chatgpt')
WORKER = APP / 'resources' / 'codex'
LAUNCHER = APP / 'codex-launcher'


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def worker_reaches_relay(work):
    """True when the worker, given an address and a certificate, sends something there."""
    relay = load('codex_relay', '/probe/codex-relay')
    leaf, key, bundle = relay.ensure_certificate(work / 'certificate')
    reached = []

    class StandIn(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def answer(self):
            reached.append((self.command, relay.masked_path(self.path)))
            body = b'{"detail": "stand-in"}'
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = answer

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), StandIn)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(leaf), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')

    now = int(time.time())
    claims = {'iss': 'https://auth.openai.com', 'sub': 'auth0|invented',
              'aud': ['https://api.openai.com/v1', 'https://api.openai.com/auth'], 'iat': now, 'exp': now + 240 * 3600,
              'session_id': 'invented-session',
              'https://api.openai.com/auth': {
                  'user_id': 'user-invented', 'chatgpt_account_id': 'acct-invented', 'chatgpt_plan_type': 'pro',
                  'chatgpt_subscription_active_start': now - 86400, 'chatgpt_subscription_active_end': now + 30 * 86400},
              'https://api.openai.com/profile': {'email': 'invented@example.com', 'email_verified': True}}
    token = part({'alg': 'RS256', 'kid': 'invented', 'typ': 'JWT'}) + '.' + part(claims) + '.invented-signature'
    home = work / 'codex'
    home.mkdir()
    home.chmod(0o700)
    given = os.environ.get('PROBE_SIGN_IN')  # a real sign-in streamed in on standard input, see the docstring
    if given:
        # A ranked account's own sign-in file, streamed into this container and never
        # written anywhere else. With no network, its token can only reach the stand-in.
        target = home / 'auth.json'
        target.write_bytes(Path(given).read_bytes())
        target.chmod(0o600)
    else:
        (home / 'auth.json').write_text(json.dumps({
        'auth_mode': 'chatgpt', 'OPENAI_API_KEY': None, 'last_refresh': datetime.now(timezone.utc).isoformat(),
            'tokens': {'id_token': 'invented', 'access_token': token, 'refresh_token': 'invented',
                       'account_id': 'acct-invented'}}))
    environment = dict(os.environ, CODEX_HOME=str(home), CODEX_CA_CERTIFICATE=str(bundle))
    environment.pop('CODEX_CLI_PATH', None)
    worker = subprocess.Popen([str(WORKER), '-c', f'chatgpt_base_url="https://127.0.0.1:{port}/backend-api"', 'app-server'],
                              env=environment, cwd='/', stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, bufsize=1)
    lines = queue.Queue()

    def read():
        try:
            for line in worker.stdout:
                lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)
    threading.Thread(target=read, daemon=True).start()

    def ask(number, method, params):
        worker.stdin.write(json.dumps({'id': number, 'method': method, 'params': params}) + '\n')
        worker.stdin.flush()

    try:
        ask(0, 'initialize', {'clientInfo': {'name': 'update_probe', 'version': '0'}})
        worker.stdin.write('{"method":"initialized"}\n')
        worker.stdin.flush()
        ask(1, 'account/rateLimits/read', {})
        ask(2, 'thread/start', {'cwd': '/tmp'})
        deadline, thread, asked_turn, answers = time.monotonic() + 45, None, False, []
        while time.monotonic() < deadline and not reached:
            try:
                event = json.loads(lines.get(timeout=2) or '')
            except queue.Empty:
                continue
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            result = event.get('result')
            if event.get('id') in (0, 1, 2, 3) and ('result' in event or 'error' in event):
                # What the worker answered the probe (its words about an invented sign-in; nothing of an account).
                error = event.get('error') or {}
                answers.append({'id': event.get('id'), 'error': str(error.get('message') or '')[:140]})
            if event.get('id') == 2 and isinstance(result, dict):
                thread = (result.get('thread') or {}).get('id')
            if thread and not asked_turn:
                ask(3, 'turn/start', {'threadId': thread, 'input': [
                    {'type': 'text', 'text': 'Reply with exactly the single word OK and nothing else.', 'text_elements': []}]})
                asked_turn = True
        return bool(reached), [' '.join(entry) for entry in reached[:4]], answers[:6]
    finally:
        try:
            worker.stdin.close()
        except OSError:
            pass
        worker.terminate()
        try:
            worker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait()
        server.shutdown()
        server.server_close()


STAND_IN = '''#!/bin/sh
# Stands in for the worker the app should start: notes the call, then is the real worker.
printf '%s\\n' "$*" >> "$PROBE_DIR/worker-calls.log"
exec /usr/lib/chatgpt/resources/codex "$@"
'''


def app_starts_named_worker(work):
    """True when the desktop app, told to start a certain worker, starts it for app-server."""
    (work / 'bin').mkdir(parents=True)
    stand_in = work / 'bin' / 'codex-worker-stand-in'
    stand_in.write_text(STAND_IN)
    stand_in.chmod(0o755)
    for name in ('codex', 'config', 'data', 'cache', 'state', 'chromium'):
        (work / name).mkdir()
    environment = dict(os.environ, HOME=str(work), CODEX_HOME=str(work / 'codex'), CODEX_CLI_PATH=str(stand_in),
                       PROBE_DIR=str(work), XDG_CONFIG_HOME=str(work / 'config'), XDG_DATA_HOME=str(work / 'data'),
                       XDG_CACHE_HOME=str(work / 'cache'), XDG_STATE_HOME=str(work / 'state'))
    app = subprocess.Popen([str(LAUNCHER), '--no-sandbox', '--disable-gpu', f'--user-data-dir={work / "chromium"}'],
                           env=environment, cwd=str(work), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, start_new_session=True)
    log = work / 'worker-calls.log'
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and app.poll() is None:
            try:
                calls = log.read_text().splitlines()
            except OSError:
                calls = []
            if any(call.split().count('app-server') for call in calls):
                return True
            time.sleep(0.5)
        return False
    finally:
        # The app's own group: the worker it started goes with it.
        try:
            os.killpg(app.pid, signal.SIGTERM)
            app.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(app.pid, signal.SIGKILL)
            except OSError:
                pass


def missing_libraries():
    """Libraries this build needs that the test image does not have. Then nothing can be judged."""
    missing = set()
    for program in (APP / 'ChatGPT', WORKER):
        listing = subprocess.run(['ldd', str(program)], capture_output=True, text=True, timeout=120).stdout
        missing.update(line.split()[0] for line in listing.splitlines() if 'not found' in line)
    return sorted(missing)


def main():
    started = time.monotonic()
    work = Path(tempfile.mkdtemp(prefix='update-probe-'))
    result = {'worker_version': subprocess.run([str(WORKER), '--version'], capture_output=True, text=True,
                                                timeout=30).stdout.strip()[:60],
              'missing_libraries': missing_libraries()}
    try:
        (result['worker_reaches_given_address'], result['requests_seen'],
         result['worker_answers']) = worker_reaches_relay(work / 'a')
        result['app_starts_named_worker'] = app_starts_named_worker(work / 'b')
    except Exception as error:  # reported, never raised: the verdict line is the contract
        result['error'] = f'{type(error).__name__}: {str(error)[:120]}'
    result['seconds'] = round(time.monotonic() - started)
    result['ok'] = (not result['missing_libraries'] and result.get('worker_reaches_given_address') is True
                    and result.get('app_starts_named_worker') is True)
    print('UPDATE_PROBE ' + json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
