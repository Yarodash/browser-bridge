"""Browser bridge: Claude sees and drives only the Chrome tabs Yarik shares, through the Tampermonkey script
tools/claude-bridge.user.js (badge in the bottom-left corner: «Раздать доступ к вкладке» / «Забрать доступ»).
Yarik presses Send / Submit himself. Docs and examples: tools/BRIDGE.md.

  python -I tools/browser_bridge.py start          start in the background if not running and check it is up
  python -I tools/browser_bridge.py status | stop | serve (foreground)
  python -I tools/browser_bridge.py tabs           shared tabs and their frames
  python -I tools/browser_bridge.py watch [--tab ID] [--level key]   endless: one JSON line per event (Monitor);
                                                   with --tab also the tabs opened from that tab
  python -I tools/browser_bridge.py events [--since N]
  python -I tools/browser_bridge.py snapshot | text [selector] | fill <selector> <value> | click <selector|text> ...
  Options anywhere: --tab <id> (default: the shared tab Yarik used last), --frame top|<frame id>|<url part>,
  --timeout <s> (default 20), --value-file <path> (value read from a UTF-8 file).

Ops (run in the page): snapshot, text {selector}, navigate {url}, open {url}, fill/type {selector, value},
radio {name, text}, click {selector | text}, select {selector, value | text}, check {selector, checked},
upload {selector, path under cv/}, scroll {selector}, wait {ms}, eval {js}.
Without --frame, element ops try the top page first, then each frame of the tab (Greenhouse / Lever embeds).

Everything (events and commands) is appended to automation/logs/bridge-events.jsonl (gitignored).

Launchers: folders bound to the badge's «▸ Claude» button (automation/launchers.json). Pressing it shares the tab
and opens a new console in that folder with `claude --continue "<check tab ...>"` (without --continue when the folder
has no conversation yet). Ops: launchers, bind {folder, label}, unbind {id}, launch {id, tab}.

Safety: 127.0.0.1 only and the Host header is checked (no DNS rebinding); every endpoint except /ping and the
script download needs the header X-Claude-Bridge, which a web page cannot send without a CORS preflight (never
allowed); /file serves only files under cv/; the script refuses to click submit / send buttons.
"""
import collections
import itertools
import json
import hashlib
import os
import pathlib
import re
import secrets
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
REPO = pathlib.Path(__file__).resolve().parent.parent
HOST, PORT = "127.0.0.1", int(os.environ.get("CLAUDE_BRIDGE_PORT") or 8766)  # another port only for tests
VERSION = "2.1"
FILE_ROOT = (REPO / "cv").resolve()
USERSCRIPT = REPO / "tools" / "claude-bridge.user.js"
LOG_DIR = REPO / "automation" / "logs"          # gitignored: holds what Yarik types in shared tabs
EVENT_LOG = LOG_DIR / "bridge-events.jsonl"     # every event and every command, one JSON per line
SERVER_LOG = LOG_DIR / "browser-bridge.log"
BOOT = secrets.token_hex(3)   # command ids stay unique across bridge restarts
LIVE_S = 75                   # a shared tab without any request for this long is gone
FRAME_LIVE_S = 30
DEBUG = bool(os.environ.get("CLAUDE_BRIDGE_DEBUG"))
HOLD_S = 10                   # long poll: a command reaches the tab at once, also in throttled background tabs
MAX_HELD = 4                  # Chrome allows 6 connections per host: never hold more than 4 polls
DEFAULT_TIMEOUT = 20
KEY_TYPES = {"page", "active", "share", "unshare", "gone", "submit", "file", "dialog", "launch", "selection"}
EVENT_TYPES = KEY_TYPES | {"click", "input", "change", "mutation"}
SEARCH_OPS = {"fill", "type", "click", "select", "check", "radio", "upload", "text", "scroll"}

# Autofill plans (kept for old flows): automation/autofill.json = [{"match": "<url prefix>", "label", "vacancy",
#   "steps": [{"op": ..., "selector": ..., "value"|"text"|"path"|"ms"|"file": ...}]}]; "file" = value from that repo
#   file. GET /autofill?url= returns the plan; Claude runs its steps as ordinary commands.
AUTOFILL = REPO / "automation" / "autofill.json"


def find_plan(url):
    try:
        plans = json.loads(AUTOFILL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    best = None
    for p in plans:
        if p.get("done") or not p.get("match"):
            continue
        if url.split("#")[0].startswith(p["match"]) and (best is None or len(p["match"]) > len(best["match"])):
            best = p
    if best:
        best = json.loads(json.dumps(best))
        for s in best.get("steps", []):
            if s.get("file") and "value" not in s:
                f = (REPO / s["file"]).resolve()
                if REPO.resolve() in f.parents and f.is_file():
                    s["value"] = f.read_text(encoding="utf-8").strip()
    return best


LAUNCHERS = REPO / "automation" / "launchers.json"
TAB_RE = re.compile(r"^t[a-z0-9]{1,16}$")
# Variables of the Claude Code session that may have started the bridge: a new console must not look nested.
SESSION_ENV = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_SSE_PORT",
               "CLAUDE_CODE_SESSION", "CLAUDE_CODE_CHILD", "CLAUDE_CODE_MESSAGING")
# Never handed to a launched Claude: the bridge may run under an MCP server, whose environment has NO_COLOR=1 and
# FORCE_COLOR=0 (Claude then draws everything white), or under a shell / agent session.
NOT_INHERITED = {"NO_COLOR", "FORCE_COLOR", "AI_AGENT", "TRACEPARENT", "CLAUDE_EFFORT", "GIT_EDITOR", "SHELL", "SHLVL",
                 "MSYSTEM", "TERM", "PWD", "OLDPWD", "EXEPATH"}
launch_lock = threading.Lock()


def user_environment():
    """A fresh environment of the logged-in user (what a program started from the Start menu gets), not the bridge's
    own. Windows: CreateEnvironmentBlock. Elsewhere, or if that fails: the bridge's environment, cleaned."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            userenv, advapi, kernel = ctypes.WinDLL("userenv"), ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
            userenv.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
            userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            token, block = wintypes.HANDLE(), ctypes.c_void_p()
            if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008 | 0x0002, ctypes.byref(token)):  # QUERY|DUPLICATE
                raise OSError("OpenProcessToken failed")
            try:
                if not userenv.CreateEnvironmentBlock(ctypes.byref(block), token, False):
                    raise OSError("CreateEnvironmentBlock failed")
                env, ptr = {}, block.value
                while True:  # NAME=value strings, each ending in a NUL, then one more NUL (UTF-16)
                    item = ctypes.wstring_at(ptr)
                    if not item:
                        break
                    k, _, v = item.partition("=")
                    if k:
                        env[k] = v
                    ptr += (len(item) + 1) * 2
                userenv.DestroyEnvironmentBlock(block)
            finally:
                kernel.CloseHandle(token)
            if env.get("PATH") or env.get("Path"):
                return {k: v for k, v in env.items() if k.upper() not in NOT_INHERITED}
        except (OSError, AttributeError) as e:
            log("user environment not available, using the bridge's:", e)
    return {k: v for k, v in os.environ.items()
            if k.upper() not in NOT_INHERITED and not k.upper().startswith(SESSION_ENV)}


def load_launchers():
    try:
        data = json.loads(LAUNCHERS.read_text(encoding="utf-8"))
        return [d for d in data if isinstance(d, dict) and d.get("id") and d.get("folder")]
    except (OSError, ValueError):
        return []


def save_launchers(items):
    LAUNCHERS.parent.mkdir(parents=True, exist_ok=True)
    tmp = LAUNCHERS.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(LAUNCHERS)


def bind_folder(folder, label=None):
    f = pathlib.Path(str(folder or "").strip().strip('"')).expanduser()
    if not f.is_absolute() or not f.is_dir():
        return {"ok": False, "error": f"not an existing absolute folder: {folder}"}
    f = f.resolve()
    lid = hashlib.sha1(str(f).lower().encode()).hexdigest()[:6]
    with launch_lock:
        items = [d for d in load_launchers() if d["id"] != lid]
        entry = {"id": lid, "folder": str(f), "label": clip(str(label or f.name or str(f)), 40)}
        items.append(entry)
        save_launchers(items)
    return {"ok": True, "launcher": entry, "launchers": items}


def unbind_folder(key):
    with launch_lock:
        items = load_launchers()
        keep = [d for d in items if key not in (d["id"], d["folder"])]
        save_launchers(keep)
    return {"ok": len(keep) < len(items), "launchers": keep, **({} if len(keep) < len(items) else {"error": f"no launcher {key}"})}


def claude_project_dir(folder):
    """~/.claude/projects/<folder with every non-alphanumeric char as '-'>, matched case-insensitively."""
    root = pathlib.Path.home() / ".claude" / "projects"
    name = re.sub(r"[^A-Za-z0-9]", "-", folder)
    if (root / name).is_dir():
        return root / name
    try:
        return next((d for d in root.iterdir() if d.name.lower() == name.lower()), None)
    except OSError:
        return None


def launch_claude(lid, tab=""):
    """Open a new console in a bound folder: claude [--continue] "check the shared tab"."""
    entry = next((d for d in load_launchers() if d["id"] == lid), None)
    if not entry:
        return {"ok": False, "error": f"no launcher {lid}; bind a folder first"}
    tab = str(tab or "")
    if tab and not TAB_RE.match(tab):
        return {"ok": False, "error": "bad tab id"}
    folder = entry["folder"]
    if not pathlib.Path(folder).is_dir():
        return {"ok": False, "error": f"folder is gone: {folder}"}
    env = user_environment()
    exe = shutil.which("claude", path=env.get("Path") or env.get("PATH")) or shutil.which("claude") or str(pathlib.Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude"))
    if not pathlib.Path(exe).exists():
        return {"ok": False, "error": "claude CLI not found on PATH"}
    proj = claude_project_dir(folder)
    cont = bool(proj and any(proj.glob("*.jsonl")))
    # Only fixed text and the validated tab id go on the command line (never the page's url or title).
    watch_cmd = f"python -I {pathlib.Path(__file__).resolve().as_posix()} watch" + (f" --tab {tab}" if tab else "")
    prompt = (f"Чекни вкладку браузера{' ' + tab if tab else ''}, которой со мной поделились: MCP browser-bridge "
              f"(tabs, snapshot, text). Посмотри, что там открыто, и скажи, что видишь. Потом включи Monitor на "
              f"события этой вкладки (persistent, по строке JSON на событие): {watch_cmd} - и реагируй на то, что "
              f"я там делаю (переходы, клики, ввод, диалоги, новые сообщения).")
    args = [exe] + (["--continue"] if cont else []) + [prompt.replace(";", ",")]  # ';' splits wt's command line
    kw = {"cwd": folder, "env": env, "stdin": None, "stdout": None, "stderr": None, "close_fds": True}
    # Windows Terminal, not a bare console: a new conhost window has no virtual-terminal mode, and Claude then
    # draws everything without colours.
    wt = shutil.which("wt") if os.name == "nt" else None
    if wt:
        args = [wt, "-w", "new", "new-tab", "-d", folder] + args
    try:
        if os.name == "nt":
            base = (0 if wt else subprocess.CREATE_NEW_CONSOLE) | subprocess.CREATE_NEW_PROCESS_GROUP
            try:  # outlive the bridge's job object
                subprocess.Popen(args, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
            except OSError:
                subprocess.Popen(args, creationflags=base, **kw)
        else:
            term = shutil.which("x-terminal-emulator") or shutil.which("gnome-terminal")
            if not term:
                return {"ok": False, "error": "no terminal emulator found"}
            subprocess.Popen([term, "--"] + args, start_new_session=True, **kw)
    except OSError as e:
        return {"ok": False, "error": f"launch failed: {e}"}
    with cv:
        emit({"type": "launch", "tab": tab, "folder": folder, "label": entry["label"], "continue": cont})
    return {"ok": True, "launched": entry, "continue": cont, "tab": tab}


def clip(s, n):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    return s if len(s) <= n else s[: n - 1] + "…"


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


log_lock = threading.Lock()


def jsonl(rec):
    """Append to the event log; rotate at 20 MB."""
    with log_lock:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            if EVENT_LOG.exists() and EVENT_LOG.stat().st_size > 20_000_000:
                EVENT_LOG.replace(EVENT_LOG.with_suffix(".jsonl.1"))
            with EVENT_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            log("event log write failed:", e)


# ---------------------------------------------------------------------------------------------- state
cv = threading.Condition()  # guards everything below; notify_all on every change
tabs = {}       # tab id -> {"url", "title", "shared_at", "active_at", "seen"}
clients = {}    # (tab, frame) -> {"url", "title", "seen", "page", "gen", "queue": deque}
pending = {}    # command id -> {"state": "queued"|"delivered", "result"}
events = collections.deque(maxlen=5000)
unshared = {}   # tab id -> time: a poll that was already on its way must not register the tab again
counter = itertools.count(1)
seq = 0
held = 0


def new_client():
    return {"url": "", "title": "", "seen": 0, "page": "", "gen": 0, "queue": collections.deque(), "retired": set()}


def touch_tab(tab, now):
    t = tabs.get(tab)
    if t is None:
        t = tabs[tab] = {"url": "", "title": "", "shared_at": now, "active_at": 0, "seen": now}
    t["seen"] = now
    return t


def emit(ev):
    """Add an event (caller holds cv)."""
    global seq
    seq += 1
    ev = {"seq": seq, "ts": now_iso(), **ev}
    events.append(ev)
    cv.notify_all()
    jsonl(ev)
    return ev


def alive_tabs(now=None):
    now = now or time.time()
    return {t: v for t, v in tabs.items() if now - v["seen"] < LIVE_S}


def pick_tab(requested):
    with cv:
        alive = alive_tabs()
        if requested:
            return requested if requested in alive else None
        if not alive:
            return None
        return max(alive, key=lambda t: (alive[t]["active_at"], alive[t]["shared_at"]))


def tab_list():
    with cv:
        now = time.time()
        out = {}
        for t, v in alive_tabs(now).items():
            frames = [{"frame": f, "url": c["url"]} for (tt, f), c in clients.items()
                      if tt == t and f != "top" and now - c["seen"] < FRAME_LIVE_S]
            out[t] = {"url": v["url"], "title": v["title"], "seen_s": round(now - v["seen"]), "frames": frames}
        return out


def drop_tab(tab):
    tabs.pop(tab, None)
    for k in [k for k in clients if k[0] == tab]:
        clients.pop(k)
    cv.notify_all()


def reaper():
    while True:
        time.sleep(5)
        now = time.time()
        with cv:
            for t in [t for t, v in tabs.items() if now - v["seen"] >= LIVE_S]:
                info = tabs[t]
                drop_tab(t)
                emit({"type": "gone", "tab": t, "url": info["url"], "title": info["title"]})
            for k in [k for k, c in clients.items() if k[1] != "top" and now - c["seen"] >= FRAME_LIVE_S and not c["queue"]]:
                clients.pop(k, None)
            for t in [t for t, ts in unshared.items() if now - ts > 10]:
                unshared.pop(t, None)


def handle_events(body):
    """A batch of events from a shared tab or one of its frames."""
    tab, frame = str(body.get("tab", "")), str(body.get("frame", "top"))
    if not tab:
        return {"ok": False, "error": "tab"}
    now = time.time()
    with cv:
        for ev in body.get("events", [])[:100]:
            typ = ev.get("type")
            if typ not in EVENT_TYPES:
                continue
            if typ == "unshare":
                unshared[tab] = now
                drop_tab(tab)
            elif typ == "share":
                unshared.pop(tab, None)
            elif tab in unshared:
                continue
            if typ != "unshare":
                t = touch_tab(tab, now)
                if frame == "top" and typ in ("page", "share"):
                    t["url"], t["title"] = str(ev.get("url", "")), str(ev.get("title", ""))
                if typ in ("share", "active", "page", "click", "input", "selection"):
                    t["active_at"] = now  # commands without --tab go to the tab Yarik used last
            out = {"type": typ, "tab": tab, "frame": frame}
            if frame != "top":
                out["frame_url"] = clip(str(body.get("url", "")), 300)
            for k, v in ev.items():
                if k not in out:
                    out[k] = clip(v, 4000 if k in ("value", "text") else 1000) if isinstance(v, str) else v
            emit(out)
    return {"ok": True}


def peer_closed(sock):
    """True if the client closed the connection (its page went away while the poll was held)."""
    try:
        r, _, _ = select.select([sock], [], [], 0)
        return bool(r) and sock.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def poll(q, sock):
    """GET /next from a shared tab or frame -> (command or None, retry_ms, unshared)."""
    global held
    tab, frame, page = q.get("tab", ""), q.get("frame", "top"), q.get("page", "")
    now = time.time()
    with cv:
        if tab in unshared:
            return None, 1000, True
        t = touch_tab(tab, now)
        key = (tab, frame)
        c = clients.setdefault(key, new_client())
        if page in c["retired"]:  # this page answered "navigate" and is leaving: it gets nothing more
            return None, 1000, False
        if frame == "top" and c["page"] and c["page"] != page:  # a new page: the old page's frames are gone
            for k in [k for k in clients if k[0] == tab and k[1] != "top"]:
                clients.pop(k)  # live frames register again with their next poll
        c.update(url=q.get("url", ""), title=q.get("title", ""), seen=now, page=page)
        if frame == "top" and q.get("url"):
            t["url"], t["title"] = q["url"], q.get("title", "")
        c["gen"] += 1
        gen = c["gen"]
        cv.notify_all()  # an older held poll of this client (or of its previous page) returns now
        wait = min(float(q.get("wait", 0) or 0), HOLD_S)
        if held >= MAX_HELD or (frame != "top" and held >= MAX_HELD - 1):
            wait = 0
        end = now + wait
        held += 1
        try:
            while True:
                if clients.get(key) is not c or c["gen"] != gen or c["page"] != page:
                    return None, 0, False
                if c["queue"]:
                    if peer_closed(sock):
                        return None, 0, False
                    cmd = c["queue"].popleft()
                    if cmd["id"] in pending:
                        pending[cmd["id"]].update(state="delivered", page=page)
                    return cmd, 0, False
                rem = end - time.time()
                if rem <= 0:
                    return None, (0 if wait > 0 else 1000), False
                cv.wait(rem)
        finally:
            held -= 1


def send_to(key, cmd, timeout):
    """Queue a command for one client and wait for its result. A command is delivered at most once."""
    cid = f"{BOOT}-{next(counter)}"
    c = dict(cmd, id=cid)
    with cv:
        cl = clients.setdefault(key, new_client())
        cl["queue"].append(c)
        pending[cid] = {"state": "queued", "result": None, "key": key, "op": cmd.get("op")}
        cv.notify_all()
        end = time.time() + timeout
        while pending[cid]["result"] is None and time.time() < end:
            cv.wait(end - time.time())
        p = pending.pop(cid)
        if p["result"] is not None:
            res = dict(p["result"])
            res.pop("id", None)
            return {**res, "frame": key[1]}
        if p["state"] == "queued":
            try:
                cl["queue"].remove(c)
            except ValueError:
                pass
            return {"ok": False, "executed": False, "frame": key[1],
                    "error": f"the tab did not take the command in {timeout:g} s (closed, unshared or reloading); "
                             f"NOT executed. Check `tabs` and send it again."}
        return {"ok": False, "executed": "unknown", "frame": key[1],
                "error": f"the tab took the command but sent no result in {timeout:g} s (the page navigated or the op "
                         f"hangs); it may have run. Never repeat a navigate: check `tabs` first."}


def frames_for(tab, frame, op):
    now = time.time()
    with cv:
        frames = sorted((f for (t, f), c in clients.items() if t == tab and f != "top" and now - c["seen"] < FRAME_LIVE_S),
                        key=lambda f: -clients[(tab, f)]["seen"])
        if frame in (None, "", "auto"):
            keys = ["top"] + frames if op in SEARCH_OPS else ["top"]
        elif frame == "top":
            keys = ["top"]
        elif frame in frames:
            keys = [frame]
        else:
            keys = [f for f in frames if frame in clients[(tab, f)]["url"]]
    return [(tab, f) for f in keys]


def dispatch(tab, frame, cmd, timeout):
    op = cmd.get("op")
    keys = frames_for(tab, frame, op)
    if not keys:
        return {"ok": False, "error": f"no frame '{frame}' in tab {tab}; see `tabs`"}
    if op == "snapshot" and frame in (None, "", "auto"):  # top page plus every frame
        res = send_to(keys[0], cmd, timeout)
        subs = frames_for(tab, "", "fill")[1:]
        if res.get("ok") and subs:
            res["data"]["frames"] = []
            for k in subs:
                r = send_to(k, cmd, min(timeout, 6))
                res["data"]["frames"].append({"frame": k[1], **(r.get("data") or {"error": r.get("error")})})
        return res
    res = {}
    for i, k in enumerate(keys):
        res = send_to(k, cmd, timeout if i == 0 else min(timeout, 6))
        if res.get("ok") or not str(res.get("error", "")).startswith("not found"):
            return res
    return res


def run_command(body):
    op = body.get("op")
    if op in ("tabs", "status"):
        return 200, {"ok": True, "boot": BOOT, "version": VERSION, "tabs": tab_list(), "default": pick_tab(None)}
    if op == "autofill-plan":
        return 200, {"ok": True, "plan": find_plan(body.get("url", ""))}
    if op == "launchers":
        return 200, {"ok": True, "launchers": load_launchers()}
    if op == "bind":
        return 200, bind_folder(body.get("folder"), body.get("label"))
    if op == "unbind":
        return 200, unbind_folder(str(body.get("id") or body.get("folder") or ""))
    if op == "launch":
        return 200, launch_claude(str(body.get("id", "")), body.get("tab") or pick_tab(None) or "")
    tab = pick_tab(body.pop("tab", None))
    if not tab:
        return 409, {"ok": False, "tabs": tab_list(),
                     "error": "no shared tab: Yarik presses «Раздать доступ к вкладке» in the badge (bottom left)"}
    frame = body.pop("frame", None)
    timeout = float(body.pop("timeout", DEFAULT_TIMEOUT))
    t0 = time.time()
    res = dispatch(tab, frame, body, timeout)
    res["tab"] = tab
    jsonl({"ts": now_iso(), "type": "command", "tab": tab, "frame": res.get("frame"),
           "cmd": {k: clip(v, 2000) if isinstance(v, str) else v for k, v in body.items()},
           "ok": res.get("ok"), "error": res.get("error"), "ms": round((time.time() - t0) * 1000)})
    return 200, res


# ---------------------------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "ClaudeBridge/" + VERSION

    def _json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *a):
        if DEBUG:  # every request with its arrival time and duration (CLAUDE_BRIDGE_DEBUG=1)
            t0 = getattr(self, "_t0", time.time())
            log(f"[{time.strftime('%H:%M:%S', time.localtime(t0))}.{int(t0 % 1 * 1000):03d} +{time.time() - t0:.2f}s]",
                self.path[:90], fmt % a)
        elif not any(p in self.path for p in ("/next", "/event", "/result")):
            log(self.address_string(), fmt % a)

    def _allowed(self, needs_header=True):
        if (self.headers.get("Host") or "").lower() not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self._json(403, {"error": "bad Host header"})
            return False
        if needs_header and not self.headers.get("X-Claude-Bridge"):
            self._json(403, {"error": "missing X-Claude-Bridge header"})
            return False
        return True

    def do_OPTIONS(self):  # no CORS: web pages never get in
        self.send_response(403)
        self.end_headers()

    def do_GET(self):
        self._t0 = time.time()
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/ping":
            if self._allowed(False):
                self._json(200, {"ok": True, "boot": BOOT, "version": VERSION})
            return
        if u.path == "/claude-bridge.user.js":  # Tampermonkey installs and updates the script from here
            if self._allowed(False):
                data = USERSCRIPT.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            return
        if not self._allowed():
            return
        if u.path == "/next":
            if not q.get("tab"):
                return self._json(400, {"error": "tab"})
            cmd, retry, stop = poll(q, self.connection)
            try:
                return self._json(200, {"cmd": cmd, "retry": retry, "boot": BOOT, "unshared": stop})
            except OSError:  # the page went away meanwhile; a command was not handed out to a closed socket
                return None
        if u.path == "/events":
            since, wait = int(q.get("since", 0) or 0), min(float(q.get("wait", 0) or 0), 25)
            end = time.time() + wait
            with cv:
                if since > seq:  # the bridge restarted: start over
                    since = 0
                while seq <= since and time.time() < end:
                    cv.wait(end - time.time())
                evs = [e for e in events if e["seq"] > since]
                last = seq
            return self._json(200, {"boot": BOOT, "last": last, "events": evs[-500:]})
        if u.path == "/autofill":
            return self._json(200, {"plan": find_plan(q.get("url", ""))})
        if u.path == "/file":  # CV files for uploads
            p = (REPO / q.get("path", "")).resolve()
            if FILE_ROOT not in p.parents or not p.is_file():
                return self._json(403, {"error": "only files under cv/"})
            data = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf" if p.suffix == ".pdf" else "application/octet-stream")
            self.end_headers()
            self.wfile.write(data)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        self._t0 = time.time()
        if not self._allowed():
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > 5_000_000:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad json"})
        if self.path == "/result":  # from the userscript
            with cv:
                p = pending.get(body.get("id"))
                if p is not None:
                    p["result"] = body
                    if p["op"] == "navigate" and body.get("ok") and p["key"] in clients:
                        clients[p["key"]]["retired"].add(p.get("page"))  # the next command goes to the new page
                    cv.notify_all()
                else:
                    log("late result ignored:", clip(body, 200))
            return self._json(200, {"ok": True})
        if self.path == "/event":  # what happens in a shared tab
            return self._json(200, handle_events(body))
        if self.path == "/cmd":  # from Claude (CLI)
            if body.get("op") == "stop":
                self._json(200, {"ok": True, "stopping": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            code, res = run_command(body)
            return self._json(code, res)
        self._json(404, {"error": "not found"})


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows SO_REUSEADDR would let a second bridge bind the same port
    daemon_threads = True


def make_server(port=None):
    global PORT
    PORT = port or PORT
    srv = Server((HOST, PORT), Handler)
    threading.Thread(target=reaper, daemon=True).start()
    return srv


def serve(port=None):
    srv = make_server(port)
    log(f"browser bridge {VERSION} on http://{HOST}:{PORT} (boot {BOOT})")
    try:
        srv.serve_forever()
    finally:
        srv.server_close()


# ---------------------------------------------------------------------------------------------- CLI
def request(method, path, data=None, timeout=10.0):
    req = urllib.request.Request(f"http://{HOST}:{PORT}{path}", method=method,
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json", "X-Claude-Bridge": "1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}") | {"http": e.code}
        except ValueError:
            return {"ok": False, "http": e.code}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "down": True,
                "error": f"bridge not running ({e}); start it: python -I tools/browser_bridge.py start"}


def send(cmd):
    return request("POST", "/cmd", cmd, timeout=float(cmd.get("timeout", DEFAULT_TIMEOUT)) * 3 + 10)


def ping():
    r = request("GET", "/ping", timeout=2)
    return r if r.get("ok") else None


def start():
    if ping():
        return {"already_running": True, **send({"op": "status"})}
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(SERVER_LOG, "a", encoding="utf-8")
    args = [sys.executable, "-I", str(pathlib.Path(__file__).resolve()), "serve"]
    kw = {"stdin": subprocess.DEVNULL, "stdout": logf, "stderr": subprocess.STDOUT, "cwd": str(REPO), "close_fds": True}
    if os.name == "nt":
        # CREATE_NO_WINDOW, not DETACHED_PROCESS: a venv's python.exe is a launcher that starts the real
        # interpreter as a child; under DETACHED_PROCESS that child has no console to inherit and opens its own
        # visible window (bpo-41619). A hidden console is inherited, so nothing shows.
        base = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:  # leave the caller's job object, so closing the terminal or the tool does not kill the bridge
            subprocess.Popen(args, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:
            subprocess.Popen(args, creationflags=base, **kw)
    else:
        subprocess.Popen(args, start_new_session=True, **kw)
    for _ in range(50):
        time.sleep(0.1)
        if ping():
            return {"started": True, "log": str(SERVER_LOG), **send({"op": "status"})}
    return {"ok": False, "error": f"did not come up in 5 s; see {SERVER_LOG}"}


def follow(watched, e):
    """watch --tab: True if event e belongs to a watched tab. A tab opened from a watched tab (its `share` event has
    reason child and from = a watched tab) is watched from then on, and so are the tabs opened from it.
    watched: the set of watched tab ids (changed in place), or None for every tab."""
    if watched is None:
        return True
    if e.get("type") == "share" and e.get("from") in watched:
        watched.add(e.get("tab"))
    return e.get("tab") in watched


def watch(level="all", since=None, tab=None):
    """Endless: one JSON line per event, flushed at once (run it under Monitor). tab: only that tab's events, plus
    the tabs opened from it (followed automatically, see follow())."""
    types = KEY_TYPES if level == "key" else EVENT_TYPES
    watched = {tab} if tab else None
    boot, down = None, False
    if since is None:  # only new events; the recent ones only teach follow() which tabs were opened from the tab
        r = request("GET", "/events?since=0&wait=0")
        for e in r.get("events", []):
            follow(watched, e)
        since, boot = r.get("last", 0), r.get("boot")
        if watched and len(watched) > 1:
            print(json.dumps({"type": "bridge", "state": "following", "tabs": sorted(watched), "ts": now_iso()}), flush=True)
    while True:
        r = request("GET", f"/events?since={since}&wait=25", timeout=35)
        if "events" not in r:
            if not down:
                print(json.dumps({"type": "bridge", "state": "down", "ts": now_iso()}), flush=True)
                down = True
            time.sleep(3)
            continue
        if boot and r["boot"] != boot:  # restarted: its event numbers start again from 1
            print(json.dumps({"type": "bridge", "state": "restarted", "ts": now_iso()}), flush=True)
            boot, since, down = r["boot"], 0, False
            continue
        if down:
            print(json.dumps({"type": "bridge", "state": "up", "ts": now_iso()}), flush=True)
            down = False
        boot = r["boot"]
        for e in r["events"]:
            if follow(watched, e) and e["type"] in types:  # follow() first: it must see every share event
                print(json.dumps(e, ensure_ascii=False), flush=True)
        since = max(since, r["last"])


ARGS = {"navigate": ["url"], "open": ["url"], "text": ["selector"], "fill": ["selector", "value"],
        "type": ["selector", "value"], "click": ["selector"], "select": ["selector", "text"],
        "check": ["selector"], "upload": ["selector", "path"], "scroll": ["selector"], "wait": ["ms"],
        "eval": ["js"], "radio": ["name", "text"], "autofill-plan": ["url"], "bind": ["folder", "label"],
        "unbind": ["id"], "launch": ["id"]}


def parse(argv):
    opts, pos, i = {}, [], 0
    while i < len(argv):
        if argv[i].startswith("--") and len(argv[i]) > 2:
            opts[argv[i][2:].replace("-", "_")] = argv[i + 1] if i + 1 < len(argv) else ""
            i += 2
        else:
            pos.append(argv[i])
            i += 1
    return opts, pos


def cli(argv):
    opts, pos = parse(argv)
    op, args = (pos[0] if pos else "status"), pos[1:]
    for k in [k for k in opts if k.endswith("_file")]:  # --value-file / --js-file: read the value from a file
        opts[k[:-5]] = pathlib.Path(opts.pop(k)).read_text(encoding="utf-8-sig")  # PowerShell may add a BOM
    if op == "serve":
        return serve(int(opts["port"]) if "port" in opts else None)
    if op == "watch":
        return watch(opts.get("level", "all"), int(opts["since"]) if "since" in opts else None, opts.get("tab"))
    if op == "start":
        out = start()
    elif op == "ping":
        out = ping() or {"ok": False, "error": "bridge not running"}
    elif op == "summary":  # one short line (Explorer Panels value)
        r = request("POST", "/cmd", {"op": "tabs"}, timeout=3)
        print("мост выключен" if r.get("down") else f"вкладок: {len(r.get('tabs') or {})}")
        return
    elif op == "events":
        out = request("GET", f"/events?since={int(opts.get('since', 0))}&wait={float(opts.get('wait', 0))}", timeout=40)
        if opts.get("level") == "key" and "events" in out:
            out["events"] = [e for e in out["events"] if e["type"] in KEY_TYPES]
    else:
        cmd = dict(opts)
        if op == "cmd":
            cmd.update(json.loads(args[0]))
        else:
            cmd["op"] = op
            cmd.update({k: v for k, v in zip(ARGS.get(op, []), args) if k not in cmd})
        if "timeout" in cmd:
            cmd["timeout"] = float(cmd["timeout"])
        out = send(cmd)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    cli(sys.argv[1:]) if len(sys.argv) > 1 else serve()
