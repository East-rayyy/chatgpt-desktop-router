"""Exercise the installed Codex app-server with an offline Responses fixture.

Run inside the offline lab image with --network none. No signed-in profile,
credentials, or provider traffic is used. Covers worker behavior, not Desktop UI
or Remote Control pairing.
"""

import argparse
import http.server
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


WORKER = '/usr/lib/chatgpt/resources/codex'
MODEL = 'gpt-5.3-codex'
MARKERS = ('OFFLINE_FIRST_USER_MARKER', 'OFFLINE_SECOND_USER_MARKER')
REPLIES = ('OFFLINE_BACKEND_A_REPLY', 'OFFLINE_BACKEND_B_REPLY')


def emit(handler, payload):
    body = json.dumps(payload).encode()
    handler.send_response(200)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class QuietHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def read_body(self):
        return self.rfile.read(int(self.headers['Content-Length']))


class Backend(QuietHandler):
    def do_POST(self):
        if self.path.split('?')[0] != '/v1/responses':
            self.send_error(404)
            return
        payload = json.loads(self.read_body())
        self.server.requests.put(payload)
        refusal = ((429, 'fixture_quota_exhausted') if self.path.endswith('?fixture=exhausted')
                   else self.server.refusal)
        if refusal is not None:
            status, code = refusal
            body = json.dumps({'error': {'code': code}}).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        suffix = 'a' if self.server.reply == REPLIES[0] else 'b'
        part = {'type': 'output_text', 'text': self.server.reply, 'annotations': []}
        item = {'id': 'msg_' + suffix, 'type': 'message', 'role': 'assistant',
                'status': 'completed', 'content': [part]}
        response = {'id': 'resp_' + suffix, 'object': 'response', 'model': MODEL,
                    'created_at': 0, 'status': 'completed', 'output': [item],
                    'usage': {'input_tokens': 10, 'output_tokens': 3, 'total_tokens': 13}}
        events = [
            ('response.created', {'response': {**response, 'status': 'in_progress', 'output': []}}),
            ('response.output_item.added', {'output_index': 0, 'item': {**item, 'status': 'in_progress', 'content': []}}),
            ('response.output_text.delta', {'output_index': 0, 'item_id': item['id'], 'content_index': 0, 'delta': self.server.reply}),
            ('response.output_item.done', {'output_index': 0, 'item': item}),
            ('response.completed', {'response': response}),
        ]
        body = ''.join(f'event: {typ}\ndata: {json.dumps(dict(data, type=typ))}\n\n' for typ, data in events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Selector(QuietHandler):
    def do_GET(self):
        if self.path.split('?')[0] == '/v1/models':
            emit(self, {'data': [{'id': MODEL, 'object': 'model'}], 'object': 'list'})
        elif self.server.desktop_fixture and self.path == '/fixture/result':
            rows = self.server.desktop_results
            emit(self, {'turns': rows.copy()})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path.split('?')[0] != '/v1/responses':
            self.send_error(404)
            return
        # This is an unsigned test fixture, not a production router. Never
        # forward request headers, so no credentials can reach the fixture.
        payload = self.read_body()
        request_text = json.dumps(json.loads(payload)['input']) if self.server.desktop_fixture else ''
        second_turn = MARKERS[1] in request_text
        # Desktop may generate a title in the background. Give those requests a
        # separate fixture so they cannot consume the two foreground slots.
        first_turn = MARKERS[0] in request_text and not second_turn and not self.server.desktop_results
        routes = list(range(self.server.selected, len(self.server.addresses)))
        if self.server.desktop_fixture:
            routes = [0, 1] if second_turn else [0] if first_turn else [2]
        attempts = []
        for route in routes:
            address = self.server.addresses[route]
            attempts.append(route)
            if self.server.desktop_fixture and second_turn and route == 0:
                request = Request(address + '/v1/responses?fixture=exhausted', payload,
                                  {'Content-Type': 'application/json'})
            else:
                request = Request(address + '/v1/responses', payload, {'Content-Type': 'application/json'})
            try:
                with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
                    body = response.read()
            except HTTPError as error:
                with error:
                    refusal = json.load(error).get('error', {}).get('code')
                if error.code == 429 and refusal == 'fixture_quota_exhausted':
                    continue
                self.send_error(error.code)
                return
            break
        else:
            self.send_error(429)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.server.desktop_fixture and (first_turn or second_turn):
            self.server.desktop_results.append({
                'attempts': attempts,
                'first_prompt': MARKERS[0] in request_text,
                'first_reply': REPLIES[0] in request_text,
                'second_prompt': MARKERS[1] in request_text,
            })
        self.wfile.write(body)


def serve(stack, handler, port=0, **fields):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', port), handler)
    stack.callback(server.server_close)
    vars(server).update(fields)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stack.callback(server.shutdown)
    return server


def address(server):
    return f'http://127.0.0.1:{server.server_port}'


class Worker:
    def __init__(self, proc):
        self.proc = proc
        self.events = queue.Queue()
        self.serial = 0
        self.backlog = []
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            for line in self.proc.stdout:
                self.events.put(json.loads(line))
        finally:
            self.events.put(None)

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + '\n')
        self.proc.stdin.flush()

    def receive(self, predicate, label, timeout=20):
        for index, event in enumerate(self.backlog):
            if predicate(event):
                return self.backlog.pop(index)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                event = self.events.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if event is None:
                raise RuntimeError(f'Worker exited while waiting for {label}')
            if predicate(event):
                return event
            self.backlog.append(event)
        raise RuntimeError(f'Timed out waiting for {label}')

    def rpc(self, method, params=None):
        self.serial += 1
        number = self.serial
        request = {'id': number, 'method': method}
        if params is not None:
            request['params'] = params
        self.send(request)
        response = self.receive(lambda e: e.get('id') == number and 'method' not in e, method)
        if 'error' in response:
            raise RuntimeError(f"{method}: {response['error'].get('message', 'worker error')}")
        return response['result']


def require(condition, label):
    if not condition:
        raise RuntimeError(label)
    print('PASS:', label, flush=True)


def main():
    options = argparse.ArgumentParser(description=__doc__)
    control = options.add_mutually_exclusive_group()
    control.add_argument('--keep-first-backend', action='store_true', help='negative control: do not switch')
    control.add_argument('--quota-failover', action='store_true', help='test a pre-stream quota refusal')
    control.add_argument('--non-quota-refusal', action='store_true', help='verify auth errors do not fall through')
    control.add_argument('--desktop-fixture', type=int, metavar='PORT', help='serve the fixture for a stock desktop test')
    args = options.parse_args()
    require(set(os.listdir('/sys/class/net')) == {'lo'}, 'container has only loopback networking')
    with ExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='codex-thread-lab-')))
        backends = [serve(stack, Backend, reply=reply, requests=queue.Queue(), refusal=None) for reply in REPLIES]
        if args.desktop_fixture is not None:
            backends.append(serve(stack, Backend, reply='Offline fixture title', requests=queue.Queue(), refusal=None))
        selector = serve(stack, Selector, port=args.desktop_fixture or 0,
                         addresses=[address(server) for server in backends], selected=0,
                         desktop_fixture=args.desktop_fixture is not None, desktop_results=[], backends=backends)
        if args.desktop_fixture is not None:
            print('Desktop fixture ready', flush=True)
            threading.Event().wait()
            return
        env = {'HOME': str(home), 'CODEX_HOME': str(home / 'codex'), 'PATH': '/usr/bin:/bin',
               'XDG_CONFIG_HOME': str(home / 'config'), 'XDG_STATE_HOME': str(home / 'state'),
               'LANG': 'C.UTF-8'}
        Path(env['CODEX_HOME']).mkdir(mode=0o700)
        config = Path(env['CODEX_HOME']) / 'config.toml'
        config.write_text(f'''model = "{MODEL}"
model_provider = "offline_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
[model_providers.offline_fixture]
name = "Offline fixture"
base_url = "{address(selector)}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[analytics]
enabled = false
''')
        with subprocess.Popen([WORKER, 'app-server'], env=env, cwd=home, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as proc:
            try:
                worker = Worker(proc)
                worker.rpc('initialize', {'clientInfo': {'name': 'offline_thread_test', 'version': '1'}})
                worker.send({'method': 'initialized'})
                identity = worker.rpc('account/read', {'refreshToken': False})
                require(identity.get('account') is None, 'worker starts without a signed-in account')
                thread = worker.rpc('thread/start', {'cwd': str(home), 'model': MODEL})['thread']['id']
                for index, prompt in enumerate(MARKERS):
                    if index == 1 and (args.quota_failover or args.non_quota_refusal):
                        backends[0].refusal = ((429, 'fixture_quota_exhausted') if args.quota_failover
                                               else (401, 'fixture_unauthorized'))
                    else:
                        selector.selected = 0 if args.keep_first_backend else index
                    turn = worker.rpc('turn/start', {
                        'threadId': thread, 'input': [{'type': 'text', 'text': prompt, 'text_elements': []}],
                    })['turn']['id']
                    finished = worker.receive(lambda event: event.get('method') == 'turn/completed'
                                              and event['params']['turn']['id'] == turn, 'turn completion')
                    expected = 'failed' if index == 1 and args.non_quota_refusal else 'completed'
                    require(finished['params']['turn']['status'] == expected, f'turn {index + 1} {expected}')
                    require(finished['params']['threadId'] == thread, f'turn {index + 1} kept the original thread ID')
                counts = [server.requests.qsize() for server in backends]
                if args.non_quota_refusal:
                    require(counts == [2, 0], 'an authentication refusal never reached backend B')
                elif args.quota_failover:
                    require(counts == [2, 1], 'a pre-stream quota refusal fell through to backend B exactly once')
                else:
                    require(counts == [1, 1], 'each distinct backend served exactly one turn')
                first = json.dumps(backends[0].requests.get_nowait()['input'])
                require(MARKERS[0] in first and MARKERS[1] not in first, 'backend A received the first turn without future history')
                if not args.non_quota_refusal:
                    second = backends[1].requests.get_nowait()
                    if args.quota_failover:
                        require(backends[0].requests.get_nowait() == second, 'failover delivered the unchanged request body')
                    require(all(s in json.dumps(second['input']) for s in (*MARKERS, REPLIES[0])),
                            'backend B received the same conversation history')
                history = worker.rpc('thread/read', {'threadId': thread, 'includeTurns': True})['thread']
                require(history['id'] == thread and len(history['turns']) == 2, 'worker retained two turns in one thread')
                for index, entry in enumerate(history['turns']):
                    replies = [item.get('text') for item in entry['items'] if item['type'] == 'agentMessage']
                    if index == 1 and args.non_quota_refusal:
                        require(not replies, 'failed turn did not acquire a fake reply')
                    else:
                        require(replies == [REPLIES[index]], f'thread history contains exactly one backend {index + 1} reply')
                require(worker.rpc('account/read', {'refreshToken': False}) == identity, 'worker account state did not change')
                require(not (Path(env['CODEX_HOME']) / 'auth.json').exists(), 'no auth file was created')
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)


if __name__ == '__main__':
    main()
