"""Offline smoke test for the packaged ChatGPT app. No account data is imported."""

import argparse
import json
import os
import re
import subprocess as sp
import tempfile
import time
from pathlib import Path


APP = Path('/usr/lib/chatgpt/codex-launcher')
WINDOW = re.compile(r'^0x[0-9a-f]+$')


def wait_for(test, label, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = test()
        if value:
            return value
        time.sleep(0.25)
    raise RuntimeError(label)


def windows(pid):
    output = sp.check_output(['wmctrl', '-lpGx'], text=True, timeout=5)
    return [row for line in output.splitlines() if len(row := line.split(None, 8)) >= 8
            and WINDOW.fullmatch(row[0]) and row[2] == str(pid)]


def run(home, *, size=None, capture=None):
    """Use a separate home and explicitly scoped Chromium and Codex data paths."""
    env = {k: os.environ[k] for k in ('DISPLAY', 'XAUTHORITY', 'DBUS_SESSION_BUS_ADDRESS') if k in os.environ}
    env.update(HOME=str(home), PATH='/usr/bin:/bin', LANG='C.UTF-8', CODEX_HOME=str(home / 'codex'),
               XDG_CONFIG_HOME=str(home / 'config'), XDG_DATA_HOME=str(home / 'data'), XDG_CACHE_HOME=str(home / 'cache'))
    app = sp.Popen([str(APP), '--no-sandbox', '--disable-gpu', f'--user-data-dir={home / "chromium"}'],
                   cwd=home, env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        row = wait_for(lambda: next(iter(windows(app.pid)), None), 'No window from the test app')
        if size:
            width, height = size
            sp.run(['wmctrl', '-ir', row[0], '-e', f'0,50,45,{width},{height}'], check=True, timeout=5)
            row = wait_for(lambda: next((w for w in windows(app.pid)
                                         if w[5:7] == [str(width), str(height)]), None),
                           'The test window did not resize', seconds=8)
        # Allow the app to settle after opening or resizing before reading geometry.
        time.sleep(2)
        row = next(w for w in windows(app.pid) if w[0] == row[0])
        if capture:
            sp.run(['import', '-window', 'root', str(capture)], check=True, timeout=10)
        # Electron can rewrite argv after launch; check the files it created instead.
        roots = [home / n for n in ('chromium', 'codex', 'config')]
        if not all(p.is_dir() for p in roots):
            raise RuntimeError('The test app did not create its expected isolated data directories')
        geometry = tuple(map(int, row[5:7]))
        print(json.dumps({'profile': home.name, 'window': geometry, 'resized': size is not None,
                          'isolated_data_roots': [p.name for p in roots]}), flush=True)
        if app.poll() is not None:
            raise RuntimeError('Test app exited before its window was closed')
        sp.run(['wmctrl', '-ic', row[0]], timeout=5, check=True)
        if app.wait(timeout=10) != 0:
            raise RuntimeError(f'Test app closed with exit code {app.returncode}')
        return geometry
    finally:
        if app.poll() is None:
            app.terminate()
            try:
                app.wait(timeout=5)
            except sp.TimeoutExpired:
                app.kill()
                app.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture', type=Path)
    args = parser.parse_args()
    if set(os.listdir('/sys/class/net')) != {'lo'}:
        raise SystemExit('Refusing to run without an offline network namespace')
    with tempfile.TemporaryDirectory(prefix='chatgpt-lab-') as name:
        root = Path(name)
        profiles = [root / n for n in ('account-a', 'account-b')]
        for p in profiles:
            p.mkdir(mode=0o700)
        wm = sp.Popen(['openbox'], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            wait_for(lambda: 'Name: Openbox' in sp.run(
                ['wmctrl', '-m'], capture_output=True, text=True, timeout=5).stdout,
                'No test window manager')
            sizes = [(1040, 680), (1160, 720)]
            run(profiles[0], size=sizes[0], capture=args.capture)
            if any(profiles[1].iterdir()):
                raise RuntimeError('Profile B was written during the profile A run')
            run(profiles[1], size=sizes[1])
            restored = [run(p) for p in profiles]
            if restored != sizes:
                raise RuntimeError(f'Window sizes did not restore independently: expected {sizes}, got {restored}')
            print('PASS: offline launch, resize, and independent window-size restoration', flush=True)
        finally:
            wm.terminate()
            wm.wait(timeout=5)


if __name__ == '__main__':
    main()
