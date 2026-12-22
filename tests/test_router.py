"""Behavior checks for the launcher's decisions; no app, account or network is used.

The worker replies here follow the recorded shapes of the installed app's own worker,
written inline in these checks and in tests/fake-worker.py.
"""
import base64
import contextlib
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / 'chatgpt-router'
FAKE_WORKER = HERE / 'fake-worker.py'
loader = importlib.machinery.SourceFileLoader('chatgpt_router', str(SOURCE))
spec = importlib.util.spec_from_loader('chatgpt_router', loader)
router = importlib.util.module_from_spec(spec)
loader.exec_module(router)

EMPTY = {'state': 'not probed', 'plan': None, 'used_pct': None, 'resets_at': None, 'reason': None}


def entry(state='ok', used=40):
    return {'state': state, 'plan': 'pro' if state == 'ok' else None,
            'used_pct': used if state == 'ok' else None, 'resets_at': None, 'reason': None}


PART_DIRS = {'CODEX_HOME': 'codex', 'XDG_CONFIG_HOME': 'config', 'XDG_DATA_HOME': 'data',
             'XDG_CACHE_HOME': 'cache', 'XDG_STATE_HOME': 'state'}


def fake_workers_alive():
    found = 0
    for path in Path('/proc').glob('[0-9]*'):
        try:
            found += b'fake-worker.py\x00app-server' in (path / 'cmdline').read_bytes()
        except OSError:
            pass
    return found


class IsolatedHome(unittest.TestCase):
    """Each test gets its own empty router root and restores the environment afterwards."""

    def setUp(self):
        saved = os.environ.get('CHATGPT_ROUTER_HOME')
        self.home = tempfile.mkdtemp(prefix='chatgpt-router-test-')
        os.environ['CHATGPT_ROUTER_HOME'] = self.home
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        if saved is None:
            self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_HOME', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'CHATGPT_ROUTER_HOME', saved)

    def make_profile(self, name):
        Path(self.home, 'profiles', name, 'codex').mkdir(parents=True)


class Selection(unittest.TestCase):
    def test_first_available_in_order(self):
        self.assertEqual(router.select(['one', 'two'], {'one': entry(used=10), 'two': entry(used=90)}, 5), 'one')

    def test_skips_exhausted_signed_out_and_erroring_profiles(self):
        results = {'one': entry(used=97), 'two': entry('signed-out'), 'three': entry('error'), 'four': entry(used=60)}
        self.assertEqual(router.select(['one', 'two', 'three', 'four'], results, 5), 'four')

    def test_main_is_never_selected_even_with_allowance(self):
        self.assertIsNone(router.select(['main'], {'main': entry(used=0)}, 5))

    def test_exactly_at_minimum_counts_as_available(self):
        self.assertEqual(router.select(['one'], {'one': entry(used=95)}, 5), 'one')
        self.assertIsNone(router.select(['one'], {'one': entry(used=95)}, 6))

    def test_nothing_available(self):
        self.assertIsNone(router.select(['one', 'two'], {'one': entry(used=100), 'two': entry(used=99)}, 5))


class Replies(unittest.TestCase):
    def test_reads_primary_allowance(self):
        reply = {'id': 1, 'result': {'accountId': 'abc', 'rateLimits': {
            'planType': 'pro', 'primary': {'usedPercent': 40, 'resetsAt': 1797896216}}}}
        result = router.classify(reply)
        self.assertEqual((result['state'], result['used_pct'], result['resets_at']), ('ok', 40, 1797896216))
        self.assertNotIn('abc', repr(result))

    def test_recorded_not_signed_in_error(self):
        result = router.classify({'id': 1, 'error': {'code': -32600,
                                                     'message': 'codex account authentication required to read rate limits'}})
        self.assertEqual(result['state'], 'signed-out')

    def test_another_worker_error_is_not_mistaken_for_signed_out(self):
        result = router.classify({'id': 1, 'error': {'code': -32000, 'message': 'server shutting down'}})
        self.assertEqual((result['state'], result['reason']), ('error', 'worker error -32000'))
        self.assertNotIn('shutting down', result['reason'])

    def test_reply_without_allowance_is_signed_out(self):
        for reply in ({'id': 1, 'result': {'rateLimits': None}}, {'id': 1, 'result': {}},
                     {'id': 1, 'result': {'rateLimits': {'primary': None}}}):
            self.assertEqual(router.classify(reply)['state'], 'signed-out', reply)


class Probe(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.make_profile('one')
        self.saved = router.read_limits
        self.addCleanup(setattr, router, 'read_limits', self.saved)

    def test_probe_reports_the_ranked_fields(self):
        router.read_limits = lambda env: {'id': 1, 'result': {'rateLimits': {
            'planType': 'pro', 'primary': {'usedPercent': 40, 'resetsAt': 1797896216}}}}
        self.assertEqual(router.probe('one')['state'], 'ok')

    def test_profile_without_a_sign_in_is_reported_without_starting_a_worker(self):
        router.read_limits = lambda env: self.fail('the worker must not start for an empty profile')
        result = router.probe('empty')
        self.assertEqual((result['state'], result['reason']), ('signed-out', 'no sign-in in this profile'))

    def test_probe_receives_this_profiles_paths(self):
        seen = {}
        router.read_limits = lambda env: seen.setdefault('env', env) and {'id': 1, 'error': {'code': -1}}
        router.probe('one')
        self.assertEqual(seen['env']['CODEX_HOME'], str(Path(self.home, 'profiles', 'one', 'codex')))


class WorkerStream(IsolatedHome):
    """The real feed, read and stop path, against a local stand-in worker."""

    def setUp(self):
        super().setUp()
        self.make_profile('one')
        for name, value in (('WORKER', str(FAKE_WORKER)), ('PROBE_SECONDS', router.PROBE_SECONDS)):
            self.addCleanup(setattr, router, name, getattr(router, name))
        router.WORKER = str(FAKE_WORKER)
        self.addCleanup(os.environ.pop, 'CHATGPT_ROUTER_TEST_WORKER', None)

    def mode(self, value):
        os.environ['CHATGPT_ROUTER_TEST_WORKER'] = value

    def test_reads_the_recorded_reply_through_a_real_stream(self):
        self.mode('ok')
        result = router.probe('one')
        self.assertEqual((result['state'], result['plan'], result['used_pct'], result['resets_at']),
                         ('ok', 'pro', 40, 1797896216))

    def test_recorded_signed_out_error_over_the_stream(self):
        self.mode('signed-out')
        self.assertEqual(router.probe('one')['state'], 'signed-out')

    def test_ignores_a_worker_request_that_reuses_the_reply_id(self):
        self.mode('request-first')
        self.assertEqual(router.probe('one')['state'], 'ok')

    def test_gives_up_when_the_worker_never_answers(self):
        self.mode('stall')
        router.PROBE_SECONDS = 0.5
        started = time.monotonic()
        result = router.probe('one')
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual((result['state'], result['reason']), ('error', 'no reply'))

    def test_stops_the_worker_afterwards(self):
        self.assertEqual(fake_workers_alive(), 0)
        for behavior in ('ok', 'stall'):
            self.mode(behavior)
            router.PROBE_SECONDS = 0.5
            router.probe('one')
        time.sleep(0.3)
        self.assertEqual(fake_workers_alive(), 0)


class Ranking(IsolatedHome):
    def test_main_is_probed_only_when_enabled(self):
        calls = []
        self.addCleanup(setattr, router, 'probe', router.probe)
        router.probe = lambda name: calls.append(name) or entry(used=0)
        order = {'order': ['one', 'main'], 'probe_main': False}
        router.probe_all(order)
        self.assertEqual(calls, ['one'])
        router.probe_all({**order, 'probe_main': True})
        self.assertEqual(calls, ['one', 'one', 'main'])


class Opening(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.make_profile('one')
        Path(self.home, 'profiles', 'one', '.router.pid').write_text('111\n')
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'probe_main': False}))
        self.calls = []
        self.out = io.StringIO()
        for name in ('probe_all', 'launch', 'focus', 'is_running', 'windows'):
            self.addCleanup(setattr, router, name, getattr(router, name))

    def run_open(self, results, *argv, running=False, found=(), focused=False, exit_code=None):
        class Child:
            pid = 4242

            def wait(self, timeout=None):
                if exit_code is None:
                    raise subprocess.TimeoutExpired('app', timeout)
                return exit_code
        router.probe_all = lambda config: results
        router.launch = lambda name, extra: self.calls.append('launch') or Child()
        router.focus = lambda name: self.calls.append('focus') or focused
        router.is_running = lambda name: running
        router.windows = lambda name: list(found)
        with contextlib.redirect_stdout(self.out):
            code = router.main(['open', *argv])
        return code, self.out.getvalue()

    def test_dry_run_reports_without_focusing_or_launching(self):
        code, text = self.run_open({'one': entry()}, '--dry-run', running=True, found=['0x1'], focused=True)
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('Would open "one"', text)

    def test_refuses_to_open_the_default_profile(self):
        code, _ = self.run_open({'one': entry(), 'main': entry()}, '--profile', 'main')
        self.assertEqual((code, self.calls), (2, []))

    def test_focuses_an_existing_window_instead_of_starting_another(self):
        code, text = self.run_open({'one': entry()}, found=['0x1'], focused=True)
        self.assertEqual((code, self.calls), (0, ['focus']))
        self.assertIn('Focused', text)

    def test_starts_the_app_when_no_window_can_be_focused(self):
        code, text = self.run_open({'one': entry()}, found=['0x1'], focused=False)
        self.assertEqual((code, self.calls), (0, ['focus', 'launch']))
        self.assertIn('Opened', text)

    def test_brings_back_the_window_of_a_running_app_and_keeps_its_recorded_process(self):
        code, text = self.run_open({'one': entry()}, running=True, exit_code=0)
        self.assertEqual((code, self.calls), (0, ['focus', 'launch']))
        self.assertIn('Brought back', text)
        self.assertEqual(Path(self.home, 'profiles', 'one', '.router.pid').read_text(), '111\n')

    def test_a_started_process_that_stays_alive_is_reported_as_opened(self):
        code, text = self.run_open({'one': entry()}, running=True)
        self.assertEqual((code, self.calls, 'Brought back' in text), (0, ['focus', 'launch'], False))
        self.assertIn('Opened', text)

    def test_the_app_exiting_at_once_is_reported_not_opened(self):
        code, text = self.run_open({'one': entry()}, running=False, exit_code=0)
        self.assertEqual((code, self.calls), (1, ['focus', 'launch']))
        self.assertEqual(text.splitlines()[-1], 'The app for "one" exited at once and no window appeared.')
        self.assertNotIn('Opened', text)

    def test_reports_when_no_profile_has_allowance(self):
        code, text = self.run_open({'one': entry(used=100), 'main': entry()})
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn('No profile with allowance', text)

    def test_unreadable_config_stops_before_any_probe(self):
        Path(self.home, 'config.json').write_text('{not json')
        router.probe_all = lambda config: self.fail('nothing may be probed with a broken config')
        with contextlib.redirect_stdout(self.out), self.assertRaises(SystemExit):
            router.main(['status'])
        self.assertEqual(self.calls, [])


class Profiles(IsolatedHome):
    PATHS = ('CODEX_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME')

    def test_default_profile_keeps_the_inherited_environment(self):
        self.assertEqual(router.profile_env('main'), dict(os.environ))

    def test_router_profile_overrides_only_its_own_paths(self):
        env = router.profile_env('one')
        self.assertEqual({k: v for k, v in env.items() if k not in self.PATHS},
                         {k: v for k, v in os.environ.items() if k not in self.PATHS})
        self.assertEqual(tuple(env[k] for k in self.PATHS),
                         tuple(str(Path(self.home, 'profiles', 'one', PART_DIRS[p])) for p in self.PATHS))

    def run_launch(self):
        """Run the real launch against a harmless stand-in command and keep what it started."""
        self.command = self.options = None
        real = subprocess.Popen
        test = self

        class Fake(real):
            def __init__(fake, command, **options):
                test.command, test.options = command, options
                real.__init__(fake, ['sleep', '0'])
        self.addCleanup(setattr, subprocess, 'Popen', real)
        subprocess.Popen = Fake
        return router.launch('one', ['--lab-only-flag'])

    def test_every_profile_path_is_created_before_launch(self):
        child = self.run_launch()
        self.assertEqual(sorted(p.name for p in Path(self.home, 'profiles', 'one').iterdir() if p.is_dir()),
                         sorted(router.PARTS))
        self.assertEqual(Path(self.home, 'profiles', 'one', '.router.pid').read_text(), f'{child.pid}\n')

    def test_launch_targets_only_this_profile_and_leaves_the_rest_of_the_environment(self):
        self.run_launch()
        self.assertEqual(self.command[0], router.APP)
        self.assertIn(f'--user-data-dir={self.home}/profiles/one/chromium', self.command)
        self.assertEqual(self.command[-1], f'--user-data-dir={self.home}/profiles/one/chromium',
                         "the profile's own data directory comes after extra_args, so it always wins")
        self.assertEqual(self.options['env']['HOME'], os.environ['HOME'])
        self.assertTrue(self.options['start_new_session'])
        self.assertEqual({k for k, v in self.options['env'].items() if v != os.environ.get(k)},
                         {'CODEX_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME'})


class Windows(IsolatedHome):
    def test_router_window_class_names_its_own_data_directory(self):
        self.assertEqual(router.window_class('one'), f'chatgpt ({self.home}/profiles/one/chromium).Chatgpt')

    # Recorded shape of `wmctrl -lpx`: id, desktop, pid, a WM class that contains a space, machine, title.
    LISTING = ('0x00400003  0 308    chatgpt (/home/lab/chromium).Chatgpt  acd4e7d5c42c ChatGPT\n'
               '0x00400004  0 900    chatgpt (/tmp/router-test/profiles/one/chromium).Chatgpt  acd4e7d5c42c ChatGPT\n'
               '0x00400005  0 950    chatgpt (/tmp/router-test/profiles/one-two/chromium).Chatgpt  acd4e7d5c42c ChatGPT\n'
               '0x00400006  0 60     chatgpt (/tmp/router-test/profiles/xone/chromium).Chatgpt  acd4e7d5c42c ChatGPT\n'
               '0x00400008  0 61     openbox  lab  Openbox\n'
               '0x00400007 -1 901    chatgpt (/tmp/router-test/profiles/one/chromium).Chatgpt  acd4e7d5c42c ChatGPT  two words\n'
               '0x00400009  0 902    terminal  lab  chatgpt (/tmp/router-test/profiles/one/chromium).Chatgpt\n')

    def test_finds_only_the_windows_of_that_exact_profile(self):
        target = 'chatgpt (/tmp/router-test/profiles/one/chromium).Chatgpt'
        self.assertEqual(router.window_ids(self.LISTING, target), ['0x00400004', '0x00400007'])

    def test_default_profile_window_is_matched_from_the_listing(self):
        self.assertEqual(router.window_ids(self.LISTING, 'chatgpt (/home/lab/chromium).Chatgpt'), ['0x00400003'])

    def test_default_profile_has_no_router_window(self):
        self.assertIsNone(router.window_class('main'))
        self.assertEqual(router.windows('main'), [])


class SessionLaunch(IsolatedHome):
    """Starting the session app the one way that works: key pinned, worker routed."""

    def setUp(self):
        super().setUp()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'probe_main': False}))
        self.calls, self.out = [], io.StringIO()
        self.real_start_relay = router.start_relay
        for name in ('relay', 'relay_pin', 'chatgpt_windows', 'launch', 'update_guard', 'start_relay', 'start_pill'):
            self.addCleanup(setattr, router, name, getattr(router, name))
        router.start_relay = lambda: ('codex-relay did not start (it was not run in this test)', '')
        router.start_pill = lambda env: (4321, None)

    def start(self, *argv, running=True, windows=(), guard=None, relay=None, app_missing=False):
        router.relay = relay or (lambda: {'port': 8797} if running else None)
        router.relay_pin = lambda: 'PIN'
        router.chatgpt_windows = lambda: list(windows)
        router.update_guard = guard or (lambda config, quiet=False: None)  # the build check has its own tests

        class Child:
            pid = 4242
        router.launch = lambda name, extra: self.calls.append(('profile-launch', name)) or Child()
        real_popen = subprocess.Popen
        launched = self.calls

        class Fake(real_popen):
            def __init__(fake, command, **options):
                if app_missing:
                    raise FileNotFoundError(2, 'No such file or directory', command[0])
                launched.append(('command', command, options.get('env', {})))
                real_popen.__init__(fake, ['sleep', '0'])
                fake.wait(timeout=5)  # reap the stand-in at once; it exits immediately
        self.addCleanup(setattr, subprocess, 'Popen', real_popen)
        subprocess.Popen = Fake
        with contextlib.redirect_stdout(self.out):
            code = router.main(['session', *argv])
        return code, self.out.getvalue()

    def test_a_relay_that_cannot_be_started_gets_the_app_started_unrouted(self):
        os.environ['CODEX_WORKER_ROUTE'] = '1'  # left in the caller's environment
        self.addCleanup(os.environ.pop, 'CODEX_WORKER_ROUTE', None)
        code, text = self.start(running=False)
        self.assertEqual(code, 3)
        self.assertIn('Started the app without routing, because codex-relay did not start', text)
        self.assertIn('codex-relay start', text)
        command, environment = self.calls[0][1], self.calls[0][2]
        self.assertEqual(command[0], router.APP)
        self.assertNotIn('CODEX_CLI_PATH', environment, 'the real worker, started by the app as usual')
        self.assertNotIn('CODEX_WORKER_ROUTE', environment, 'nothing says the key is pinned')
        self.assertNotIn('--ignore-certificate-errors-spki-list', ' '.join(command), 'no relay key pinned')

    def test_session_starts_the_relay_when_it_is_not_running(self):
        seen = []

        def by_call():
            seen.append('asked')
            return {'port': 8797} if len(seen) > 1 else None
        router.start_relay = lambda: seen.append('started') or (None, 'codex-relay is listening on 127.0.0.1:8797')
        code, text = self.start(relay=by_call)
        self.assertEqual(code, 0)
        self.assertEqual(seen, ['asked', 'started', 'asked'], 'looked, started it, looked again')
        self.assertIn('codex-relay is listening on 127.0.0.1:8797', text)
        command, environment = self.calls[0][1], self.calls[0][2]
        self.assertIn('--ignore-certificate-errors-spki-list=PIN', ' '.join(command))
        self.assertEqual(environment['CODEX_CLI_PATH'], router.WRAPPER)

    def test_start_relay_runs_the_sibling_relay_and_waits_for_it(self):
        seen = []

        class Done:
            stdout, stderr, returncode = 'codex-relay is listening on 127.0.0.1:8797\n', '', 0
        real_run = subprocess.run
        router.start_relay = self.real_start_relay

        def fake_run(command, **options):
            seen.append(command)
            return Done()
        subprocess.run = fake_run
        self.addCleanup(setattr, subprocess, 'run', real_run)
        router.relay = lambda: {'port': 8797}
        self.assertEqual(router.start_relay(), (None, 'codex-relay is listening on 127.0.0.1:8797'))
        self.assertEqual(seen, [[sys.executable, '-I', router.RELAY, 'start']])
        router.relay = lambda: None
        why, _ = router.start_relay()
        self.assertIn('codex-relay did not start', why)

    def test_dry_run_reports_every_step_and_starts_nothing(self):
        code, text = self.start('--dry-run', running=False)
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('Would start the relay (codex-relay start)', text)
        self.assertIn('The installed build would be tested offline before routing through it', text)
        self.assertIn('Would start the pill (quota-pill)', text)
        self.assertIn('Would start the session app with its worker routed through the relay.', text)

    def test_dry_run_with_the_relay_up_reports_the_command_and_the_record(self):
        for name in ('build_fingerprint', 'on_record'):
            self.addCleanup(setattr, router, name, getattr(router, name))
        router.build_fingerprint = lambda folder=None: 'fp1'
        Path(self.home, 'verified.json').write_text(json.dumps(
            {'fp1': {'ok': True, 'tested': True, 'why': '', 'at': 1}}))
        code, text = self.start('--dry-run')
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('The relay is running on 127.0.0.1:8797', text)
        self.assertIn('The installed build is on record as ok for routing', text)
        self.assertIn('Would start the session app with its worker routed through the relay: '
                      f'{router.APP} --ignore-certificate-errors-spki-list=PIN', text)

    def test_dry_run_with_the_build_check_off_says_the_test_would_be_skipped(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'update_check': False}))
        code, text = self.start('--dry-run')
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('The offline build test would be skipped: it is switched off in config.json', text)
        self.assertIn('"update_check": false', text)
        self.assertNotIn('would be tested offline', text)

    def test_the_pill_is_brought_up_with_the_session(self):
        seen = []
        router.start_pill = lambda env: seen.append(env) or (4321, None)
        code, text = self.start()
        self.assertEqual(code, 0)
        self.assertEqual(len(seen), 1, 'the pill is started once')
        self.assertIn('Started the session app', text)

    def test_a_pill_that_cannot_start_does_not_stop_the_app(self):
        router.start_pill = lambda env: (None, 'the pill did not start (chatgpt-router doctor says what it needs)')
        code, text = self.start()
        self.assertEqual(code, 0)
        self.assertIn('the pill did not start', text)
        self.assertIn('Started the session app', text)

    def test_the_pill_is_skipped_without_a_display(self):
        had = os.environ.get('DISPLAY')
        os.environ.pop('DISPLAY', None)
        if had is None:
            self.addCleanup(os.environ.pop, 'DISPLAY', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'DISPLAY', had)
        code, text = self.start()
        self.assertEqual(code, 0)
        self.assertIn('The pill is skipped: DISPLAY is not set', text)
        self.assertIn('Started the session app', text)

    def test_the_pill_is_switched_off_in_config(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'pill': False}))
        seen = []
        router.start_pill = lambda env: seen.append(env) or (None, None)
        code, text = self.start()
        self.assertEqual(code, 0)
        self.assertEqual(seen, [], 'nothing is started for the pill')
        self.assertIn('The pill is switched off in config.json', text)

    def test_an_app_that_is_already_open_is_left_alone_and_reported(self):
        code, text = self.start(windows=[('0x1', 'chatgpt (/home/someone/.config/Codex).Chatgpt')])
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn('Quit it fully first', text)

    def test_a_window_of_a_router_profile_does_not_block(self):
        own = f'chatgpt ({self.home}/profiles/one/chromium).Chatgpt'
        code, text = self.start('--dry-run', windows=[('0x1', own)])
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('Would start', text)

    def test_an_app_that_cannot_be_started_is_one_line_and_no_traceback(self):
        had = os.environ.get('DISPLAY')
        os.environ['DISPLAY'] = ':99'  # only so the pill adds no note; nothing opens it
        if had is None:
            self.addCleanup(os.environ.pop, 'DISPLAY', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'DISPLAY', had)
        for running in (True, False):  # the routed start, and the plain one after a failed relay
            self.calls.clear()
            self.out.seek(0), self.out.truncate()
            code, text = self.start(running=running, app_missing=True)
            self.assertEqual((code, len(text.splitlines())), (1, 1), running)
            self.assertIn('The app could not be started', text)
            self.assertIn('No such file or directory', text)
            self.assertFalse(Path(self.home, '.session.pid').exists(), 'no process-id file')

    def test_windows_that_cannot_be_listed_refuse_the_session(self):
        real_run = subprocess.run

        def no_wmctrl(command, **options):
            raise FileNotFoundError('wmctrl')
        subprocess.run = no_wmctrl
        self.assertIsNone(router.chatgpt_windows(), 'could not list them is not the same as none')
        subprocess.run = real_run
        router.chatgpt_windows = lambda: None
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = router.main(['session'])
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn('could not be listed', out.getvalue())
        self.assertIn('wmctrl', out.getvalue())
        self.assertFalse(Path(self.home, '.session.pid').exists())

    def test_the_app_is_started_with_the_relay_key_pinned_and_its_worker_routed(self):
        code, text = self.start()
        self.assertEqual(code, 0)
        self.assertEqual([call[0] for call in self.calls], ['command'])
        command, environment = self.calls[0][1], self.calls[0][2]
        self.assertEqual(command[:2], [router.APP, '--ignore-certificate-errors-spki-list=PIN'])
        self.assertTrue(router.WRAPPER.endswith('/codex-worker'), 'the stand-in, not the real worker')
        self.assertEqual(environment['CODEX_CLI_PATH'], router.WRAPPER)
        self.assertNotEqual(environment['CODEX_CLI_PATH'], router.WORKER)
        self.assertNotIn('CODEX_WORKER_ROUTE', environment,
                         'the key is read from command lines; in the environment it would reach everything the app starts')
        self.assertNotIn('--user-data-dir', ' '.join(command), 'the session app keeps the default profile')

    def test_the_build_is_checked_before_the_app_is_started_with_routing(self):
        checked = []
        router.update_guard = lambda config, quiet=False: checked.append([call[0] for call in self.calls]) or None
        code, text = self.start(guard=router.update_guard)
        self.assertEqual((code, [call[0] for call in self.calls]), (0, ['command']))
        self.assertEqual(checked, [[]], 'nothing was started before the build was checked')

    def test_a_build_that_is_not_verified_gets_the_app_started_as_without_the_router(self):
        code, text = self.start(guard=lambda config, quiet=False: 'its build is on record as broken in some way')
        self.assertEqual(code, 3)
        self.assertIn('Started the app without routing, because its build is on record as broken in some way', text)
        self.assertIn('chatgpt-router update check', text)
        command, environment = self.calls[0][1], self.calls[0][2]
        self.assertEqual(command[0], router.APP)
        self.assertNotIn('--ignore-certificate-errors-spki-list', ' '.join(command), 'no relay key pinned')
        self.assertNotIn('CODEX_CLI_PATH', environment, 'the real worker, started by the app as usual')
        self.assertNotIn('CODEX_WORKER_ROUTE', environment, 'nothing says the key is pinned')

    def test_routing_can_be_switched_off_for_good(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'route': False}))
        code, text = self.start(guard=lambda config, quiet=False: self.fail('no build test when routing is off'))
        self.assertEqual(code, 3)
        self.assertIn('Started the app without routing, because routing is switched off in config.json', text)
        self.assertNotIn('CODEX_CLI_PATH', self.calls[0][2])
        self.assertNotIn('CODEX_WORKER_ROUTE', self.calls[0][2])
        self.assertNotIn('--ignore-certificate-errors-spki-list', ' '.join(self.calls[0][1]))

    def test_a_route_marker_left_in_the_callers_environment_does_not_reach_a_plain_app(self):
        os.environ['CODEX_WORKER_ROUTE'] = '1'
        self.addCleanup(os.environ.pop, 'CODEX_WORKER_ROUTE', None)
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'route': False}))
        code, text = self.start(guard=lambda config, quiet=False: self.fail('no build test when routing is off'))
        self.assertEqual(code, 3)
        self.assertNotIn('CODEX_WORKER_ROUTE', self.calls[0][2], 'the app was not started with the key pinned')
        self.assertNotIn('CODEX_CLI_PATH', self.calls[0][2])

    def test_a_route_marker_left_in_the_callers_environment_reaches_no_routed_app_either(self):
        os.environ['CODEX_WORKER_ROUTE'] = '1'
        self.addCleanup(os.environ.pop, 'CODEX_WORKER_ROUTE', None)
        code, text = self.start()
        self.assertEqual(code, 0)
        environment = self.calls[0][2]
        self.assertNotIn('CODEX_WORKER_ROUTE', environment, 'everything started from inside the app would be handed it')
        self.assertEqual(environment['CODEX_CLI_PATH'], router.WRAPPER)

    def test_dry_run_starts_nothing(self):
        code, text = self.start('--dry-run')
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('--ignore-certificate-errors-spki-list', text)

    def test_the_pin_is_chromium_encoding_of_the_relay_public_key(self):
        folder = Path(self.home, 'relay')
        folder.mkdir()
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(folder / 'key.pem'),
                        '-out', str(folder / 'cert.pem'), '-days', '2', '-subj', '/CN=pin-test'], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pin = router.relay_pin()
        self.assertEqual(len(pin), 44, 'base64 of a 32-byte SHA-256 digest, unpadded length check')
        self.assertEqual(pin, router.relay_pin(), 'stable for the same key')
        self.assertEqual(len(base64.b64decode(pin)), 32)


class WorkerName(unittest.TestCase):
    """The app writes the stand-in's path into its own config at every start; the launcher
    puts the real worker's name back, leaving the file as it was before the router."""

    def test_the_stand_ins_name_is_replaced_by_the_real_worker_s(self):
        with tempfile.TemporaryDirectory(prefix='router-worker-name-') as home:
            path = Path(home, 'config.toml')
            path.write_text('[mcp_servers.node_repl.env]\n'
                            f'CODEX_CLI_PATH = "{router.WRAPPER}"\nanswer = 7\n')
            self.assertTrue(router.restore_worker_name({'session_home': home}))
            text = path.read_text()
            self.assertIn(f'CODEX_CLI_PATH = "{router.WORKER}"', text)
            self.assertNotIn(router.WRAPPER, text)
            self.assertIn('answer = 7', text, 'nothing else in the file is touched')
            self.assertFalse(router.restore_worker_name({'session_home': home}), 'once is enough')

    def test_a_config_without_the_stand_ins_name_is_left_alone(self):
        with tempfile.TemporaryDirectory(prefix='router-worker-name-') as home:
            path = Path(home, 'config.toml')
            path.write_text(f'[mcp_servers.node_repl.env]\nCODEX_CLI_PATH = "{router.WORKER}"\n')
            self.assertFalse(router.restore_worker_name({'session_home': home}))
            self.assertIn(router.WORKER, path.read_text())

    def test_a_missing_config_is_no_trouble(self):
        with tempfile.TemporaryDirectory(prefix='router-worker-name-') as home:
            self.assertFalse(router.restore_worker_name({'session_home': home}))

    def test_only_that_whole_line_changes(self):
        with tempfile.TemporaryDirectory(prefix='router-worker-name-') as home:
            path = Path(home, 'config.toml')
            path.write_text('[tool]\n'
                            f'OTHER_CODEX_CLI_PATH = "{router.WRAPPER}"\n'
                            f'# CODEX_CLI_PATH = "{router.WRAPPER}" was written here once\n'
                            '[mcp_servers.node_repl.env]\n'
                            f'CODEX_CLI_PATH = "{router.WRAPPER}"\n')
            self.assertTrue(router.restore_worker_name({'session_home': home}))
            text = path.read_text()
            self.assertIn(f'CODEX_CLI_PATH = "{router.WORKER}"\n', text)
            self.assertEqual(text.count(router.WRAPPER), 2, 'the other key and the comment keep their text')

    def test_a_link_to_the_config_is_followed_and_stays_a_link(self):
        with tempfile.TemporaryDirectory(prefix='router-worker-name-') as home:
            real = Path(home, 'real.toml')
            real.write_text(f'[mcp_servers.node_repl.env]\nCODEX_CLI_PATH = "{router.WRAPPER}"\n')
            link = Path(home, 'config.toml')
            link.symlink_to(real)
            self.assertTrue(router.restore_worker_name({'session_home': home}))
            self.assertTrue(link.is_symlink(), 'the link is not replaced by a file')
            self.assertIn(router.WORKER, real.read_text())
            self.assertEqual(sorted(item.name for item in Path(home).iterdir()), ['config.toml', 'real.toml'],
                             'no temporary file is left beside it')

    def test_a_file_that_changed_while_the_replacement_was_made_is_left_alone(self):
        real_compile = router.re.compile

        def someone_saves_a_setting_meanwhile(*args, **options):
            # The app writes its config between the pill's first and second look at the file.
            pattern = real_compile(*args, **options)
            path.write_text(path.read_text() + 'answer = 7\n')
            later = real_compile and int(time.time() * 10 ** 9) + 10 ** 9
            os.utime(path, ns=(later, later))
            return pattern

        with tempfile.TemporaryDirectory(prefix='router-worker-name-') as home:
            path = Path(home, 'config.toml')
            path.write_text(f'[mcp_servers.node_repl.env]\nCODEX_CLI_PATH = "{router.WRAPPER}"\n')
            router.re.compile = someone_saves_a_setting_meanwhile
            try:
                self.assertFalse(router.restore_worker_name({'session_home': home}))
            finally:
                router.re.compile = real_compile
            text = path.read_text()
            self.assertIn('answer = 7', text, 'the setting that was saved in between is kept')
            self.assertIn(router.WRAPPER, text, 'not overwritten with an older copy; the next attempt takes it')
            self.assertEqual(sorted(item.name for item in Path(home).iterdir()), ['config.toml'],
                             'nothing is written when the file changed in between')
            self.assertTrue(router.restore_worker_name({'session_home': home}), 'and the next attempt does')


class Settings(IsolatedHome):
    def test_a_cap_is_written_into_the_config_file_and_keeps_what_is_there(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'caps': {'two': 80}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['set', 'one', '50']), 0)
        self.assertIn('one is passed over once it has used 50% of its weekly allowance', out.getvalue())
        config = json.loads(Path(self.home, 'config.json').read_text())
        self.assertEqual(config, {'order': ['one', 'main'], 'caps': {'two': 80, 'one': 50.0}})
        self.assertEqual(list(Path(self.home).glob('*.tmp')), [], 'written in one step, no half file left')

    def test_a_cap_outside_zero_to_hundred_changes_nothing(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one']}))
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                router.main(['set', 'one', '120'])
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()), {'order': ['one']})

    def test_setting_a_cap_to_one_hundred_clears_the_entry(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'two'],
                                                              'caps': {'one': 90, 'two': 80}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['set', 'one', '100']), 0)
        self.assertIn('one has no cap of its own any more', out.getvalue())
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()),
                         {'order': ['one', 'two'], 'caps': {'two': 80}})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(router.main(['set', 'two', '100']), 0)
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()), {'order': ['one', 'two']},
                         'an empty caps object is removed from the file')

    def test_a_setting_with_the_wrong_shape_is_named_and_stops_everything(self):
        saved = router.probe_all
        router.probe_all = lambda config: {}
        self.addCleanup(setattr, router, 'probe_all', saved)
        wrong = [('order', {'order': 'one'}), ('order', {'order': [7]}), ('caps', {'caps': []}),
                 ('extra_args', {'extra_args': '--flag'}), ('extra_args', {'extra_args': [7]}),
                 ('min_remaining_pct', {'min_remaining_pct': '5'}), ('probe_main', {'probe_main': 'yes'}),
                 ('route', {'route': 1}), ('update_check', {'update_check': 'true'}),
                 ('pill', {'pill': 0}), ('update_watch', {'update_watch': 1})]
        for key, settings in wrong:
            Path(self.home, 'config.json').write_text(json.dumps(settings))
            with self.assertRaises(SystemExit) as stopped:
                with contextlib.redirect_stdout(io.StringIO()):
                    router.main(['status'])
            self.assertIn(f'"{key}"', str(stopped.exception), key)
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one'], 'unknown': {'whatever': 1}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['status']), 0)
        self.assertIn('one', out.getvalue(), 'a key the router does not rely on is not its business')


class Seed(IsolatedHome):
    """A quota reading noted by hand: one small file for the relay, written in one step."""

    def setUp(self):
        super().setUp()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'caps': {'one': 90}}))

    def run_seed(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = router.main(['seed', *argv])
        return code, out.getvalue()

    def test_the_reading_is_written_in_one_step_with_the_reset_time(self):
        Path(self.home, 'seed.json').write_text(json.dumps({'name': 'one', 'used_pct': 10, 'resets_at': 1}))
        code, text = self.run_seed('one', '55', '1797896216')
        self.assertEqual(code, 0)
        self.assertIn('Noted by hand: one 55% used. The relay takes it as its current reading', text)
        self.assertEqual(json.loads(Path(self.home, 'seed.json').read_text()),
                         {'name': 'one', 'used_pct': 55.0, 'resets_at': 1797896216})
        self.assertEqual(list(Path(self.home).glob('*.tmp')), [], 'written in one step, no half file left')

    def test_the_reset_time_can_be_left_out(self):
        code, _ = self.run_seed('one', '55')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(Path(self.home, 'seed.json').read_text()),
                         {'name': 'one', 'used_pct': 55.0, 'resets_at': None})

    def test_a_name_outside_the_order_writes_nothing(self):
        code, text = self.run_seed('nope', '55')
        self.assertEqual(code, 2)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn('is not a ranked account', text)
        self.assertIn('Add it to "order"', text)
        self.assertFalse(Path(self.home, 'seed.json').exists())
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()),
                         {'order': ['one', 'main'], 'caps': {'one': 90}})

    def test_a_percentage_outside_zero_to_hundred_writes_nothing(self):
        for percent in ('120', '-1', 'nan'):
            code, text = self.run_seed('one', percent)
            self.assertEqual(code, 2, percent)
            self.assertEqual(len(text.splitlines()), 1, percent)
            self.assertIn('A percentage between 0 and 100', text)
            self.assertFalse(Path(self.home, 'seed.json').exists(), percent)


class BuildCheck(IsolatedHome):
    """What goes on record about an app build, and what is made of it."""

    GOOD = {'ok': True, 'worker_version': 'codex-cli 1', 'worker_reaches_given_address': True,
            'app_starts_named_worker': True, 'requests_seen': ['GET /backend-api/wham/usage'],
            'worker_answers': [{'id': 1, 'error': ''}], 'missing_libraries': [], 'seconds': 12}

    def setUp(self):
        super().setUp()
        self.build = Path(self.home, 'build')
        for name in router.BUILD_FILES:
            (self.build / name).parent.mkdir(parents=True, exist_ok=True)
            (self.build / name).write_bytes(b'build file')
        for owned in ('APP_DIR', 'run_probe', 'installed_version', 'candidate_version', 'unpack_candidate',
                      'TEST_IMAGE', 'feed_candidate', 'unpack_from_feed'):
            self.addCleanup(setattr, router, owned, getattr(router, owned))
        router.APP_DIR, router.installed_version, router.candidate_version = self.build, (lambda: '1.0'), (lambda: '2.0')
        # nothing in these tests reads the network: the feed is only a stand-in
        router.feed_candidate = lambda: (None, 'the feed was not read in this test')

    def answering(self, verdict):
        """The offline test answers with this verdict; what it was given is listed in self.tested."""
        self.tested = []
        router.run_probe = lambda folder, sign_in: self.tested.append(sign_in) or dict(verdict)

    def sign_in_one(self):
        """A first ranked profile with a sign-in (invented), so verdicts about the worker can be judged."""
        self.make_profile('one')
        Path(self.home, 'profiles/one/codex/auth.json').write_text('{"tokens": {"access_token": "invented-one"}}')
        return {'order': ['one']}

    def test_a_build_is_known_by_the_files_the_router_depends_on(self):
        first = router.build_fingerprint(self.build)
        self.assertEqual(len(first), 16)
        self.assertEqual(router.build_fingerprint(), first, 'the router looks at the installed app by default')
        replaced = self.build / 'resources' / 'app.asar'
        replaced.write_bytes(b'build file of another size')
        self.assertNotEqual(router.build_fingerprint(self.build), first, 'a replaced file is another build')
        stamp = replaced.stat()
        before = router.build_fingerprint(self.build)
        os.utime(replaced, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 5_000_000_000))
        self.assertNotEqual(router.build_fingerprint(self.build), before, 'the same file at another time is another build')
        replaced.unlink()
        self.assertIsNone(router.build_fingerprint(self.build), 'without the app bundle it is no build')
        router.APP_DIR = Path(self.home, 'nowhere')
        self.assertIsNone(router.build_fingerprint())

    def test_the_next_build_is_read_from_the_package_managers_own_lists(self):
        listing = 'chatgpt:\n  Installed: 26.1117.41037\n  Candidate: 26.1215.40051\n  Version table:\n'
        self.assertEqual(router.parse_candidate(listing), '26.1215.40051')
        self.assertIsNone(router.parse_candidate('chatgpt:\n  Installed: 1\n  Candidate: (none)\n'))
        self.assertIsNone(router.parse_candidate(''))

    def test_the_offline_verdict_is_read_from_the_tests_own_line(self):
        class Done:
            def __init__(self, stdout, stderr=b'', code=0):
                self.stdout, self.stderr, self.returncode = stdout, stderr, code
        seen, real_run = [], subprocess.run
        answer = [b'noise\nUPDATE_PROBE ' + json.dumps(self.GOOD).encode() + b'\ntrailing\n', b'']

        def fake_run(command, **options):
            seen.append((command, options.get('input')))
            return Done(*answer)
        subprocess.run = fake_run
        self.addCleanup(setattr, subprocess, 'run', real_run)
        router.TEST_IMAGE = 'lab:image'
        self.assertEqual(router.run_probe(self.build, b'{"tokens": {"access_token": "invented"}}'), self.GOOD)
        command, given = seen[0]
        self.assertEqual((command[command.index('--network') + 1], command[-3], command[-2], command[-1]),
                         ('none', 'lab:image', '-c', router.PROBE_SCRIPT))
        self.assertIn('--security-opt', command)
        self.assertFalse(any('invented' in part for part in command), 'the sign-in is never on the command line')
        self.assertEqual(given, b'{"tokens": {"access_token": "invented"}}', 'it goes in through standard input')
        self.assertIn(f'{self.build}:/usr/lib/chatgpt:ro', command, 'the build is mounted, read-only')
        self.assertEqual(sum(':ro' in part for part in command), 3, 'build, relay and probe: all three read-only')
        answer[0] = b''
        self.assertIn('no verdict', router.run_probe(self.build, None)['why'])
        answer[1] = b'docker: Error response from daemon: No such image: lab:image'
        self.assertIn('No such image', router.run_probe(self.build, None)['why'])

    def test_what_goes_on_record_from_a_verdict(self):
        good = router.entry_for(self.GOOD, True)
        self.assertEqual((good['ok'], good['tested'], good['why']), (True, True, ''))
        untested = router.entry_for(dict(self.GOOD, ok=False, worker_reaches_given_address=False), False)
        self.assertEqual((untested['ok'], untested['tested']), (False, False), 'without a sign-in the worker half is not judged')
        refused = dict(self.GOOD, ok=False, worker_reaches_given_address=False,
                       worker_answers=[{'id': 1, 'error': 'codex account authentication required to read rate limits'}])
        self.assertFalse(router.entry_for(refused, True)['tested'], 'an expired sign-in is not the build\'s fault')
        broken = router.entry_for(dict(self.GOOD, ok=False, app_starts_named_worker=False), True)
        self.assertEqual((broken['tested'], broken['why']), (True, 'the app no longer starts the worker it is given'))
        both = router.entry_for(dict(self.GOOD, ok=False, app_starts_named_worker=False,
                                     worker_reaches_given_address=False), True)
        self.assertIn('the worker no longer sends', both['why'])
        libs = router.entry_for(dict(self.GOOD, ok=False, missing_libraries=['libnew.so.1']), True)
        self.assertEqual((libs['tested'], libs['why']), (False, 'the test image lacks libraries this build needs: libnew.so.1'))
        self.assertEqual(router.entry_for({'why': 'Docker is not installed.'}, True)['why'], 'Docker is not installed.')

    def test_a_build_is_tested_once_and_stays_on_record_until_the_app_changes(self):
        config = self.sign_in_one()
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertIsNone(router.update_guard(config))
        self.assertIn('Testing the installed app build offline', out.getvalue())
        self.assertEqual(self.tested, [b'{"tokens": {"access_token": "invented-one"}}'], 'tested with the ranked sign-in')
        self.assertIsNone(router.update_guard(config))
        self.assertEqual(len(self.tested), 1, 'not tested again while the build is the same')
        (self.build / 'resources' / 'app.asar').write_bytes(b'build file of another size')
        self.answering(dict(self.GOOD, ok=False, app_starts_named_worker=False))
        reason = router.update_guard(config, quiet=True)
        self.assertEqual(reason, 'its build is not verified for routing: the app no longer starts the worker it is given')
        again = router.update_guard(config, quiet=True)
        self.assertEqual(again, 'its build is on record as the app no longer starts the worker it is given')
        self.assertEqual(len(self.tested), 1, 'tested once for the new build, then left on record')

    def test_an_inconclusive_record_is_tried_again_later(self):
        self.answering(dict(self.GOOD, ok=False, worker_reaches_given_address=False))
        self.assertIn('no extra account is signed in', router.update_guard({'order': []}, quiet=True))
        self.assertIn('no extra account is signed in', router.update_guard({'order': []}, quiet=True))
        self.assertEqual(len(self.tested), 2)
        self.answering(self.GOOD)
        self.assertIsNone(router.update_guard({'order': []}, quiet=True), 'a later run that passes clears it')

    def test_checking_can_be_turned_off_and_a_missing_app_is_reported(self):
        router.run_probe = lambda folder, sign_in: self.fail('the offline test must not run')
        self.assertIsNone(router.update_guard({'order': [], 'update_check': False}))
        router.APP_DIR = Path(self.home, 'nowhere')
        self.assertEqual(router.update_guard({'order': []}, quiet=True), 'the app is not installed where the router expects it')

    def test_the_sign_in_for_the_test_comes_from_the_first_ranked_profile(self):
        config = {'order': ['two', 'one', 'main']}
        self.assertIsNone(router.first_sign_in(config), 'nothing is signed in')
        self.make_profile('one')
        Path(self.home, 'profiles/one/codex/auth.json').write_text('{"tokens": {"access_token": "invented-one"}}')
        self.assertIn(b'invented-one', router.first_sign_in(config))
        self.make_profile('two')
        Path(self.home, 'profiles/two/codex/auth.json').write_text('{"tokens": {"access_token": "invented-two"}}')
        self.assertIn(b'invented-two', router.first_sign_in(config), 'the first in the order')

    def test_update_says_what_is_on_record(self):
        self.sign_in_one()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one']}))
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'status']), 0)
            self.assertIn('Installed build  1.0  not tested yet', out.getvalue())
            self.assertIn('Next build       2.0', out.getvalue())
            out.seek(0), out.truncate()
            self.assertEqual(router.main(['update', 'check']), 0)
            self.assertIn('ok for routing', out.getvalue())
            out.seek(0), out.truncate()
            self.assertEqual(router.main(['update', 'status']), 0)
            self.assertIn('Installed build  1.0  ok for routing', out.getvalue())
        self.assertIn(b'invented-one', self.tested[-1], 'tested with the first ranked profile\'s sign-in')
        router.APP_DIR = Path(self.home, 'build-2')
        for name in router.BUILD_FILES:
            (router.APP_DIR / name).parent.mkdir(parents=True, exist_ok=True)
            (router.APP_DIR / name).write_bytes(b'another build')
        self.answering(dict(self.GOOD, ok=False, app_starts_named_worker=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check']), 1)
        self.assertIn('not ok for routing: the app no longer starts the worker it is given', out.getvalue())
        self.assertIn('Installed build  1.0  not ok for routing', out.getvalue())

    def test_the_next_build_is_tested_without_being_installed(self):
        folder = Path(self.home, 'candidate')
        build = folder / 'build' / 'usr' / 'lib' / 'chatgpt'
        build.mkdir(parents=True)
        for name in router.BUILD_FILES:
            (build / name).parent.mkdir(parents=True, exist_ok=True)
            (build / name).write_bytes(b'next build file')
        router.unpack_candidate = lambda version: (str(folder), build)
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 0)
        self.assertIn('Next build       2.0  ok for routing', out.getvalue())
        self.assertFalse(folder.exists(), 'the unpacked build is removed afterwards')
        self.assertTrue(router.on_record('candidate:2.0')['ok'], 'remembered under the version it was offered as')
        self.assertNotIn(router.build_fingerprint(self.build), router.verifications(),
                         'the installed build is not certified by the next one passing')

    def test_the_next_build_is_unpacked_from_the_package_the_package_manager_offers(self):
        root = Path(self.home, 'package-root')
        (root / 'DEBIAN').mkdir(parents=True)
        (root / 'DEBIAN' / 'control').write_text('Package: chatgpt\nVersion: 2.0\nArchitecture: all\nMaintainer: none\n')
        (root / 'usr' / 'lib' / 'chatgpt').mkdir(parents=True)
        (root / 'usr' / 'lib' / 'chatgpt' / 'ChatGPT').write_bytes(b'app of the next build')
        package = Path(self.home, 'chatgpt_2.0_amd64.deb')
        subprocess.run(['dpkg-deb', '--build', str(root), str(package)], check=True, capture_output=True)
        tools = Path(self.home, 'tools')
        tools.mkdir()
        (tools / 'apt-get').write_text(f'#!/bin/sh\n# stands in for the package manager: hands over the package\ncp {package} .\n')
        (tools / 'apt-get').chmod(0o755)
        self.addCleanup(os.environ.__setitem__, 'PATH', os.environ['PATH'])
        os.environ['PATH'] = f'{tools}:{os.environ["PATH"]}'
        folder, build = router.unpack_candidate('2.0')
        self.assertEqual((build / 'ChatGPT').read_bytes(), b'app of the next build')
        self.assertEqual(sorted(part.name for part in Path(folder).iterdir()), ['build', package.name])
        shutil.rmtree(folder)

    def test_a_next_build_that_cannot_be_downloaded_is_reported(self):
        folder, why = router.unpack_candidate('not-a-version-anywhere')
        self.assertIsNone(folder)
        self.assertIn('could not be downloaded', why)

    def test_the_candidate_is_read_through_the_verified_feed_first(self):
        offered = {'version': '2.0', 'url': 'https://feed.example/pool/main/c/chatgpt/chatgpt_2.0_amd64.deb',
                   'sha256': 'b' * 64, 'size': 42}
        router.feed_candidate = lambda: (dict(offered), None)
        given = {}

        def via_feed(url, sha256, size):
            given.update(url=url, sha256=sha256, size=size)
            return str(self.build), self.build
        router.unpack_from_feed = via_feed
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 0)
        text = out.getvalue()
        self.assertEqual(given, {'url': offered['url'], 'sha256': 'b' * 64, 'size': 42})
        self.assertIn('Next build       2.0  ok for routing', text)
        self.assertIn('downloaded through the signed feed', text)

    def test_a_feed_that_cannot_be_used_falls_back_to_the_lists_and_says_so(self):
        router.feed_candidate = lambda: (None, 'the feed index is not signed by the key this machine trusts')
        folder = Path(self.home, 'lists-build')
        build = folder / 'usr' / 'lib' / 'chatgpt'
        build.mkdir(parents=True)
        router.unpack_candidate = lambda version: (str(folder), build)
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 0)
        text = out.getvalue()
        self.assertIn("downloaded through the package manager's lists", text)
        self.assertIn('the feed could not be used: the feed index is not signed', text)

    def test_a_candidate_on_record_is_not_downloaded_again(self):
        router.record('candidate:2.0', {'ok': True, 'tested': True, 'why': '', 'version': '2.0', 'worker': None})
        router.run_probe = lambda folder, sign_in: self.fail('a recorded candidate is not tested again')
        router.unpack_candidate = lambda version: self.fail('a recorded candidate is not downloaded again')
        router.unpack_from_feed = lambda url, sha, size: self.fail('a recorded candidate is not downloaded again')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 0)
        self.assertIn('already on record', out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate', '--quiet']), 0)
        verdict = json.loads(out.getvalue().strip()[len('UPDATE_CHECK '):])
        self.assertEqual((verdict['ok'], verdict['tested'], verdict['offered']), (True, True, '2.0'))
        self.assertIn('already on record', verdict['why'])
        # one that was conclusively not ok stays refused, without a download
        router.record('candidate:2.0', {'ok': False, 'tested': True, 'version': '2.0', 'worker': None,
                                        'why': 'the app no longer starts the worker it is given'})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 1)
        self.assertIn('not ok for routing', out.getvalue())

    def test_retry_downloads_a_candidate_that_is_on_record_again(self):
        self.sign_in_one()  # only a test with a sign-in can find a build conclusively not ok
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one']}))
        router.record('candidate:2.0', {'ok': True, 'tested': True, 'why': '', 'version': '2.0', 'worker': None})
        folder = Path(self.home, 'again-build')
        build = folder / 'usr' / 'lib' / 'chatgpt'
        build.mkdir(parents=True)
        router.unpack_candidate = lambda version: (str(folder), build)
        self.answering(dict(self.GOOD, ok=False, app_starts_named_worker=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate', '--retry']), 1)
        self.assertIn('the app no longer starts the worker it is given', out.getvalue())
        self.assertIn('downloaded through', out.getvalue())

    def test_an_inconclusive_record_older_than_an_hour_is_tried_again(self):
        Path(self.home, 'verified.json').write_text(json.dumps(
            {'candidate:2.0': {'ok': False, 'tested': False, 'version': '2.0', 'worker': None,
                                'why': 'the offline test could not run', 'at': time.time() - 7200}}))
        folder = Path(self.home, 'stale-build')
        build = folder / 'usr' / 'lib' / 'chatgpt'
        build.mkdir(parents=True)
        router.unpack_candidate = lambda version: (str(folder), build)
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 0)
        self.assertIn('ok for routing', out.getvalue())
        self.assertIn('downloaded through', out.getvalue(), 'a stale inconclusive record does not block')
        Path(self.home, 'verified.json').write_text(json.dumps(
            {'candidate:2.0': {'ok': False, 'tested': False, 'version': '2.0', 'worker': None,
                                'why': 'the offline test could not run', 'at': time.time()}}))
        router.unpack_candidate = lambda version: self.fail('a fresh inconclusive record is not retested')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 2)
        self.assertIn('already on record', out.getvalue())

    def test_a_next_build_that_could_not_be_looked_up_says_so(self):
        router.feed_candidate = lambda: (None, 'no apt source named ChatGPT was found')
        router.candidate_version = lambda: None
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate']), 2)
        self.assertIn('No next build could be looked up', out.getvalue())
        self.assertIn('no apt source named ChatGPT was found', out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate', '--quiet']), 2)
        verdict = json.loads(out.getvalue().strip()[len('UPDATE_CHECK '):])
        self.assertEqual((verdict['ok'], verdict['tested'], verdict['installed'], verdict['offered']),
                         (None, False, '1.0', None))
        self.assertIn('no next build could be looked up', verdict['why'])

    def test_update_status_fails_only_when_the_installed_build_is_on_record_as_not_ok(self):
        fingerprint = router.build_fingerprint(self.build)
        router.record(fingerprint, {'ok': False, 'tested': True, 'version': '1.0', 'worker': None,
                                    'why': 'the app no longer starts the worker it is given'})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'status']), 1)
        self.assertIn('not ok for routing', out.getvalue())
        router.record(fingerprint, {'ok': True, 'tested': True, 'version': '1.0', 'worker': None, 'why': ''})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'status']), 0)
        self.assertIn('ok for routing', out.getvalue())

    def test_what_goes_on_record_is_written_in_one_step(self):
        router.record('fp1', {'ok': True, 'tested': True, 'version': '1.0', 'worker': None, 'why': ''})
        self.assertTrue(router.on_record('fp1')['ok'])
        self.assertEqual(list(Path(self.home).glob('*.tmp')), [], 'written in one step, no half file left')

    def test_check_candidate_quiet_prints_one_line_and_the_matching_exit_code(self):
        folder = Path(self.home, 'quiet-build')
        build = folder / 'usr' / 'lib' / 'chatgpt'
        build.mkdir(parents=True)
        router.unpack_candidate = lambda version: (str(folder), build)
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate', '--quiet']), 0)
        self.assertEqual(len(out.getvalue().splitlines()), 1, 'exactly one line')
        verdict = json.loads(out.getvalue().strip()[len('UPDATE_CHECK '):])
        self.assertEqual(sorted(verdict), ['installed', 'offered', 'ok', 'tested', 'why'])
        self.assertEqual((verdict['ok'], verdict['tested'], verdict['installed'], verdict['offered']),
                         (True, True, '1.0', '2.0'))
        self.sign_in_one()  # a verdict about the worker can only be conclusive with a sign-in
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one']}))
        self.answering(dict(self.GOOD, ok=False, app_starts_named_worker=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate', '--quiet', '--retry']), 1)
        self.assertEqual(json.loads(out.getvalue().strip()[len('UPDATE_CHECK '):])['ok'], False)
        router.unpack_candidate = lambda version: (None, 'build 2.0 could not be downloaded')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check', '--candidate', '--quiet', '--retry']), 2)
        verdict = json.loads(out.getvalue().strip()[len('UPDATE_CHECK '):])
        self.assertEqual((verdict['ok'], verdict['tested']), (None, False))
        self.assertIn('could not be downloaded', verdict['why'])

    def test_a_build_that_cannot_be_tested_is_reported_with_two(self):
        router.run_probe = lambda folder, sign_in: {'why': 'The offline test could not start.'}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'check']), 2)
        self.assertIn('Installed build  1.0', out.getvalue())
        self.assertIn('could not be tested: The offline test could not start.', out.getvalue(),
                      'an inconclusive test leaves its reason on record')

    def test_an_inconclusive_record_says_why_the_build_could_not_be_tested(self):
        self.sign_in_one()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one']}))
        router.run_probe = lambda folder, sign_in: {'why': 'Docker is not installed, so the build '
                                                           'cannot be tested offline.'}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'retry']), 2)
        text = out.getvalue()
        self.assertIn('could not be tested: Docker is not installed, so the build cannot be '
                      'tested offline.', text)
        self.assertIn('(at ', text)
        self.assertNotIn('not tested yet', text)

    def test_update_status_reads_the_offered_version_through_the_feed(self):
        router.feed_candidate = lambda: ({'version': '3.0', 'url': 'x', 'sha256': 'a' * 64, 'size': 1}, None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'status', '--feed']), 0)
        text = out.getvalue()
        self.assertIn('Installed build  1.0', text)
        self.assertIn('Next build       2.0', text)
        self.assertIn('Feed offers      3.0', text)
        router.feed_candidate = lambda: (None, 'no apt source named ChatGPT was found')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'status', '--feed']), 1)
        self.assertIn('nothing: no apt source named ChatGPT was found', out.getvalue())

    def test_update_retry_drops_the_record_of_the_installed_build(self):
        self.sign_in_one()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one']}))
        router.record(router.build_fingerprint(self.build),
                      {'ok': False, 'tested': True, 'version': None, 'worker': None,
                       'why': 'the app no longer starts the worker it is given'})
        self.answering(self.GOOD)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'retry']), 0)
        self.assertIn('ok for routing', out.getvalue())
        self.assertEqual(len(self.tested), 1, 'the record was dropped, so the build was tested again')

    def test_update_on_and_off_write_the_setting_and_keep_the_rest(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one'], 'caps': {'one': 50}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'off']), 0)
        self.assertIn('build check is off', out.getvalue())
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()),
                         {'order': ['one'], 'caps': {'one': 50}, 'update_check': False})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['update', 'on']), 0)
        self.assertIn('build check is on', out.getvalue())
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text())['update_check'], True)

    def test_a_sign_in_from_elsewhere_can_be_piped_in(self):
        real_input = sys.stdin
        self.addCleanup(setattr, sys, 'stdin', real_input)
        sys.stdin = type('Input', (), {'buffer': io.BytesIO(b'{"tokens": {"access_token": "piped-in"}}')})()
        self.assertIn(b'piped-in', router.sign_in_from('-'))
        self.assertIsNone(router.sign_in_from(None))


class FakePage:
    """A stand-in for a fetched page: it can be read once, in bounded pieces."""

    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        if n is None or n < 0:
            take, self.data = self.data, b''
        else:
            take, self.data = self.data[:n], self.data[n:]
        return take


class PillCommand(IsolatedHome):
    """The pill's process note, and the start, stop and status words.

    A live process whose command line names quota-pill stands in for the pill; the pill
    itself is never started here.
    """

    def stand_in(self):
        child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)', 'quota-pill'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        return child

    def test_pill_pid_reads_only_a_live_pill_process(self):
        child = self.stand_in()
        Path(self.home, '.pill.pid').write_text(f'{child.pid}\n')
        self.assertEqual(router.pill_pid(), child.pid)
        child.terminate()
        child.wait()
        self.assertIsNone(router.pill_pid(), 'a dead process is not the pill')
        Path(self.home, '.pill.pid').write_text(f'{os.getpid()}\n')
        self.assertIsNone(router.pill_pid(), 'a process that is not the pill does not count')

    def test_pill_start_runs_the_sibling_and_notes_its_pid(self):
        had = os.environ.get('DISPLAY')
        os.environ['DISPLAY'] = ':99'  # only so the pill is not skipped; nothing opens it
        if had is None:
            self.addCleanup(os.environ.pop, 'DISPLAY', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'DISPLAY', had)
        seen = {}
        real = subprocess.Popen

        def fake(command, **options):
            seen['command'], seen['options'] = command, options
            child = real([sys.executable, '-I', '-c', 'import time; time.sleep(30)', 'quota-pill'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(child.wait)
            self.addCleanup(child.terminate)
            return child
        subprocess.Popen = fake
        self.addCleanup(setattr, subprocess, 'Popen', real)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill', 'start']), 0)
        self.assertEqual(seen['command'], [sys.executable, '-I', router.PILL])
        self.assertTrue(seen['options']['start_new_session'], 'its own session')
        self.assertEqual(seen['options']['env']['CHATGPT_ROUTER_HOME'], self.home)
        self.assertIn('The pill is running', out.getvalue())
        self.assertEqual(router.pill_pid(), int(Path(self.home, '.pill.pid').read_text()))

    def test_no_pid_note_is_left_while_the_pill_has_not_come_up(self):
        had = os.environ.get('DISPLAY')
        os.environ['DISPLAY'] = ':99'  # only so the pill is not skipped; nothing opens it
        if had is None:
            self.addCleanup(os.environ.pop, 'DISPLAY', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'DISPLAY', had)
        real = subprocess.Popen

        def slow(command, **options):
            child = real([sys.executable, '-I', '-c', 'import time; time.sleep(30)'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(child.wait)
            self.addCleanup(child.terminate)
            return child
        subprocess.Popen = slow
        self.addCleanup(setattr, subprocess, 'Popen', real)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill', 'start']), 1)
        self.assertIn('the pill did not start', out.getvalue())
        self.assertFalse(Path(self.home, '.pill.pid').exists(), 'the note is written only once the pill is alive')

    def test_pill_start_without_a_display_says_so(self):
        had = os.environ.pop('DISPLAY', None)
        if had is None:
            self.addCleanup(os.environ.pop, 'DISPLAY', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'DISPLAY', had)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill', 'start']), 1)
        self.assertIn('DISPLAY is not set', out.getvalue())
        self.assertFalse(Path(self.home, '.pill.pid').exists())

    def test_pill_start_when_already_running_starts_nothing(self):
        child = self.stand_in()
        Path(self.home, '.pill.pid').write_text(f'{child.pid}\n')
        real = subprocess.Popen

        def no_second_pill(*args, **options):
            return self.fail('no second pill may be started')
        subprocess.Popen = no_second_pill
        self.addCleanup(setattr, subprocess, 'Popen', real)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill', 'start']), 0)
        self.assertIn(f'The pill is already running (pid {child.pid})', out.getvalue())

    def test_pill_stop_ends_only_the_pill_process_and_clears_the_note(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill', 'stop']), 0)
        self.assertIn('The pill is not running.', out.getvalue())
        child = self.stand_in()
        Path(self.home, '.pill.pid').write_text(f'{child.pid}\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill', 'stop']), 0)
        self.assertIn('Stopped the pill.', out.getvalue())
        self.assertFalse(Path(self.home, '.pill.pid').exists())
        self.assertIsNone(router.pill_pid())

    def test_pill_status_and_its_default_word(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill', 'status']), 0)
        self.assertEqual(out.getvalue(), 'The pill is not running.\n')
        child = self.stand_in()
        Path(self.home, '.pill.pid').write_text(f'{child.pid}\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['pill']), 0)  # no word means status
        self.assertIn(f'The pill is running (pid {child.pid}).', out.getvalue())


class Doctor(IsolatedHome):
    """One line per part, each ok or needing attention, and the count at the end."""

    def setUp(self):
        super().setUp()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'probe_main': False,
                                                              'caps': {'one': 90}}))
        self.out = io.StringIO()
        had = os.environ.get('CODEX_CLI_PATH')
        os.environ.pop('CODEX_CLI_PATH', None)
        if had is None:
            self.addCleanup(os.environ.pop, 'CODEX_CLI_PATH', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'CODEX_CLI_PATH', had)
        for name in ('relay', 'installed_version', 'candidate_version', 'build_fingerprint', 'on_record',
                     'docker_image', 'routed_worker', 'pill_needs', 'pill_pid'):
            self.addCleanup(setattr, router, name, getattr(router, name))
        self.real = {name: getattr(router, name) for name in
                     ('relay', 'installed_version', 'candidate_version', 'build_fingerprint', 'on_record',
                      'docker_image', 'routed_worker', 'pill_needs', 'pill_pid')}
        router.relay = lambda: {'port': 8797}
        router.installed_version = lambda: '1.0'
        router.candidate_version = lambda: None
        router.build_fingerprint = lambda folder=None: 'fp1'
        router.on_record = lambda fingerprint: {'ok': True, 'tested': True, 'why': '', 'at': 1}
        router.docker_image = lambda image=None: (True, 'lab:image')
        router.routed_worker = lambda: True
        router.pill_needs = lambda: []
        router.pill_pid = lambda: 1234
        folder = Path(self.home, 'relay')
        folder.mkdir()
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(folder / 'key.pem'),
                        '-out', str(folder / 'cert.pem'), '-days', '30', '-subj', '/CN=doctor-test'], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def token(self, hours):
        """An invented access token whose only readable claim is its expiry."""
        payload = base64.urlsafe_b64encode(json.dumps({'exp': time.time() + hours * 3600}).encode()).decode()
        return f'invented-header.{payload}.invented-signature'

    def write_sign_in(self, name, token):
        folder = Path(self.home, 'profiles', name, 'codex')
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'auth.json').write_text(json.dumps({'tokens': {'access_token': token}}))
        return token

    def run_doctor(self, config=None):
        with contextlib.redirect_stdout(self.out):
            code = router.doctor(config or router.load_config())
        return code, self.out.getvalue()

    def test_every_part_ok_ends_all_good(self):
        token = self.write_sign_in('one', self.token(71))
        Path(self.home, 'relay-state.json').write_text(json.dumps({'accounts': {
            'one': {'used_pct': 40, 'plan': 'pro', 'updated_at': time.time() - 42},
            'main': {'used_pct': 10, 'updated_at': time.time()}}}))
        code, text = self.run_doctor()
        self.assertEqual(code, 0)
        self.assertIn('listening on 127.0.0.1:8797, newest reading', text)
        self.assertIn('days left', text)
        self.assertIn('worker stand-in', text)
        self.assertIn('CODEX_CLI_PATH is unset', text)
        self.assertIn('signed in (its token has 7', text)
        self.assertNotIn(token, text, 'no part of the token may be printed')
        self.assertIn('40% used, read', text)
        self.assertIn('cap 90%', text)
        self.assertIn('profile main', text)
        self.assertIn("the session's own account", text)
        self.assertIn('not running', text.split('session app')[1][:40])
        self.assertIn('running (pid 1234)', text)
        self.assertIn('the image lab:image is present', text)
        self.assertIn('routing on, build check on', text)
        self.assertEqual(text.splitlines()[-1], 'all good')
        self.assertNotIn('needs attention', text)

    def test_a_relay_that_is_not_running_needs_attention(self):
        router.relay = lambda: None
        code, text = self.run_doctor({'order': []})
        self.assertEqual(code, 1)
        self.assertIn('not running (start it with: codex-relay start)', text)
        self.assertEqual(text.splitlines()[-1], '1 item needs attention')

    def test_a_certificate_near_its_end_is_flagged_and_one_without_a_home_too(self):
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout',
                        str(Path(self.home, 'relay', 'key.pem')), '-out', str(Path(self.home, 'relay', 'cert.pem')),
                        '-days', '2', '-subj', '/CN=doctor-test'], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        code, text = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('days left (restart the relay to renew it)', text)
        Path(self.home, 'relay', 'cert.pem').unlink()
        code, text = self.run_doctor()
        self.assertIn('no certificate yet', text)

    def test_an_unverified_or_missing_build_needs_attention_with_the_next_one_beside_it(self):
        router.on_record = lambda fingerprint: None
        router.candidate_version = lambda: '2.0'
        code, text = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('needs attention, 1.0, not tested yet', text)
        self.assertIn('next offered: 2.0, not tested yet', text)
        router.build_fingerprint = lambda folder=None: None
        code, text = self.run_doctor()
        self.assertIn('the app is not installed where the router expects it', text)

    def test_the_worker_stand_in_is_checked_against_the_environment(self):
        code, text = self.run_doctor()
        self.assertIn('in place, CODEX_CLI_PATH is unset', text)
        os.environ['CODEX_CLI_PATH'] = router.WRAPPER
        code, text = self.run_doctor()
        self.assertIn('in place, CODEX_CLI_PATH names it', text)
        os.environ['CODEX_CLI_PATH'] = '/somewhere/else/entirely'
        code, text = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('CODEX_CLI_PATH names another program', text)
        real = router.WRAPPER
        router.WRAPPER = '/no/such/codex-worker'
        self.addCleanup(setattr, router, 'WRAPPER', real)
        code, text = self.run_doctor()
        self.assertIn('is missing', text)

    def test_a_profile_without_a_sign_in_needs_attention(self):
        self.make_profile('one')  # no sign-in file
        code, text = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('profile one', text)
        self.assertIn('not signed in, no reading yet, cap 90%', text)

    def test_an_expired_token_and_one_without_a_readable_expiry_are_reported_plainly(self):
        self.write_sign_in('one', self.token(-2))
        code, text = self.run_doctor()
        self.assertIn('its token ran out 2', text)
        self.assertEqual(code, 0)
        self.write_sign_in('one', 'invented.not-a-real-jwt.invented')
        code, text = self.run_doctor()
        self.assertIn('its token carries no readable expiry', text)

    def test_a_reading_whose_share_is_not_a_number_does_not_stop_the_report(self):
        self.write_sign_in('one', self.token(5))
        Path(self.home, 'relay-state.json').write_text(json.dumps({'accounts': {
            'one': {'used_pct': 'garbage', 'updated_at': time.time()}}}))
        code, text = self.run_doctor()
        self.assertEqual(code, 0)
        self.assertIn('profile one', text)
        self.assertIn('no reading yet', text)

    def test_the_session_account_is_listed_only_when_it_is_probed_or_read(self):
        self.write_sign_in('one', self.token(5))
        code, text = self.run_doctor()
        self.assertNotIn('profile main', text, 'not probed and no reading: not the relay\'s business')
        Path(self.home, 'relay-state.json').write_text(json.dumps(
            {'accounts': {'main': {'used_pct': 10, 'updated_at': time.time()}}}))
        code, text = self.run_doctor()
        self.assertIn('profile main', text)
        self.assertIn("the session's own account, 10% used", text)
        Path(self.home, 'relay-state.json').write_text(json.dumps({'accounts': {}}))
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'probe_main': True}))
        code, text = self.run_doctor()
        self.assertIn("the session's own account, no reading yet", text)

    def test_the_session_app_is_judged_from_its_recorded_process(self):
        child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)',
                                  '--ignore-certificate-errors-spki-list=PIN'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        Path(self.home, '.session.pid').write_text(f'{child.pid}\n')
        code, text = self.run_doctor({'order': []})
        self.assertEqual(code, 0)
        self.assertIn(f'running (pid {child.pid}), key pinned, worker routed', text)
        other = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(other.wait)
        self.addCleanup(other.terminate)
        Path(self.home, '.session.pid').write_text(f'{other.pid}\n')
        code, text = self.run_doctor({'order': []})
        self.assertEqual(code, 1)
        self.assertIn('but started without the router', text)

    def test_docker_and_the_image_are_checked_with_a_short_timeout(self):
        seen = []

        class Done:
            returncode = 0
        real_run = subprocess.run
        router.docker_image = self.real['docker_image']

        def fake_run(command, **options):
            if command[:3] == ['docker', 'image', 'inspect']:
                seen.append((command, options.get('timeout')))
                return Done()
            return real_run(command, **options)
        subprocess.run = fake_run
        self.addCleanup(setattr, subprocess, 'run', real_run)
        self.assertEqual(router.docker_image(), (True, router.TEST_IMAGE))
        self.assertEqual(seen, [(['docker', 'image', 'inspect', router.TEST_IMAGE], 5)],
                         'the image is inspected with a short timeout')

        def no_docker(command, **options):
            raise FileNotFoundError('docker')
        subprocess.run = no_docker
        self.assertEqual(router.docker_image(), (False, 'docker is not installed'))

        class Unreachable:
            returncode = 1
            stderr = b'docker: Cannot connect to the Docker daemon at unix:///var/run/docker.sock'
        subprocess.run = lambda command, **options: Unreachable()
        self.assertEqual(router.docker_image(), (False, 'Cannot connect to the Docker daemon'))
        router.docker_image = lambda image=None: (False, 'docker is not installed')
        code, text = self.run_doctor({'order': []})
        self.assertEqual(code, 1)
        self.assertIn('docker is not installed (the offline build test needs it)', text)

    def test_the_settings_line_says_what_is_switched_off(self):
        self.write_sign_in('one', self.token(5))
        code, text = self.run_doctor({'order': ['one'], 'route': False, 'update_check': False})
        self.assertIn('routing off ("route": false), build check off ("update_check": false)', text)
        self.assertEqual(code, 0)

    def test_the_pill_line_lists_what_it_is_missing(self):
        router.pill_pid = lambda: None
        router.pill_needs = lambda: ['DISPLAY is not set', 'xdotool is not installed']
        code, text = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn('not running; missing: DISPLAY is not set, xdotool is not installed', text)
        router.pill_needs = lambda: []
        code, text = self.run_doctor()
        self.assertIn('not running (chatgpt-router pill start)', text)

    def test_pill_needs_reports_a_screen_that_cannot_be_checked(self):
        had = os.environ.get('DISPLAY')
        os.environ['DISPLAY'] = ':99'
        if had is None:
            self.addCleanup(os.environ.pop, 'DISPLAY', None)
        else:
            self.addCleanup(os.environ.__setitem__, 'DISPLAY', had)
        router.pill_needs = self.real['pill_needs']
        real_note = router.screen_note
        self.addCleanup(setattr, router, 'screen_note', real_note)
        router.screen_note = lambda: 'the screen is not composited'
        self.assertEqual(router.pill_needs(), [], 'the pill starts and runs without compositing')
        router.screen_note = lambda: 'GTK bindings cannot be imported (ImportError)'
        self.assertIn('GTK bindings cannot be imported (ImportError)', router.pill_needs())
        os.environ.pop('DISPLAY', None)
        router.screen_note = real_note
        self.assertEqual([note for note in router.pill_needs() if 'GTK' in note], [],
                         'nothing is imported without a display')

    def test_a_screen_that_is_not_composited_is_a_note_on_an_ok_pill_row(self):
        self.write_sign_in('one', self.token(71))
        Path(self.home, 'relay-state.json').write_text(json.dumps({'accounts': {
            'one': {'used_pct': 40, 'plan': 'pro', 'updated_at': time.time() - 42},
            'main': {'used_pct': 10, 'updated_at': time.time()}}}))
        real_note = router.screen_note
        self.addCleanup(setattr, router, 'screen_note', real_note)
        router.screen_note = lambda: 'the screen is not composited'
        code, text = self.run_doctor()
        self.assertEqual(code, 0)
        self.assertIn("ok, running (pid 1234) (the screen is not composited: the pill's corners "
                      'will not be transparent)', text)
        self.assertNotIn('missing', text)
        self.assertEqual(text.splitlines()[-1], 'all good')


class StatusFromRelay(IsolatedHome):
    """With the relay running, the status table and its JSON come from the relay's own
    notes: no worker is started."""

    def setUp(self):
        super().setUp()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'two', 'three', 'main'],
                                                              'probe_main': False, 'caps': {'one': 90}}))
        Path(self.home, 'relay-state.json').write_text(json.dumps({'accounts': {
            'one': {'used_pct': 40, 'plan': 'pro', 'resets_at': 1797896216, 'updated_at': time.time(),
                    'limit_reached': False, 'reset_credits': 2},
            'two': {'used_pct': 100, 'plan': 'pro', 'updated_at': time.time(), 'limit_reached': True,
                    'reset_credits': 0},
            'main': {'used_pct': 10, 'updated_at': time.time(), 'limit_reached': False}}}))
        for name in ('relay', 'probe_all'):
            self.addCleanup(setattr, router, name, getattr(router, name))
        router.relay = lambda: {'port': 8797}
        router.probe_all = lambda config: self.fail('no worker may be started while the relay runs')

    def test_the_table_comes_from_the_notes_with_caps_and_moves_on_at(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['status']), 0)
        text = out.getvalue()
        self.assertIn('CAP  MOVES ON AT', text)
        self.assertIn('one      ok          pro   40%   60%   90%  10%', text)
        self.assertIn('two      ok          pro   100%  0%    100% 0%', text)
        self.assertIn('three    no reading  -     -     -     100% 0%', text)
        self.assertIn('main     ok          -     10%   90%   100% 0%', text)
        self.assertIn("Readings from the relay's own notes; no worker was started.", text)

    def test_a_reset_time_that_is_not_a_number_never_reaches_the_table(self):
        Path(self.home, 'relay-state.json').write_text(json.dumps({'accounts': {
            'one': {'used_pct': 40, 'plan': 'pro', 'resets_at': 'not a number', 'updated_at': time.time()}}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['status']), 0)
        self.assertIn('one      ok          pro   40%   60%   90%  10%          -', out.getvalue())
        reply = {'id': 1, 'result': {'rateLimits': {'planType': 'pro',
                                                    'primary': {'usedPercent': 40, 'resetsAt': 'not a number'}}}}
        self.assertIsNone(router.classify(reply)['resets_at'], 'a worker reply gets the same guard')

    def test_the_json_rows_carry_the_caps_and_the_relay_facts(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['status', '--json']), 0)
        rows = {row['name']: row for row in json.loads(out.getvalue())}
        one = rows['one']
        self.assertEqual((one['state'], one['used_pct'], one['cap'], one['moves_on_at']), ('ok', 40, 90, 10))
        self.assertEqual((one['reset_credits'], one['limit_reached']), (2, False))
        self.assertEqual((one['resets_at'], one['plan']), (1797896216, 'pro'))
        two = rows['two']
        self.assertEqual((two['used_pct'], two['limit_reached'], two['moves_on_at']), (100, True, 0))
        for key in ('state', 'plan', 'used_pct', 'resets_at', 'reason', 'name', 'window_class'):
            self.assertIn(key, one, 'the keys the pill reads are all there')
        self.assertEqual(rows['three']['state'], 'no reading')

    def test_without_the_relay_the_worker_is_asked_as_before(self):
        router.relay = lambda: None
        results = {'one': {'state': 'ok', 'plan': 'pro', 'used_pct': 40, 'resets_at': None, 'reason': None,
                           'reset_count': 1, 'windows': [], 'credits_available': None, 'ordinary_allowed': True,
                           'spend_blocked': None}}
        router.probe_all = lambda config: results
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['status', '--json']), 0)
        one = next(row for row in json.loads(out.getvalue()) if row['name'] == 'one')
        self.assertEqual((one['used_pct'], one['cap'], one['moves_on_at']), (40, 90, 10))
        self.assertEqual((one['reset_credits'], one['limit_reached']), (1, False),
                         'a probed row maps its own facts onto the same keys')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['status']), 0)
        self.assertIn('one      ok          pro   40%   60%   90%  10%', out.getvalue())
        self.assertNotIn("the relay's own notes", out.getvalue())


class AddRemove(IsolatedHome):
    """Adding a profile and taking one back out, both reversible."""

    def setUp(self):
        super().setUp()
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'caps': {'one': 80}}))
        self.calls, self.out = [], io.StringIO()
        for name in ('launch', 'focus', 'is_running', 'windows'):
            self.addCleanup(setattr, router, name, getattr(router, name))

        class Child:
            pid = 4242
        self.opened = []
        router.launch = lambda name, extra: (self.opened.append(name)
                                             or self.calls.append(('launch', name, extra)) or Child())
        router.focus = lambda name: False
        router.is_running = lambda name: False
        router.windows = lambda name: ['0x1'] if name in self.opened else []

    def test_add_creates_the_profile_ranks_it_before_main_and_opens_its_window(self):
        with contextlib.redirect_stdout(self.out):
            self.assertEqual(router.main(['add', 'two']), 0)
        text = self.out.getvalue()
        self.assertEqual(self.calls, [('launch', 'two', [])])
        self.assertEqual(sorted(part.name for part in Path(self.home, 'profiles', 'two').iterdir()),
                         sorted(router.PARTS))
        self.assertEqual(oct(Path(self.home, 'profiles', 'two', 'codex').stat().st_mode & 0o777), '0o700')
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()),
                         {'order': ['one', 'two', 'main'], 'caps': {'one': 80}})
        self.assertIn('Opened "two"', text)
        self.assertIn('Sign in to ChatGPT inside that window; the sign-in stays in profile "two"', text)

    def test_add_appends_when_no_main_is_ranked(self):
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one']}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(router.main(['add', 'two']), 0)
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text())['order'], ['one', 'two'])

    def test_add_is_idempotent_in_the_order_but_still_opens_the_window(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(router.main(['add', 'one']), 0)
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text())['order'], ['one', 'main'])
        self.assertEqual(self.calls, [('launch', 'one', [])])

    def test_add_when_the_app_exits_at_once_says_so_and_keeps_the_profile(self):
        router.windows = lambda name: []

        class Dead:
            pid = 4242

            def wait(self, timeout=None):
                return 0
        router.launch = lambda name, extra: self.calls.append(('launch', name, extra)) or Dead()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['add', 'two']), 1)
        text = out.getvalue()
        self.assertEqual(self.calls, [('launch', 'two', [])])
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn('The app for "two" exited at once and no window appeared', text)
        self.assertIn('remove it with chatgpt-router remove two', text)
        self.assertNotIn('Sign in to ChatGPT', text, 'there is no window to sign in inside')
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text())['order'], ['one', 'two', 'main'])
        self.assertTrue(Path(self.home, 'profiles', 'two').is_dir(), 'the profile folder stays for another try')

    def test_add_rejects_names_that_are_not_plain_profile_names(self):
        for name in ('main', 'Main', 'UPPER', 'a/b', 'a.b', '.hidden', 'a b', 'x' * 33, '', 'two/x'):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stdout(io.StringIO()):
                    router.main(['add', name])
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()), {'order': ['one', 'main'],
                                                                                 'caps': {'one': 80}})
        self.assertEqual(self.calls, [])
        self.assertFalse(Path(self.home, 'profiles').exists())

    def test_remove_refuses_while_the_window_or_the_recorded_process_is_alive(self):
        router.windows = lambda name: ['0x1']
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(router.main(['remove', 'one']), 2)
        router.windows = lambda name: []
        router.is_running = lambda name: True
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(router.main(['remove', 'one']), 2)
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text())['order'], ['one', 'main'])
        self.assertEqual(self.calls, [])

    def test_remove_moves_the_folder_aside_and_takes_the_name_out_of_the_order(self):
        self.make_profile('one')
        Path(self.home, 'profiles', 'one', 'codex', 'auth.json').write_text('{"tokens": {}}')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['remove', 'one']), 0)
        text = out.getvalue()
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()),
                         {'order': ['main'], 'caps': {'one': 80}})
        moved = next(Path(self.home, 'removed').iterdir())
        self.assertTrue(moved.name.startswith('one-'), moved.name)
        self.assertEqual((moved / 'codex' / 'auth.json').read_text(), '{"tokens": {}}')
        self.assertFalse(Path(self.home, 'profiles', 'one').exists())
        self.assertIn('Move the folder back to profiles/one to undo this', text)

    def test_remove_takes_the_name_out_of_the_order_before_the_folder_is_moved(self):
        self.make_profile('one')
        Path(self.home, 'config.json').write_text(json.dumps({'order': ['one', 'main'], 'caps': {'one': 80}}))
        config = router.load_config()
        Path(self.home, 'config.json').write_text('{became invalid while the command ran')
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(io.StringIO()):
                router.remove_profile('one', config)
        self.assertTrue(Path(self.home, 'profiles', 'one').exists(), 'not moved while its name is still ranked')
        self.assertEqual(list(Path(self.home).glob('removed')), [])

    def test_a_move_that_fails_puts_the_name_back_and_leaves_the_profile_ranked(self):
        self.make_profile('one')
        real_move = shutil.move

        def failing(source, target):
            raise OSError('cannot move it')
        shutil.move = failing
        self.addCleanup(setattr, shutil, 'move', real_move)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['remove', 'one']), 1)
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text()),
                         {'order': ['one', 'main'], 'caps': {'one': 80}})
        self.assertTrue(Path(self.home, 'profiles', 'one').exists())
        self.assertIn('could not be moved aside', out.getvalue())

    def test_remove_also_takes_a_name_that_has_no_folder(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['remove', 'one']), 0)
        self.assertEqual(json.loads(Path(self.home, 'config.json').read_text())['order'], ['main'])
        self.assertIn('is out of the order', out.getvalue())

    def test_remove_refuses_a_name_that_was_never_there(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(router.main(['remove', 'nope']), 1)
        self.assertIn('There is no profile "nope".', out.getvalue())


class Feed(unittest.TestCase):
    """The app's own signed feed: the parsers against made-up releases, the reading chain
    against stand-in fetch and verify calls, and the client against fake openers. No
    network is touched, and no gpgv is run."""

    OTHER = ('Types: deb\nURIs: https://other.example/deb\nSuites: old\nComponents: main\n'
             'Architectures: amd64\nSigned-By: /usr/share/keyrings/other.gpg\n')
    SOURCE = ('### THIS FILE IS AUTOMATICALLY CONFIGURED ###\nX-Repolib-Name: ChatGPT\nTypes: deb\n'
              'URIs: https://example.app/deb\nSuites: stable\nComponents: main\nArchitectures: amd64\n'
              'Signed-By: /usr/share/keyrings/chatgpt.gpg\n')

    def release(self, sha, size, name='main/binary-amd64/Packages'):
        return ('-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\nOrigin: ChatGPT\nSuite: stable\n'
                f'SHA256:\n {sha} {size} {name}\n {sha} {size} other/binary-amd64/Packages\n'
                '-----BEGIN PGP SIGNATURE-----\n\nwsBc\n-----END PGP SIGNATURE-----\n')

    def stanza(self, version, sha, size, package='chatgpt', arch='amd64', filename=None):
        return ('Package: %s\nVersion: %s\nArchitecture: %s\nFilename: %s\nSHA256: %s\nSize: %d\n'
                % (package, version, arch, filename or f'pool/main/c/chatgpt/chatgpt_{version}_amd64.deb', sha, size))

    def test_the_apps_own_source_is_found_among_the_deb822_files(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / 'a-other.sources').write_text(self.OTHER + '\n\n' + self.OTHER)
            (folder / 'z-chatgpt.sources').write_text(self.OTHER + '\n\n' + self.SOURCE)
            found = router.chatgpt_source(str(folder / '*.sources'))
            self.assertEqual(found, {'uris': ['https://example.app/deb'], 'suite': 'stable', 'component': 'main',
                                     'arch': 'amd64', 'signed_by': '/usr/share/keyrings/chatgpt.gpg'})
        self.assertIsNone(router.parse_sources(self.OTHER), 'not the app\'s stanza')
        self.assertIsNone(router.parse_sources(self.SOURCE.replace(
            'Signed-By: /usr/share/keyrings/chatgpt.gpg\n', '')), 'without a signing key nothing is trusted')

    def test_the_signed_body_is_taken_without_armor_or_signature(self):
        body = router.clearsigned_body(self.release('a' * 64, 100))
        self.assertNotIn('BEGIN PGP', body)
        self.assertIn('Suite: stable', body)
        self.assertIn('SHA256:', body)
        self.assertEqual(router.clearsigned_body('Suite: stable\n'), 'Suite: stable\n')

    def test_the_release_lists_the_index_for_this_machine_only(self):
        self.assertEqual(router.parse_release(router.clearsigned_body(self.release('a' * 64, 100)),
                                               'main', 'amd64'), [('a' * 64, 100, '')])
        gz = router.clearsigned_body(self.release('b' * 64, 90, 'main/binary-amd64/Packages.gz'))
        self.assertEqual(router.parse_release(gz, 'main', 'amd64'), [('b' * 64, 90, '.gz')])
        body = router.parse_release(router.clearsigned_body(self.release('a' * 64, 100)), 'universe', 'amd64')
        self.assertEqual(body, [], 'another component is not ours')
        self.assertEqual(router.parse_release(router.clearsigned_body(self.release('a' * 64, 100)), 'main', 'i386'),
                         [], 'another machine is not ours')

    def test_only_the_apps_own_wellformed_stanzas_are_offered(self):
        text = '\n\n'.join([self.stanza('1.0', 'a' * 64, 1000),
                            self.stanza('2.0', 'b' * 64, 2000, arch='all'),
                            self.stanza('3.0', 'c' * 64, 3000, package='chatgpt-docs'),
                            self.stanza('4.0', 'd' * 64, 4000, arch='arm64'),
                            self.stanza('5.0', 'not-a-sha', 5000),
                            self.stanza('6.0', 'e' * 64, 6000, filename='../../evil.deb')])
        entries = router.parse_packages(text)
        self.assertEqual(sorted(entries), ['1.0', '2.0'])
        self.assertEqual(entries['1.0'], {'filename': 'pool/main/c/chatgpt/chatgpt_1.0_amd64.deb',
                                          'sha256': 'a' * 64, 'size': 1000})

    def test_the_newest_version_is_chosen_the_way_the_package_manager_orders_them(self):
        self.assertEqual(router.newest({'1.2', '1.9', '1.10'}), '1.10')

    def through(self, pages, verify=None):
        source = {'uris': ['https://example.app/deb'], 'suite': 'stable', 'component': 'main',
                  'arch': 'amd64', 'signed_by': 'keyring.gpg'}

        def fetch(url, maximum):
            data = pages[url]
            if len(data) > maximum:
                raise ValueError('too large')
            return data
        return router.read_feed(source, fetch, verify or (lambda keyring, data: ''))

    def test_the_feed_offers_the_newest_package(self):
        packages = self.stanza('2.0', 'b' * 64, 2000) + '\n\n' + self.stanza('1.0', 'a' * 64, 1000)
        sha = hashlib.sha256(packages.encode()).hexdigest()
        pages = {'https://example.app/deb/dists/stable/InRelease': self.release(sha, len(packages)).encode(),
                 'https://example.app/deb/dists/stable/main/binary-amd64/Packages': packages.encode()}
        offered, why = self.through(pages)
        self.assertIsNone(why)
        self.assertEqual(offered, {'version': '2.0',
                                   'url': 'https://example.app/deb/pool/main/c/chatgpt/chatgpt_2.0_amd64.deb',
                                   'sha256': 'b' * 64, 'size': 2000})

    def test_a_compressed_index_is_read_the_same_way(self):
        raw = gzip.compress(self.stanza('2.0', 'b' * 64, 2000).encode())
        sha = hashlib.sha256(raw).hexdigest()
        pages = {'https://example.app/deb/dists/stable/InRelease':
                     self.release(sha, len(raw), 'main/binary-amd64/Packages.gz').encode(),
                 'https://example.app/deb/dists/stable/main/binary-amd64/Packages.gz': raw}
        offered, why = self.through(pages)
        self.assertEqual((offered or {}).get('version'), '2.0')

    def test_a_signature_that_does_not_verify_stops_everything(self):
        seen = []

        def fetch(url, maximum):
            seen.append(url)
            return b''
        source = {'uris': ['https://example.app/deb'], 'suite': 'stable', 'component': 'main',
                  'arch': 'amd64', 'signed_by': 'keyring.gpg'}
        offered, why = router.read_feed(source, fetch,
                                        lambda keyring, data: 'the feed index is not signed by the key this machine trusts')
        self.assertIsNone(offered)
        self.assertIn('not signed', why)
        self.assertEqual(seen, ['https://example.app/deb/dists/stable/InRelease'], 'nothing is read after it')

    def test_an_index_that_does_not_match_the_signed_release_is_refused(self):
        pages = {'https://example.app/deb/dists/stable/InRelease': self.release('a' * 64, 100).encode(),
                 'https://example.app/deb/dists/stable/main/binary-amd64/Packages': b'tampered'}
        offered, why = self.through(pages)
        self.assertIsNone(offered)
        self.assertIn('does not match the signed release', why)

    def test_a_verified_feed_without_the_app_is_reported(self):
        packages = self.stanza('2.0', 'b' * 64, 2000, package='chatgpt-docs')
        sha = hashlib.sha256(packages.encode()).hexdigest()
        pages = {'https://example.app/deb/dists/stable/InRelease': self.release(sha, len(packages)).encode(),
                 'https://example.app/deb/dists/stable/main/binary-amd64/Packages': packages.encode()}
        offered, why = self.through(pages)
        self.assertIsNone(offered)
        self.assertIn('offers no chatgpt package', why)

    def test_fetch_url_reads_at_most_the_maximum(self):
        opener = type('Opener', (), {})()
        opener.open = lambda url, timeout=None: FakePage(b'12345678901')
        real = router.feed_opener
        router.feed_opener = lambda: opener
        self.addCleanup(setattr, router, 'feed_opener', real)
        self.assertEqual(router.fetch_url('https://example.app/x', 20), b'12345678901')
        with self.assertRaises(ValueError):
            router.fetch_url('https://example.app/x', 10)

    def test_download_checked_writes_only_a_matching_package(self):
        data = b'package bytes'
        opener = type('Opener', (), {})()
        opener.open = lambda url, timeout=None: FakePage(data)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            target = folder / 'package.deb'
            router.download_checked('https://example.app/p.deb', target, hashlib.sha256(data).hexdigest(),
                                    len(data), opener=opener)
            self.assertEqual(target.read_bytes(), data)
            # a package that does not match the feed is refused, and nothing is left behind
            for sha, size in (('a' * 64, len(data)), (hashlib.sha256(data).hexdigest(), len(data) - 1)):
                refused = folder / 'refused.deb'
                with self.assertRaises(ValueError):
                    router.download_checked('https://example.app/p.deb', refused, sha, size, opener=opener)
                self.assertFalse(refused.exists())
                self.assertFalse(Path(str(refused) + '.part').exists())

    def test_a_redirect_to_another_host_is_refused_and_one_within_is_followed(self):
        handler = router.SameHostRedirect()
        request = urllib.request.Request('https://a.example/dists/stable/InRelease')
        followed = handler.redirect_request(request, None, 302, 'Found', {}, 'https://a.example/elsewhere')
        self.assertEqual(followed.full_url, 'https://a.example/elsewhere')
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(request, None, 302, 'Found', {}, 'https://b.example/elsewhere')

    def test_the_signature_is_checked_with_gpgv_and_missing_pieces_are_said_plainly(self):
        self.assertIn('is missing', router.verify_release('/no/such/keyring.gpg', b'signed'))
        with tempfile.TemporaryDirectory() as folder:
            keyring = Path(folder, 'keyring.gpg')
            keyring.write_bytes(b'key material')
            real_run = subprocess.run

            def no_gpgv(command, **options):
                raise FileNotFoundError('gpgv')
            subprocess.run = no_gpgv
            self.addCleanup(setattr, subprocess, 'run', real_run)
            self.assertEqual(router.verify_release(str(keyring), b'signed'), 'gpgv is not installed')

            class Refused:
                returncode = 1
            subprocess.run = lambda command, **options: Refused()
            self.assertIn('not signed by the key', router.verify_release(str(keyring), b'signed'))


if __name__ == '__main__':
    unittest.main()
