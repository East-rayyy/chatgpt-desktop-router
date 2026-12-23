"""Exercise icon dispatch without opening any real app or keyring."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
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
                           ('chatgpt-router', 'echo "$1${ACCESSIBILITY_ENABLED:+ exposed}" >> "$HOME/events"; exit "${CODE:-0}"'),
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
        self.assertEqual(self.launch(), (0, ['session exposed','launch']))

    def test_disabled(self):
        self.assertEqual(self.launch(enabled=False), (0, ['session']))

    def test_cold_link_skips_workspace(self):
        self.assertEqual(self.launch('codex://threads/new'), (0, ['session','app codex://threads/new']))

    def test_handoff(self):
        self.assertEqual(self.launch('codex://threads/new', OPEN='yes'), (0, ['app codex://threads/new']))

    def test_launch_failure(self):
        self.assertEqual(self.launch(CODE='2'), (2, ['session exposed','notified']))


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

    def test_a_local_page_falls_back_to_its_file_once_its_server_is_gone(self):
        class Tab:
            get_state_set = lambda self: SimpleNamespace(contains=lambda state: True)
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder)/'preview.html'
            page.write_text('page')
            def restore_page(server):
                seen = []
                def tabs(_):
                    seen.append(1)
                    return [] if len(seen) == 1 else [Tab()]
                gone = isinstance(server, BaseException)
                with patch.object(restore,'foreground',return_value=1), patch.object(restore,'tabs',side_effect=tabs), \
                     patch.object(restore,'preview_file',side_effect=server if gone else None,
                                  return_value=None if gone else server), \
                     patch.object(restore,'open_chat') as chat, patch.object(restore,'open_file') as file, \
                     patch.object(restore,'wait',return_value=True), patch.object(restore,'resize',return_value=True), \
                     patch.object(restore.time,'sleep'), \
                     patch.object(restore,'A',SimpleNamespace(StateType=SimpleNamespace(SELECTED=1)),create=True):
                    restore.restore_tabs(7,dict(tabs=[dict(url='http://127.0.0.1:8000/a.html?preview=one',
                                                           preview_file=str(page),page_title='Gallery')],
                                                selected=0,width=900),'A')
                return (chat.call_count, [call.args[2] for call in file.call_args_list],
                        [call.args[3] for call in file.call_args_list])
            self.assertEqual(restore_page(str(page)), (1, [], []))
            self.assertEqual(restore_page('/elsewhere/a.html'), (0, [page], ['Gallery']))
            self.assertEqual(restore_page(SystemExit('no such server')), (0, [page], ['Gallery']))

    def test_a_page_preview_is_recognised_by_its_page_title(self):
        class Tab:
            def __init__(self,name,selected): self.name,self.selected = name,selected
            get_name = lambda self: self.name
            get_state_set = lambda self: SimpleNamespace(contains=lambda state: self.selected)
        def window(tabs,shown):
            return patch.multiple(restore, tabs=lambda _: tabs, page=lambda _: shown)
        path = Path.home()/'site'/'index.html'
        cases = [([Tab('Gallery',True)],None,('index.html','Gallery'),True),
                 ([Tab('Gallery',False)],None,('index.html','Gallery'),False),
                 ([Tab('index.html',True)],None,('index.html',),True),
                 ([Tab(None,True)],None,('index.html',),False),
                 ([],path.as_uri(),('index.html',),True)]
        for tabs,shown,names,expected in cases:
            with patch.object(restore,'A',SimpleNamespace(StateType=SimpleNamespace(SELECTED=1)),create=True), \
                 window(tabs,shown):
                self.assertEqual(restore.opened(1,path,names), expected, [t.name for t in tabs])

    def test_a_chat_of_a_repeated_name_is_told_apart_by_its_nearest_entry(self):
        class Node:
            def __init__(self,role,name,y,current=None):
                self.role,self.name,self.y,self.current = role,name,y,current
            get_role_name = lambda self: self.role
            get_name = lambda self: self.name
            get_extents = lambda self,kind: SimpleNamespace(x=90,y=self.y,width=200,height=24)
            get_attributes = lambda self: {'current':self.current} if self.current else {}
        def window(current_y):
            nodes = [Node('static','Ads',114)] + [Node('push button','Ads',y,'page' if y==current_y else None)
                                                  for y in (300,372,640)]
            return patch.object(restore,'controls',return_value=[(n,n.role,n.get_extents(None)) for n in nodes])
        row = dict(thread=str(restore.uuid.uuid4()),workspace=0,selected_y=290)
        with window(300): self.assertTrue(restore.matches(1,row,'Ads'), 'the list moved 10 px and still matches')
        with window(372): self.assertFalse(restore.matches(1,row,'Ads'), 'another chat of that name is open')
        self.assertFalse(restore.matches(None,row,'Ads'))


if __name__=='__main__':
    unittest.main()
