"""Windows preview smoke test: never use the installed database or the live NAS."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

root = Path(tempfile.mkdtemp(prefix="shift-preview-")).resolve()
print(root, flush=True)
install = root / "package"
data = root / "profile"
data.mkdir()
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
(data / "settings.json").write_text(json.dumps({"port": port}))
with zipfile.ZipFile("dist-maintenance/ShiftPlanner-preview.zip") as archive:
    archive.extractall(install)
env = {k: v for k, v in os.environ.items() if not k.startswith("SHIFT_")}
env.update(SHIFT_PLANNER_NO_BROWSER="1", SHIFT_PLANNER_DATA_DIR=str(data))
exe = install / "ShiftPlanner.exe"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(route, payload=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/" + route,
                                 data=json.dumps(payload).encode() if payload is not None else None,
                                 headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=30) as response:
        return json.load(response)


def wait_for(version, expected):
    for _ in range(150):
        try:
            status = api("maintenance/status")
            if status["update"]["state"] == "failed":
                raise RuntimeError(status)
            if status["version"] == version and status["update"]["state"] == expected:
                print(status, flush=True)
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("No expected server response")


def launch():
    return subprocess.Popen([str(exe)], cwd=install, env=env, creationflags=subprocess.CREATE_NO_WINDOW)


process = launch()
wait_for("1.1.0", "ready")
assert launch().wait(timeout=30) == 0
assert api("health")["version"] == "1.1.0"
if "--browser" in sys.argv:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page()
        page.on("pageerror", lambda error: print(str(error), flush=True))
        page.goto(f"http://127.0.0.1:{port}/")
        page.locator('[data-view="operations"]').click()
        page.locator("#retention-monthly").wait_for()
        assert page.locator("#retention-monthly").input_value() == "24"
        page.locator('[data-update="now"]').click(timeout=18000)
        page.locator("dialog[open] button").last.click()
        page.locator("#retention-monthly").fill("18")
        assert page.locator('[data-update="now"]').is_disabled()
        page.locator("#retention-save").click()
        page.locator("dialog[open] button").first.click()
        page.wait_for_function("document.querySelector('#retention-result').textContent.includes('保存しました')")
        assert api("maintenance/retention")["monthly"] == 18
        page.goto("about:blank")
        browser.close()
        print("Browser PASS", flush=True)
api("periods", {"year": 2026, "month": 9})
before = api("stats")
assert before["periods"] == 1
assert api("maintenance/update", {"action": "later"})["success"]
assert api("health")["version"] == "1.1.0"
assert api("maintenance/update", {"action": "now", "dirty": False, "version": "1.1.1"})["success"]
wait_for("1.1.1", "current")
assert api("stats") == before
assert not list(install.glob(".shift-update-*"))
assert list((data / "backups").glob("*.zip"))
api("browser/closed", {})
assert process.wait(timeout=60) == 0
print("PASS")
