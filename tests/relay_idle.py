"""Lab check: what happens to a routed worker's connection between turns.

Run inside the signed-in lab container after `codex-relay start`, like
relay_live.py (same output rules: names, statuses and counts only). Two short
turns with a gap between them. For the gap it prints whether the worker kept its
connection to the relay open; after the second turn it prints what the relay
recorded. With --restart the relay is stopped and started again from outside
while the script waits, which is what a relay update or a resumed laptop does.

    relay_idle.py --gap 90 [--restart]
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # kept out by python -I; relay_live.py sits beside this file

import relay_live


def connections_to_relay(pid, port):
    """Sockets of this process whose other end is the relay's port."""
    inodes = set()
    try:
        for fd in Path(f'/proc/{pid}/fd').iterdir():
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith('socket:['):
                inodes.add(target[8:-1])
    except OSError:
        return 0
    remote = f'0100007F:{port:04X}'
    count = 0
    for table in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) > 9 and parts[2] == remote and parts[9] in inodes:
                count += 1
    return count


def main():
    options = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    options.add_argument('--gap', type=int, default=60)
    options.add_argument('--restart', action='store_true')
    options.add_argument('--cap', help='three seconds into the gap, cap this account (NAME=PCT) in the router config')
    options.add_argument('--wrapper', default=str(Path.home() / 'bin' / 'codex-worker'))
    options.add_argument('--session-home', default=str(Path.home() / 'codex'))
    args = options.parse_args()
    root = relay_live.ROOT
    info = json.loads((root / 'relay.json').read_text())
    port, first = info['port'], info['pid']
    log = root / 'relay.jsonl'
    marker = log.read_text().count('\n') if log.exists() else 0
    env = dict(os.environ, CODEX_HOME=str(args.session_home))
    env.pop('CODEX_CA_CERTIFICATE', None)
    worker = relay_live.Worker([args.wrapper, 'app-server', '--analytics-default-enabled'], env)
    try:
        worker.rpc('initialize', {'clientInfo': {'name': 'relay_idle', 'version': '0'},
                                  'capabilities': {'experimentalApi': True}})
        worker.proc.stdin.write('{"method":"initialized"}\n')
        thread = worker.rpc('thread/start', {'cwd': '/tmp'})['thread']['id']
        for index in range(2):
            if index:
                samples = []
                for second in range(args.gap):
                    time.sleep(1)
                    if args.cap and second == 2:
                        name, pct = args.cap.split('=')
                        config_path = root / 'config.json'
                        config = json.loads(config_path.read_text())
                        config.setdefault('caps', {})[name] = int(pct)
                        config_path.write_text(json.dumps(config))
                        print(f'during the gap, {second + 1} s in: account "{name}" capped at {pct}% '
                              'in the router config', flush=True)
                    samples.append(connections_to_relay(worker.proc.pid, port))
                print(f'gap of {args.gap} s: a connection to the relay was open for '
                      f'{sum(1 for open in samples if open)} of {len(samples)} seconds', flush=True)
                try:
                    replaced = json.loads((root / 'relay.json').read_text())['pid'] != first
                except (OSError, ValueError, KeyError):
                    replaced = False
                print('the relay was replaced during the gap:', replaced, flush=True)
            turn = worker.rpc('turn/start', {'threadId': thread, 'input': [
                {'type': 'text', 'text': f'Reply with exactly the single word OK and nothing else. ({index + 1})',
                 'text_elements': []}]})['turn']['id']
            print(f'turn {index + 1}:', json.dumps(worker.turn(thread, turn)), flush=True)
        print('stream notices:', worker.notices[:6], flush=True)
    finally:
        worker.proc.terminate()
        worker.proc.wait(timeout=5)
    time.sleep(1)
    served = [json.loads(line) for line in log.read_text().splitlines()[marker:]]
    print('relay log:', json.dumps([entry for entry in served if entry.get('account')][:8]), flush=True)


if __name__ == '__main__':
    main()
