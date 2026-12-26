"""Open filled-in forms in Chrome and Firefox and read back what they show.

Both run hidden with a throwaway profile, so nobody's own browser, sign-ins or
settings are touched and the screen is not needed. For every page this saves a
screenshot. From Firefox it also reads the value of every box, because its PDF
viewer turns each one into an ordinary input.

    python browsers.py <output folder>

fills the sample forms (fill_forms.py), opens them in both, compares every value
Firefox shows with what the engine stored, and exits 1 if any differs. Chrome
shows a picture only, so its screenshots are for looking at.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import aiohttp
import fill_forms
import pymupdf

CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
FIREFOX = Path(r"C:\Program Files\Mozilla Firefox\firefox.exe")
SIZE = (1500, 2050)


class Remote:
    """One websocket to a browser: send a command, wait for its answer."""

    def __init__(self, socket) -> None:
        self.socket = socket
        self.count = 0

    async def __call__(self, method: str, params: dict | None = None, session: str = ""):
        self.count += 1
        message = {"id": self.count, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        await self.socket.send_json(message)
        while True:
            answer = await asyncio.wait_for(self.socket.receive_json(), 60)
            if answer.get("id") == self.count:
                if "error" in answer:
                    raise RuntimeError(f"{method}: {answer}")
                return answer["result"]


def _until_line(process: subprocess.Popen, pattern: str) -> str:
    """The first match in what a starting browser prints."""
    for line in process.stderr:
        if match := re.search(pattern, line):
            return match[1]
    raise RuntimeError("the browser ended before it was ready")


async def chrome(files: list[Path], out: Path, profile: Path) -> dict:
    process = subprocess.Popen(
        [
            str(CHROME),
            "--headless=new",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            f"--user-data-dir={profile}",
            f"--window-size={SIZE[0]},{SIZE[1]}",
            "about:blank",
        ],
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    try:
        url = _until_line(process, r"DevTools listening on (\S+)")
        async with aiohttp.ClientSession() as http, http.ws_connect(url, max_msg_size=0) as ws:
            call = Remote(ws)
            for path in files:
                with pymupdf.open(path) as doc:
                    pages = doc.page_count
                tabs = []
                for n in range(pages):  # open them all, so they load side by side
                    where = f"{path.as_uri()}#page={n + 1}&zoom=150&toolbar=0&navpanes=0"
                    target = (await call("Target.createTarget", {"url": where}))["targetId"]
                    how = {"targetId": target, "flatten": True}
                    tabs.append((await call("Target.attachToTarget", how))["sessionId"])
                await asyncio.sleep(4.0)
                for n, session in enumerate(tabs):
                    await call("Page.bringToFront", session=session)  # or it never draws
                    await asyncio.sleep(0.8)
                    shot = await call("Page.captureScreenshot", {"format": "png"}, session)
                    name = f"chrome-{path.stem}-{n + 1}.png"
                    (out / name).write_bytes(base64.b64decode(shot["data"]))
            await call("Browser.close")
    finally:
        _end(process)
    return {}


_READ = """(async () => {
  const find = () => window.wrappedJSObject?.PDFViewerApplication ?? window.PDFViewerApplication;
  for (let i = 0; i < 100 && !find(); i++) await new Promise(r => setTimeout(r, 100));
  const app = find();
  await app.initializedPromise;
  for (let i = 0; i < 100 && !app.pdfViewer?.pagesCount; i++)
    await new Promise(r => setTimeout(r, 100));
  await app.pdfViewer.pagesPromise;
  app.pdfViewer.currentScaleValue = "1.5";
  app.page = PAGE;
  const page = document.querySelector('.page[data-page-number="PAGE"]');
  for (let i = 0; i < 100 && !page.querySelector('.annotationLayer'); i++)
    await new Promise(r => setTimeout(r, 100));
  await new Promise(r => setTimeout(r, 700));
  const read = [...page.querySelectorAll('.annotationLayer [data-element-id]')].map(e => {
    const id = e.dataset.elementId, box = e.closest('section') ?? e;
    if (e.tagName === 'SELECT')
      return [id, e.name, 'choice', [...e.selectedOptions].map(o => o.text).join('|')];
    if (e.type === 'checkbox' || e.type === 'radio') return [id, e.name, e.type, e.checked];
    return [id, e.name, 'text', e.value ?? box.textContent];
  });
  const view = document.querySelector('#viewerContainer');
  view.scrollTop = page.offsetTop;
  await new Promise(r => setTimeout(r, 200));
  return JSON.stringify(read);
})()"""


async def firefox(files: list[Path], out: Path, profile: Path) -> dict:
    process = subprocess.Popen(
        [
            str(FIREFOX),
            "--headless",
            "--no-remote",
            "--profile",
            str(profile),
            "--remote-debugging-port=0",
            f"--width={SIZE[0]}",
            f"--height={SIZE[1]}",
        ],
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    values: dict[str, dict] = {}
    try:
        url = _until_line(process, r"WebDriver BiDi listening on (\S+)") + "/session"
        async with aiohttp.ClientSession() as http, http.ws_connect(url, max_msg_size=0) as ws:
            call = Remote(ws)
            await call("session.new", {"capabilities": {}})
            for path in files:  # each in a tab of its own
                tab = (await call("browsingContext.create", {"type": "tab"}))["context"]
                await call(
                    "browsingContext.setViewport",
                    {"context": tab, "viewport": {"width": SIZE[0], "height": SIZE[1]}},
                )
                with pymupdf.open(path) as doc:
                    pages = doc.page_count
                await call(
                    "browsingContext.navigate",
                    {"context": tab, "url": path.as_uri(), "wait": "complete"},
                )
                values[path.stem] = {}
                for n in range(pages):
                    answer = await call(
                        "script.evaluate",
                        {
                            "expression": _READ.replace("PAGE", str(n + 1)),
                            "target": {"context": tab},
                            "awaitPromise": True,
                        },
                    )
                    if answer["type"] != "success":
                        raise RuntimeError(f"{path.name} page {n + 1}: {answer}")
                    for xref, name, kind, value in json.loads(answer["result"]["value"]):
                        key = f"{n}:{int(re.match(r'(\d+)', xref)[1])}"
                        values[path.stem][key] = {"name": name, "kind": kind, "value": value}
                    shot = await call("browsingContext.captureScreenshot", {"context": tab})
                    name = f"firefox-{path.stem}-{n + 1}.png"
                    (out / name).write_bytes(base64.b64decode(shot["data"]))
            await call("browser.close")
    finally:
        _end(process)
    return values


def _end(process: subprocess.Popen) -> None:
    try:
        process.wait(8)
    except subprocess.TimeoutExpired:  # ours alone: end it and what it started
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False
        )


async def main(folder: Path, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    files = sorted(folder.resolve().glob("*.pdf"))
    home = Path(tempfile.mkdtemp(prefix="pdf-editor-browsers-"))
    try:
        for name in ("chrome", "firefox"):
            (home / name).mkdir()
        _, values = await asyncio.gather(
            chrome(files, out, home / "chrome"), firefox(files, out, home / "firefox")
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)
    (out / "firefox-values.json").write_text(
        json.dumps(values, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    return values


def _same(kind: str, shown, want) -> bool:
    """Firefox formats numbers ("1,061.45"), and drops a space from a comb box."""
    if isinstance(want, bool) or shown == want:
        return shown == want
    numbers = [re.sub(r"[,$% ]", "", str(v)) for v in (shown, want)]
    try:
        return abs(float(numbers[0]) - float(numbers[1])) < 0.005
    except ValueError:
        return kind == "comb" and numbers[0] == numbers[1]


def compare(shown: dict, expected: dict) -> list[str]:
    """One line for every box that does not show what the engine stored."""
    wrong = []
    for form, boxes in expected.items():
        checked = 0
        for key, box in boxes.items():
            if box["kind"] in ("signature", "button"):
                continue
            checked += 1
            got = shown[form].get(key, {}).get("value", "nothing at all")
            want = box["shown"] if box["kind"] in ("combo", "list") else box["value"]
            kind = "comb" if box["comb"] else box["kind"]
            if not _same(kind, got, want):
                wrong.append(f"{form} {box['name']!r}: Firefox shows {got!r}, stored {want!r}")
        print(f"{form}: {checked} boxes compared")
    return wrong


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    expected = fill_forms.main(folder)
    wrong = compare(asyncio.run(main(folder, folder / "browsers")), expected)
    print("\n".join(wrong) or "every box in Firefox shows what was stored")
    sys.exit(1 if wrong or not expected else 0)
