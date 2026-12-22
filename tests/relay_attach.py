"""Lab check: does a turn with an attached image work while its model request is routed?

Run inside the signed-in lab container after `codex-relay start`, like relay_live.py
(same output rules: statuses, event names and short replies only, never a token or
identifier). The worker is started on the session profile.

    relay_attach.py --routed    the worker through the wrapper and the relay
    relay_attach.py --direct    the real worker, as the app starts it without the router

The image is made here: a plain red square. The reply asked for is one word.
"""
import argparse
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path

WORKER = '/usr/lib/chatgpt/resources/codex'
ROOT = Path(os.environ.get('CHATGPT_ROUTER_HOME') or Path.home() / '.local/share/chatgpt-router')


def ask(command, env, image):
    worker = subprocess.Popen(command, env=env, cwd='/', stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, bufsize=1)
    events, names, errors, replies = queue.Queue(), [], [], []

    def read():
        try:
            for line in worker.stdout:
                events.put(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            events.put(None)
    threading.Thread(target=read, daemon=True).start()

    def rpc(number, method, params):
        worker.stdin.write(json.dumps({'id': number, 'method': method, 'params': params}) + '\n')
        worker.stdin.flush()
        while True:
            event = events.get(timeout=120)
            if event is None:
                raise RuntimeError('worker exited')
            if event.get('id') == number and 'method' not in event:
                if 'error' in event:
                    raise RuntimeError(f"{method}: {str(event['error'].get('message'))[:160]}")
                return event.get('result')
    try:
        rpc(0, 'initialize', {'clientInfo': {'name': 'relay_attach', 'version': '0'}, 'capabilities': {'experimentalApi': True}})
        worker.stdin.write('{"method":"initialized"}\n')
        worker.stdin.flush()
        thread = rpc(1, 'thread/start', {'cwd': '/tmp'})['thread']['id']
        turn = rpc(2, 'turn/start', {'threadId': thread, 'input': [
            {'type': 'localImage', 'path': image},
            {'type': 'text', 'text': 'Reply with exactly one word: the main color of this image.', 'text_elements': []}]})['turn']['id']
        deadline, status = time.monotonic() + 240, None
        while status is None and time.monotonic() < deadline:
            try:
                event = events.get(timeout=5)
            except queue.Empty:
                continue
            if event is None:
                break
            method, params = event.get('method'), event.get('params') or {}
            if method and method not in names:
                names.append(method)
            if method == 'error':
                errors.append(str((params.get('error') or {}).get('message'))[:200])
            item = params.get('item') or {}
            if method == 'item/completed' and item.get('type') == 'agentMessage':
                replies.append((item.get('text') or '').strip()[:40])
            if method == 'turn/completed' and params['turn']['id'] == turn:
                status = params['turn'].get('status')
        return {'turn status': status, 'replies': replies[:3], 'errors': errors[:3],
                'stream events seen': len(names)}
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


def main():
    options = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    options.add_argument('--routed', action='store_true')
    options.add_argument('--direct', action='store_true')
    options.add_argument('--wrapper', default=str(Path.home() / 'bin' / 'codex-worker'))
    options.add_argument('--session-home', default=str(Path.home() / 'codex'))
    args = options.parse_args()
    if not (args.routed or args.direct):
        raise SystemExit('say --routed or --direct')
    subprocess.run(['convert', '-size', '48x48', 'xc:red', '/tmp/relay-attach-red.png'], check=True)
    env = dict(os.environ, CODEX_HOME=str(args.session_home))
    env.pop('CODEX_CA_CERTIFICATE', None)
    log = ROOT / 'relay.jsonl'
    marker = log.read_text().count('\n') if log.exists() else 0
    command = ([args.wrapper, 'app-server', '--analytics-default-enabled'] if args.routed
               else [WORKER, 'app-server', '--analytics-default-enabled'])
    env.pop('CODEX_CLI_PATH', None)
    print('mode:', 'through the relay' if args.routed else 'direct, without the router', flush=True)
    print(json.dumps(ask(command, env, '/tmp/relay-attach-red.png')), flush=True)
    Path('/tmp/relay-attach-red.png').unlink(missing_ok=True)
    if args.routed:
        time.sleep(1)
        served = [json.loads(line) for line in log.read_text().splitlines()[marker:]]
        print('relay notes:', json.dumps([(entry.get('account'), entry.get('status'), entry.get('note'))
                                         for entry in served if entry.get('account')][:4]), flush=True)
        routes = sorted({entry.get('note') for entry in served if not entry.get('account')
                         and 'file' in str(entry.get('note')).lower()})
        print('routes with a file in their name (masked, session sign-in):', json.dumps(routes), flush=True)


if __name__ == '__main__':
    main()
