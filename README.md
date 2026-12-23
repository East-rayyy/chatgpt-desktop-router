# Account router for the ChatGPT desktop app

The ChatGPT desktop app (the one that hosts Codex) sends each model request to a small program on this machine
(the **relay**). The relay sends the request out under the first account in a ranked list that still has
allowance left. The app itself, your conversations, settings, Apps and Remote Control stay on the account the
app is signed in as.

It comes with a **quota pill** inside the app's window, and an **offline test** that a new app build has to pass
before anything is routed through it.

## Why this exists

I have more than one ChatGPT account, and I was tired of hitting a limit on one while another sat unused. This
router lets me keep working in a single ChatGPT window instead of signing out and back in. It only decides which
of my own accounts sends each turn. Every request is still a turn I started myself, by typing in the app.

That is all I use it for: Codex in the desktop app can draw on the allowance of more than one account, while the
rest of the app in the same window stays on my main account. Nothing else about my setup changes.

I'm not trying to get around anything with it. To be specific:

- It doesn't scrape, crawl, batch, or generate any traffic of its own. It carries the turns I start, one for
  one, nothing more.
- It doesn't make an account go further than it otherwise would. Each account is used exactly as much as if I had
  typed the same turn under it, and it's never run on paid credits.
- It isn't account sharing. The accounts are mine, signed in on my own machine, and nothing here can reach an
  account that isn't.

It's an unofficial personal tool, not an OpenAI product. Whether routing your own accounts this way fits the
terms you agreed to is your call to make for your own accounts; I made mine.

## What it does

- **Ranked routing.** Requests go to the first account that is signed in, has a current reading of its
  allowance, is not at its limit and is under its cap. An account at its limit is skipped, because OpenAI would
  then use paid credits.
- **The app keeps its own sign-in.** Conversations, history, settings, Apps and Remote Control all stay on the
  account the app is signed in as. Only the model request travels under another account.
- **Quota pill.** A small capsule inside the app's window showing which account is serving and how much it has
  left. Click it for each account's allowances and free resets. Shows only while the app is the front window.
- **Build test.** A new version of the app is tested offline, in a container with no network, before anything is
  routed through it. Nothing is ever installed by it.

## Requirements

- Linux, amd64, Debian or Ubuntu, with the ChatGPT desktop app installed from OpenAI's apt repository (the
  `.deb`). Tested with `26.1117.41037`.
- An X11 session (the pill follows the app's window through X11; it does not show on Wayland).
- Python 3.10 or newer with PyGObject (GTK 3).
- For the build test: Docker, and the lab image (see "Desktop updates").
- Two or more ChatGPT accounts with a Codex allowance. One of them is the account the app is signed in as.

## Install

Nothing here is packaged: it is a folder. In a terminal:

```sh
git clone <this repository> ~/chatgpt-desktop-lab
```

The commands below are run from that folder (`./codex-relay`, `./chatgpt-router`, `./quota-pill`). To have them
on your path, symlink them into `~/.local/bin`.

Then add your accounts:

```sh
./codex-relay start                                  # the relay; its certificate is made on first start
./chatgpt-router add NAME                            # opens a window on a new profile: sign in inside it
./chatgpt-router list                                # the ranked accounts
./chatgpt-router session                             # brings everything up and starts the app with routing
```

**Start the app through the router.** `chatgpt-router session` must be how the app is started for routing;
started any other way, it runs on its own sign-in as usual. To make the app's icon do that, install
`chatgpt.desktop` as `~/.local/share/applications/chatgpt.desktop` after putting your own path to
`chatgpt-icon` on its `Exec` line. It takes the place of the app package's own entry for the icon, the menu and
`codex://` links. With the app closed the icon runs `chatgpt-router session`; with it open, the icon hands a
link or file to the app as before.

## Saved workspace on icon launch

An optional X11 helper restores a **fixed snapshot**, not whatever was open at the last quit. It only runs on a cold icon launch with no arguments. Clicking the icon with the app running still hands off to the existing window. Direct `chatgpt-router session` starts do not run the helper.

The helper needs `python3-gi`, `gir1.2-atspi-2.0`, `python3-secretstorage`, an unlocked login keyring, `wmctrl`, `xdotool` and `ss`. The keyring holds the ordered thread IDs, zero-based workspace numbers and any saved page and preview references. No layout is shipped. To save one, call `workspace_restore.save(rows)` locally with a list of dictionaries containing `thread` (local thread UUID) and `workspace`. The last window gets focus. Optional `tabs` entries use `file` for local preview paths or `url` for supported browser pages; supply a zero-based `selected` and a panel `width` in pixels. A local page with a file fallback opens the file, not a possibly unrelated service on a reused port. A local page with `preview_file` reopens by address while the user's own static server still serves that file, and opens the file once that server is gone. Only use non-sensitive page links: Codex receives them as command-line arguments. Do not put personal layouts in this repo.

`/usr/bin/python3 -I -B workspace_restore.py check` checks a saved layout against open windows. Remove the `restore-workspace` marker under the state directory to disable restore. This leaves the keyring item intact.

The helper reads the app through the accessibility API. A recent app build exposes itself that way only when told so as it starts: the icon sets `ACCESSIBILITY_ENABLED=1` for a launch that restores, and `config.json` needs `"extra_args": ["--force-renderer-accessibility"]`. Without both the helper stops after 45 seconds, reports that Codex's controls are not readable, and leaves the app open.

Thread links open chats; the File menu creates separate windows. Recovery uses file search and moves focus and the mouse, so leave input idle during startup. This depends on the English UI, display geometry, available workspaces, accessible controls and the local thread index. If a check fails, the app stays open and the layout may be partial. Unsaved page state, scroll position, logins and running servers are not restored.

## Everyday use

```sh
./chatgpt-router status          # every account: allowance, cap, reset time
./chatgpt-router set NAME 80     # pass NAME over once it has used 80% of its allowance; 100 clears the cap
./chatgpt-router doctor          # one line per part: relay, build, profiles, session app, pill
./codex-relay log                # the last requests: model, account, status; no content
./chatgpt-router pill stop       # the pill off; `pill start` brings it back
```

Settings are in `~/.local/share/chatgpt-router/config.json`:

```json
{"order": ["one", "two", "main"], "caps": {}, "probe_main": false,
 "update_check": true, "update_watch": true, "extra_args": []}
```

- `order` — the ranked accounts; the profile named `main` is the app's default profile.
- `caps` — a percentage of the weekly allowance per account at or above which it is passed over. 100 means never.
- `probe_main` — also read the session's own allowance for the pill. It starts a worker on your real Codex home
  every four minutes, so it is off unless you ask for it.
- `route` — `false` starts the app without routing (the off switch), applied at the next `session`.
- `pill` — `false` keeps `session` from starting the pill.
- `update_check`, `update_watch` — the build test at `session`, and the relay's own check of the next build.

Each extra account lives in `profiles/<name>/` under the same folder: its own Codex home, app data and window
state.

## Commands

```sh
./codex-relay start | stop | restart | status | log
./chatgpt-router session          # the app with routing
./chatgpt-router status | list    # allowances; the ranked accounts
./chatgpt-router set NAME PERCENT # a cap, live while the relay runs
./chatgpt-router seed NAME PERCENT [RESET_AT]   # note a reading nothing has reported yet
./chatgpt-router add | remove NAME              # a profile: sign in inside its own window; removed ones are kept
./chatgpt-router open            # the first profile with allowance, in its own window
./chatgpt-router pill start | stop | status
./chatgpt-router doctor
./chatgpt-router update status | check | retry | on | off   # the build test on record
./quota-pill                     # the pill itself; --describe prints what it would show, --demo made-up numbers
```

## How a request is placed

| Part | What it does |
|---|---|
| `codex-relay` | A small HTTPS relay on `127.0.0.1:8797`. For a model request it signs the request with the chosen account's sign-in and passes it on to OpenAI unchanged; everything else goes through untouched, including WebSockets. |
| `codex-worker` | The worker the app starts when `CODEX_CLI_PATH` names it. For `app-server` it starts the real worker with the backend address set to the relay and told to trust the relay's certificate. Any other call runs the real worker untouched. |
| `chatgpt-router` | The launcher. `session` starts the relay, runs the build test, starts the pill, then the app told to trust the relay's public key and nothing else. |
| `quota-pill` | The capsule inside the app's window. |
| `chatgpt-icon` | What the app's icon runs: `session` with the app closed, a hand-off with it open. |

An account is chosen for each model request: the first in your order that is signed in, whose sign-in was not
refused lately, has a current reading of its allowance, is not at its limit and is under its cap. Readings come
from OpenAI's own quota headers on each reply and from each account's worker every four minutes. A refusal that
is about the account moves the request to the next account before anything reaches the app; when none can take
it, it goes out on the session's own sign-in.

The worker keeps one WebSocket for turn after turn, so the choice is made when a stream opens. Once a later
reading says its account should no longer be used, the relay ends that stream at its next quiet moment and the
next request is routed again.

The app asks about its own allowance every quarter of an hour and stops offering to send at 100%. The relay
carries that question like a model request, so the account in use answers it.

The worker signs only what it sends to OpenAI's own address, so its requests to OpenAI's Apps (the account's
connectors) arrive at the relay without a sign-in and would be refused there. Those, and only those, go out
signed with the session's own sign-in, as they would have without the relay. A request that arrives with any
sign-in of its own is left exactly as it came.

## Desktop updates

A new app build can change what the router depends on, so nothing is routed through a build that has not been
tested. The test (`tests/update_probe.py`) runs the build offline in a container with no network and checks the
two things the relay needs from it. It runs on the first `session` after an app update, and the relay checks the
next build on OpenAI's signed feed every half hour so the answer is ready before that build is installed.

A build that fails, or that cannot be proven, gets the app started as without the router, and the reason is
said. `update status` and `update retry` say why a build could not be tested. Nothing is installed by any of
this.

Tested and ok for routing: `26.1117.41037` and `26.1215.41732`.

## Where things are

- Program: the folder you cloned.
- Settings and state: `~/.local/share/chatgpt-router/`. `config.json` (ranked accounts, caps), then
  `relay-state.json` (what is known about each allowance), `relay.jsonl` (one line per request, no content),
  `verified.json` (what is on record per app build), `pill.json` (where the pill was put), `seed.json` (a
  reading noted by hand), and `relay/` (the relay's certificate, this machine only).
- Each extra account: `profiles/<name>/` under the same folder.
- Relay: `https://127.0.0.1:8797` (this machine only).
- Tests: `python3 -I tests/test_relay.py && python3 -I tests/test_router.py`; the pill's own checks are
  `tests/pill_check.py`, which belongs on a private display:
  `xvfb-run -a -s "-screen 0 1000x700x24" python3 -I tests/pill_check.py`.

## Off, or back to plain

- Routing off, launcher kept: `"route": false` in `config.json`, then start the app again through `session`.
- Everything off: start the app the way you did before (its own icon once the installed `chatgpt.desktop` is
  deleted), then `./chatgpt-router pill stop` and `./codex-relay stop`. The app and its files are exactly as
  they were; nothing in the installed app is modified.

## Known limits

- An account whose allowance nothing has reported yet is not used until it has a reading. When no account has
  one, a request waits a few seconds for it instead of going out on the session's sign-in at once.
- The app's own allowance reading is only shown with `"probe_main": true`, which starts a worker on your real
  Codex home every four minutes.
- A reset that succeeds has never been seen: no test account had a free reset, so only the `noCredit` answer of
  the reset command was ever exercised.
- Remote Control was never paired with a phone through the relay. The session keeps its own sign-in and the
  relay carries WebSockets, which is what it needs.
- A limit reached in the middle of a streaming turn, and a sign-in expiring and being renewed by its account's
  worker, were never exercised.
- The newest build on the feed, `26.1215.41732`, was tested offline but never run end to end in the app.

## Privacy and what it touches

Everything here runs on your machine and talks only to OpenAI's own services, as your own accounts. There is no
telemetry and no other destination. The relay's socket binds to `127.0.0.1` only.

What it reads and keeps, so nothing is a surprise:

- **Your accounts' sign-in files.** Each account's `auth.json` (in that account's Codex home) is read into memory
  to sign that account's model requests, and is streamed into the offline build test, which has no network. It
  is never written by these tools, logged, or sent anywhere but OpenAI.
- **The session account's sign-in file** is read only to compare with incoming requests, so the relay re-signs
  nothing that did not come from the session's own worker.
- **The text of your turns is never stored here.** The relay passes each request through and records only the
  model, the account and the status.
- **Nothing in the installed app is modified.** The app is started with one flag that tells it to trust the
  relay's public key, and the icon's launcher entry is a user-level copy of the app's own with one line changed.
  Delete that copy and the app starts exactly as it did.

## License and status

I built this for my own machine and am sharing it as-is, for personal use. There's no support and no warranty,
and it depends on details of the ChatGPT desktop app that OpenAI can change in any release. It has been used on
one machine, on Ubuntu 22.04 with an X11 session, and is untested elsewhere.
