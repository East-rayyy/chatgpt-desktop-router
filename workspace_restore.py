"""Opt-in cold-start recovery of a saved Codex workspace, not a session recorder.

The private layout is in the login keyring. Never print thread, tab or file identifiers.
Uses native thread links, the X11 window manager and Codex accessibility controls.
"""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import quote, urlsplit
import uuid
import warnings

ROOT = Path(os.environ.get('CHATGPT_ROUTER_HOME') or Path.home()/'.local/share/chatgpt-router')
ENABLED = ROOT/'restore-workspace'
KEY = {'application': 'codex-icon-workspace-v1', 'profile': str(ROOT.resolve())}
APP = '/usr/lib/chatgpt/ChatGPT'


def require(value, message):
    if not value:
        raise SystemExit(message)
    return value


def run(*args):
    return subprocess.check_output(args, timeout=10, stderr=subprocess.DEVNULL, text=True).strip()


def wait(fn, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except (OSError, StopIteration, subprocess.SubprocessError, ValueError):
            pass
        time.sleep(.35)
    return None


def store():
    import secretstorage
    collection = secretstorage.get_default_collection(secretstorage.dbus_init())
    require(not collection.is_locked(), 'Unlock your login keyring to restore the workspace.')
    return collection


def preview_file(url):
    """Resolve only the user's loopback Python static server; never request the URL."""
    from urllib.parse import unquote
    v = urlsplit(url)
    require(v.scheme=='http' and v.hostname in ('localhost','127.0.0.1') and v.port,
            'Expected a local preview.')
    owners = set(re.findall(r'pid=(\d+)',run('ss','-Hlnpt','sport','=',str(v.port))))
    require(len(owners)==1,'Local preview server not uniquely identified.')
    proc = Path('/proc')/owners.pop()
    require(proc.stat().st_uid==os.getuid(),'Preview server owner changed.')
    args = (proc/'cmdline').read_bytes().split(b'\0')
    require(args[1:3]==[b'-m',b'http.server'] and not any(a.startswith((b'-d',b'--directory',b'--cgi')) for a in args[3:]),'Unknown preview server root.')
    root = (proc/'cwd').resolve(strict=True)
    path = (root/unquote(v.path).lstrip('/')).resolve(strict=True)
    if path.is_dir():path=(path/'index.html').resolve(strict=True)
    require(path.is_relative_to(root) and path.is_relative_to(Path.home()) and path.is_file(),'Local preview file unavailable.')
    return str(path)


def validate(rows):
    require(isinstance(rows, list) and 0 < len(rows) <= 16, 'Invalid saved workspace.')
    for row in rows:
        require(str(uuid.UUID(row['thread'])) == row['thread'], 'Invalid thread reference.')
        require(type(row['workspace']) is int and 0 <= row['workspace'] < 64, 'Invalid workspace.')
        items = row.get('tabs', [])
        if items:
            require(len(items) <= 20 and 0 <= row['selected'] < len(items), 'Invalid tab selection.')
        for item in items:
            if 'url' in item:
                url = item['url']
                v = urlsplit(url)
                require(v.scheme in ('http', 'https') and v.hostname and not v.username and not v.password
                        and not re.search(r'(?i)token|password|signature|secret|authorization|sessionid|code=|[\x00-\x20]', url),
                        'Unsupported or sensitive page address.')
                if 'preview_file' in item:
                    require(v.scheme=='http' and v.hostname in ('localhost','127.0.0.1') and v.port
                            and Path(item['preview_file']).is_relative_to(Path.home()),'Invalid local preview.')
                require(not v.query or re.fullmatch(r'v=\d+', v.query) or ('preview_file' in item and
                        re.fullmatch(r'(?:gallery|preview)=[a-zA-Z0-9_-]{1,16}',v.query)), 'Unsupported page query.')
                require(not v.fragment or re.fullmatch(r'[\w.-]{1,16}', v.fragment), 'Unsupported page fragment.')
                if v.scheme == 'http':
                    require(v.hostname in ('localhost','127.0.0.1') and v.port, 'Expected a local preview.')
            if 'file' in item:
                path = Path(item['file'])
                require(path.is_absolute() and path.resolve().is_relative_to(Path.home())
                        and path.suffix.lower() in ('.png','.jpg','.jpeg','.html','.htm')
                        and not re.search(r'[\x00-\x1f]', path.name), 'Missing or invalid preview file.')
            require('file' in item or 'url' in item, 'Missing tab reference.')
    return rows


def load():
    items = list(store().search_items(KEY))
    require(len(items) == 1, 'No unique workspace in your login keyring.')
    return validate(json.loads(items[0].get_secret()))


def save(rows):
    validate(rows)
    store().create_item('Codex workspace for icon launch', KEY, json.dumps(rows).encode(), replace=True)
    require(load() == rows, 'Workspace save did not verify.')
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    ENABLED.touch(mode=0o600)


def pid():
    p = int((ROOT/'.session.pid').read_text())
    proc = Path('/proc')/str(p)
    if proc.stat().st_uid != os.getuid() or os.readlink(proc/'exe') != APP or b'--type=' in (proc/'cmdline').read_bytes():
        raise ValueError('Not the expected desktop')
    return p


def windows():
    owner = str(pid())
    return {int(a[0],16):int(a[1]) for line in run('wmctrl','-lpG').splitlines()
            if (a:=line.split())[2] == owner and int(a[5]) > 600 and int(a[6]) > 400}


def children(x):
    return [child for i in range(min(90,x.get_child_count())) if (child:=x.get_child_at_index(i)) is not None]


def frames():
    owner = pid()
    root = A.get_desktop(0)
    result = children(next(x for x in children(root) if x.get_process_id() == owner))
    for f in result:
        f.clear_cache()
    return result


def controls(f, top=False):
    queue = [f]
    while queue:
        x = queue.pop()
        role = x.get_role_name()
        box = x.get_extents(A.CoordType.SCREEN)
        if top and box.y > 270:
            continue
        yield x, role, box
        if role == 'document web' and box.x > 0:
            continue  # never inspect children of a browser page
        if role not in ('paragraph','text','entry','static','terminal','password text'):
            queue.extend(reversed(children(x)))


def active(win):
    return int(run('xdotool','getactivewindow')) == win and win in windows()


def current(win):
    if active(win):
        focused = [f for f in frames() if f.get_state_set().contains(A.StateType.ACTIVE)]
        if len(focused) == 1:
            return focused[0]


def foreground(win):
    if not active(win):
        desktop = windows()[win]
        run('wmctrl','-s',str(desktop))
        require(wait(lambda: run('xdotool','get_desktop') == str(desktop), 4), 'Workspace did not activate.')
        run('wmctrl','-ia',hex(win))
    return require(wait(lambda:current(win),12), 'Codex did not take focus.')


def click(x):
    require(x and x.get_n_actions() and x.get_action_name(0) in ('select','click','press') and x.do_action(0),
            'Expected Codex control not available.')


def menu(f, title):
    return next((x for x,r,b in controls(f) if r=='menu item' and x.get_name()==title), None)


def new_window(win):
    f = foreground(win)
    before = set(windows())
    click(menu(f,'File'))
    item = wait(lambda:menu(f,'New Window'),5)
    require(active(win), 'Focus changed before New Window.')
    click(item)
    added = wait(lambda:set(windows())-before,20)
    require(added and len(added)==1, 'Could not identify a single new Codex window.')
    return added.pop()


def tabs(f):
    return [x for x,r,b in controls(f,True) if r=='page tab' and 0<b.y<165]


def page(f):
    return next((x.get_document_attributes().get('URI') for x,r,b in controls(f,True)
                 if r=='document web' and b.x>0), None)


def matches(f, row, name):
    if not f:
        return False
    top = list(controls(f,True))
    if not any(x.get_name()==name for x,t,b in top if t=='static' and 75<b.y<165):
        return False
    if 'selected_y' not in row:
        return True
    # An Electron document URI can keep its initial route after navigation. With several chats of one
    # name, the saved position tells them apart: the nearest entry of that name has to be the current
    # one. Nearest, not the exact spot: a new app version may place the list a few pixels off.
    entries = [(x,b.y) for x,t,b in controls(f) if t=='push button' and b.x>=75 and x.get_name()==name]
    nearest = min(entries, key=lambda entry: abs(entry[1]-row['selected_y']), default=None)
    return nearest is not None and nearest[0].get_attributes().get('current') in ('true','page')


def link(row, url=None):
    target = 'codex://threads/'+row['thread']
    return target if url is None else target+'?browserUrl='+quote(url,safe='')


def open_chat(win,row,name,url=None):
    foreground(win)
    run('/usr/bin/chatgpt',link(row,url))
    require(wait(lambda:matches(current(win),row,name),25), 'Could not confirm the requested chat.')


def opened(f,path,names):
    """The preview is the selected tab under one of `names`, or the page shows the file itself."""
    return (any(t.get_state_set().contains(A.StateType.SELECTED) and t.get_name() in names for t in tabs(f))
            or page(f)==path.as_uri())


def open_file(win,f,path,title=None):
    require(active(win), 'Codex focus lost.')
    run('xdotool','key','--window',str(win),'ctrl+p')
    def search():
        return next((x for x,t,b in controls(f) if t=='combo box' and 300<b.y<650
                     and 'command' in (x.get_name() or '').lower() and x.get_state_set().contains(A.StateType.FOCUSED)),None)
    field = wait(search,5)
    require(field and active(win), 'No verified file search box.')
    if field.get_character_count()>2:
        sel = field.get_selection(0) if field.get_n_selections()==1 else None
        require(sel and sel.start_offset==0 and sel.end_offset==field.get_character_count(), 'Previous search is not selected.')
    require(search()==field and active(win), 'File search lost focus.')
    subprocess.run(['xdotool','type','--window',str(win),'--file','-'],input=path.name,text=True,check=True,timeout=8)
    require(wait(lambda:field.get_text(0,-1).endswith(path.name),2), 'Search text not confirmed.')
    def result():
        hits = [x for x,t,b in controls(f) if t=='list item' and (x.get_name() or '').startswith(path.name)
                and path.parent.name in x.get_name() and b.x>300 and b.y>400]
        return hits[0] if len(hits)==1 else None
    item = wait(result,6)
    require(item and active(win), 'No unambiguous file result.')
    click(item)
    # A page preview is titled by the page, an image preview by its file name.
    names = (path.name,) if not title else (path.name, title)
    require(wait(lambda:opened(f,path,names),8), 'Preview did not open.')


def resize(win,f,target):
    def divider():
        hits = [b for x,t,b in controls(f,True) if t=='separator' and b.y<160 and b.height>600 and 'Value' in x.get_interfaces()]
        return hits[0].x+hits[0].width//2 if len(hits)==1 else None
    geo = dict(line.split('=',1) for line in run('xdotool','getwindowgeometry','--shell',str(win)).splitlines() if '=' in line)
    start = divider()
    end = int(geo['X'])+int(geo['WIDTH'])-target+1
    if (start is None or not active(win) or not 320 <= target <= int(geo['WIDTH'])-400
            or not int(geo['X']) < start < int(geo['X'])+int(geo['WIDTH'])):return False
    if abs(end-start)>2:
        y = int(geo['Y'])+320
        run('xdotool','mousemove',str(start),str(y))
        if not active(win) or 'WINDOW='+str(win) not in run('xdotool','getmouselocation','--shell').splitlines():return False
        try:
            run('xdotool','mousedown','1')
            for i in range(1,5):
                run('xdotool','mousemove',str(round(start+(end-start)*i/4)),str(y))
                time.sleep(.06)
        finally:
            run('xdotool','mouseup','1')
    return bool(wait(lambda:abs((divider() or 0)-end)<=2,3))


def served(item):
    """A saved local page can be reopened by address only while its own server still serves that file.
    Once that server is gone, the page's file is opened instead."""
    try:
        return urlsplit(item['url']).scheme=='http' and preview_file(item['url'])==item['preview_file']
    except (SystemExit, OSError, ValueError, subprocess.SubprocessError):
        return False


def restore_tabs(win,row,name):
    f = foreground(win)
    if tabs(f):
        raise SystemExit('Existing tabs left untouched; review them manually.')
    for index,item in enumerate(row['tabs']):
        url = item.get('url')
        if 'preview_file' in item and not served(item):
            url = None
        if url and urlsplit(url).scheme=='http' and 'file' in item:
            # Never assume that a process reusing the old local port is the preview server.
            url = None
        if url:
            open_chat(win,row,name,url)
            require(wait(lambda:page(f)==url,15), 'Check browser sign-in or navigation.')
        else:
            path = Path(item.get('file') or item['preview_file'])
            require(path.is_file(), 'Chats restored, but a preview file is missing.')
            open_file(win,f,path,item.get('page_title'))
        require(len(tabs(f))==index+1, 'Unexpected tab count.')
        time.sleep(.5)
    i = row['selected']
    if not tabs(f)[i].get_state_set().contains(A.StateType.SELECTED):click(tabs(f)[i])
    require(wait(lambda:tabs(f)[i].get_state_set().contains(A.StateType.SELECTED)), 'Tab selection not confirmed.')
    require(resize(win,f,row['width']), 'Panel width not confirmed.')


def titles(rows):
    folder = Path.home()/'.codex'
    candidates = [p for p in folder.glob('state_*.sqlite') if p.stem[6:].isdigit()]
    require(candidates, 'No local thread database found.')
    latest = max(candidates, key=lambda p:int(p.stem[6:]))
    db = sqlite3.connect(latest.as_uri()+'?mode=ro',uri=True)
    try:
        names = []
        for row in rows:
            record = db.execute('select name from threads where id=? and archived=0',(row['thread'],)).fetchone()
            require(record and record[0], 'A saved chat is missing or archived.')
            names.append(record[0])
        return names
    finally:
        db.close()


def restore(rows):
    ws = wait(windows,180)
    require(ws and len(ws)==1, 'Expected one new Codex window. Existing windows left alone.')
    names = titles(rows)
    win = next(iter(ws))
    require(wait(lambda:any(menu(f,'File') for f in frames()),45),
            'Codex is open but its controls are not readable (still loading, or started without accessibility on).')
    mapped = []
    try:
        for i,(row,name) in enumerate(zip(rows,names)):
            if i:win = new_window(win)
            mapped.append((win,row))
            foreground(win)
            run('wmctrl','-ir',hex(win),'-b','add,maximized_vert,maximized_horz')
            open_chat(win,row,name)
            print('Confirmed chat',i+1,flush=True)
        for (win,row),name in zip(mapped,names):
            if row.get('tabs'):restore_tabs(win,row,name)
    finally:
        for win,row in mapped:
            if win in windows():run('wmctrl','-ir',hex(win),'-t',str(row['workspace']))
    require(wait(lambda:all(windows().get(x)==r['workspace'] for x,r in mapped),6),'Check workspace assignments.')
    foreground(mapped[-1][0])
    print('Workspace restored.',flush=True)


def main():
    global A
    mode = sys.argv[1]
    if mode=='launch' and not ENABLED.is_file():return
    import gi
    gi.require_version('Atspi','2.0')
    from gi.repository import Atspi as A
    warnings.filterwarnings('ignore',category=DeprecationWarning)
    rows = load()
    if mode=='check':
        names = titles(rows)
        fs = frames()
        for row,name in zip(rows,names):
            hits = [f for f in fs if matches(f,row,name)]
            require(len(hits)==1,'A saved chat could not be matched to a unique window.')
            if row.get('tabs'):
                ts = tabs(hits[0])
                require(len(ts)==len(row['tabs']) and ts[row['selected']].get_state_set().contains(A.StateType.SELECTED),'Tab state changed.')
                for t,item in zip(ts,row['tabs']):
                    titled = {Path(item.get('file') or item['preview_file']).name}
                    if item.get('page_title'):titled.add(item['page_title'])
                    if 'file' in item:require(t.get_name() in titled,'File preview changed.')
                    # A local page whose server has gone is shown as its file instead.
                    if 'preview_file' in item:require(served(item) or t.get_name() in titled,'Local preview changed.')
                chosen=row['tabs'][row['selected']]
                if 'url' in chosen and 'file' not in chosen:
                    require(page(hits[0])==chosen['url'] or not served(chosen),'Selected browser address changed.')
        require(sorted(windows().values())==sorted(r['workspace'] for r in rows),'Workspace layout changed.')
        print('Saved layout matches the open chats, file previews, tab selection and workspace counts.')
    elif mode=='launch':restore(rows)
    else:raise SystemExit('Use check or launch.')


if __name__=='__main__':
    try:main()
    except Exception as error:raise SystemExit('Recovery stopped: '+type(error).__name__+'. Private layout retained.') from None
