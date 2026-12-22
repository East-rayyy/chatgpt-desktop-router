"""Short-lived relay from this machine's loopback port to an isolated lab app.

The desktop app starts its sign-in listener on its own loopback (default port
1455). When the app runs in a container without published ports, the browser on
the host cannot reach it, so this relay forwards each connection through
`docker exec`. It never looks at what passes through: the app receives the
browser's return itself.

Usage: callback-relay.py <1455|1457> <container-name>
Stops by itself after ten minutes.
"""
import socketserver
import subprocess as sp
import sys
import time

PORT, NAME = sys.argv[1], sys.argv[2]
BRIDGE = '''import socket, sys, threading
with socket.create_connection(('127.0.0.1',int(sys.argv[1])), timeout=5) as s:
 s.settimeout(None)
 def send():
  try:
   while chunk := sys.stdin.buffer.read1(65536): s.sendall(chunk)
   s.shutdown(socket.SHUT_WR)
  except OSError: pass
 threading.Thread(target=send, daemon=True).start()
 while chunk := s.recv(65536):
  sys.stdout.buffer.write(chunk)
  sys.stdout.buffer.flush()
'''


class Forward(socketserver.BaseRequestHandler):
    def handle(self):
        with sp.Popen(['docker', 'exec', '-i', NAME, 'python3', '-I', '-c', BRIDGE, PORT],
                      stdin=self.request, stdout=self.request, stderr=sp.DEVNULL) as child:
            try:
                child.wait(timeout=45)
            except sp.TimeoutExpired:
                child.kill()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


if PORT not in ('1455', '1457'):
    sys.exit('port must be 1455 or 1457')
with Server(('127.0.0.1', int(PORT)), Forward) as server:
    server.timeout = 1
    until = time.monotonic() + 600
    while time.monotonic() < until:
        server.handle_request()
