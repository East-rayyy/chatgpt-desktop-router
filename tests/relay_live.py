"""Lab check with real sign-ins: the installed worker through the real relay.

Run inside the signed-in lab container after `codex-relay start`. The worker is
signed in as the session profile; the relay should serve its model requests under
the first ranked account. Prints account names, statuses and OpenAI's quota
numbers only: never a token, identifier or conversation text.

    relay_live.py [--turns N] [--wrapper] [--session-home DIR]
"""

import argparse
import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(os.environ.get('CHATGPT_ROUTER_HOME') or Path.home() / '.local/share/chatgpt-router')
WORKER = '/usr/lib/chatgpt/resources/codex'


class Worker:
    def __init__(self, command, env):
        self.proc = subprocess.Popen(command, env=env, cwd='/', stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.events, self.serial, self.notices = queue.Queue(), 0, []
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            for line in self.proc.stdout:
                event = json.loads(line)
                if event.get('method') == 'error':
                    self.notices.append(str((event.get('params') or {}).get('error', {}).get('message'))[:60])
                self.events.put(event)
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
                    raise RuntimeError(f"{method}: {event['error'].get('code')} {str(event['error'].get('message'))[:160]}")
                return event['result']

    def turn(self, thread, turn_id):
        replies = []
        started = time.monotonic()
        while True:
            event = self.events.get(timeout=240)
            if event is None:
                raise RuntimeError('worker exited during the turn')
            params = event.get('params') or {}
            if event.get('method') == 'item/completed' and (params.get('item') or {}).get('type') == 'agentMessage':
                replies.append('OK' if 'OK' in (params['item'].get('text') or '') else 'other')
            if event.get('method') == 'turn/completed' and params['turn']['id'] == turn_id:
                return {'status': params['turn'].get('status'), 'replies': replies,
                        'seconds': round(time.monotonic() - started, 1)}


def quota(home):
    """The account's own weekly allowance, read by its own worker."""
    worker = Worker([WORKER, 'app-server'], dict(os.environ, CODEX_HOME=home))
    try:
        worker.rpc('initialize', {'clientInfo': {'name': 'relay_live', 'version': '0'}})
        worker.proc.stdin.write('{"method":"initialized"}\n')
        limits = worker.rpc('account/rateLimits/read')['rateLimits']
        return {'used': (limits.get('primary') or {}).get('usedPercent'), 'resets': (limits.get('primary') or {}).get('resetsAt')}
    finally:
        worker.proc.terminate()
        worker.proc.wait(timeout=5)


def main():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument('--turns', type=int, default=2)
    options.add_argument('--wrapper', default=str(Path.home() / 'bin' / 'codex-worker'))
    options.add_argument('--session-home', default=str(Path.home() / 'codex'))
    args = options.parse_args()
    config = json.loads((ROOT / 'config.json').read_text())
    info = json.loads((ROOT / 'relay.json').read_text())
    session = Path(args.session_home)
    before = {'session': quota(session)}
    for name in config['order']:
        if name != 'main' and (ROOT / 'profiles' / name / 'codex' / 'auth.json').exists():
            before[name] = quota(ROOT / 'profiles' / name / 'codex')
    print('before:', json.dumps(before), flush=True)
    env = dict(os.environ, CODEX_HOME=str(session))
    env.pop('CODEX_CA_CERTIFICATE', None)
    log = ROOT / 'relay.jsonl'
    marker = log.read_text().count('\n') if log.exists() else 0
    worker = Worker([args.wrapper, 'app-server', '--analytics-default-enabled'], env)
    try:
        worker.rpc('initialize', {'clientInfo': {'name': 'relay_live', 'version': '0'}, 'capabilities': {'experimentalApi': True}})
        worker.proc.stdin.write('{"method":"initialized"}\n')
        account = worker.rpc('account/read', {'refreshToken': False}).get('account') or {}
        print('worker sign-in type:', account.get('type'), flush=True)
        try:
            remote = worker.rpc('remoteControl/status/read')
            print('remote control status:', remote.get('status'), '| paired to a server:', bool(remote.get('serverName')), flush=True)
        except RuntimeError as error:
            print('remote control status unavailable:', str(error)[:120], flush=True)
        thread = worker.rpc('thread/start', {'cwd': '/tmp'})['thread']['id']
        for index in range(args.turns):
            turn = worker.rpc('turn/start', {'threadId': thread, 'input': [
                {'type': 'text', 'text': f'Reply with exactly the single word OK and nothing else. ({index + 1})',
                 'text_elements': []}]})['turn']['id']
            print(f'turn {index + 1}:', json.dumps(worker.turn(thread, turn)), flush=True)
        print('stream notices:', worker.notices[:4], flush=True)
    finally:
        worker.proc.terminate()
        worker.proc.wait(timeout=5)
    time.sleep(1)
    served = [json.loads(line) for line in log.read_text().splitlines()[marker:]]
    print('relay log:', json.dumps([entry for entry in served if entry.get('account')][:6]), flush=True)
    state = json.loads((ROOT / 'relay-state.json').read_text())
    print('relay state:', json.dumps(state.get('accounts')), flush=True)


if __name__ == '__main__':
    main()
