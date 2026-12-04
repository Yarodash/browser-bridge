"""End-to-end check of the bridge with the local test site (tools/bridge_test/serve_test.py) open in one shared tab.

  1. start a test bridge on port 8770 and the test site (see serve_test.py),
  2. open http://127.0.0.1:8767/app/start in a browser and press «раздать доступ к вкладке»,
  3. CLAUDE_BRIDGE_PORT=8770 python -I tools/bridge_test/scenario.py

Checks the generic ops (React inputs, contenteditable, select, radio, checkbox, file upload, frames, refusal to
click Send) and a series of navigations (normal, link click, pushState, cross-origin, reload, back) with a command
sent right after each one.
"""
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import browser_bridge as bb  # noqa: E402

failures = []


def check(name, cond, info=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  -> {info}"), flush=True)
    if not cond:
        failures.append(name)


def cmd(**kw):
    kw.setdefault("timeout", 10)
    return bb.send(kw)


def text(sel):
    r = cmd(op="text", selector=sel, frame="top")
    return r.get("data", {}).get("text", "") if r.get("ok") else f"<{r.get('error')}>"


def ops():
    cmd(op="navigate", url="http://127.0.0.1:8767/app/start")
    time.sleep(0.5)
    r = cmd(op="fill", selector="#rname", value="Yaroslav Lukianets")
    check("React input fill", r.get("ok") and "Yaroslav Lukianets" in text("#rname-state"), r)
    cmd(op="fill", selector="#rcover", value="Line one\nLine two")
    check("React textarea fill", "state:17" in text("#rcover-state"), text("#rcover-state"))
    r = cmd(op="select", selector="#rlang", text="English")
    check("React select", r.get("ok") and "state:en" in text("#rlang-state"), r)
    r = cmd(op="fill", selector="#ce", value="Hello Anna,\nthanks for the reply!")
    check("contenteditable fill", "thanks for the reply" in text("#ce-mirror"), (r, text("#ce-mirror")))
    r = cmd(op="radio", name="lvl", text="B2")
    check("radio", r.get("ok") and r["data"]["checked"], r)
    r = cmd(op="check", selector="#agree")
    check("checkbox", r.get("ok") and r["data"]["checked"], r)
    r = cmd(op="upload", selector="#cvfile", path="cv/Yaroslav_Lukianets_CV.pdf")
    check("file upload (DataTransfer)", r.get("ok") and "Yaroslav_Lukianets_CV.pdf" in text("#cvname"), r)
    r = cmd(op="upload", path="FACTS.md")
    check("upload outside cv/ refused", not r.get("ok"), r)
    r = cmd(op="click", selector="#send")
    check("Send button refused", not r.get("ok") and "refused" in r.get("error", "") and text("#sent") == "0", r)
    r = cmd(op="fill", selector="#fname", value="Yaroslav")
    check("fill inside cross-origin iframe (frame search)", r.get("ok") and r.get("frame", "top") != "top", r)
    r = cmd(op="upload", selector="#ffile", path="cv/Yaroslav_Lukianets_CV.pdf")
    check("upload inside iframe", r.get("ok") and r.get("frame") != "top", r)
    r = cmd(op="click", text="Submit application")
    check("Submit in iframe refused", not r.get("ok") and "refused" in r.get("error", ""), r)
    r = cmd(op="text", frame="localhost")
    check("frame by URL part", r.get("ok") and "First name" in r["data"]["text"], r)
    r = cmd(op="snapshot")
    check("snapshot includes frames", r.get("ok") and r["data"].get("frames") and r["data"]["frames"][0].get("elements"), r.get("error"))
    r = cmd(op="eval", js="document.title")
    check("eval", r.get("ok") and r["data"]["value"] == "Bridge test", r)


def where():
    r = cmd(op="eval", js="location.href", frame="top")
    return r["data"]["value"] if r.get("ok") else f"<{r.get('error')}>"


def nav(name, expect, **kw):
    t0 = time.time()
    r = cmd(**kw)
    first_ok = r.get("ok")
    url = where()  # sent immediately: must reach the new page
    dt = time.time() - t0
    check(f"{name}: next command reaches the new page ({dt:.1f} s)", first_ok and expect in url, (r, url))


def navigation(rounds=2):
    for i in range(rounds):
        nav("navigate", "/app/page2", op="navigate", url="http://127.0.0.1:8767/app/page2")
        nav("click pushState button", "/app/spa/", op="click", selector="#spa")
        nav("navigate cross-origin", "localhost:8767/app/cross", op="navigate", url="http://localhost:8767/app/cross")
        nav("click a link (full page load)", "/app/page2", op="click", selector="#page2")
        nav("reload", "/app/page2", op="eval", js="setTimeout(() => location.reload(), 50); 1")
        nav("history.back", "/app/cross", op="eval", js="setTimeout(() => history.back(), 50); 1")
        nav("navigate back to 127.0.0.1", "127.0.0.1:8767/app/start", op="navigate", url="http://127.0.0.1:8767/app/start")


if __name__ == "__main__":
    if not bb.ping():
        sys.exit(f"no bridge on port {bb.PORT}")
    ops()
    navigation()
    print("FAILED: " + ", ".join(failures) if failures else "ALL OK")
    sys.exit(1 if failures else 0)
