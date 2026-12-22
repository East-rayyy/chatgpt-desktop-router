"""Click the signed-out lab desktop app's sign-in controls through its inspection port.

The inspection port exists only inside the lab container's loopback. This never
prints a link: the app's own Copy button puts the link on the lab clipboard.

Usage: lab-signin-ui.py [--profile-b] [read|--click|--copy]
  read     list the visible controls (no arguments)
  --click  press Continue to sign in
  --copy   press Copy sign-in link
"""
import json
import socket
import subprocess as sp
import sys

import websocket

CONTAINER = 'chatgpt-lab-browser-a'
if sys.argv[1:2] == ['--profile-b']:
    CONTAINER = 'chatgpt-lab-browser-b'
    del sys.argv[1]
BRIDGE = '''import socket, sys, threading
with socket.create_connection(('127.0.0.1',9222), timeout=5) as s:
 s.settimeout(None)
 def send():
  while chunk := sys.stdin.buffer.read1(65536): s.sendall(chunk)
  s.shutdown(socket.SHUT_WR)
 threading.Thread(target=send, daemon=True).start()
 while chunk := s.recv(65536):
  sys.stdout.buffer.write(chunk)
  sys.stdout.buffer.flush()
'''

pages = json.loads(sp.check_output(['docker', 'exec', CONTAINER, 'python3', '-I', '-c',
    'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:9222/json/list",timeout=3).read().decode())']))
page, = [p for p in pages if p['type'] == 'page' and p['url'] == 'app://-/index.html']
local, remote = socket.socketpair()
try:
    with sp.Popen(['docker', 'exec', '-i', CONTAINER, 'python3', '-I', '-c', BRIDGE],
                  stdin=remote, stdout=remote, stderr=sp.DEVNULL) as child:
        remote.close()
        try:
            ws = websocket.create_connection(page['webSocketDebuggerUrl'], socket=local,
                                              suppress_origin=True, timeout=8)
            if sys.argv[1:] == ['--copy']:
                js = '''(() => {
                 const entry = [...document.querySelectorAll('button,a,[role=button]')].find(e =>
                   e.getClientRects().length && e.innerText.trim() === 'Copy sign-in link');
                 if (!entry) return false;
                 entry.click(); return true;
                })()'''
            elif sys.argv[1:] == ['--click']:
                js = '''(() => {
                 const entry = [...document.querySelectorAll('button,a,[role=button]')].find(e =>
                   e.getClientRects().length && /^(continue to sign in|(sign|log) in( with chatgpt)?)$/i.test(e.innerText.trim()));
                 if (!entry) return false;
                 entry.click(); return true;
                })()'''
            else:
                js = '''[...document.querySelectorAll('button,a,[role=button]')]
                 .filter(e=>e.getClientRects().length).slice(0,20)
                 .map(e=>e.innerText.trim().slice(0,80))'''
            ws.send(json.dumps({'id': 1, 'method': 'Runtime.evaluate', 'params':
                               {'expression': js, 'returnByValue': True}}))
            while (reply := json.loads(ws.recv())).get('id') != 1:
                pass
            print(json.dumps(reply['result']['result'].get('value')))
            ws.close()
        finally:
            child.terminate()
finally:
    local.close()
    remote.close()
