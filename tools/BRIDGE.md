# Browser bridge (Claude in Yarik's Chrome)

Yarik browses LinkedIn, Djinni, DOU, NoFluffJobs, JustJoin and career pages himself. In a tab he shares, Claude
sees what happens (pages, clicks, typing, dialogs, new messages) and can read the page, fill fields and attach a
CV. **Yarik presses Send / Submit himself**; the script refuses to click send / submit buttons and never touches
captchas.

Parts:
- `tools/browser_bridge.py`: local server on `127.0.0.1:8766` plus the CLI Claude uses.
- `tools/claude-bridge.user.js`: Tampermonkey script (thin: share switch, event stream, generic commands).

## Start

```
python -I tools/browser_bridge.py start     # starts in the background if not running, prints status
```
or double-click `start-bridge.bat` (project root) / `tools/start-bridge.cmd`, or press ▶ in the Explorer Panels
panel of this folder (`.explorer_components/panel.json`: bridge status, shared-tab count, start / stop, userscript
install, logs, tests). `status` checks it, `stop` stops it. Server log:
`automation/logs/browser-bridge.log`. After a reboot run `start` again; open tabs reconnect by themselves.

## Install / update the userscript (once per version)

1. Start the bridge (above).
2. In Chrome open **http://127.0.0.1:8766/claude-bridge.user.js**. Tampermonkey shows its install page:
   press **Install** / **Update** (it replaces the old "Claude browser bridge (Yarik)" 1.x).
3. Later versions: Tampermonkey picks them up from the same address (Dashboard → "Check for userscript updates",
   or open the address again).

## Use

Bottom-left on every page: a small grey button **«Claude: раздать доступ к вкладке»**. Nothing is sent from a
tab until it is pressed. A shared tab shows the status, (v2.9) its id (`t…`, the id Claude uses with `--tab`; a
click copies it) (подключена / выполняю / мост выключен / подключаюсь…) and
**«Забрать доступ»**. Access stays with the tab through reloads, links, SPA navigation, other domains and
back/forward, until the tab is closed or access is taken back. Frames inside a shared tab (Greenhouse, Lever,
Workable forms) work too; they have no badge of their own. Passwords and card fields are always sent as `***`.

(v2.6) A tab opened **from** a shared tab is shared at once, on any domain: a `target=_blank` link, a middle /
Ctrl / Shift click, "Open link in new tab", or a button that calls `window.open` (an ATS "Apply"). Tampermonkey
cannot see a tab's opener (and `rel=noopener` hides it), so each click in a shared tab leaves a token in GM
storage for 20 s; a brand-new tab that loads in that time takes it (one token per tab that opened). A tab
Yarik opens himself (Ctrl+T, then a URL or bookmark) does not. Its event is `share` with `reason: child` and
`from: <opener tab id>`.

## «▸ Claude»: open Claude Code in a folder to check the tab (v2.7)

Next to «раздать доступ» the badge has **«▸ Claude: <папка>»** and **«▾»**. The button (or **Alt+Shift+C** on the page)
shares the tab and has the bridge open a new console in the bound folder with
`claude --continue "Чекни вкладку браузера <tab id> ..., потом включи Monitor: ... watch --tab <tab id>"` (without `--continue` if that folder has no conversation in
`~/.claude/projects` yet). «▾» lists the bound folders: pick one, «×» unbinds, «+ привязать папку…» asks for a path.
Bindings live in `automation/launchers.json`. From any Claude session: the MCP tool `bind_folder` (default: that
session's folder), or `python -I tools/browser_bridge.py bind <folder> [label]` / `unbind <id>` / `launchers` /
`launch <id> [--tab ID]`. Only the fixed prompt and the tab id go on the command line, never the page's url or title.

## MCP server

`tools/bridge_mcp.py` exposes the bridge as MCP tools (`tabs`, `events`, `snapshot`, `text`, `fill`, `click`,
`select`, `check`, `radio`, `upload`, `scroll`, `navigate`, `open_tab`, `eval_js`, `css`, `command`, `status`,
`launchers`, `bind_folder`, `unbind_folder`); every tool starts the bridge if it is down. It runs from the project's
own venv (`.venv`, package `mcp`). Registered for all projects:

```
claude mcp add -s user browser-bridge -- D:/browser_bridge/.venv/Scripts/python.exe -I D:/browser_bridge/tools/bridge_mcp.py
```

## CLI for Claude

All commands: `python -I tools/browser_bridge.py <command> [args] [--tab ID] [--frame top|ID|url-part] [--timeout S]`.
Without `--tab`, a command goes to the shared tab Yarik used last. Results are JSON.

| Command | What |
|---|---|
| `start`, `status`, `stop`, `ping` | the server |
| `tabs` | shared tabs: url, title, frames |
| `watch [--level all\|key] [--tab ID]` | endless, one JSON line per event, flushed at once; run it under Monitor; `--tab`: only that tab **and every tab opened from it** (its `share` with `reason: child`, `from` = a watched tab; grandchildren too, also those opened shortly before the watch started: it prints `{"type":"bridge","state":"following","tabs":[...]}`) |
| `events [--since N] [--level key]` | recent events (the last 5,000 are kept in memory) |
| `snapshot` | form elements with refs (`[data-cb-ref=r12]`), dialogs, frames (each frame's elements too), page text |
| `text [selector]` | visible text of the page or an element (`--max 50000`) |
| `fill <selector> <value>` | inputs, textareas, React-controlled fields, contenteditable editors (LinkedIn) |
| `select <selector> <text>`, `check <selector>`, `radio <name> <text>` | choices |
| `upload [selector] <cv/...pdf>` | attaches a file from `cv/` to a file input (without a selector: the CV-looking one) |
| `click <selector or text>` | refused for send / submit buttons |
| `scroll [selector]`, `wait <ms>`, `eval <js>` | misc |
| `navigate <url>` | answers first, then leaves; the next command reaches the new page |
| `open <url>` | new tab, shared automatically (if it opens on the same host) |
| `autofill-plan <url>` | the plan for that URL from `automation/autofill.json` (Claude runs its steps as commands) |
| `cmd '<json>'` | any op as JSON, e.g. `cmd '{"op":"radio","name":"lvl","text":"B2"}'` |
| `cmd '{"op":"css","css":"...","persist":true}'` | (v2.5) add CSS to the page; `persist` keeps it for this site on every load, `"css":""` with persist clears it |

Long values from a file (no quoting trouble in PowerShell): `--value-file path` (also `--js-file`), e.g.
`python -I tools/browser_bridge.py fill "[data-cb-ref=r7]" --value-file outreach-style/drafts/<id>/post.txt`.

Element ops without `--frame` try the top page first, then each frame of the tab. A result carries `frame`.

### Events (`watch`)

One JSON per line: `seq`, `ts`, `type`, `tab`, `frame` (`top` or a frame id plus `frame_url`), and:

| type | level | fields |
|---|---|---|
| `share` / `page` | key | `url`, `title`, `summary` (h1 + start of the main text, ≤500 chars), `reason`: share, child (+ `from`), load, spa, bfcache, reconnect, frame |
| `active` | key | Yarik switched to this tab |
| `unshare`, `gone` | key | access taken back; tab closed (no requests for 75 s) |
| `submit` | key | a form was submitted: `form`, `button` |
| `file` | key | Yarik chose a file: `field`, `files` |
| `dialog` | key | a modal, alert, error or toast appeared: `kind`, `text` |
| `selection` | key | (v2.8) Yarik selected text (sent 0.7 s after the selection stops changing): `text`, `context` (the paragraph / block around it), `path`, or `field` when selected inside an input; never from password fields |
| `click` | all | `el`: tag, text, name, href, short CSS path |
| `input` | all | `field` (label, name, path) and the final `value`, after a 1.5 s pause or on leaving the field |
| `change` | all | select / checkbox / radio: `field`, `value`, `checked` |
| `mutation` | all | `kind: messages`, `text`: new messages in an open chat (at most one batch per 3 s) |

`watch` also prints `{"type": "bridge", "state": "down" | "up" | "restarted"}` when the bridge goes away or
comes back. Events and Claude's commands are appended to `automation/logs/bridge-events.jsonl` (gitignored,
rotated at 20 MB).

### Errors

- `no shared tab`: Yarik has not pressed «раздать доступ» (or the tab was closed).
- `did not take the command ... NOT executed`: safe to send again.
- `took the command but sent no result ... may have run`: check with `tabs` / `text` first; never repeat a navigate.
- `not found: <selector>`: no such element in the top page or any frame.
- `refused: ... looks like a send / submit button`: by design.

Timeouts are short (20 s by default). Commands never run twice and a timed-out command never runs later.

## Tests

- Python side: `python -I tools/test_browser_bridge.py -v`.
- Browser: `tools/bridge_test/` has a test site (React inputs, contenteditable, file input, Send button, pushState,
  dialog, chat messages, cross-origin iframe) that runs the real userscript through a small GM_* shim. See
  `tools/bridge_test/serve_test.py` and `tools/bridge_test/scenario.py` (ops plus a series of navigations with a
  command right after each).
