"""Tests for tools/browser_bridge.py with a fake userscript client (no browser).

Run from the repo root:  python -I tools/test_browser_bridge.py -v
"""
import json
import pathlib
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import browser_bridge as bb  # noqa: E402

CRLF = chr(13) + chr(10)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http(method, path, data=None, headers=None, timeout=30):
    h = {"X-Claude-Bridge": "1", "Content-Type": "application/json"} if headers is None else headers
    req = urllib.request.Request(f"http://127.0.0.1:{bb.PORT}{path}", method=method, headers=h,
                                 data=json.dumps(data).encode() if data is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return r.status, (json.loads(body) if body[:1] in (b"{", b"[") else body)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class FakeTab:
    """What the userscript does: poll /next, run the command, post /result."""

    def __init__(self, tab, frame="top", page="p1", url="https://example.com/a", handler=None):
        self.tab, self.frame, self.page, self.url = tab, frame, page, url
        self.handler = handler or (lambda cmd: {"echo": cmd["op"]})
        self.got, self.stop = [], False

    def poll_once(self, wait=5):
        q = f"/next?wait={wait}&tab={self.tab}&frame={self.frame}&page={self.page}&url={self.url}&title=T"
        return http("GET", q)[1]

    def run(self):
        while not self.stop:
            d = self.poll_once(2)
            cmd = d.get("cmd")
            if cmd:
                self.got.append(cmd)
                try:
                    res = {"id": cmd["id"], "ok": True, "data": self.handler(cmd)}
                except LookupError as e:
                    res = {"id": cmd["id"], "ok": False, "error": str(e)}
                http("POST", "/result", res)

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self


def share(tab, url="https://example.com/a"):
    return http("POST", "/event", {"tab": tab, "frame": "top", "events": [{"type": "share", "url": url, "title": "A"}]})


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        bb.LOG_DIR = pathlib.Path(cls.tmp.name)
        bb.EVENT_LOG = bb.LOG_DIR / "bridge-events.jsonl"
        cls.srv = bb.make_server(free_port())
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        with bb.cv:
            bb.tabs.clear()
            bb.clients.clear()
            bb.unshared.clear()

    # ---------------------------------------------------------------- watch --tab follows child tabs
    def test_watch_follows_child_tabs(self):
        w = {"ta"}
        evs = [{"type": "click", "tab": "ta"},
               {"type": "click", "tab": "tx"},                                   # an unrelated tab
               {"type": "share", "tab": "tb", "reason": "child", "from": "ta"},  # opened from ta
               {"type": "page", "tab": "tb"},
               {"type": "share", "tab": "tc", "reason": "child", "from": "tb"},  # grandchild
               {"type": "share", "tab": "td", "reason": "child", "from": "tx"},  # child of the other tab
               {"type": "click", "tab": "tc"}]
        self.assertEqual([bb.follow(w, e) for e in evs], [True, False, True, True, True, False, True])
        self.assertEqual(w, {"ta", "tb", "tc"})
        self.assertTrue(bb.follow(None, {"type": "click", "tab": "tz"}))  # no --tab: every tab

    # ---------------------------------------------------------------- security
    def test_security(self):
        self.assertEqual(http("GET", "/ping", headers={})[0], 200)
        self.assertEqual(http("POST", "/cmd", {"op": "tabs"}, headers={"Content-Type": "application/json"})[0], 403)
        self.assertEqual(http("GET", "/next?tab=x", headers={})[0], 403)
        self.assertEqual(http("POST", "/cmd", {"op": "tabs"}, headers={"X-Claude-Bridge": "1", "Host": "evil.example:80"})[0], 403)
        self.assertEqual(http("OPTIONS", "/cmd", headers={})[0], 403)
        self.assertEqual(http("GET", "/file?path=FACTS.md")[0], 403)
        self.assertEqual(http("GET", "/file?path=cv/../FACTS.md")[0], 403)
        pdf = next((bb.REPO / "cv").rglob("*.pdf"), None)
        if pdf:
            self.assertEqual(http("GET", "/file?path=" + str(pdf.relative_to(bb.REPO)).replace("\\", "/"))[0], 200)
        code, body = http("GET", "/claude-bridge.user.js", headers={})
        self.assertEqual(code, 200)
        self.assertIn(b"==UserScript==", body)

    def test_no_shared_tab(self):
        code, res = http("POST", "/cmd", {"op": "snapshot"})
        self.assertEqual(code, 409)
        self.assertIn("Раздать доступ", res["error"])

    # ---------------------------------------------------------------- commands
    def test_roundtrip_and_default_tab(self):
        share("tA")
        a = FakeTab("tA", page="pa").start()
        time.sleep(0.2)
        share("tB", "https://example.com/b")  # shared later: becomes the default
        b = FakeTab("tB", url="https://example.com/b").start()
        time.sleep(0.2)
        t0 = time.time()
        res = bb.send({"op": "text", "timeout": 5})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["tab"], "tB")
        self.assertLess(time.time() - t0, 1.5, "long poll must deliver at once")
        res = bb.send({"op": "text", "tab": "tA", "timeout": 5})
        self.assertEqual(res["tab"], "tA")
        self.assertEqual(len(a.got) + len(b.got), 2)
        tabs = bb.send({"op": "tabs"})["tabs"]
        self.assertEqual(set(tabs), {"tA", "tB"})
        a.stop = b.stop = True

    def test_timeout_not_executed_and_not_delivered_later(self):
        share("tC")
        res = bb.send({"op": "click", "selector": "#x", "timeout": 1})
        self.assertFalse(res["ok"])
        self.assertIs(res["executed"], False)
        self.assertIsNone(FakeTab("tC").poll_once(0)["cmd"], "a timed-out command must not run later")

    def test_navigation_keeps_commands(self):
        """navigate answers before the page leaves; the next command waits for the new page and reaches it,
        even while the old page's poll was still held when it unloaded."""
        share("tN")
        old = FakeTab("tN", page="old")
        old.start()
        time.sleep(0.3)
        res = bb.send({"op": "navigate", "url": "https://other.example/x", "timeout": 5})
        self.assertTrue(res["ok"], res)
        old.stop = True  # the old page leaves ...
        # ... but a poll of it may still arrive: it must not take the next command
        self.assertIsNone(old.poll_once(0)["cmd"])
        # a held poll whose page unloaded (socket closed by the browser) must not swallow a command either
        raw = socket.create_connection(("127.0.0.1", bb.PORT))
        raw.sendall(("GET /next?wait=10&tab=tN&frame=top&page=gone HTTP/1.1" + CRLF + f"Host: 127.0.0.1:{bb.PORT}" + CRLF
                     + "X-Claude-Bridge: 1" + CRLF + CRLF).encode())
        time.sleep(0.3)
        raw.close()
        out = {}
        sender = threading.Thread(target=lambda: out.setdefault("r", bb.send({"op": "text", "timeout": 8})))
        sender.start()
        time.sleep(1.0)  # the new page is still loading
        new = FakeTab("tN", page="new", url="https://other.example/x").start()
        sender.join(10)
        self.assertTrue(out["r"]["ok"], out["r"])
        self.assertEqual([c["op"] for c in new.got], ["text"])
        new.stop = True

    def test_command_waits_for_reconnect(self):
        share("tR")
        out = {}
        sender = threading.Thread(target=lambda: out.setdefault("r", bb.send({"op": "text", "timeout": 8})))
        sender.start()
        time.sleep(1.5)  # nobody polls: the page is loading
        t = FakeTab("tR", page="p2").start()
        sender.join(10)
        self.assertTrue(out["r"]["ok"], out["r"])
        t.stop = True

    def test_frame_search(self):
        share("tF")

        def top(cmd):
            raise LookupError("not found: #inframe")

        a = FakeTab("tF", handler=top).start()
        f = FakeTab("tF", frame="fx1", url="https://boards.greenhouse.io/embed/job_app", handler=lambda c: {"filled": True}).start()
        time.sleep(0.3)
        res = bb.send({"op": "fill", "selector": "#inframe", "value": "v", "timeout": 5})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["frame"], "fx1")
        res = bb.send({"op": "fill", "selector": "#a", "value": "v", "frame": "greenhouse", "timeout": 5})
        self.assertEqual(res["frame"], "fx1")
        self.assertEqual(bb.send({"op": "tabs"})["tabs"]["tF"]["frames"][0]["frame"], "fx1")
        a.stop = f.stop = True

    # ---------------------------------------------------------------- events
    def test_events_unshare_and_log(self):
        last = http("GET", "/events?since=999999999")[1]["last"]
        share("tE")
        http("POST", "/event", {"tab": "tE", "frame": "top", "events": [
            {"type": "click", "el": {"tag": "button", "text": "Next"}},
            {"type": "input", "field": {"label": "Message"}, "value": "x" * 5000},
            {"type": "bogus"}]})
        evs = http("GET", f"/events?since={last}")[1]["events"]
        self.assertEqual([e["type"] for e in evs], ["share", "click", "input"])
        self.assertLessEqual(len(evs[2]["value"]), 4000)
        http("POST", "/event", {"tab": "tE", "frame": "top", "events": [{"type": "unshare"}]})
        self.assertNotIn("tE", bb.send({"op": "tabs"})["tabs"])
        d = FakeTab("tE").poll_once(0)  # a poll that was already on its way
        self.assertTrue(d["unshared"])
        self.assertNotIn("tE", bb.send({"op": "tabs"})["tabs"])
        logged = [json.loads(x) for x in bb.EVENT_LOG.read_text(encoding="utf-8").splitlines()]
        self.assertIn("unshare", [r["type"] for r in logged])

    def test_events_long_poll_wakes(self):
        last = http("GET", "/events?since=999999999")[1]["last"]
        threading.Timer(0.5, lambda: share("tW")).start()
        t0 = time.time()
        r = http("GET", f"/events?since={last}&wait=10")[1]
        self.assertLess(time.time() - t0, 3)
        self.assertEqual(r["events"][0]["type"], "share")

    def test_command_logged(self):
        share("tL")
        t = FakeTab("tL").start()
        bb.send({"op": "fill", "selector": "#a", "value": "hello", "timeout": 5})
        t.stop = True
        recs = [json.loads(x) for x in bb.EVENT_LOG.read_text(encoding="utf-8").splitlines()]
        cmd = [r for r in recs if r["type"] == "command"][-1]
        self.assertEqual(cmd["cmd"]["value"], "hello")
        self.assertTrue(cmd["ok"])

    def test_cli_value_file(self):
        f = pathlib.Path(self.tmp.name) / "msg.txt"
        f.write_text("﻿Привіт", encoding="utf-8")
        opts, pos = bb.parse(["fill", "#m", "--value-file", str(f), "--tab", "t1"])
        self.assertEqual(pos, ["fill", "#m"])
        self.assertEqual(opts["value_file"], str(f))

    def test_autofill_plan_file_values(self):
        plans = json.loads(bb.AUTOFILL.read_text(encoding="utf-8"))
        with_file = next((p for p in plans if not p.get("done") and any(s.get("file") for s in p["steps"])), None)
        if with_file:
            plan = bb.find_plan(with_file["match"])
            step = next(s for s in plan["steps"] if s.get("file"))
            self.assertTrue(step["value"])


class LauncherTest(unittest.TestCase):
    """Folders bound to «▸ Claude» (no console is opened: Popen is replaced)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = bb.LAUNCHERS, bb.subprocess.Popen
        bb.LAUNCHERS = pathlib.Path(self.tmp.name) / "launchers.json"
        self.calls = []
        bb.subprocess.Popen = lambda args, **kw: self.calls.append((args, kw))

    def tearDown(self):
        bb.LAUNCHERS, bb.subprocess.Popen = self.old
        self.tmp.cleanup()

    def test_bind_launch_unbind(self):
        self.assertFalse(bb.bind_folder("relative/path")["ok"])
        self.assertFalse(bb.bind_folder(self.tmp.name + "/missing")["ok"])
        r = bb.bind_folder(self.tmp.name, "proj")
        self.assertTrue(r["ok"])
        lid = r["launcher"]["id"]
        self.assertEqual(bb.bind_folder(self.tmp.name)["launchers"].__len__(), 1)  # same folder: replaced
        self.assertFalse(bb.launch_claude(lid, 'x" & calc')["ok"])  # tab ids only
        self.assertFalse(bb.launch_claude("nope", "tabc")["ok"])
        bb.os.environ.update(NO_COLOR="1", FORCE_COLOR="0", AI_AGENT="x")
        try:
            res = bb.launch_claude(lid, "tabc12")
        finally:
            for k in ("NO_COLOR", "FORCE_COLOR", "AI_AGENT"):
                bb.os.environ.pop(k, None)
        if not res["ok"] and "not found" in res["error"]:
            self.skipTest("claude CLI not installed")
        self.assertTrue(res["ok"], res)
        args, kw = self.calls[-1]
        self.assertEqual(kw["cwd"], str(pathlib.Path(self.tmp.name).resolve()))
        self.assertNotIn("--continue", args)  # a temp folder has no conversation
        self.assertIn("tabc12", args[-1])
        self.assertIn("watch --tab tabc12", args[-1])  # asks to run Monitor on this tab's events
        self.assertNotIn("CLAUDECODE", kw["env"])
        for k in ("NO_COLOR", "FORCE_COLOR", "AI_AGENT"):  # an MCP-started bridge has these; Claude would draw white
            self.assertNotIn(k, kw["env"])
        self.assertTrue(bb.unbind_folder(lid)["ok"])
        self.assertFalse(bb.unbind_folder(lid)["ok"])

    def test_project_dir_name(self):
        d = bb.claude_project_dir("Z:\\no_such\\folder.x")
        self.assertIsNone(d)


if __name__ == "__main__":
    unittest.main()
