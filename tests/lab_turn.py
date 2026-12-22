"""Send one message from the stock lab app's composer with real input, then wait for its reply.

Runs on the host against the signed-in lab container, which must already show the
app (started with `chatgpt-router session`). The message is typed with X11 input
into the composer; the reply is read from the page through the lab's debug port.
Prints states, coordinates and the relay's own notes only: no sign-in, no
identifier, no conversation text beyond whether the expected word arrived.

    lab_turn.py [--container NAME] [--port PORT] [--message TEXT] [--expect WORD]
"""
import argparse
import json
import socket
import subprocess as sp
import time
from pathlib import Path

import websocket

HERE = Path(__file__).resolve().parent
PROBES = HERE.parent / '.claude' / 'temp' / 'offline-lab'
BRIDGE = '''import socket, sys, threading
with socket.create_connection(('127.0.0.1',int(sys.argv[1])),timeout=4) as s:
 def write():
  while x:=sys.stdin.buffer.read1(65536): s.sendall(x)
 threading.Thread(target=write,daemon=True).start()
 while x:=s.recv(65536): sys.stdout.buffer.write(x); sys.stdout.buffer.flush()
'''


def lab(container, *command, check=True):
    return sp.run(['docker', 'exec', '-u', 'lab', '-e', 'HOME=/home/lab', '-e', 'DISPLAY=:99', container, *command],
                  capture_output=True, text=True, timeout=120, check=check)


def pages(container, port):
    out = lab(container, 'python3', '-I', '-c',
              f'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:{port}/json/list",timeout=3)'
              '.read().decode())').stdout
    return [page for page in json.loads(out) if page['type'] == 'page' and 'app://-/index.html' in page['url']]


def evaluate(container, port, page, source):
    left, right = socket.socketpair()
    child = sp.Popen(['docker', 'exec', '-i', container, 'python3', '-I', '-c', BRIDGE, str(port)],
                     stdin=right, stdout=right, stderr=sp.DEVNULL)
    right.close()
    try:
        ws = websocket.create_connection(page['webSocketDebuggerUrl'], socket=left, suppress_origin=True, timeout=20)
        ws.send(json.dumps({'id': 1, 'method': 'Runtime.evaluate', 'params': {
            'expression': source, 'awaitPromise': True, 'returnByValue': True}}))
        while (reply := json.loads(ws.recv())).get('id') != 1:
            pass
        result = reply.get('result', {}).get('result', {})
        ws.close()
        return result.get('value')
    finally:
        left.close()
        child.terminate()
        child.wait(timeout=2)


def look(container, port, script):
    """What the visible page of the app reports, or None when its page is not visible."""
    source = (PROBES / script).read_text()
    for page in pages(container, port):
        value = evaluate(container, port, page, source)
        if value is not None:
            return value
    return None


def place_at_origin(container):
    """The app's window at the top-left corner, so that page coordinates are screen coordinates."""
    listing = lab(container, 'wmctrl', '-lpx').stdout
    windows = [line.split(None, 4)[0] for line in listing.splitlines()
               if len(line.split(None, 4)) == 5 and line.split(None, 4)[3] == 'chatgpt']
    if not windows:
        raise SystemExit('no ChatGPT window on the lab display')
    for window in windows:
        lab(container, 'wmctrl', '-i', '-r', window, '-e', '0,0,0,1500,950', check=False)
        lab(container, 'wmctrl', '-i', '-a', window, check=False)
    time.sleep(1.5)
    geometry = lab(container, 'wmctrl', '-lGx').stdout
    for line in geometry.splitlines():
        columns = line.split(None, 4)
        if len(columns) == 5 and columns[0] in windows:
            return int(columns[2]), int(columns[3])
    raise SystemExit('the app window was not found in the window list')


def relay_notes(container, marker):
    out = lab(container, 'python3', '-I', '-c', '''
import json, sys
root = '/home/lab/.local/share/chatgpt-router/'
try:
    lines = open(root + 'relay.jsonl').read().splitlines()[int(sys.argv[1]):]
except OSError:
    lines = []
print(json.dumps([json.loads(line) for line in lines if json.loads(line).get('account')][-6:]))
''', str(marker)).stdout
    return json.loads(out) if out.strip() else []


def main():
    options = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    options.add_argument('--container', default='chatgpt-lab-router-c')
    options.add_argument('--port', type=int, default=9222)
    options.add_argument('--message', default='Reply with exactly the single word OK and nothing else.')
    options.add_argument('--expect', default='OK')
    options.add_argument('--seconds', type=int, default=120)
    args = options.parse_args()
    before = look(args.container, args.port, 'ui-state.js')
    print('before:', json.dumps(before), flush=True)
    if not before or before['signedOut'] or before['onboarding'] or not before['composer']:
        raise SystemExit('the app does not show a signed-in composer')
    x, y = place_at_origin(args.container)
    print(f'window at {x},{y}', flush=True)
    ui = look(args.container, args.port, 'live-ui.js')
    if not ui or not ui['composer']:
        raise SystemExit('no composer on the page')
    lab(args.container, 'xdotool', 'mousemove', str(ui['composer'][0]), str(ui['composer'][1]), 'click', '1')
    time.sleep(0.6)
    lab(args.container, 'xdotool', 'key', 'ctrl+a', 'BackSpace')
    lab(args.container, 'xdotool', 'type', '--delay', '15', args.message)
    time.sleep(0.6)
    lab(args.container, 'xdotool', 'key', 'Return')
    started, marker, seen = time.monotonic(), None, []
    deadline = started + args.seconds
    while time.monotonic() < deadline:
        time.sleep(2)
        ui = look(args.container, args.port, 'live-ui.js')
        if ui is None:
            continue
        if ui.get('reconnecting'):
            seen.append('reconnecting')
        if ui['saidOk']:
            print(f'reply visible in the app after {time.monotonic() - started:.0f} s', flush=True)
            break
    else:
        print(f'no reply with the expected word within {args.seconds} s', flush=True)
    print('stream trouble seen in the app:', sorted(set(seen)) or 'none', flush=True)
    time.sleep(1)
    print('relay notes since the message:', json.dumps(relay_notes(args.container, 0)[-4:]), flush=True)


if __name__ == '__main__':
    main()
