"""Check the quota pill against the real launcher on a private virtual display.

Run on this machine (it needs the GTK 3, wmctrl, xdotool and ImageMagick the pill
needs):  xvfb-run -a -s "-screen 0 1000x700x24" python3 -I tests/pill_check.py

Uses a throwaway router root with one empty profile and two stand-in windows, one
of them carrying that profile's window class. First without the relay, then with a
stand-in process and made-up allowance notes, where the second stand-in
window stands for the session's app. No account, real profile, network route or
app window is involved: the launcher's quota read answers "signed-out".

The account card is checked twice over: as text through the pill's --describe, and
driven in this process with the pill's ask_worker put under one that answers
through tests/fake-worker.py, so no real worker is ever started. With
PILL_CHECK_OUTPUT=<dir> three cropped demo images are written there.
"""

import importlib.machinery
import importlib.util
import json
import os
import io
import subprocess as sp
import sys
import tempfile
import time
import uuid
from pathlib import Path

from PIL import Image

sys.dont_write_bytecode = True

PILL = Path(__file__).resolve().parent.parent / 'quota-pill'
ROUTER = PILL.with_name('chatgpt-router')
RELAY = PILL.with_name('codex-relay')
FAKE = str(PILL.with_name('tests') / 'fake-worker.py')
MARGIN_RIGHT, OFFSET_TOP = 110, 40

STAND_IN = r'''
import sys
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, GLib
window = Gtk.Window(title=sys.argv[1])
window.set_default_size(700, 420)
window.set_wmclass(sys.argv[2], sys.argv[3])
css = Gtk.CssProvider()
css.load_from_data(b'.dark { background: #202020; } .light { color: #ffffff; font-size: 20px; }')
Gtk.StyleContext.add_provider_for_screen(window.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
window.get_style_context().add_class('dark')
label = Gtk.Label(label='stand-in window')
label.get_style_context().add_class('light')
label.set_valign(Gtk.Align.END)
label.set_margin_bottom(30)
window.add(label)
window.connect('destroy', Gtk.main_quit)
GLib.timeout_add_seconds(150, lambda: window.destroy())
window.show_all()
Gtk.main()
'''


def run(*command, check=True, env=None):
    return sp.run(command, capture_output=True, text=True, check=check, env=env, timeout=20)


def geometry(window_id):
    values = dict(line.split('=', 1) for line in run('xdotool', 'getwindowgeometry', '--shell', str(window_id)).stdout.splitlines() if '=' in line)
    return tuple(int(values[key]) for key in ('X', 'Y', 'WIDTH', 'HEIGHT'))


def window(named):
    return int(run('xdotool', 'search', '--name', named).stdout.split()[0])


def bright(window_id, rows):
    """Bounding box of light pixels in the top `rows` rows of the window, or None."""
    x, y, width, _ = geometry(window_id)
    image = Image.open(io.BytesIO(sp.check_output(['import', '-window', 'root', 'png:-']))).convert('RGB')
    pixels = image.load()
    lit = [(column, row) for row in range(y, y + rows) for column in range(x, x + width)
           if sum(pixels[column, row]) > 620]
    if not lit:
        return None
    return (min(p[0] for p in lit), min(p[1] for p in lit), max(p[0] for p in lit), max(p[1] for p in lit))


def require(condition, label):
    if not condition:
        raise RuntimeError(label)
    print('PASS:', label, flush=True)


def wait_for(test, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = test()
        if value:
            return value
        time.sleep(0.25)
    return None


def load(name, path):
    """A repo file without an importable name, loaded as a module (as test_relay does)."""
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def main():
    if not os.environ.get('DISPLAY') or os.environ.get('DISPLAY') == ':0':
        raise SystemExit('Run this check through xvfb-run on its private display.')
    with tempfile.TemporaryDirectory(prefix='pill-check-') as temp:
        root = Path(temp)
        (root / 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'probe_main': False, 'session_home': str(root / 'session')}))
        env = dict(os.environ, CHATGPT_ROUTER_HOME=root)
        window_manager = sp.Popen(['openbox'], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        relay_fixtures = []
        wait_for(lambda: 'Name: Openbox' in run('wmctrl', '-m', check=False).stdout, 5)
        # The installed app's window class is "chatgpt (<data directory>).Chatgpt":
        # Chromium puts the data directory into the instance part of WM_CLASS.
        stand_in = sp.Popen(['/usr/bin/python3', '-I', '-c', STAND_IN, 'pill-check stand-in',
                             f'chatgpt ({root}/profiles/one/chromium)', 'Chatgpt'], env=env)
        other = sp.Popen(['/usr/bin/python3', '-I', '-c', STAND_IN, 'pill-check other', 'pill-check', 'Other'], env=env)
        pill, fake_relay = None, None

        def start_relay_fixture():
            # Sleep with a relay-shaped command line so fetch checks the real /proc
            # boundary without launching the relay or opening any network route.
            child = sp.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(150)', str(RELAY), 'run'], env=env)
            relay_fixtures.append(child)
            (root / 'relay.json').write_text(json.dumps({'pid': child.pid}))
            return child

        try:
            target = wait_for(lambda: int(run('xdotool', 'search', '--name', 'pill-check stand-in', check=False).stdout.split()[0]) if run('xdotool', 'search', '--name', 'pill-check stand-in', check=False).stdout.split() else None)
            bystander = wait_for(lambda: int(run('xdotool', 'search', '--name', 'pill-check other', check=False).stdout.split()[0]) if run('xdotool', 'search', '--name', 'pill-check other', check=False).stdout.split() else None)
            require(target and bystander, 'two stand-in windows opened')
            run('xdotool', 'windowactivate', '--sync', str(bystander))
            pill = sp.Popen(['/usr/bin/python3', '-I', str(PILL)], env=env, stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
            time.sleep(4)
            require(bright(target, 80) is None, 'no pill while another window is focused')
            run('xdotool', 'windowactivate', '--sync', str(target))
            def capsule(window_id, rows, right, top):
                """The pill's light box inside the top `rows` rows, where its corner is `right`/`top` from
                the window's: None when nothing is there, False when it is somewhere else."""
                box = bright(window_id, rows)
                if box is None:
                    return None
                x, y, width, _ = geometry(window_id)
                return box if abs((x + width - box[2] - 1) - right) <= 4 and abs((box[1] - y) - top) <= 4 else False

            def placed():
                return capsule(target, 80, MARGIN_RIGHT, OFFSET_TOP)
            box = wait_for(placed)
            require(box is not None, 'pill appears when the router profile window is focused')
            require(box is not False, 'pill sits inside the window header, right of centre and below the title bar')
            require(12 <= box[3] - box[1] <= 40, 'pill is a single capsule')
            center = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
            # It can be dragged to another place inside the window, and stays there.
            right, top = MARGIN_RIGHT + 150, OFFSET_TOP + 30
            moved = (center[0] - 150, center[1] + 30)
            run('xdotool', 'mousemove', str(center[0]), str(center[1]), 'mousedown', '1')
            run('xdotool', 'mousemove', '--sync', str(center[0] - 60), str(center[1] + 10))
            run('xdotool', 'mousemove', '--sync', str(moved[0]), str(moved[1]))
            time.sleep(0.3)
            require(bright(target, 240) is None or bright(target, 240)[3] - bright(target, 240)[1] <= 40,
                    'dragging it does not open the account card')
            run('xdotool', 'mouseup', '1')
            settled = wait_for(lambda: capsule(target, 130, right, top) not in (None, False), 6)
            require(settled, f'the pill can be dragged somewhere else inside the window '
                             f'(light box in the top rows: {bright(target, 130)}, window: {geometry(target)}, '
                             f'expected corner {right}/{top} from the right/top)')
            require(json.loads((root / 'pill.json').read_text()) == {'right': right, 'top': top},
                    'and writes down where it was put')
            time.sleep(1.5)
            require(capsule(target, 130, right, top) not in (None, False), 'and stays there')
            capsule_right = capsule(target, 130, right, top)[2]
            center = moved
            run('xdotool', 'mousemove', str(center[0]), str(center[1]), 'click', '1')
            card = wait_for(lambda: (box := bright(target, 300)) and box[3] - box[1] > 50 and box)
            require(card is not None, 'clicking the pill opens a taller account card')
            require(abs(card[2] - capsule_right) <= 2, 'opening the card preserves the right edge')
            time.sleep(1)  # outside the double-click interval, so this is a fresh click
            run('xdotool', 'mousemove', str(center[0]), str(center[1]), 'click', '1')
            time.sleep(0.8)
            require(bright(target, 240)[3] - bright(target, 240)[1] <= 40, 'clicking again closes the card')
            run('xdotool', 'mousemove', str(center[0]), str(center[1]), 'click', '1')

            def tall_box():
                box = bright(target, 240)
                return box if box is not None and box[3] - box[1] > 50 else None

            reopened = wait_for(tall_box)
            require(reopened is not None, 'the card expands from the pill again')

            run('xdotool', 'windowactivate', '--sync', str(bystander))
            require(wait_for(lambda: bright(target, 80) is None, 5),
                    'the expanded pill hides as one window when focus changes')
            require(wait_for(lambda: bright(target, 80) is None, 5), 'pill hides when focus moves to an unrelated window')
            run('xdotool', 'windowactivate', '--sync', str(target))
            require(wait_for(tall_box, 5), 'the pill returns with its card still open')
            require(pill.poll() is None, 'pill kept running throughout')
            rows = json.loads(run('/usr/bin/python3', '-I', str(ROUTER), 'status', '--json', env=env).stdout)
            require([row['name'] for row in rows] == ['one', 'main'] and rows[0]['state'] == 'signed-out',
                    'launcher reports only the configured profiles and never probes the default one')
            require(not (root / 'profiles' / 'main').exists(), 'default profile directory was never created')

            # With the relay running, the pill belongs to the window of the app started for the
            # session. The second stand-in plays that app; the relay's notes are written by hand.
            # update_watch stays off: this check must not download or test a candidate build.
            (root / 'config.json').write_text(json.dumps({'order': ['one', 'two', 'main'], 'probe_main': False,
                                                           'port': 0, 'update_watch': False, 'session_home': str(root / 'session')}))
            (root / '.session.pid').write_text(f'{other.pid}\n')
            fake_relay = start_relay_fixture()
            require(fake_relay.poll() is None, 'the stand-in for the relay process is running')

            def reading(used, limited=False):
                return {'used_pct': used, 'resets_at': 1797896216, 'plan': 'pro', 'credits': False,
                        'limit_reached': limited, 'updated_at': time.time()}
            state = {'accounts': {'one': reading(40.0)}, 'requests': 1,
                     'last': {'account': 'one', 'status': 101, 'at': time.time()}}

            def noted():
                (root / 'relay-state.json').write_text(json.dumps(state))

            def describe():
                return json.loads(run('/usr/bin/python3', '-I', str(PILL), '--describe', env=env).stdout)

            def what_is_shown():
                return describe()['shown']

            place = json.loads((root / 'pill.json').read_text())

            def capsule_on(window_id):
                return capsule(window_id, 130, place['right'], place['top'])
            noted()
            pill.terminate()
            pill.wait(timeout=5)
            run('xdotool', 'windowactivate', '--sync', str(bystander))
            pill = sp.Popen(['/usr/bin/python3', '-I', str(PILL)], env=env, stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
            require(what_is_shown() == 'one  60%', 'with the relay, the session window names the account serving its requests')
            box = wait_for(lambda: capsule_on(bystander))
            require(box is not None and box is not False,
                    'pill appears on the window of the session app, at the place it was given in the other window')
            state['accounts']['one'] = reading(100.0, limited=True)
            state['accounts']['two'] = reading(0.0)
            noted()
            require(wait_for(lambda: what_is_shown() == 'two  100%', 10), 'when that account runs dry, the next one is named')
            run('xdotool', 'windowactivate', '--sync', str(target))
            require(wait_for(lambda: capsule_on(target) not in (None, False), 5),
                    'a profile window still shows that profile\'s own pill, at the remembered place')
            fake_relay.terminate()
            fake_relay.wait(timeout=5)
            fake_relay = None
            (root / 'relay.json').write_text(json.dumps({'pid': 999999, 'port': 8797}))
            require(wait_for(lambda: what_is_shown() == 'one  (signed-out)', 20), 'without a relay, a profile window asks the launcher as before')
            run('xdotool', 'windowactivate', '--sync', str(bystander))
            require(wait_for(lambda: what_is_shown() is None, 8),
                    'a leftover relay file does not make the pill claim the session window')

            # ---- the account card: one account at a time, its usage, free resets, the next build ----
            # Without the relay the front window is a profile's own; its card is that profile's state.
            run('xdotool', 'windowactivate', '--sync', str(target))
            require(describe()['card'] == ['CODEX ACCOUNTS', 'One', 'PLAN USAGE', 'Weekly limit   not seen yet',
                                           'No reset time yet', 'FREE RESETS',
                                           'Weekly limit · 0 left   No free reset available'],
                    'without the relay the profile card shows unread usage and no route')

            # The relay comes back with notes that give "one" two free resets and put a next
            # app build on offer. The pill is restarted so it sees the relay again, and its
            # open card is captured once; the card's inner behaviour is then driven in this
            # process, with the pill's ask_worker answering through tests/fake-worker.py.
            def fresh(used, credits=0):
                return {'used_pct': used, 'resets_at': int(time.time()) + 3 * 3600, 'plan': 'pro',
                        'credits': False, 'limit_reached': False, 'reset_credits': credits,
                        'updated_at': time.time()}
            state = {'accounts': {'one': fresh(40.0, 2), 'two': fresh(0.0)}, 'requests': 1,
                     'last': {'account': 'one', 'status': 101, 'at': time.time()},
                     'app_update': {'offered': '26.1215.40051', 'ok': True, 'why': '', 'at': time.time()}}
            noted()
            fake_relay = start_relay_fixture()
            pill.terminate()
            pill.wait(timeout=5)
            run('xdotool', 'windowactivate', '--sync', str(bystander))
            pill = sp.Popen(['/usr/bin/python3', '-I', str(PILL)], env=env, stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
            require(wait_for(lambda: capsule_on(bystander) not in (None, False), 20),
                    'the pill claims the session window again once the relay is back')
            report = describe()
            require(set(report) == {'shown', 'relayed', 'card', 'accounts'} and
                    all(set(row) == {'name', 'state', 'used_pct', 'limit_reached'} for row in report['accounts']),
                    '--describe preserves its top-level and account JSON keys')
            require(report['card'][:4] == ['CODEX ACCOUNTS', 'One', 'PLAN USAGE', 'Weekly limit   40% used']
                    and report['card'][4].startswith('Resets ')
                    and report['card'][5:] == ['FREE RESETS', 'Weekly limit · 2 left   Reset for free',
                                               'Codex → One', 'next app build 26.1215.40051: ok for routing'],
                    '--describe prints the session card usage, resets, route and next build')
            center = ((capsule_on(bystander)[0] + capsule_on(bystander)[2]) // 2,
                      (capsule_on(bystander)[1] + capsule_on(bystander)[3]) // 2)
            run('xdotool', 'mousemove', str(center[0]), str(center[1]), 'click', '1')
            card_box = wait_for(lambda: (b := bright(bystander, 320)) and b[3] - b[1] > 50 and b)
            image = Image.open(io.BytesIO(sp.check_output(['import', '-window', 'root', 'png:-']))).convert('RGB')
            crop = image.crop((max(0, card_box[0] - 10), max(0, card_box[1] - 10),
                               min(image.width, card_box[2] + 10), min(image.height, card_box[3] + 10)))
            light = sum(1 for pixel in crop.getdata() if sum(pixel) > 620)
            require(light > 20000, 'the capsule expands into a white account card')
            run('xdotool', 'mousemove', str(center[0]), str(center[1]), 'click', '1')
            time.sleep(0.8)
            pill.terminate()
            pill.wait(timeout=5)
            pill = None

            # In this process: the pill's own code, with ask_worker under the stand-in.
            # The pill binds the state root at import, so this process needs the variable too.
            os.environ['CHATGPT_ROUTER_HOME'] = str(root)
            module = load('quota_pill_under_check', PILL)
            relay_module = load('codex_relay_under_check', RELAY)
            relay_module.CODEX = FAKE  # ask_worker then starts the stand-in worker, never the app's own
            os.environ['CHATGPT_ROUTER_TEST_WORKER'] = 'credit'
            os.environ['CHATGPT_ROUTER_TEST_CONSUME_PARAMS'] = str(root / 'consume-params.json')
            os.environ['CHATGPT_ROUTER_TEST_CONSUME_OUTCOME'] = 'reset'
            module.ask_worker = relay_module.ask_worker
            Gtk, GLib = module.Gtk, module.GLib

            def pump(seconds):
                """Let GTK draw and the pill's idle callbacks run, without a main loop."""
                end = time.monotonic() + seconds
                context = GLib.MainContext.default()
                while time.monotonic() < end:
                    while context.pending():
                        context.iteration(False)
                    time.sleep(0.02)

            credit_reply = relay_module.ask_worker(str(root / 'profiles' / 'one' / 'codex'),
                                                   'account/rateLimits/read', {})
            require((((credit_reply or {}).get('result') or {}).get('rateLimitResetCredits') or {}
                     ).get('availableCount') == 1,
                    'the stand-in worker offers one free reset in its allowance reply')
            view = module.fetch()
            require([row['reset_credits'] for row in view['profiles']] == [2, 0, 0],
                    "the relay's notes carry each account's free resets to the card")

            pill_here = module.Pill(demo=False)
            pill_here.rows, pill_here.last, pill_here.relayed = view['profiles'], view['last'], True
            pill_here.app_update = view['app_update']
            pill_here.tick()
            pump(0.4)
            require(wait_for(lambda: bright(bystander, 80) is not None, 5) is not None,
                    'the in-process pill shows on the session window')
            pill_here.toggle()
            pump(0.4)
            require(pill_here.card is not None and pill_here.card.get_toplevel() is pill_here
                    and pill_here.card_name == 'one',
                    'the card opens on the account the pill is naming')
            require(pill_here.reset_button is not None
                    and pill_here.reset_button.get_label() == 'Reset for free',
                    'an account with free resets carries a Reset for free button')
            def find(container, kind, label=None):
                matches = []

                def walk(widget):
                    if isinstance(widget, kind) and (label is None or widget.get_label() == label):
                        matches.append(widget)
                    if isinstance(widget, Gtk.Container):
                        for child in widget.get_children():
                            walk(child)

                walk(container)
                return matches

            def card_texts(pill=pill_here):
                return [label.get_label() for label in find(pill.card, Gtk.Label)] if pill.card is not None else []

            def segment(pill, label):
                find(pill.card, Gtk.RadioButton, label)[0].set_active(True)
                pump(0.1)

            require('CODEX ACCOUNTS' in card_texts() and 'PLAN USAGE' in card_texts()
                    and 'Weekly limit' in card_texts() and '40% used' in card_texts()
                    and pill_here.head.get_toplevel() is pill_here,
                    'the card is inside the one pill window and shows the reference layout')
            segments = find(pill_here.card, Gtk.RadioButton)
            require([(b.get_label(), b.get_active()) for b in segments] ==
                    [('One', True), ('Two', False), ('Main', False)],
                    'the checked segments follow the router order and mark the visible account')
            segment(pill_here, 'Two')
            require(pill_here.card_name == 'two' and '0% used' in card_texts() and pill_here.reset_button is None,
                    'selecting Two directly shows its usage and no reset button')
            segment(pill_here, 'Main')
            require(pill_here.card_name == 'main' and 'not seen yet' in card_texts(),
                    'selecting Main directly shows its own reading')
            segment(pill_here, 'One')

            consume_file = root / 'consume-params.json'
            pill_here.reset_button.emit('clicked')
            require('Use 1 reset?' in card_texts() and pill_here.confirm_button.get_label() == 'Reset for free',
                    'one click opens a confirm row with an explicit question and action')
            require(not consume_file.exists(), 'no reset is asked for before the confirming click')
            pill_here.confirm_button.emit('clicked')
            require(pill_here.pending_reset and not pill_here.working and not consume_file.exists(),
                    'a second click within 400 ms confirms nothing')
            find(pill_here.card, Gtk.Button, 'Cancel')[0].emit('clicked')
            require(not pill_here.pending_reset and pill_here.confirm_button is None and not consume_file.exists(),
                    'Cancel restores the reset offer without asking a worker')

            original_rows = pill_here.rows
            for changed_rows, label in (
                ([{**row, 'reset_credits': 1} for row in original_rows if row['name'] == 'two'],
                 'a stale confirmation never sends a reset to a replacement account'),
                ([{**row, 'reset_credits': 0} if row['name'] == 'one' else row for row in original_rows],
                 'a stale confirmation never sends a reset after the offer disappears'),
            ):
                pill_here.reset_button.emit('clicked')
                stale_confirm = pill_here.confirm_button
                # The background refresh replaced the rows before GTK rebuilt the card.
                pill_here.rows = changed_rows
                pill_here.reset_asked_at = time.monotonic() - 0.5
                stale_confirm.emit('clicked')
                aborted = not pill_here.working and pill_here.pending_reset is None
                pump(0.1)
                require(aborted and not consume_file.exists(), label)
                pill_here.rows = original_rows
                pill_here.card_name = 'one'
                pill_here.build_card()

            pill_here.reset_button.emit('clicked')
            time.sleep(0.5)  # past the double-click interval
            pill_here.confirm_button.emit('clicked')
            require(pill_here.reset_button.get_label() == 'Working…', 'while the reset runs the button says so')

            def settled(line, seconds=20):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    pump(0.1)
                    if pill_here.reset_notice and pill_here.reset_notice[1] == line:
                        return True
                return False

            def spend(line, seconds=20):
                """Two clicks on the reset button, then wait for the card's outcome line."""
                pill_here.reset_button.emit('clicked')
                time.sleep(0.5)  # past the double-click interval: the second click confirms
                pill_here.confirm_button.emit('clicked')
                return settled(line, seconds)

            def confirmed(seconds=10):
                """Two clicks that confirm one reset; True once it is over, judged by the
                button coming back up rather than by the outcome line (which repeats)."""
                pill_here.reset_button.emit('clicked')
                time.sleep(0.5)
                pill_here.confirm_button.emit('clicked')
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    pump(0.1)
                    if not pill_here.working:
                        return True
                return False

            require(settled('Free reset used. The allowance is read again in a few minutes.'),
                    'a reset answer becomes one line on the card')
            sent = json.loads(consume_file.read_text())
            try:
                key = uuid.UUID(sent['idempotencyKey'])
            except (KeyError, TypeError, ValueError):
                key = None
            require(sent.get('creditId') is None and key is not None,
                    'the consume asks for no particular credit and carries a fresh UUID as its idempotency key')
            require(spend('Free reset used. The allowance is read again in a few minutes.'),
                    'a second reset is asked for the same way')
            require(json.loads(consume_file.read_text())['idempotencyKey'] != sent['idempotencyKey'],
                    'each confirmed reset carries its own idempotency key')
            for outcome, line in (('nothingToReset', 'Nothing to reset right now.'),
                                  ('noCredit', 'No free reset available.'),
                                  ('alreadyRedeemed', 'That reset was already used.')):
                os.environ['CHATGPT_ROUTER_TEST_CONSUME_OUTCOME'] = outcome
                require(spend(line), f'outcome "{outcome}" becomes the line "{line}"')
            sent_keys = []
            module.ask_worker = lambda home, method, params, seconds=30: \
                sent_keys.append(params['idempotencyKey']) or None
            require(spend("The reset could not be started. Try again, or use the app's own Settings."),
                    'a worker that cannot be started or does not answer leaves the reset undone and the card says so')
            require(confirmed() and len(sent_keys) == 2 and sent_keys[1] == sent_keys[0],
                    'a confirm while no outcome has come back reuses the same idempotency key, '
                    'so a retry cannot spend a second free reset')
            os.environ['CHATGPT_ROUTER_TEST_CONSUME_OUTCOME'] = 'reset'
            module.ask_worker = relay_module.ask_worker
            require(spend('Free reset used. The allowance is read again in a few minutes.'),
                    'after an unanswered start the button works again')
            before = json.loads(consume_file.read_text())['idempotencyKey']
            require(before == sent_keys[0] and confirmed()
                    and json.loads(consume_file.read_text())['idempotencyKey'] != before,
                    'once an outcome has said what happened, the next confirm takes a fresh idempotency key')
            require('Free reset used. The allowance is read again in a few minutes.' in card_texts(),
                    'the card shows its outcome line under the free resets')

            # The card is closed while a reset is still under way, then opened again.
            module.ask_worker = lambda home, method, params, seconds=30: (time.sleep(1.5) or None)
            pill_here.reset_button.emit('clicked')
            time.sleep(0.5)
            pill_here.confirm_button.emit('clicked')
            pump(0.1)
            pill_here.toggle()  # closed while the reset runs
            require(settled("The reset could not be started. Try again, or use the app's own Settings.")
                    and pill_here.card is None and not pill_here.working,
                    'the outcome of a reset that outlived its card is kept all the same')
            pill_here.toggle()  # opened again
            pump(0.2)
            require(any('could not be started' in text for text in card_texts())
                    and pill_here.reset_button is not None
                    and pill_here.reset_button.get_label() == 'Reset for free',
                    'a card opened again shows the outcome line of the reset that ran while it was closed')
            module.ask_worker = relay_module.ask_worker

            # The relay's notes change while the card is open.
            state['accounts']['one'] = fresh(70.0, 2)
            noted()
            view = module.fetch()
            pill_here.rows, pill_here.last, pill_here.relayed = view['profiles'], view['last'], view['relayed']
            pill_here.app_update = view.get('app_update')
            pill_here.tick()
            pump(0.3)
            describe_card = json.loads(run('/usr/bin/python3', '-I', str(PILL), '--describe', env=env).stdout)['card']
            require('Weekly limit   70% used' in describe_card
                    and '70% used' in card_texts()
                    and pill_here.left.get_text() == '30% left'
                    and pill_here.card_name == 'one'
                    and any('could not be started' in text for text in card_texts()),
                    "an open card takes in the relay's new notes without a click, "
                    'keeping its account and its outcome line')

            # A reset just over three minutes away, with room for check overhead.
            state['accounts']['one']['resets_at'] = int(time.time()) + 210
            noted()
            pill_here.rows = module.fetch()['profiles']
            pill_here.tick()
            pump(0.3)
            require(any(text.startswith('Resets ') and ('(in 3m)' in text or '(in 2m)' in text)
                        for text in card_texts()),
                    'a reset within the hour keeps the reference wording and minute count')

            # With every other account dry, the session's own account is the one serving.
            state['accounts']['one'] = fresh(100.0, 2)
            state['accounts']['one']['limit_reached'] = True
            state['accounts']['two'] = fresh(100.0)
            state['accounts']['two']['limit_reached'] = True
            state['accounts']['main'] = fresh(10.0, 1)
            state['last']['account'] = 'main'
            noted()
            view = module.fetch()
            pill_here.rows, pill_here.last = view['profiles'], view['last']
            pill_here.tick()
            pump(0.2)
            segment(pill_here, 'Main')
            require(pill_here.card_name == 'main' and 'Codex → Main' in card_texts(),
                    "the route note names Main when requests pass through on the session's sign-in")

            # A session_home that is not text: no home to ask, so no reset is started.
            (root / 'config.json').write_text(json.dumps({'order': ['one', 'two', 'main'], 'probe_main': False,
                                                           'port': 0, 'update_watch': False, 'session_home': 42}))
            require(pill_here.reset_button is not None and module.codex_home_for('main') is None
                    and module.codex_home_for('one') == str(root / 'profiles' / 'one' / 'codex'),
                    "a session_home that is not text names no home to ask, and a profile's own home is unaffected")
            consume_file.unlink()
            pill_here.reset_button.emit('clicked')
            time.sleep(0.5)
            pill_here.confirm_button.emit('clicked')
            require(settled("The reset could not be started. Try again, or use the app's own Settings.")
                    and not consume_file.exists(),
                    "a reset on the session's own account with no usable home says so on the card, "
                    'and no reset is asked of any worker')
            # The config goes back to a readable one: a session_home of 42 would make the
            # relay's own stop command die on its config read before it stopped anything.
            (root / 'config.json').write_text(json.dumps({'order': ['one', 'two', 'main'], 'probe_main': False,
                                                           'port': 0, 'update_watch': False, 'session_home': str(root / 'session')}))
            require(module.router_row({'reset_credits': 3})['reset_credits'] == 3
                    and module.router_row({'reset_count': 2})['reset_credits'] == 2
                    and module.router_row({})['reset_credits'] == 0,
                    'the router\'s free-reset count reaches the card under either of its two names')

            # Real state projection through fetch; no secondary allowance is invented by demo or aggregate state.
            (root / 'config.json').write_text(json.dumps({'order': ['one', 'two', 'main'], 'probe_main': False,
                    'port': 0, 'update_watch': False, 'session_home': str(root / 'session'),
                    'caps': {'one': 95}, 'pill_scale': 1.25}))
            state['accounts']['one']['windows'] = [
                {'minutes': 300, 'used_pct': 92, 'resets_at': int(time.time()) + 3600},
                {'minutes': 10080, 'used_pct': 78, 'resets_at': int(time.time()) + 86400}]
            state['accounts']['one']['used_pct'] = 92
            state['accounts']['one']['limit_reached'] = False
            state['last']['account'] = 'one'
            noted()
            next_view = module.fetch()
            pill_here.rows, pill_here.last = next_view['profiles'], next_view['last']
            pill_here.tick()
            segment(pill_here, 'One')
            displayed = card_texts()
            require({'Weekly limit', '78% used', '5-hour limit', '92% used', 'Weekly limit · 2 left',
                     '5-hour limit · 0 left'} <= set(displayed)
                    and any('the router moves on at 95% used' in line for line in displayed)
                    and len(find(pill_here.card, Gtk.Button, 'Reset for free')) == 1,
                    'two known windows render independently without duplicating the account-wide reset offer')
            require(pill_here.ring.used == 0.92 and pill_here.left.get_text() == '3% left',
                    'the capsule ring and remaining text use the binding reading and cap')
            require(module.scale_of({}) == 1 and module.scale_of({'pill_scale': 0.1}) == 0.5
                    and module.scale_of({'pill_scale': 8}) == 4 and module.Pill().ring.get_size_request().width == 20,
                    'pill_scale defaults to one, clamps at both ends, and scales the GTK ring')

            pill_here.hide()

            out = os.environ.get('PILL_CHECK_OUTPUT')
            if out:
                output = Path(out)
                output.mkdir(parents=True, exist_ok=True)
                (root / 'config.json').write_text(json.dumps({'pill_scale': 1}))
                demo = module.Pill(demo=True)
                demo.tick()
                pump(0.3)

                def screenshot(state):
                    x, y = demo.get_position()
                    width, height = demo.get_size()
                    rectangle = f'{width + 12}x{height + 12}+{x - 6}+{y - 6}'
                    root_png = sp.check_output(['import', '-window', 'root', 'png:-'])
                    sp.run(['convert', 'png:-', '-crop', rectangle, '+repage', str(output / f'{state}.png')],
                           input=root_png, check=True, timeout=10)

                run('xdotool', 'mousemove', '0', '0')
                screenshot('collapsed')
                demo.toggle()
                pump(0.3)
                screenshot('card-one')
                segment(demo, 'Two')
                screenshot('card-two')
                demo.destroy()
        finally:
            children = (pill, stand_in, other, window_manager, *relay_fixtures)
            for process in children:
                if process is not None and process.poll() is None:
                    process.terminate()
            for process in children:
                if process is not None:
                    try:
                        process.wait(timeout=5)
                    except sp.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
        require(relay_fixtures and all(process.poll() is not None for process in relay_fixtures),
                'no relay fixture of this check is left running behind it')


if __name__ == '__main__':
    main()
