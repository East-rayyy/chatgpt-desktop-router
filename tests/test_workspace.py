"""Exercise icon dispatch without opening any real app or keyring."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import workspace_restore as restore


class Icon(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.env = dict(PATH=f'{tmp.name}:/usr/bin:/bin', HOME=tmp.name,
                        CHATGPT_ROUTER_HOME=tmp.name, XDG_RUNTIME_DIR=tmp.name)
        shutil.copy2(ROOT/'chatgpt-icon', self.dir/'chatgpt-icon')
        for name, body in [('pgrep', 'test "$OPEN" = yes || test -s "$HOME/events"'),
                           ('chatgpt-router', 'echo "$1" >> "$HOME/events"; exit "${CODE:-0}"'),
                           ('chatgpt', 'echo "app $*" >> "$HOME/events"'),
                           ('notify-send', 'echo notified >> "$HOME/events"')]:
            path = self.dir/name
            path.write_text('#!/bin/sh\n'+body+'\n')
            path.chmod(0o700)
        (self.dir/'workspace_restore.py').write_text(
            'import os,sys\nwith open(os.environ["HOME"]+"/events", "a") as f: print(sys.argv[1],file=f)\n')

    def launch(self, *args, enabled=True, **extra):
        if enabled:
            (self.dir/'restore-workspace').touch()
        result = subprocess.run([self.dir/'chatgpt-icon', *args], env=dict(self.env, **extra), timeout=5)
        return result.returncode, (self.dir/'events').read_text().splitlines()

    def test_cold_launch(self):
        self.assertEqual(self.launch(), (0, ['session','launch']))

    def test_disabled(self):
        self.assertEqual(self.launch(enabled=False), (0, ['session']))

    def test_cold_link_skips_workspace(self):
        self.assertEqual(self.launch('codex://threads/new'), (0, ['session','app codex://threads/new']))

    def test_handoff(self):
        self.assertEqual(self.launch('codex://threads/new', OPEN='yes'), (0, ['app codex://threads/new']))

    def test_launch_failure(self):
        self.assertEqual(self.launch(CODE='2'), (2, ['session','notified']))


class Layout(unittest.TestCase):
    def test_multiple_windows_left_alone(self):
        with patch.object(restore,'windows',return_value={1:0,2:0}):
            with self.assertRaisesRegex(SystemExit,'Existing windows'):
                restore.restore([])

    def test_deep_link_encodes_query(self):
        row = dict(thread='00000000-0000-4000-8000-000000000001',workspace=0)
        self.assertEqual(restore.link(row,'https://example.org/a?v=1'),
                         'codex://threads/'+row['thread']+'?browserUrl=https%3A%2F%2Fexample.org%2Fa%3Fv%3D1')
        for bad in ['file:///etc/passwd','https://example.org/?token=test','https://user@example.org/']:
            with self.assertRaises(SystemExit):
                restore.validate([dict(row,tabs=[dict(url=bad)],selected=0,width=500)])

    def test_layout_order(self):
        rows = [dict(thread=str(restore.uuid.uuid4()),workspace=i) for i in [2,2,1]]
        rows[-1].update(tabs=[dict(url='https://example.org')],selected=0,width=636)
        with patch.object(restore,'windows',return_value={11:2,12:2,13:1}) as wins, \
             patch.object(restore,'titles',return_value=['A','B','C']), \
             patch.object(restore,'frames',return_value=[1]), patch.object(restore,'menu',return_value=True), \
             patch.object(restore,'foreground') as focus, patch.object(restore,'run'), \
             patch.object(restore,'open_chat') as chat, patch.object(restore,'restore_tabs') as panel, \
             patch.object(restore,'new_window',side_effect=[12,13]):
            wins.side_effect=[{11:0}]+[{11:2,12:2,13:1}]*12
            restore.restore(rows)
            self.assertEqual([x.args[0] for x in chat.call_args_list],[11,12,13])
            panel.assert_called_once_with(13,rows[-1],'C')
            self.assertEqual(focus.call_args.args,(13,))


if __name__=='__main__':
    unittest.main()
