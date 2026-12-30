#!/usr/bin/env python3
"""CDP screencast recorder for the Loom Crew walkthrough video.

Launches headless Chrome against the live UI, records a real browser
session via the DevTools Protocol (Page.startScreencast frames with wall
clock timestamps), drives the UI through Runtime.evaluate (fill goal,
click Run), and saves a final full-quality screenshot.

Usage:
    python tools/screencast.py --url https://... --goal "..." \
        --outdir /tmp/opencode/video --duration 420 [--start-delay 10]

Output:
    frames/frame_####.jpg + frames.tsv (elapsed_s \t path)
    final.png  (full-quality Page.captureScreenshot at the end)
"""
import argparse
import asyncio
import base64
import json
import os
import signal
import subprocess
import time
import urllib.request

PORT = 9222
W, H = 1600, 1000


def http_json(method: str, path: str):
    url = f"http://127.0.0.1:{PORT}{path}"
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def launch_chrome():
    proc = subprocess.Popen(
        [
            "google-chrome",
            "--headless=new",
            f"--remote-debugging-port={PORT}",
            f"--window-size={W},{H}",
            "--no-sandbox",
            "--disable-gpu",
            "--hide-scrollbars",
            "--force-device-scale-factor=1",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(50):
        try:
            http_json("GET", "/json/version")
            return proc
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("chrome did not start")


class CDP:
    """Single-reader CDP client: one recv loop demuxes responses (by id)
    and events (into a queue). websockets forbids concurrent recv."""

    def __init__(self, ws_url):
        self.ws_url = ws_url
        self._id = 0
        self.ws = None
        self._futures: dict = {}
        self._events: asyncio.Queue = asyncio.Queue()
        self._reader_task = None

    async def connect(self):
        import websockets

        self.ws = await websockets.connect(self.ws_url, max_size=64 * 1024 * 1024)
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self):
        try:
            while True:
                raw = await self.ws.recv()
                msg = json.loads(raw)
                mid = msg.get("id")
                if mid is not None and mid in self._futures:
                    fut = self._futures.pop(mid)
                    if not fut.done():
                        fut.set_result(msg)
                else:
                    await self._events.put(msg)
        except Exception:
            for fut in list(self._futures.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("cdp reader closed"))
            self._futures.clear()

    async def send(self, method, params=None):
        self._id += 1
        await self.ws.send(json.dumps({"id": self._id, "method": method, "params": params or {}}))
        return self._id

    async def call(self, method, params=None, timeout=30):
        mid = await self.send(method, params)
        fut = asyncio.get_running_loop().create_future()
        self._futures[mid] = fut
        msg = await asyncio.wait_for(fut, timeout)
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg.get("result", {})

    async def next_event(self, timeout=1.0):
        try:
            return await asyncio.wait_for(self._events.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def close(self):
        if self._reader_task:
            self._reader_task.cancel()
        try:
            await self.ws.close()
        except Exception:
            pass


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--goal", required=True)
    ap.add_argument("--urls", default="")
    ap.add_argument("--schema", default="auto")
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--duration", type=float, default=300)
    ap.add_argument("--start-delay", type=float, default=12, help="seconds of idle landing page before interaction")
    ap.add_argument("--wait-after-click", type=float, default=0, help="extra seconds after run reaches done/failed")
    args = ap.parse_args()

    os.makedirs(f"{args.outdir}/frames", exist_ok=True)
    tsv = open(f"{args.outdir}/frames.tsv", "w")
    t0 = time.time()

    chrome = launch_chrome()
    try:
        # open a tab with the target URL
        target = http_json("PUT", f"/json/new?{args.url}")
        ws_url = target["webSocketDebuggerUrl"]
        cdp = CDP(ws_url)
        await cdp.connect()
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("Page.startScreencast", {"format": "jpeg", "quality": 88, "maxWidth": W, "maxHeight": H})

        stop = asyncio.Event()
        n_frames = 0

        async def pump():
            nonlocal n_frames
            while not stop.is_set():
                msg = await cdp.next_event(timeout=0.5)
                if msg is None:
                    continue
                m = msg.get("method")
                if m == "Page.screencastFrame":
                    p = msg["params"]
                    n_frames += 1
                    path = f"{args.outdir}/frames/frame_{n_frames:05d}.jpg"
                    with open(path, "wb") as f:
                        f.write(base64.b64decode(p["data"]))
                    tsv.write(f"{time.time() - t0:.3f}\t{path}\n")
                    tsv.flush()
                    await cdp.send("Page.screencastFrameAck", {"sessionId": p["sessionId"]})

        pump_task = asyncio.create_task(pump())

        # wait until the UI is actually interactive (readiness poll, not sleep)
        ready = False
        for _ in range(30):
            r = await cdp.call(
                "Runtime.evaluate",
                {"expression": "!!document.querySelector('#goal') && !!document.querySelector('#go')",
                 "returnByValue": True},
                timeout=10,
            )
            if r.get("result", {}).get("value") is True:
                ready = True
                break
            await asyncio.sleep(1)
        print(f"[{time.time()-t0:6.1f}s] UI ready: {ready}", flush=True)
        if not ready:
            raise RuntimeError("UI never became ready — page did not render")

        # interact: fill the form and click Run
        await asyncio.sleep(args.start_delay)
        js = f"""
        (() => {{
          const goal = document.querySelector('#goal');
          const urls = document.querySelector('#urls');
          const schema = document.querySelector('#schema');
          goal.value = {json.dumps(args.goal)};
          urls.value = {json.dumps(args.urls)};
          schema.value = {json.dumps(args.schema)};
          document.querySelector('#go').click();
          return 'clicked';
        }})()
        """
        r = await cdp.call("Runtime.evaluate", {"expression": js, "returnByValue": True})
        print(f"[{time.time()-t0:6.1f}s] clicked Run -> {r.get('result', {}).get('value')}", flush=True)

        # record until duration expires (or a bit beyond if wait-after-click)
        deadline = t0 + args.duration + args.wait_after_click
        while time.time() < deadline and not stop.is_set():
            await asyncio.sleep(1)

        # final full-quality screenshot
        stop.set()
        await asyncio.sleep(0.6)
        shot = await cdp.call("Page.captureScreenshot", {"format": "png"}, timeout=60)
        with open(f"{args.outdir}/final.png", "wb") as f:
            f.write(base64.b64decode(shot["data"]))
        pump_task.cancel()
        print(f"[{time.time()-t0:6.1f}s] done: {n_frames} frames + final.png", flush=True)
    finally:
        tsv.close()
        chrome.send_signal(signal.SIGTERM)
        try:
            chrome.wait(timeout=10)
        except Exception:
            chrome.kill()


if __name__ == "__main__":
    asyncio.run(main())