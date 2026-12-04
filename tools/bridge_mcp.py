"""MCP server for the browser bridge: Claude sees and drives the Chrome tabs Yarik shares (Tampermonkey badge
«Claude: раздать доступ к вкладке»). A thin wrapper over tools/browser_bridge.py: every tool sends one command to
the local bridge on 127.0.0.1:8766 and starts the bridge first if it is not running.

Register (user scope):  claude mcp add -s user browser-bridge -- D:/browser_bridge/.venv/Scripts/python.exe -I D:/browser_bridge/tools/bridge_mcp.py
"""
import json
import os
import pathlib
import sys

import anyio
from mcp.server.fastmcp import FastMCP

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import browser_bridge as bb  # noqa: E402

INSTRUCTIONS = """Browser bridge: the Chrome tabs Yarik shares with you (badge bottom-left «Claude: раздать доступ к вкладке»).
Typical flow: tabs → snapshot (elements with refs like [data-cb-ref=r12]) → fill / select / click by that selector → snapshot again.
Without `tab`, a command goes to the shared tab Yarik used last. `frame`: top | frame id | part of the frame url (default: top, then each frame).
Yarik presses Send / Submit himself: click refuses send / submit buttons; never touch captchas. Passwords come as ***.
`events` returns what Yarik did in shared tabs (pages, clicks, typing, dialogs, selected text); pass `since` = the last `seq` you saw.
A `selection` event means Yarik highlighted that text: usually he wants you to look at it (explain, use or answer it).
If you were started with a prompt like «чекни вкладку tXXXX», call `tabs`, then `snapshot` / `text` for that tab, then
run the Monitor tool (persistent) on `python -I D:/browser_bridge/tools/browser_bridge.py watch --tab tXXXX` to see live events
(it also follows every tab opened from that tab: their events carry their own tab id, see `share` with reason child).
`bind_folder` binds a project folder to the badge's «▸ Claude» button (Claude opens there with --continue)."""

mcp = FastMCP("browser-bridge", instructions=INSTRUCTIONS)


def _call(cmd):
    """Send one command; start the bridge once if it is down."""
    cmd = {k: v for k, v in cmd.items() if v is not None and v != ""}
    if "timeout" in cmd:
        cmd["timeout"] = float(cmd["timeout"])
    res = bb.send(cmd)
    if res.get("down"):
        started = bb.start()
        if not started.get("ok", True) and not started.get("started"):
            return started
        res = bb.send(cmd)
    return res


async def run(cmd):
    res = await anyio.to_thread.run_sync(_call, cmd)
    return json.dumps(res, ensure_ascii=False, indent=1)


def target(tab, frame, timeout):
    return {"tab": tab, "frame": frame, "timeout": timeout}


@mcp.tool()
async def status() -> str:
    """Start the bridge if needed; its version, shared tabs and the default tab."""
    return json.dumps(await anyio.to_thread.run_sync(bb.start), ensure_ascii=False, indent=1)


@mcp.tool()
async def tabs() -> str:
    """Shared tabs: id, url, title, seconds since last seen, frames. `default` is the tab commands go to."""
    return await run({"op": "tabs"})


@mcp.tool()
async def events(since: int = 0, level: str = "key", wait: float = 0) -> str:
    """Events from shared tabs after `since` (seq). level: key (pages, shares, submits, dialogs, files, launches) or
    all (also clicks, typing, changes, new chat messages). wait: long-poll up to 25 s for new events."""
    def go():
        r = bb.request("GET", f"/events?since={int(since)}&wait={min(float(wait), 25)}", timeout=40)
        if r.get("down"):
            bb.start()
            r = bb.request("GET", f"/events?since={int(since)}&wait=0", timeout=10)
        if level == "key" and "events" in r:
            r["events"] = [e for e in r["events"] if e.get("type") in bb.KEY_TYPES]
        return r
    return json.dumps(await anyio.to_thread.run_sync(go), ensure_ascii=False, indent=1)


@mcp.tool()
async def snapshot(tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Form elements with refs (use selector `[data-cb-ref=r12]`), dialogs, frames (with their elements) and the
    start of the page text."""
    return await run({"op": "snapshot", **target(tab, frame, timeout)})


@mcp.tool()
async def text(selector: str = "", max: int = 20000, tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Visible text of the page or of one element."""
    return await run({"op": "text", "selector": selector, "max": max, **target(tab, frame, timeout)})


@mcp.tool()
async def fill(selector: str, value: str, tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Set an input / textarea / React-controlled field / contenteditable editor (LinkedIn) to `value`."""
    return await run({"op": "fill", "selector": selector, "value": value, **target(tab, frame, timeout)})


@mcp.tool()
async def click(selector_or_text: str, tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Click an element by CSS selector or by its visible text. Refused for send / submit buttons (Yarik presses those)."""
    return await run({"op": "click", "selector": selector_or_text, **target(tab, frame, timeout)})


@mcp.tool()
async def select(selector: str, text: str, tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Choose the option of a <select> whose text equals (or contains) `text`."""
    return await run({"op": "select", "selector": selector, "text": text, **target(tab, frame, timeout)})


@mcp.tool()
async def check(selector: str, checked: bool = True, tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Check or uncheck a checkbox."""
    return await run({"op": "check", "selector": selector, "checked": checked, **target(tab, frame, timeout)})


@mcp.tool()
async def radio(name: str, text: str, tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Pick the radio button in group `name` whose label equals (or starts with) `text`."""
    return await run({"op": "radio", "name": name, "text": text, **target(tab, frame, timeout)})


@mcp.tool()
async def upload(path: str, selector: str = "", tab: str = "", frame: str = "", timeout: float = 30) -> str:
    """Attach a file under cv/ (e.g. cv/CV.pdf) to a file input; without a selector, the CV-looking one."""
    return await run({"op": "upload", "path": path, "selector": selector, **target(tab, frame, timeout)})


@mcp.tool()
async def scroll(selector: str = "", tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Scroll an element (or the page) into view."""
    return await run({"op": "scroll", "selector": selector, **target(tab, frame, timeout)})


@mcp.tool()
async def navigate(url: str, tab: str = "", timeout: float = 20) -> str:
    """Load `url` in the shared tab (answers first, then leaves). Never repeat a navigate that timed out: check tabs."""
    return await run({"op": "navigate", "url": url, "tab": tab, "timeout": timeout})


@mcp.tool()
async def open_tab(url: str, tab: str = "", timeout: float = 20) -> str:
    """Open `url` in a new tab; it shares itself if it opens on the same host."""
    return await run({"op": "open", "url": url, "tab": tab, "timeout": timeout})


@mcp.tool()
async def eval_js(js: str, tab: str = "", frame: str = "", timeout: float = 20) -> str:
    """Run JavaScript in the page and return its value (an expression, or `(() => {...})()`)."""
    return await run({"op": "eval", "js": js, **target(tab, frame, timeout)})


@mcp.tool()
async def css(css: str, persist: bool = False, tab: str = "", timeout: float = 20) -> str:
    """Add CSS to the page; persist keeps it for this site on every load ("" with persist clears it)."""
    return await run({"op": "css", "css": css, "persist": persist, "tab": tab, "timeout": timeout})


@mcp.tool()
async def command(json_cmd: str) -> str:
    """Any bridge op as JSON, e.g. {"op":"wait","ms":1500} or {"op":"text","selector":"main","tab":"tabc12"}."""
    try:
        cmd = json.loads(json_cmd)
    except ValueError as e:
        return json.dumps({"ok": False, "error": f"bad json: {e}"})
    return await run(cmd)


@mcp.tool()
async def launchers() -> str:
    """Folders bound to the badge's «▸ Claude» button."""
    return await run({"op": "launchers"})


@mcp.tool()
async def bind_folder(folder: str = "", label: str = "") -> str:
    """Bind a project folder to the badge's «▸ Claude» button: pressing it (or Alt+Shift+C) shares the tab and
    opens `claude --continue "чекни вкладку ..."` in that folder. Default folder: this Claude session's folder."""
    return await run({"op": "bind", "folder": folder or os.getcwd(), "label": label})


@mcp.tool()
async def unbind_folder(id_or_folder: str) -> str:
    """Remove a bound folder (by launcher id or folder path)."""
    return await run({"op": "unbind", "id": id_or_folder})


if __name__ == "__main__":
    mcp.run()
